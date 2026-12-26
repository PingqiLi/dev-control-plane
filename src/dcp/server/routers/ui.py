"""Web UI and browser-facing JSON API router mixin."""

from __future__ import annotations

import json
import time
from typing import Any

from ...core import ConflictError, NotFoundError
from ...core.tasks.path_guidance import path_instruction
from ...core.tasks.path_scope import path_capabilities
from ...core.schema import check_exact_keys, check_text, require
from ...core.tasks import OPERATOR_PRIVILEGED_DECISION_ACTIONS
from ...core.tasks.fsm import compute_goal_blocked_summary
from ...executors import acceptance_batch_policy
from ...pipeline.compound import build_compound_global_overview, collect_compound_signals, load_task_receipts
from ...pipeline.compound.state import load_compound_state
from ...pipeline.patrol import board_health, index_patrol_findings_by_task
from ..ui import (
    _build_lease_acquired_map,
    _project_task_ui,
    project_logo_url,
    render_board_page,
    resolve_project_logo,
)
from ..ui.a2a import browser_message
from ..ui.board import _classify_board_tasks, _extract_preland_by_tid, board_blocked_summary
from ..ui.common import inbox_count
from ..ui.details import is_pre_land_review_enabled
from ..ui.scorecard import is_scored_goal_catalog
from ..ui_client import UIClient
from .base import HttpResponse
from .path_display import add_path_details, add_presentation, delivery_rows


def _aligned_tasks(records, alignments, receipts=None) -> list[dict[str, Any]]:
    tasks = []
    for record in records:
        task = record.to_dict()
        if record.task_id in alignments:
            task["context"] = {**(task.get("context") or {}), "goal_alignment": alignments[record.task_id]}
        receipt = (receipts or {}).get(record.task_id, {})
        add_presentation(task, receipt)
        tasks.append(task)
    return tasks


def _serialize_browser_task(task, description_sha=None):
    """Project editable and displayed fields without exposing the worker lease."""
    context = task.get("context") or {}
    public = {key: task.get(key) for key in (
        "task_id", "project_id", "title", "priority", "state", "updated_at", "acceptance",
        "exploratory_acceptance", "depends_on", "owned_paths", "reserved_paths", "max_auto_retries",
        "failure_count", "local_number",
    )}
    public["labels"] = [label for label in context.get("labels", []) if isinstance(label, str)]
    public["issue_number"] = context.get("issue_number") if type(context.get("issue_number")) is int else None
    public["pending_issue_create"] = bool((context.get("local_edit_drift") or {}).get("pending_issue_create"))
    public["rework_priority"] = bool(context.get("rework_priority"))
    sha = description_sha if description_sha is not None else context.get("description_cas_sha256")
    public["description_cas_sha256"] = public["expected_description_cas_sha256"] = sha
    return public


def _sanitize_browser_task_response(resp: HttpResponse) -> HttpResponse:
    if not isinstance(resp.body, dict):
        return resp
    body = dict(resp.body)
    for key in ("task", "followup_task"):
        if isinstance(body.get(key), dict):
            body[key] = _serialize_browser_task(body[key])
    return HttpResponse(resp.status, body, content_type=resp.content_type, headers=resp.headers)


class UiRouterMixin:
    """Handlers for `/`, `/ui/...`, and `/ui/api/...` endpoints."""

    ui_renderer: UIClient
    auth: Any
    db: Any
    github: Any
    notifications: Any
    ops: Any
    projects: Any
    tasks: Any
    proxy_access: Any

    def _authorize_ui_browser(self, headers: dict[str, str], scope: str, project_id: str | None) -> str:
        """Authorize UI actions via trusted proxy identity OR Bearer token (never leaks token to HTML)."""
        proxy_user = headers.get("x-dcp-proxy-user")
        if self.proxy_access.enabled and proxy_user:
            return proxy_user
        if self.auth is None:
            return "local"
        principal = self._authenticate(headers, scope, project_id)  # type: ignore[attr-defined]
        return principal.name

    def _handle_ui_manifest(self, params, raw_body, headers, query) -> HttpResponse:
        manifest = {
            "id": "/", "start_url": "/", "scope": "/", "display": "standalone",
            "name": "DCP TaskBoard", "short_name": "TaskBoard",
            "theme_color": "#171a21", "background_color": "#fafafb",
            "icons": [{"src": self.ui_renderer.asset_url("apple-touch-icon.png"), "sizes": "180x180", "type": "image/png"}],
        }
        return HttpResponse.asset("application/manifest+json", json.dumps(manifest))

    def _handle_ui_asset(self, params, raw_body, headers, query) -> HttpResponse:
        asset = self.ui_renderer.asset(params["name"], query.get("v"))
        return HttpResponse.public_asset(asset, query.get("v"), headers.get("if-none-match", ""))

    def _handle_ui_project_logo(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        proj = self.projects.get(pid)
        logo = resolve_project_logo(proj.to_dict())
        if logo is None:
            raise NotFoundError(f"logo not found for project '{pid}'")
        cache_ctrl = "private, max-age=3600" if query.get("v") == logo.sha256_short else "private, max-age=300"
        return HttpResponse(
            status=200,
            body={},
            content_type=logo.content_type,
            raw_bytes=logo.data,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": cache_ctrl,
                "Content-Security-Policy": (
                    "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"
                ),
            },
        )

    def _compute_board_revision(self, pid: str) -> str:
        with self.db.read() as conn:
            row = conn.execute("""
                SELECT COALESCE((SELECT version FROM kv_state WHERE project_id = p.project_id
                                 AND namespace = 'ui' AND key = 'board_revision'), 0)
                FROM projects p WHERE p.project_id = ?
            """, (pid,)).fetchone()
        if row is None:
            raise NotFoundError(f"board revision not found for project '{pid}'")
        return f"{row[0]:016x}"

    def _handle_ui_board_version(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        revision = self._compute_board_revision(pid)
        selected = query.get("task_id")
        version = {}
        if selected and query.get("revision") != revision:
            with self.db.read() as conn:
                row = conn.execute("SELECT updated_at FROM tasks WHERE project_id=? AND task_id=?", (pid, selected)).fetchone()
            version = {"selected_task_id": selected, "task_version": str(row[0]) if row else None}
        return HttpResponse(
            200,
            {
                "project_id": pid,
                "revision": revision, **version,
                "server_time": time.time(),
            },
            headers={"Cache-Control": "no-store"},
        )

    def _handle_ui_live_state(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        board_revision = self._compute_board_revision(pid)
        project = self.projects.get(pid)
        active_proj = project.to_dict()
        patrol_state = board_health(self.db, project.spec)
        task_records = self.tasks.list_tasks(pid)
        progress_data = self._progress_with_overall(pid, task_records)  # type: ignore[attr-defined]
        live_al_map = progress_data.pop("_task_alignment", None) or {}
        tasks_list = _aligned_tasks(task_records, live_al_map)
        ready_ids = {t.task_id for t in self.tasks.next_ready_tasks(pid, limit=20)}
        ops_list = self.ops.delivery_board(pid)
        acceptance_status = self._acceptance_status_dict(pid, task_records)  # type: ignore[attr-defined]
        pre_land_status = self._pre_land_status_dict(pid, limit=30, include_queue=True)  # type: ignore[attr-defined]
        patrol_enabled = patrol_state["enabled"]
        snapshot = self.ui_renderer.render(
            "live",
            active_project=active_proj,
            tasks=tasks_list,
            progress=progress_data,
            ready_next_ids=ready_ids,
            operations=ops_list,
            acceptance_status=acceptance_status,
            pre_land_status=pre_land_status,
            board_revision=board_revision,
            patrol_enabled=patrol_enabled,
            patrol_state=patrol_state,
        )
        return HttpResponse(200, snapshot, headers={"Cache-Control": "no-store"})

    def _ui_project_records(self, headers, requested_pid=None):
        principal = None
        if self.auth is not None and not (self.proxy_access.enabled and headers.get("x-dcp-proxy-user")):
            principal = self._authenticate(headers, "projects:read", requested_pid, allow_scoped_list=requested_pid is None)
            if requested_pid:
                self._authenticate(headers, "tasks:read", requested_pid)
        return self._visible_projects(principal)

    def _ui_compound_overview(self, projects, acceptance_by_project, *, include_governance_items: bool = True):
        overview = build_compound_global_overview(self.db, projects)
        for project in overview["projects"]:
            if not include_governance_items:
                project["open_governance_items"] = []
                continue
            items = project.get("open_governance_items", [])
            if any(t.get("state") == "awaiting_acceptance" for t in items):
                pid = project["project_id"]
                status = acceptance_by_project.get(pid) or self._acceptance_status_dict(pid)
                buckets = _classify_board_tasks(items, status)[0]
                for task in items:
                    task["ui_status"] = buckets[task["task_id"]]
        return overview

    def _handle_ui_compound_overview(self, params, raw_body, headers, query) -> HttpResponse:
        principal = None
        if self.auth is not None and not (self.proxy_access.enabled and headers.get("x-dcp-proxy-user")):
            principal = self._authenticate(headers, "projects:read", None, allow_scoped_list=True)
        can_read_tasks = principal is None or "tasks:read" in principal.scopes
        overview = self._ui_compound_overview(
            self._visible_projects(principal), {}, include_governance_items=can_read_tasks,
        )
        pids = [p["project_id"] for p in overview["projects"]]
        active_pid = str(query.get("active_pid") or "").strip()
        if active_pid not in pids:
            active_pid = pids[0] if pids else ""
        fragment = self.ui_renderer.render(
            "compound", overview=overview, active_pid=active_pid, ts_now=overview["generated_at"],
        )
        return HttpResponse(200, {**overview, "active_pid": active_pid, "html": fragment}, headers={"Cache-Control": "no-store"})

    def _handle_ui_compound_collect(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        result = collect_compound_signals(self.db, self.projects.get(pid).spec, require_enabled=True)
        return HttpResponse(200, result, headers={"Cache-Control": "no-store"})

    def _handle_ui_compound_adopt(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        result = self._compound_adopt(pid, params["prop_id"], raw_body, actor)
        return HttpResponse(200, result, headers={"Cache-Control": "no-store"})

    def _handle_ui_compound_dismiss(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        result = self._compound_dismiss(pid, params["prop_id"], raw_body, actor)
        return HttpResponse(200, result, headers={"Cache-Control": "no-store"})

    def _handle_ui_compound_curate(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        result = self._compound_curate(pid, raw_body, actor)
        return HttpResponse(200, result, headers={"Cache-Control": "no-store"})

    def _handle_ui_board_head(self, params, raw_body, headers, query) -> HttpResponse:
        proxy_ok = self.proxy_access.enabled and bool(headers.get("x-dcp-proxy-user"))
        requested_pid = params.get("pid")
        if requested_pid:
            if query.get("view") == "settings":
                self._settings_auth(headers, requested_pid, "tasks:read", "projects:read")  # type: ignore[attr-defined]
            elif self.auth is not None and not proxy_ok:
                self._authenticate(headers, "projects:read", requested_pid)  # type: ignore[attr-defined]
                self._authenticate(headers, "tasks:read", requested_pid)  # type: ignore[attr-defined]
            self.projects.get(requested_pid)
        elif self.auth is not None and not proxy_ok:
            principal = self._authenticate(headers, "projects:read", None, allow_scoped_list=True)  # type: ignore[attr-defined]
            first_pid = None
            with self.db.read() as conn:
                for (pid,) in conn.execute("SELECT project_id FROM projects ORDER BY project_id"):
                    if "*" in principal.projects or pid in principal.projects:
                        first_pid = str(pid)
                        break
            if first_pid is not None:
                self._authenticate(headers, "tasks:read", first_pid)  # type: ignore[attr-defined]
        return HttpResponse.html(200, "", extra_headers={"Cache-Control": "no-store"})

    def _handle_ui_board(self, params, raw_body, headers, query) -> HttpResponse:
        proxy_user = headers.get("x-dcp-proxy-user")
        requested_pid = params.get("pid")
        if requested_pid and query.get("view") == "settings":
            return self._handle_settings_page(params, raw_body, headers, query)
        all_project_recs = self._ui_project_records(headers, requested_pid)
        all_projects = [p.to_dict() for p in all_project_recs]
        allowed_pids = {str(p["project_id"]) for p in all_projects}
        state_counts_by_pid = {
            k: v for k, v in self.tasks.project_state_counts().items() if k in allowed_pids
        }
        escalated_by_pid = {
            k: v for k, v in self.tasks.escalated_preview_by_project(limit_per_project=4).items() if k in allowed_pids
        }
        uncertain_by_pid: dict[str, int] = {}
        with self.db.read() as conn:
            for urow in conn.execute(
                "SELECT project_id, COUNT(*) AS cnt FROM operations WHERE state = 'uncertain' GROUP BY project_id"
            ).fetchall():
                pid_k = str(urow["project_id"])
                if pid_k in allowed_pids:
                    uncertain_by_pid[pid_k] = int(urow["cnt"])
        active_key = requested_pid or (all_projects[0]["project_id"] if all_projects else None)
        logo_url_by_pid: dict[str, str] = {}
        for proj_d in all_projects:
            p_key = str(proj_d["project_id"])
            sc = state_counts_by_pid.get(p_key, {})
            open_cnt = sum(
                v for k, v in sc.items() if k not in ("done", "cancelled")
            )
            needs_preview = p_key != active_key and (sc.get("blocked") or sc.get("awaiting_acceptance"))
            records = self.tasks.list_tasks(p_key) if needs_preview else []
            manual = 0
            if records and sc.get("awaiting_acceptance"):
                status = self._acceptance_status_dict(p_key, records)
                manual = _classify_board_tasks([t.to_dict() for t in records], status)[1].get("manual_acceptance", 0)
            blocked_summary = compute_goal_blocked_summary(records)
            blocked_heads = blocked_summary["heads"]
            proj_d["ui_summary"] = {
                "total": sum(sc.values()) - sc.get("cancelled", 0),
                "open": open_cnt,
                "manual": manual,
                "inbox": inbox_count(sc.get("escalated", 0), uncertain_by_pid.get(p_key, 0), len(blocked_heads), manual),
                "active": sc.get("claimed", 0) + sc.get("verifying", 0),
                "escalated": sc.get("escalated", 0),
                "uncertain": uncertain_by_pid.get(p_key, 0),
                "awaiting": sc.get("awaiting_acceptance", 0),
                "blocked": sc.get("blocked", 0),
                "goal_blocked_heads_count": len(blocked_heads),
                "goal_blocked_downstream_count": blocked_summary["unique_downstream_count"],
                "goal_blocked_heads": blocked_heads[:5],
                "done": sc.get("done", 0),
                "escalated_items": escalated_by_pid.get(p_key, []),
            }
            logo = resolve_project_logo(proj_d)
            if logo is not None:
                logo_url = project_logo_url(p_key, logo)
                proj_d["ui_logo_url"] = logo_url
                logo_url_by_pid[p_key] = logo_url
        active_proj: dict[str, Any] | None = None
        if requested_pid:
            active_proj = self.projects.get(requested_pid).to_dict()
            if requested_pid in logo_url_by_pid:
                active_proj["ui_logo_url"] = logo_url_by_pid[requested_pid]
            else:
                active_logo = resolve_project_logo(active_proj)
                if active_logo is not None:
                    active_proj["ui_logo_url"] = project_logo_url(requested_pid, active_logo)
        elif all_projects:
            active_proj = all_projects[0]
            if not (self.proxy_access.enabled and proxy_user) and self.auth is not None:
                self._authenticate(headers, "tasks:read", active_proj["project_id"])  # type: ignore[attr-defined]

        tasks_list: list[dict[str, Any]] = []
        progress_data: dict[str, Any] | None = None
        ready_ids: set[str] = set()
        ops_list: list[dict[str, Any]] = []
        sync_status: dict[str, Any] | None = None
        acceptance_status: dict[str, Any] | None = None
        pre_land_status: dict[str, Any] | None = None
        board_revision = ""
        patrol_enabled = False
        patrol_state: dict[str, Any] | None = None
        notify_health: dict[str, Any] | None = None
        if active_proj is not None:
            pid = active_proj["project_id"]
            if not active_proj["config"].get("compound", {}).get("enabled"):
                _, knowledge = load_compound_state(self.db, pid)
                card_health = knowledge["card_health"]
                active_proj["has_compound_content"] = bool(
                    knowledge["pending_proposals"] or card_health.get("total") or card_health.get("active")
                )
            board_revision = self._compute_board_revision(pid)
            patrol_state = board_health(self.db, self.projects.get(pid).spec)
            task_records = self.tasks.list_tasks(pid)
            progress_data = self._progress_with_overall(pid, task_records)  # type: ignore[attr-defined]
            live_al_map = progress_data.pop("_task_alignment", None) or {}
            receipts = load_task_receipts(self.db, pid, (t.task_id for t in task_records))
            tasks_list = _aligned_tasks(task_records, live_al_map, receipts)
            ready_ids = {
                t.task_id
                for t in self.tasks.next_ready_tasks(pid, limit=20)
            }
            ops_list = delivery_rows(self.ops.delivery_board(pid))
            caps = path_capabilities(active_proj.get("config"))
            active_proj["path_capabilities"] = {**caps, "instruction": path_instruction(caps)}
            if len(task_records) <= 12:
                for record, row in zip(task_records, tasks_list):
                    add_path_details(self, record, row, ops_list, active_proj["config"], progress_data.get("active_leases") or ())
            sync_status = self.get_github_sync_status(pid)  # type: ignore[attr-defined]
            acceptance_status = self._acceptance_status_dict(pid, task_records)  # type: ignore[attr-defined]
            summary = next((p["ui_summary"] for p in all_projects if p["project_id"] == pid), {})
            blocked = board_blocked_summary(tasks_list, progress_data.get("goal_catalog"), progress_data.get("milestone_views"))
            heads = blocked["heads"]
            buckets = _classify_board_tasks(tasks_list, acceptance_status)[1]
            manual = buckets.get("manual_acceptance", 0)
            summary.update(goal_blocked_heads_count=len(heads), goal_blocked_heads=heads[:5], manual=manual,
                           goal_blocked_downstream_count=blocked["unique_downstream_count"],
                           inbox=inbox_count(buckets.get("escalated", 0), uncertain_by_pid.get(pid, 0), len(heads), manual))
            active_proj["ui_summary"] = summary
            pre_land_status = self._pre_land_status_dict(pid, limit=30, include_queue=True)  # type: ignore[attr-defined]
            active_spec = active_proj.get("spec") or active_proj
            active_cfg = active_proj.get("config") or (active_spec.get("config") if isinstance(active_spec, dict) else None)
            patrol_enabled = patrol_state["enabled"]
            if getattr(self, "notifications", None) is not None:
                notify_health = self.notifications.status_summary(
                    pid,
                    active_cfg if isinstance(active_cfg, dict) else None,
                )

        health = {
            "status": "ok",
            "writer_epoch": self.db.writer_epoch(),
            "storage": self._cached_storage_metrics(wait=False),  # type: ignore[attr-defined]
            "github_rate_limit": self.github.rate_limit_snapshot(),
        }
        raw_group_by = str(query.get("group_by") or query.get("group") or "status").strip().lower()
        group_by = raw_group_by if raw_group_by in ("status", "milestone", "domain") else "status"
        selected_milestone = str(query.get("milestone") or "").strip() or None
        markup = self.ui_renderer.render(
            "board", fallback=render_board_page,
            projects=all_projects,
            initial_view=query.get("view"),
            active_project=active_proj,
            tasks=tasks_list,
            progress=progress_data,
            ready_next_ids=ready_ids,
            operations=ops_list,
            health=health,
            portal_url=self.proxy_access.portal_url, portal_label=self.proxy_access.portal_label,
            user_login=proxy_user,
            sync_status=sync_status,
            acceptance_status=acceptance_status,
            pre_land_status=pre_land_status,
            board_revision=board_revision,
            patrol_enabled=patrol_enabled,
            patrol_state=patrol_state,
            notify_health=notify_health,
            scorecard_group=query.get("group", "") if query.get("view") == "scorecard" else None,
            scorecard_category=(query.get("category") or "").strip() or None if query.get("view") == "scorecard" else None,
            group_by=group_by,
            selected_milestone=selected_milestone,
            selected_task=query.get("task"),
        )
        return HttpResponse.html(200, markup)

    def _handle_ui_add_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor_user = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._add_task_impl(pid, self._parse_json(raw_body), actor=actor_user))  # type: ignore[attr-defined]

    def _handle_ui_update_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor_user = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._update_task_impl(
            pid, tid, self._parse_json(raw_body), actor=actor_user,
            require_operator=lambda: self._authorize_ui_browser(headers, "projects:write", pid),
        ))  # type: ignore[attr-defined]

    def _handle_ui_sync_github(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        return self._sync_github_impl(pid, self._parse_json(raw_body))  # type: ignore[attr-defined]

    def _handle_ui_reconcile_preview(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        return self._project_calibration_preview(pid)

    def _handle_ui_reconcile_full(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        return self._project_calibration_confirm(pid, self._parse_json(raw_body))

    def _handle_ui_reconcile_goal(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        return self._reconcile_goal_impl(pid, self._parse_json(raw_body), scoped=True)  # type: ignore[attr-defined]

    def _handle_ui_award_goal_nodes(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor_user = self._authorize_ui_browser(headers, "projects:write", pid)
        return self._award_goal_nodes_impl(pid, self._parse_json(raw_body), authorized_by=actor_user)  # type: ignore[attr-defined]

    def _handle_ui_claim_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        owner = self._authorize_ui_browser(headers, "tasks:write", pid)
        self._check_claim_orphan_gate(pid, tid, owner_thread=owner)
        try:
            record = self.tasks.claim_task(pid, tid, owner_thread=owner, harness="human")
        except ConflictError as exc:
            if str(exc).startswith("path lease conflict:"):
                self._maybe_trigger_event_patrol(pid, reason="claim_conflict")
            raise
        return HttpResponse(200, {"task_id": tid, "state": record.state})

    def _handle_ui_complete_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        bypass_acceptance = self._parse_strict_bool(body, "bypass_acceptance", False)  # type: ignore[attr-defined]
        scope = "projects:write" if bypass_acceptance else "tasks:write"
        actor = self._authorize_ui_browser(headers, scope, pid)
        return _sanitize_browser_task_response(self._complete_task_impl(
            pid, tid, body, actor=actor, require_operator=lambda: self._authorize_ui_browser(headers, "projects:write", pid),
        ))  # type: ignore[attr-defined]

    def _handle_ui_requeue_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        return _sanitize_browser_task_response(self._requeue_task_impl(
            pid, tid, body, actor=actor, require_operator=lambda: self._authorize_ui_browser(headers, "projects:write", pid),
        ))

    def _handle_ui_cancel_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._cancel_task_impl(pid, params["tid"], self._parse_json(raw_body), actor=actor))

    def _handle_ui_block_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._block_task_impl(pid, tid, self._parse_json(raw_body), actor=actor))  # type: ignore[attr-defined]

    def _handle_ui_unblock_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._unblock_task_impl(pid, tid, self._parse_json(raw_body), actor=actor))  # type: ignore[attr-defined]

    def _handle_ui_escalate_task(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        return _sanitize_browser_task_response(self._escalate_task_impl(
            pid, tid, self._parse_json(raw_body), actor=actor, default_source_kind="ui"
        ))  # type: ignore[attr-defined]

    def _handle_ui_submit_decision(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        raw_action = str(body.get("action") or "").strip().lower()
        if raw_action in OPERATOR_PRIVILEGED_DECISION_ACTIONS:
            resolved_action = raw_action
            actor = self._authorize_ui_browser(headers, "projects:write", pid)
        else:
            actor = self._authorize_ui_browser(headers, "tasks:write", pid)
            resolved_action = self._resolve_decision_action(pid, tid, body)  # type: ignore[attr-defined]
            if resolved_action in OPERATOR_PRIVILEGED_DECISION_ACTIONS:
                actor = self._authorize_ui_browser(headers, "projects:write", pid)
        return _sanitize_browser_task_response(self._submit_decision_impl(
            pid,
            tid,
            body,
            authorized_action=resolved_action,
            require_operator=lambda: self._authorize_ui_browser(headers, "projects:write", pid),
            actor=actor,
        ))  # type: ignore[attr-defined]

    def _handle_ui_reconcile_message(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        actor = self._authorize_ui_browser(headers, "tasks:write", pid)
        fields = ("detail", "note", "error", "external_ref")
        body = check_exact_keys(self._parse_json(raw_body), {"outcome"}, "reconciliation", optional=set(fields))
        outcome = body["outcome"]
        require(outcome in ("delivered", "failed"), "invalid reconciliation outcome")
        evidence = [check_text(body[key], key, max_len=512) for key in fields if key in body]
        detail = " · ".join(evidence) or ("人工确认已送达" if outcome == "delivered" else "人工确认未送达")
        message = self.coordination.reconcile(pid, params["mid"], outcome=outcome, detail=detail, actor=actor)
        message["delivery_confirmed"] = outcome == "delivered"
        return HttpResponse(200, {"message": browser_message(message)})

    def _handle_ui_task_detail(self, params, raw_body, headers, query) -> HttpResponse:
        pid, tid = params["pid"], params["tid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        task_records = self.tasks.list_tasks(pid)
        target = next((t for t in task_records if t.task_id == tid), None)
        if target is None:
            raise NotFoundError(f"task not found: {pid}/{tid}")
        task_state_map = {t.task_id: t.state for t in task_records}
        progress_data = self._progress_with_overall(pid, task_records)  # type: ignore[attr-defined]
        live_al_map = progress_data.pop("_task_alignment", None) or {}
        tasks_by_id = {t["task_id"]: t for t in _aligned_tasks(task_records, live_al_map)}
        td = tasks_by_id[tid]
        receipt = load_task_receipts(self.db, pid, [tid]).get(tid, {})
        add_presentation(td, receipt)
        node_code_by_id: dict[str, str] = {}
        goal_cat = progress_data.get("goal_catalog")
        if isinstance(goal_cat, dict):
            for grp in goal_cat.get("groups") or []:
                if isinstance(grp, dict):
                    for n in grp.get("nodes") or []:
                        if isinstance(n, dict) and n.get("id"):
                            node_code_by_id[str(n["id"])] = str(n.get("code") or n["id"])
            for gap in goal_cat.get("post_gate_gaps") or []:
                if isinstance(gap, dict) and gap.get("id"):
                    gid = str(gap["id"])
                    node_code_by_id.setdefault(gid, str(gap.get("code") or gid))
        proj = self.projects.get(pid)
        add_path_details(self, target, td, delivery_rows(self.ops.delivery_board(pid)), proj.spec.config,
                         progress_data.get("active_leases") or ())
        acc_pol = acceptance_batch_policy(proj.spec.config)
        signoff_ids = {str(x).strip() for x in (acc_pol.get("human_signoff_items") or []) if str(x).strip()}
        acc_st = self._acceptance_status_dict(pid, task_records)  # type: ignore[attr-defined]
        buckets = _classify_board_tasks(list(tasks_by_id.values()), acc_st)[0]
        for task_id, task in tasks_by_id.items():
            task["ui_status"] = buckets[task_id]
        bucket_key, bucket_lbl, bucket_cls = buckets[tid]
        projection = _project_task_ui(td, (bucket_key, bucket_lbl, bucket_cls))
        pre_land_status = self._pre_land_status_dict(pid, limit=30, include_queue=True)  # type: ignore[attr-defined]
        preland_info = _extract_preland_by_tid([td], pre_land_status).get(tid) or {}
        patrol_state = board_health(self.db, proj.spec)
        board_revision = self._compute_board_revision(pid)
        desc_info = self.tasks.read_task_text(pid, tid, "description")
        body_info = self.tasks.read_task_text(pid, tid, "issue_body")
        task_notifications: list[dict[str, Any]] = []
        if getattr(self, "notifications", None) is not None:
            task_notifications = self.notifications.list_notifications(project_id=pid, task_id=tid, limit=5)
        task_notifications = [{key: n.get(key) for key in (
            "state", "event_kind", "provider_id", "created_at", "updated_at", "subject", "last_error",
        )} for n in task_notifications]
        messages = [browser_message(m, tid) for m in self.coordination.recent_task_messages(pid, tid)]
        html_fragment = self.ui_renderer.render(
            "detail", t=td,
            active_pid=pid,
            task_state_map=task_state_map,
            goal_catalog=goal_cat, tasks_by_id=tasks_by_id,
            node_code_by_id=node_code_by_id,
            human_signoff_ids=signoff_ids,
            status_label=bucket_lbl,
            description_info=desc_info,
            issue_body_info=body_info,
            lease_acquired_by_tid=_build_lease_acquired_map(progress_data.get("active_leases")),
            pre_land_review_enabled=is_pre_land_review_enabled(proj.spec.config),
            a2a_messages=messages,
            owner_runtime=self.coordination.owner_runtime(pid, target.context.get("last_owner_harness"), target.owner_thread),
            task_notifications=task_notifications,
            bottlenecks=index_patrol_findings_by_task(patrol_state).get(tid, ()),
            scored_catalog=is_scored_goal_catalog(proj.spec.config),
        )
        return HttpResponse(
            200,
            {
                "task_id": tid,
                "task": _serialize_browser_task(td, desc_info["cas_sha256"]),
                "state": str(td.get("state") or ""),
                "bucket_key": bucket_key,
                "bucket_label": bucket_lbl,
                "bucket_cls": bucket_cls,
                "is_rework": bool(projection.is_rework),
                "preland_status": str(preland_info.get("status") or ""),
                "preland_label": str(preland_info.get("label") or ""),
                "preland_tip": str(preland_info.get("tip") or ""),
                "board_revision": board_revision,
                "description": desc_info["text"],
                "description_status": desc_info["status"],
                "description_cas_sha256": desc_info["cas_sha256"],
                "issue_body": body_info["text"],
                "issue_body_status": body_info["status"],
                "issue_body_cas_sha256": body_info["cas_sha256"],
                "notifications": task_notifications,
                "a2a_messages": messages,
                "html": html_fragment,
            },
        )

    def _handle_ui_acceptance_status(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:read", pid)
        return HttpResponse(200, self._acceptance_status_dict(pid))  # type: ignore[attr-defined]
