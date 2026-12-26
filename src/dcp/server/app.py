"""Hardened ControlPlaneApp with async OperationEngine routing, TaskBoard, Pull Runner API.

HTTP boundary guarantees:
- `/verify` and `/deliver` check `proj.state == 'active'`, reject caller-supplied `source_repo_path`,
  compute authoritative `changed_files` from trusted Git objects, and route through `OperationEngine`
  with real `lock_key` fencing (`branch:<target>` / plugin-resolved serialized resource locks).
- `GET /v1/projects` properly allows project-scoped principals (no false 403).
- `/health` uses cached metrics (30s TTL) to eliminate full-disk `rglob` IOPS DoS.
- `/gate` is strictly read-only (zero hidden write side effects).
- `/maintenance/prune` requires all-project admin scope (`project_id=None`) and `older_than_seconds >= 3600`.
- Adds Pull-based Runner endpoints (`/v1/runners/{claim,heartbeat,report}`), and TaskBoard endpoints.
- Webhook handler wires real `observe_pr` operations and hides unconfigured secret state as 401.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ..core import (
    Authenticator,
    AuthorizationError,
    ControlPlaneError,
    EventInbox,
    NotFoundError,
    OperationEngine,
    Principal,
    ProjectRegistry,
    ProjectSpec,
    ResourceCoordinator,
    ScheduleStore,
    StateDB,
    TaskBoard,
    ValidationError,
)
from ..core.schema import loads_strict_json
from ..executors import (
    DockerHostExecutor,
    DockerLimits,
    HostCapacityGate,
    WorkspaceManager,
)
from ..pipeline import VerificationService, WakeOutbox
from ..pipeline.git_backup import get_git_backup_status, sync_project_git_backup
from ..pipeline.merge import reconcile_pending_merge_intents
from ..pipeline.operator_notify import OperatorNotificationOutbox
from ..plugins import PluginRegistry, default_registry
from ..providers import GitHubProvider
from .services.delivery_service import DeliveryService
from .routers import (
    AcceptanceRouterMixin,
    CompoundRouterMixin,
    CoordinationRouterMixin,
    DeliverRouterMixin,
    HttpResponse,
    PatrolRouterMixin,
    Route,
    TasksRouterMixin,
    UiRouterMixin,
)
from ..core.service_presence import has_standalone_worker
from ..core.test_failures import TestFailureStore
from ..pipeline.review_policy import pre_land_config
from .routers.notify import NotifyRouterMixin
from .routers.settings import SettingsRouterMixin
from .routers.test_failures import TestFailuresRouterMixin
from .lifecycle import ShutdownController
from .observability import RuntimeMetrics, dispatch_observed
from .shadow_review import ShadowReviews
from .proxy_access import TrustedProxyConfig, is_loopback_host
from .ui_client import UIClient
from .ui_revision import install_board_revisions

__all__ = ["ControlPlaneApp", "HttpResponse", "Route"]


class ControlPlaneApp(
    SettingsRouterMixin,
    TasksRouterMixin,
    DeliverRouterMixin,
    AcceptanceRouterMixin,
    CompoundRouterMixin,
    CoordinationRouterMixin,
    PatrolRouterMixin,
    NotifyRouterMixin,
    TestFailuresRouterMixin,
    UiRouterMixin,
):
    """Core application wiring StateDB, OperationEngine, TaskBoard, Workspaces, GitHub & Plugins."""

    def __init__(
        self,
        db: StateDB,
        *,
        workspaces: WorkspaceManager | None = None,
        plugins: PluginRegistry | None = None,
        auth: Authenticator | None = None,
        webhook_secrets: dict[str, str] | None = None,
        github: GitHubProvider | None = None,
        proxy_access: TrustedProxyConfig | None = None,
        docker_limits: DockerLimits | None = None,
        capacity_gate: HostCapacityGate | None = None,
        capacity_db_path: Path | None = None,
    ) -> None:
        self.started_monotonic = time.monotonic()
        self.db = db
        self.ui_renderer = UIClient.configured()
        self.service_info: dict[str, Any] | None = None
        self.lifecycle = ShutdownController()
        self.metrics = RuntimeMetrics(db)
        self.shadow_reviews = ShadowReviews(db)
        install_board_revisions(db)
        self.workspaces = workspaces or WorkspaceManager(db.path.parent / "workspaces")
        self.workspaces.preserve_live_events = self.lifecycle.requeue_pre_merge.is_set
        self.plugins = plugins or default_registry()
        self.auth = auth
        self.webhook_secrets = dict(webhook_secrets or {})
        self.github = github or GitHubProvider()
        self.proxy_access = proxy_access or TrustedProxyConfig()
        self.capacity_gate = capacity_gate
        self.capacity_db_path = (
            Path(capacity_db_path).expanduser()
            if capacity_db_path is not None
            else (capacity_gate.db_path if capacity_gate is not None else db.path.parent / "host_capacity.sqlite3")
        )
        self.projects = ProjectRegistry(db)
        self.inbox = EventInbox(db)
        self.ops = OperationEngine(db)
        docker_exec = DockerHostExecutor(
            self.workspaces,
            db.cas,
            limits=docker_limits,
            capacity_gate=capacity_gate,
        )
        self.verifier = VerificationService(
            db, self.workspaces, docker_executor=docker_exec, capacity_gate=capacity_gate,
            maintenance_requeue=self.lifecycle.requeue_pre_merge.is_set,
        )
        self.test_failures = TestFailureStore(db)
        self.wakes = WakeOutbox(db)
        self.notifications = OperatorNotificationOutbox(db)
        self.schedules = ScheduleStore(db)
        self.tasks = TaskBoard(db, land_checklist=self._task_land_checklist)
        self.delivery = DeliveryService(self)
        self.resources = ResourceCoordinator(self.db)
        self._metrics_lock = threading.Condition()
        self._refreshing_storage = False
        self._cached_capacity = None
        self._cached_storage: tuple[float, dict[str, Any]] = (float("-inf"), dict.fromkeys(
            ("sampled_at", "sqlite_bytes", "wal_bytes", "wal_checkpoint", "capacity_db_bytes", "cas_bytes")))
        self._github_sync_status: dict[str, dict[str, Any]] = {}
        self._git_backup_cond = threading.Condition()
        self._git_backup_in_flight: set[str] = set()
        self._git_backup_pending: dict[str, tuple[str, bool]] = {}

        self._routes: tuple[Route, ...] = (
            Route("GET", re.compile(r"^/health$"), self._handle_health),
            Route("HEAD", re.compile(r"^/health$"), self._handle_health),
            # Readable TaskBoard Web UI + portal navigation routes
            Route("GET", re.compile(r"^/$"), self._handle_ui_board),
            Route("HEAD", re.compile(r"^/$"), self._handle_ui_board_head),
            Route("GET", re.compile(r"^/ui/?$"), self._handle_ui_board),
            Route("HEAD", re.compile(r"^/ui/?$"), self._handle_ui_board_head),
            Route("GET", re.compile(r"^/ui/system$"), self._handle_system_page),
            Route("HEAD", re.compile(r"^/ui/system$"), self._handle_system_page),
            Route("GET", re.compile(r"^/v1/system/overview$"), self._handle_system_overview),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/settings$"), self._handle_project_settings),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/settings/explain$"), self._handle_settings_explain),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/settings/patch-preview$"), self._handle_settings_preview),
            Route("GET", re.compile(r"^/ui/projects/(?P<pid>[^/]+)$"), self._handle_ui_board),
            Route("HEAD", re.compile(r"^/ui/projects/(?P<pid>[^/]+)$"), self._handle_ui_board_head),
            Route("GET", re.compile(r"^/app\.webmanifest$"), self._handle_ui_manifest),
            Route("HEAD", re.compile(r"^/app\.webmanifest$"), self._handle_ui_manifest),
            *(Route(method, re.compile(r"^/ui/assets/(?P<name>(?:app|dag|settings)\.(?:js|css)|theme\.js|(?:favicon|apple-touch-icon)\.png)$"),
                    self._handle_ui_asset) for method in ("GET", "HEAD")),
            Route("GET", re.compile(r"^/ui/assets/projects/(?P<pid>[^/]+)/logo$"), self._handle_ui_project_logo),
            Route("HEAD", re.compile(r"^/ui/assets/projects/(?P<pid>[^/]+)/logo$"), self._handle_ui_project_logo),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks$"), self._handle_ui_add_task),
            Route("PATCH", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)$"), self._handle_ui_update_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/sync-github$"), self._handle_ui_sync_github),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/goal-catalog/reconcile$"), self._handle_ui_reconcile_goal),
            Route("GET", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/goal-catalog/reconcile/preview$"), self._handle_ui_reconcile_preview),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/goal-catalog/reconcile/full$"), self._handle_ui_reconcile_full),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/goal-catalog/award$"), self._handle_ui_award_goal_nodes),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/claim$"), self._handle_ui_claim_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/complete$"), self._handle_ui_complete_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/requeue$"), self._handle_ui_requeue_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/cancel$"), self._handle_ui_cancel_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/block$"), self._handle_ui_block_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/unblock$"), self._handle_ui_unblock_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/escalate$"), self._handle_ui_escalate_task),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/decision$"), self._handle_ui_submit_decision),
            Route("GET", re.compile(r"^/ui/api/compound/overview$"), self._handle_ui_compound_overview),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/compound/collect$"), self._handle_ui_compound_collect),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/compound/proposals/(?P<prop_id>[^/]+)/adopt$"), self._handle_ui_compound_adopt),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/compound/proposals/(?P<prop_id>[^/]+)/dismiss$"), self._handle_ui_compound_dismiss),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/compound/curate$"), self._handle_ui_compound_curate),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/messages/(?P<mid>[^/]+)/reconcile$"), self._handle_ui_reconcile_message),
            Route("GET", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/detail$"), self._handle_ui_task_detail),
            Route("GET", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/acceptance/batch-status$"), self._handle_ui_acceptance_status),
            Route("GET", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/board-version$"), self._handle_ui_board_version),
            Route("GET", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/live-state$"), self._handle_ui_live_state),
            # Core API routes
            Route("GET", re.compile(r"^/v1/projects$"), self._handle_list_projects),
            Route("PATCH", re.compile(r"^/v1/projects/(?P<pid>[^/]+)$"), self._handle_update_project),
            Route("POST", re.compile(r"^/v1/projects$"), self._handle_register_project),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)$"), self._handle_get_project),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pause$"), self._handle_pause_project),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/resume$"), self._handle_resume_project),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/status$"), self._handle_project_status),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/guide$"), self._handle_project_guide),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/events$"), self._handle_enqueue_event),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/webhooks/github$"), self._handle_github_webhook),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/verify$"), self._handle_verify),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/test-failures$"), self._handle_list_test_failures),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/test-failures/rerun$"), self._handle_rerun_test_failures),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/test-failures/(?P<case_id>[^/]+)$"), self._handle_get_test_failure),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/test-failures/(?P<case_id>[^/]+)/note$"), self._handle_note_test_failure),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/gate$"), self._handle_gate),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/deliver$"), self._handle_deliver),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/land$"), self._handle_land),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/git-backup/status$"), self._handle_git_backup_status),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/git-backup/sync$"), self._handle_git_backup_sync),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/schedules$"), self._handle_list_schedules),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/schedules$"), self._handle_upsert_schedule),
            Route("DELETE", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/schedules/(?P<sid>[^/]+)$"), self._handle_delete_schedule),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/operations$"), self._handle_list_ops),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/operations$"), self._handle_submit_op),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/operations/(?P<op_id>[^/]+)$"), self._handle_get_op),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/operations/(?P<op_id>[^/]+)/cancel$"), self._handle_cancel_op),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/operations/(?P<op_id>[^/]+)/resolve$"), self._handle_resolve_op),
            Route("POST", re.compile(r"^/v1/maintenance/prune$"), self._handle_prune),
            *self.coordination_routes(),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/messages/(?P<mid>[^/]+)/reply$"),
                  self._handle_find_reply),
            # Multi-agent TaskBoard blackboard + GitHub Issues sync routes
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks$"), self._handle_add_task),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks$"), self._handle_list_tasks),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/next$"), self._handle_next_tasks),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/consolidate$"), self._handle_consolidate_tasks),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/sync-github$"), self._handle_sync_github_issues),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/goal-catalog/reconcile$"), self._handle_reconcile_goal),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/goal-catalog/reconcile/preview$"), self._handle_reconcile_preview),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/goal-catalog/reconcile/full$"), self._handle_reconcile_full),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/goal-catalog/award$"), self._handle_award_goal_nodes),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)$"), self._handle_get_task),
            Route("PATCH", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)$"), self._handle_update_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/notes$"), self._handle_append_task_note),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/context$"), self._handle_task_context),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/spec-rev$"), self._handle_task_spec_rev),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/audit$"), self._handle_list_audit),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/claim$"), self._handle_claim_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/heartbeat$"), self._handle_heartbeat_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/path-observations$"),
                  self._handle_path_observations),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/ack-spec$"), self._handle_ack_task_spec),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/release-paths$"), self._handle_release_task_paths),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/evidence-wait$"), self._handle_evidence_wait),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/rebuttals$"), self._handle_rebuttal),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/complete$"), self._handle_complete_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/fail$"), self._handle_fail_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/requeue$"), self._handle_requeue_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/cancel$"), self._handle_cancel_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/block$"), self._handle_block_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/unblock$"), self._handle_unblock_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/escalate$"), self._handle_escalate_task),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/tasks/(?P<tid>[^/]+)/decision$"), self._handle_submit_decision),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pre-land-reviews$"), self._handle_pre_land_status),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pre-land-reviews/purge-stale$"), self._handle_pre_land_purge_stale),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pre-land-reviews/claim$"), self._handle_pre_land_claim),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pre-land-reviews/(?P<fp>[0-9a-f]{64})/heartbeat$"), self._handle_pre_land_heartbeat),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/pre-land-reviews/(?P<fp>[0-9a-f]{64})/report$"), self._handle_pre_land_report),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/acceptance/batch-status$"), self._handle_acceptance_status),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/acceptance/run-state$"), self._handle_acceptance_run_state),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/acceptance/apply-verdicts$"), self._handle_apply_acceptance_verdicts),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/progress$"), self._handle_progress),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/goals/orchestration$"), self._handle_goal_orchestration),
            Route("GET", re.compile(r"^/v1/compound/overview$"), self._handle_compound_global_overview),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/status$"), self._handle_compound_status),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/cards$"), self._handle_compound_cards),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/collect$"), self._handle_compound_collect),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/proposals/(?P<prop_id>[^/]+)/adopt$"), self._handle_compound_adopt),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/proposals/(?P<prop_id>[^/]+)/dismiss$"), self._handle_compound_dismiss),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/proposals/backfill$"), self._handle_compound_backfill_proposals),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/curate$"), self._handle_compound_curate),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/dossier$"), self._handle_compound_dossier),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/compound/runs$"), self._handle_compound_run),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/acceptance/(?P<tid>[^/]+)/request$"), self._handle_ui_request_acceptance),
            # Current board health and operator remediation
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/patrol$"), self._handle_get_patrol),
            Route("POST", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/patrol/run$"), self._handle_run_patrol),
            Route("POST", re.compile(r"^/ui/api/projects/(?P<pid>[^/]+)/patrol/release-expired$"), self._handle_ui_release_expired),
            # Pull-based cross-host runner endpoints
            Route("POST", re.compile(r"^/v1/runners/claim$"), self._handle_runner_claim),
            Route("POST", re.compile(r"^/v1/runners/heartbeat$"), self._handle_runner_heartbeat),
            Route("POST", re.compile(r"^/v1/runners/report$"), self._handle_runner_report),
            # Operator notification outbox & Pull Relay endpoints
            Route("GET", re.compile(r"^/v1/operator-notifications$"), self._handle_list_operator_notifications),
            Route("GET", re.compile(r"^/v1/operator-notifications/health$"), self._handle_operator_notifications_health),
            Route("POST", re.compile(r"^/v1/operator-notifications/claim$"), self._handle_claim_operator_notifications),
            Route("POST", re.compile(r"^/v1/operator-notifications/test$"), self._handle_test_operator_notification),
            Route("POST", re.compile(r"^/v1/operator-notifications/(?P<nid>[^/]+)/settle$"), self._handle_settle_operator_notification),
            Route("POST", re.compile(r"^/v1/operator-notifications/(?P<nid>[^/]+)/reconcile$"), self._handle_reconcile_operator_notification),
        )

    def reconcile_on_startup(self) -> dict[str, Any]:
        """Reconcile dead verification runs, orphan containers, capacity leases, pending merge intents & workspaces."""
        projects = self.projects.list()
        for project in projects:
            try:
                self.plugins.get(project.spec.adapter)
            except NotFoundError as exc:
                raise ValidationError(f"project {project.spec.project_id}: {exc}") from exc
        docker_exec = self.verifier.docker_executor
        listed = docker_exec.list_managed_containers()
        managed_containers = listed.get("containers") or []
        run_reconcile = self.verifier.reconcile_running_runs(
            owner_id=self.workspaces.owner_id,
            current_boot_epoch=docker_exec.boot_epoch,
            managed_containers=managed_containers,
        )
        active_runs = set(run_reconcile["active_run_ids"])
        containers = docker_exec.reconcile_orphan_containers(
            active_run_ids=active_runs,
            managed_containers=listed,
        )
        owner_prefix = f"{self.workspaces.owner_id}:"
        curr_boot_prefix = f"{self.workspaces.owner_id}:{docker_exec.boot_epoch}:"
        keep_lease_owners: set[str] = set()
        for entry in list(containers.get("preserved") or ()) + list(containers.get("failed_details") or ()):
            epoch = str(entry.get("boot_epoch") or "")
            rid = str(entry.get("run_id") or "")
            lane = str(entry.get("lane") or "")
            if epoch and rid and lane:
                keep_lease_owners.add(f"{self.workspaces.owner_id}:{epoch}:{rid}:{lane}")
        stale_leases = (
            self.capacity_gate.clear_stale_leases(
                owner_prefix=owner_prefix,
                exclude_prefix=curr_boot_prefix,
                active_owners=keep_lease_owners,
            )
            if self.capacity_gate is not None
            else 0
        )
        merge_intents = reconcile_pending_merge_intents(self.db, projects)
        stale_ws = self.workspaces.cleanup_stale_runs(active_run_ids=active_runs)
        pruned_mirrors = self.workspaces.prune_mirror_worktrees()
        local_nums = self.tasks.ensure_local_numbers()
        return {
            "owner_id": self.workspaces.owner_id,
            "active_running_runs": sorted(active_runs),
            "interrupted_running_runs": run_reconcile["interrupted_run_ids"],
            "containers": containers,
            "stale_capacity_leases_cleared": stale_leases,
            "merge_intents": merge_intents,
            "stale_workspaces_removed": stale_ws,
            "mirrors_pruned": pruned_mirrors,
            "local_task_numbers_initialized": local_nums,
        }

    @staticmethod
    def _is_html_ui_path(path: str, headers: dict[str, str]) -> bool:
        if path in ("/", "/ui", "/ui/", "/ui/system") or (path.startswith("/ui/projects/") and not path.startswith("/ui/api/")):
            return True
        accept = (headers.get("accept") or "").lower()
        return "text/html" in accept and not path.startswith(("/v1/", "/ui/api/", "/health"))

    def _check_browser_csrf(
        self,
        method: str,
        path: str,
        hdrs: dict[str, str],
        client_host: str | None,
    ) -> None:
        if method == "POST" and re.fullmatch(r"/v1/projects/[^/]+/webhooks/github", path):
            return
        local_api = self.auth is None and not self.proxy_access.enabled
        if local_api and (client_host is not None or "host" in hdrs):
            authority = re.fullmatch(
                r"(\[[0-9a-fA-F:.]*:[0-9a-fA-F:.]*\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?",
                hdrs.get("host", "").strip(),
            )
            if (
                not authority
                or not is_loopback_host(authority[1])
                or (authority[2] is not None and not 1 <= int(authority[2]) <= 65535)
            ):
                raise AuthorizationError("forbidden: local requests require a loopback Host")
        if method in ("GET", "HEAD", "OPTIONS") or not path.startswith(("/ui/api/", "/v1/")):
            return
        ui_api = path.startswith("/ui/api/")
        media_type = hdrs.get("content-type", "").split(";", 1)[0].strip().lower()
        if (ui_api or local_api) and ("content-type" in hdrs or (local_api and client_host is not None)):
            if media_type != "application/json":
                raise AuthorizationError("forbidden: mutating requests require Content-Type: application/json")
        if self.proxy_access.enabled:
            return
        host = hdrs.get("host", "").strip().lower()
        for header in ("origin", "referer"):
            if header not in hdrs:
                continue
            try:
                origin = urlsplit(hdrs[header].strip())
                if (
                    origin.scheme in ("http", "https") and origin.hostname and origin.username is None
                    and origin.netloc.lower() == host
                    and (self.auth is not None or is_loopback_host(origin.hostname))
                ):
                    continue
            except ValueError:
                pass
            raise AuthorizationError(f"forbidden: cross-origin {header} rejected")

    def dispatch(
        self,
        method: str,
        path: str,
        *,
        raw_body: bytes = b"",
        headers: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        client_host: str | None = None,
        access_logger: logging.Logger | None = None,
    ) -> HttpResponse:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        return dispatch_observed(
            lambda trace: self._dispatch(method, path, raw_body, hdrs, query or {}, client_host, trace),
            method, hdrs, self.metrics, logger=access_logger,
        )

    def _dispatch(self, method, path, raw_body, hdrs, qry, client_host, trace):
        try:
            if self.proxy_access.identity_header.lower() != "x-dcp-proxy-user":
                hdrs.pop("x-dcp-proxy-user", None)
            proxy_user = self.proxy_access.check_request(
                method, path, hdrs, client_host=client_host, has_bearer_auth=self.auth is not None,
            )
            if proxy_user:
                hdrs["x-dcp-proxy-user"] = proxy_user
            else:
                hdrs.pop("x-dcp-proxy-user", None)
            self._check_browser_csrf(method, path, hdrs, client_host)
            for route in self._routes:
                if route.method != method:
                    continue
                match = route.pattern.match(path)
                if match is not None:
                    template = path
                    for name in reversed(match.groupdict()):
                        start, end = match.span(name)
                        if start >= 0:
                            template = template[:start] + "{" + name + "}" + template[end:]
                    trace["route"] = template
                    decoded_params: dict[str, str] = {}
                    for k, v in match.groupdict().items():
                        dec = unquote(v) if isinstance(v, str) else v
                        if isinstance(dec, str) and ("\x00" in dec or "/" in dec):
                            raise ValidationError(f"invalid URL-encoded character in path parameter '{k}'")
                        decoded_params[k] = dec
                    return route.handler(decoded_params, raw_body, hdrs, qry)
            raise NotFoundError(f"route not found: {method} {path}")
        except ControlPlaneError as exc:
            if self._is_html_ui_path(path, hdrs) and method in ("GET", "HEAD"):
                if method == "HEAD":
                    return HttpResponse.html(exc.http_status, "", extra_headers={"Cache-Control": "no-store"})
                return HttpResponse.html(
                    exc.http_status,
                    self.ui_renderer.render(
                        "error",
                        status=exc.http_status,
                        title=exc.code.replace("_", " ").title(),
                        message=str(exc),
                        portal_url=self.proxy_access.portal_url, portal_label=self.proxy_access.portal_label,
                    ),
                )
            return HttpResponse(exc.http_status, {"error": exc.code, "message": str(exc)})
        except (KeyError, ValueError, TypeError) as exc:
            return HttpResponse(400, {"error": "validation_error", "message": f"invalid request parameter: {exc}"})

    def _authenticate(
        self,
        headers: dict[str, str],
        scope: str,
        project_id: str | None = None,
        *,
        allow_scoped_list: bool = False,
    ) -> Principal:
        if self.auth is None:
            return Principal(name="local", projects=frozenset({"*"}), scopes=frozenset({scope}))
        principal = self.auth.authenticate_header(headers.get("authorization"))
        if allow_scoped_list:
            # Verify scope only; caller filters returned rows by `principal.projects`
            if scope not in principal.scopes:
                principal.require(scope, "*")
            return principal
        principal.require(scope, project_id)
        return principal

    @staticmethod
    def _parse_json(raw_body: bytes) -> dict[str, Any]:
        if not raw_body:
            return {}
        data = loads_strict_json(raw_body, max_bytes=512 * 1024)
        if not isinstance(data, dict):
            raise ValidationError("request body must be a JSON object")
        return data

    def _cached_storage_metrics(
        self, *, ttl_seconds: float = 30.0, wait: bool = True
    ) -> dict[str, Any]:
        with self._metrics_lock:
            while True:
                ts, data = self._cached_storage
                if data and time.monotonic() - ts < ttl_seconds:
                    return dict(data)
                if not self._refreshing_storage:
                    break
                if not wait:
                    return dict(data)
                self._metrics_lock.wait()
            self._refreshing_storage = True
            if not wait:
                try:
                    if not self.lifecycle.start_background("storage-metrics", self._refresh_storage_metrics):
                        self._refreshing_storage = False
                except RuntimeError:
                    logging.getLogger(__name__).warning("Could not start storage metrics refresh", exc_info=True)
                    self._cached_storage = (time.monotonic(), data)
                    self._refreshing_storage = False
                return dict(data)
        return self._refresh_storage_metrics()

    def _refresh_storage_metrics(self) -> dict[str, Any]:
        try:
            cas_st = self.db.cas.stats()
            def size(path):
                try:
                    return path.stat().st_size
                except FileNotFoundError:
                    return 0
            capacity = self.capacity_gate.db_path if self.capacity_gate else self.capacity_db_path
            with self.db.read() as conn:
                maintenance = {key.removeprefix("maintenance."): json.loads(value) for key, value in
                               conn.execute("SELECT key,value FROM meta WHERE key GLOB 'maintenance.*'")}
            fresh = {
                "sampled_at": time.time(),
                "wal_checkpoint": self.db.checkpoint(),
                "sqlite_bytes": size(self.db.path),
                "wal_bytes": size(Path(str(self.db.path) + "-wal")),
                "cas_bytes": cas_st.total_allocated_bytes,
                "capacity_db_bytes": size(capacity) + size(Path(str(capacity) + "-wal")),
                "maintenance": maintenance,
                "cas_logical_bytes": cas_st.total_stored_bytes,
                "cas_allocated_bytes": cas_st.total_allocated_bytes,
                "cas_objects": cas_st.object_count,
            }
            capacity_summary = self.capacity_gate.summary() if self.capacity_gate else None
            with self._metrics_lock:
                self._cached_capacity = capacity_summary
                self._cached_storage = (time.monotonic(), fresh)
            return dict(fresh)
        except Exception:
            logging.getLogger(__name__).warning("Could not refresh storage metrics", exc_info=True)
            with self._metrics_lock:
                _, cached = self._cached_storage
                self._cached_storage = (time.monotonic(), cached)
                return dict(cached)
        finally:
            with self._metrics_lock:
                self._refreshing_storage = False
                self._metrics_lock.notify_all()

    # --- Core Health & Project Handlers ---

    def _handle_health(self, params, raw_body, headers, query) -> HttpResponse:
        body: dict[str, Any] = {
            "status": "ok",
            "writer_epoch": self.db.writer_epoch(),
            "plugins": self.plugins.list_names(),
            "storage": self._cached_storage_metrics(wait=False),
        }
        body["service"] = {**(self.service_info or {}), "maintenance_requeue": True}
        if self.service_info:
            body["service"]["standalone_worker"] = has_standalone_worker(self.db.path)
        if self.capacity_gate is not None:
            body["capacity"] = self._cached_capacity or {}
        return HttpResponse(200, body)

    def _handle_find_reply(self, params, raw_body, headers, query) -> HttpResponse:
        """Look up a receipt by its indexed return address, even in a full inbox."""
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT message_id FROM task_messages WHERE project_id = ? AND in_reply_to = ? "
                "AND (? IS NULL OR kind = ?) AND state NOT IN ('expired', 'suppressed') AND expires_at > ? ORDER BY seq LIMIT 1",
                (pid, params["mid"], query.get("kind"), query.get("kind"), time.time()),
            ).fetchone()
        reply = None
        if row is not None:
            try:
                reply = self.coordination.read_message(pid, row["message_id"])
            except NotFoundError:
                pass  # A terminal receipt may be pruned between lookup and read.
        return HttpResponse(200, {"reply": reply})

    def _visible_projects(self, principal: Principal | None):
        records = self.projects.list()
        if principal is not None and "*" not in principal.projects:
            return [p for p in records if p.spec.project_id in principal.projects]
        return records

    def _handle_list_projects(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate(headers, "projects:read", allow_scoped_list=True)
        items = [p.to_dict() for p in self._visible_projects(principal)]
        return HttpResponse(200, {"projects": items})

    def _handle_register_project(self, params, raw_body, headers, query) -> HttpResponse:
        self._authenticate(headers, "projects:write", None)
        spec = ProjectSpec.from_dict(self._parse_json(raw_body))
        pre_land_config(spec)
        self.plugins.get(spec.adapter)
        return HttpResponse(201, {"project": self.projects.register(spec).to_dict()})

    def _handle_update_project(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        body = self._parse_json(raw_body)
        if "changes" in body or body.get("settings_action") is True or "x-dcp-proxy-user" in headers:
            return self._apply_settings(pid, body, headers)
        self._authenticate(headers, "projects:write", pid)
        expected = body.pop("expected_updated_at", None)
        spec = ProjectSpec.from_dict(body)
        if spec.project_id != pid:
            raise ValidationError("project_id must match path")
        pre_land_config(spec)
        self.plugins.get(spec.adapter)
        return HttpResponse(200, {"project": self.projects.update_config(spec, expected_updated_at=expected).to_dict()})

    def _handle_get_project(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "projects:read", pid)
        return HttpResponse(200, {"project": self.projects.get(pid).to_dict()})

    def _handle_pause_project(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        if self._parse_json(raw_body).get("settings_action") is True:
            self._authorize_ui_browser(headers, "projects:write", pid)
            project = self.projects.set_state(pid, "paused")
            return HttpResponse(200, {"state": project.state})
        self._authenticate(headers, "projects:write", pid)
        return HttpResponse(200, {"project": self.projects.set_state(pid, "paused").to_dict()})

    def _handle_resume_project(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        on_resume = lambda conn, ts: self.coordination.notify_project_resumed(conn, pid, now=ts)
        if self._parse_json(raw_body).get("settings_action") is True:
            self._authorize_ui_browser(headers, "projects:write", pid)
            project = self.projects.set_state(pid, "active", on_resume=on_resume)
            return HttpResponse(200, {"state": project.state})
        self._authenticate(headers, "projects:write", pid)
        return HttpResponse(200, {"project": self.projects.set_state(pid, "active", on_resume=on_resume).to_dict()})

    def trigger_git_backup_async(
        self,
        project_id: str,
        *,
        reason: str = "post_land",
        force_check: bool = False,
    ) -> bool:
        """Non-blocking single-flight async backup sync (coalesces bursts so latest HEAD is never missed)."""
        try:
            proj = self.projects.get(project_id)
        except Exception:
            return False
        if proj.state != "active" or not proj.spec.config.get("git_backup", {}).get("enabled"):
            return False

        def _worker(cur_reason: str = reason, cur_force: bool = force_check) -> None:
            next_reason: str | None = cur_reason
            next_force = cur_force
            while next_reason is not None:
                try:
                    live_proj = self.projects.get(project_id)
                    if live_proj.state == "active":
                        sync_project_git_backup(
                            self.db,
                            live_proj.spec,
                            force_check=next_force,
                            reason=next_reason,
                        )
                except Exception:
                    logging.getLogger(__name__).exception("Git backup failed for %s", project_id)
                with self._git_backup_cond:
                    queued = self._git_backup_pending.pop(project_id, None)
                    if queued is None:
                        self._git_backup_in_flight.discard(project_id)
                        self._git_backup_cond.notify_all()
                        return
                    next_reason, next_force = queued

        with self._git_backup_cond:
            if self.lifecycle.stopping.is_set():
                return False
            if project_id in self._git_backup_in_flight:
                old_reason, old_force = self._git_backup_pending.get(project_id, (reason, False))
                self._git_backup_pending[project_id] = (reason or old_reason, old_force or force_check)
                return True
            if not self.lifecycle.start_background(f"git-backup-{project_id[:12]}", _worker):
                return False
            self._git_backup_in_flight.add(project_id)
            return True

    def wait_for_git_backup(self, project_id: str, *, timeout: float = 10.0) -> bool:
        """Wait until any in-flight async git backup for `project_id` finishes (used in tests/shutdown)."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._git_backup_cond:
            while project_id in self._git_backup_in_flight or project_id in self._git_backup_pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._git_backup_cond.wait(timeout=remaining)
            return True

    def record_github_sync_status(self, project_id: str, status: dict[str, Any]) -> None:
        with self._metrics_lock:
            self._github_sync_status[project_id] = dict(status)

    def get_github_sync_status(self, project_id: str) -> dict[str, Any] | None:
        with self._metrics_lock:
            val = self._github_sync_status.get(project_id)
            return dict(val) if val is not None else None

    def _handle_project_status(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "operations:read", pid)
        proj = self.projects.get(pid)
        return HttpResponse(
            200,
            {
                "project": proj.to_dict(),
                "events": self.inbox.stats(project_id=pid),
                "operations": self.ops.stats(project_id=pid),
                "metrics": {**self.metrics.snapshot(), "oldest_queued_age_seconds": self.ops.oldest_queue_age(pid)},
                "tasks": self.tasks.progress_summary(pid),
                "schedules": [s.to_dict() for s in self.schedules.list_schedules(pid)],
                "git_backup": get_git_backup_status(self.db, proj.spec),
                "storage": self._cached_storage_metrics(),
            },
        )
