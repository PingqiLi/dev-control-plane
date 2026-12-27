"""Delivery, verification, gate, land, events, schedules, ops, runner router mixin."""

from __future__ import annotations
from dcp.server.services.event_dispatch import EVENT_DISPATCH_AUTH_KEY, resolve_event_dispatch_scope

import subprocess
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..services import path_delivery
from ...core.review_policy import review_pre_land_cfg
from ...core import continuation_recovery, delivery_supersede
from ...core.merge_recovery import retire_older
from ...core import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    Principal,
    ProjectSpec,
    StaleClaimError,
    ValidationError,
    verify_github_hmac,
)
from ...core.contracts import RunSpec
from ...core.verify_policy import new_verify_attempt_id
from ...core.verification_evidence import local_checks
from ...core.schedules import validate_schedule_kind
from ...core.projects import is_patrol_enabled
from ...core.policy import delivery_mode_for
from ...core.schema import check_finite_number, check_git_sha, loads_strict_json, sha256_json
from ...core.tasks import build_spec_status, get_claim_spec_rev, get_task_spec_rev
from ...executors.workspace import validate_local_repo_path
from ...pipeline import (
    PATROL_AGGREGATE_KEY,
    PATROL_ALLOWED_SCHEDULE_PAYLOAD_KEYS,
    PATROL_SCHEDULE_ID,
    evaluate_gate,
    validate_catalog_governance_diff,
    validate_land_catalog_guard,
)
from ...pipeline.git_backup import get_git_backup_status, sync_project_git_backup
from ...pipeline.merge import (
    MAX_EXPLICIT_COMMIT_MESSAGE_BYTES,
    candidate_delivery_path_changes,
    is_commit_ancestor,
)
from ...plugins.protocol import resolve_merge_lock_key
from ...providers.github import validate_pr_target
from ..services.scheduled_verify import advance_cursor
from ..services.runner_claims import build_runner_run_spec, claim_runner_work
from ..services.task_notifications import notify_uncertain_operation
from .base import HttpResponse


def _normalize_commit_message(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError("commit_message must be a string")
    if len(raw.encode("utf-8")) > MAX_EXPLICIT_COMMIT_MESSAGE_BYTES:
        raise ValidationError(
            f"commit_message exceeds maximum size of {MAX_EXPLICIT_COMMIT_MESSAGE_BYTES} bytes"
        )
    return raw if raw.strip() else None


def _candidate_diff_error(exc: subprocess.TimeoutExpired | OSError) -> HttpResponse:
    if isinstance(exc, subprocess.TimeoutExpired):
        return HttpResponse(503, {
            "error": "authoritative_diff_timeout",
            "message": "Git timed out computing the candidate diff. Retry dcp land.",
        })
    return HttpResponse(503, {
        "error": "authoritative_diff_unavailable",
        "message": f"Git could not read the candidate diff: {exc}. Retry dcp land.",
    })


RUNNER_CLAIMABLE_KINDS: frozenset[str] = frozenset({"verify"})
DEFAULT_RUNNER_SUPPORTED_EXECUTORS: frozenset[str] = frozenset({"local_sandbox", "docker_host"})


class DeliverRouterMixin:
    """Handlers for events, verify, gate, deliver, land, schedules, ops, prune, runners."""

    db: Any
    github: Any
    inbox: Any
    ops: Any
    plugins: Any
    projects: Any
    schedules: Any
    tasks: Any
    verifier: Any
    webhook_secrets: dict[str, str]
    workspaces: Any

    def _resolve_authoritative_base_sha(
        self, spec: ProjectSpec, *, base_sha: str | None, head_sha: str | None
    ) -> str | None:
        repo_path = spec.config.get("verify", {}).get("repo_path") or spec.config.get("goal_catalog", {}).get("repo_path")
        if not repo_path:
            return base_sha
        repo = Path(str(repo_path))
        eff_base = base_sha
        if not eff_base and repo.exists():
            target_branch = str(spec.config.get("merge", {}).get("target_branch", spec.default_branch))
            proc = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{target_branch}"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                eff_base = proc.stdout.strip()
        if eff_base and eff_base == head_sha and base_sha is None and repo.exists():
            # When verifying a commit already at target branch HEAD, diff against its first parent
            # so targeted selection still knows what files that commit changed.
            parent_proc = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", f"{head_sha}^"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if parent_proc.returncode == 0 and parent_proc.stdout.strip():
                eff_base = parent_proc.stdout.strip()
        return eff_base

    def _authoritative_changed_files(
        self, spec: ProjectSpec, *, base_sha: str | None, head_sha: str, require_pinned_diff: bool = False
    ) -> tuple[tuple[str, ...], bool]:
        """Return the trusted diff and whether Git successfully computed it."""
        repo_path = spec.config.get("verify", {}).get("repo_path")
        if repo_path:
            try:
                eff_base = self._resolve_authoritative_base_sha(spec, base_sha=base_sha, head_sha=head_sha)
                if eff_base:
                    changed = self.workspaces.changed_files_between(
                        spec.project_id, Path(str(repo_path)), eff_base, head_sha
                    )
                    return changed, True
            except (ValidationError, OSError, subprocess.TimeoutExpired) as exc:
                if not require_pinned_diff and spec.config.get("merge", {}).get("frozen_migration_prefixes"):
                    return (), False
                if base_sha is not None or not isinstance(exc, ValidationError):
                    raise
        return (), False

    def _validate_and_attest_catalog_governance(
        self,
        proj_spec: ProjectSpec,
        *,
        headers: dict[str, str],
        principal: Principal,
        body: dict[str, Any],
        changed: tuple[str, ...],
        base_sha: str | None,
        head_sha: str,
        task_id: str | None,
    ) -> dict[str, Any] | None:
        """Enforce mechanical separation between catalog governance changes and score awards."""
        cfg = proj_spec.config.get("goal_catalog")
        repo_relpath = (
            str(cfg.get("repo_relpath") or "").strip().lstrip("/")
            if isinstance(cfg, dict)
            else ""
        )
        raw_gov_reason = body.get("catalog_governance_reason")
        comment_affected = bool(body.get("comment_affected_issues", False))
        gov_reason: str | None = None
        if raw_gov_reason is not None:
            if not isinstance(raw_gov_reason, str) or not raw_gov_reason.strip():
                raise ValidationError("catalog_governance_reason must be a non-empty string when provided")
            gov_reason = raw_gov_reason.strip()
            if len(gov_reason) > 500:
                raise ValidationError("catalog_governance_reason exceeds 500 characters")
            if task_id:
                raise AuthorizationError(
                    "self-grading blocked: catalog_governance_reason cannot be combined with task_id"
                )
            if not repo_relpath:
                raise ValidationError(
                    f"project '{proj_spec.project_id}' does not configure goal_catalog.repo_relpath"
                )
            if repo_relpath not in changed:
                raise ValidationError(
                    f"catalog_governance_reason was provided, but commit {head_sha[:12]} does not modify '{repo_relpath}'"
                )
        elif comment_affected:
            raise ValidationError("comment_affected_issues requires catalog_governance_reason")

        if not repo_relpath or repo_relpath not in changed:
            return None

        # Rules 1 & 2: Never allow task-scoped lands or mixed code+catalog commits.
        base_err = validate_land_catalog_guard(
            proj_spec,
            changed,
            task_id=task_id,
            allow_catalog_update=True,
            catalog_governance_reason=gov_reason,
        )
        if base_err is not None:
            raise AuthorizationError(base_err)

        # Rule 3: Protected catalog governance requires an explicit reason AND projects:write RBAC scope.
        require_explicit = bool(isinstance(cfg, dict) and cfg.get("require_explicit_catalog_accept", False))
        enforce_governance_guard = require_explicit or bool(gov_reason)
        if not enforce_governance_guard:
            return None

        if require_explicit and not gov_reason:
            raise AuthorizationError(
                f"catalog governance reason required: '{repo_relpath}' is protected "
                f"(require_explicit_catalog_accept=true); pass catalog_governance_reason for rule/structure changes "
                f"(earned score increases must use `dcp acceptance award` or independent acceptance review)."
            )
        self._authenticate(headers, "projects:write", proj_spec.project_id)  # type: ignore[attr-defined]

        # Rule 4: Mechanical anti-score-inflation diff check on actual Git objects.
        repo_path_str = str(
            (cfg.get("repo_path") if isinstance(cfg, dict) else None)
            or (proj_spec.config.get("verify") or {}).get("repo_path")
            or ""
        ).strip()
        eff_base = self._resolve_authoritative_base_sha(proj_spec, base_sha=base_sha, head_sha=head_sha)
        diff_summary: dict[str, Any] = {}
        if repo_path_str and Path(repo_path_str).exists():
            repo_path = Path(repo_path_str)
            new_text = self.workspaces.read_file_at_commit(
                proj_spec.project_id, repo_path, head_sha, repo_relpath
            )
            if new_text is None:
                raise AuthorizationError(
                    f"catalog governance blocked: cannot delete protected goal catalog '{repo_relpath}'"
                )
            new_raw = loads_strict_json(new_text, max_bytes=1024 * 1024)
            if not isinstance(new_raw, dict):
                raise ValidationError(f"goal catalog '{repo_relpath}' must be a JSON object")
            old_raw: dict[str, Any] | None = None
            if eff_base:
                old_text = self.workspaces.read_file_at_commit(
                    proj_spec.project_id, repo_path, eff_base, repo_relpath
                )
                if old_text is not None:
                    parsed_old = loads_strict_json(old_text, max_bytes=1024 * 1024)
                    if isinstance(parsed_old, dict):
                        old_raw = parsed_old
            diff_err, diff_summary = validate_catalog_governance_diff(old_raw, new_raw)
            if diff_err is not None:
                raise AuthorizationError(diff_err)
        else:
            raise AuthorizationError(
                f"catalog governance blocked: canonical repository unavailable to verify '{repo_relpath}' diff"
            )

        return {
            "authorized": True,
            "principal": principal.name,
            "project_id": proj_spec.project_id,
            "repo_relpath": repo_relpath,
            "base_sha": eff_base,
            "commit_sha": head_sha,
            "reason": gov_reason or "catalog governance update",
            "comment_affected_issues": comment_affected,
            "diff": diff_summary,
            "attested_at": time.time(),
        }

    def _handle_enqueue_event(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "events:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        raw_payload = body.get("payload", {})
        payload: Any = dict(raw_payload) if isinstance(raw_payload, dict) else raw_payload
        if isinstance(payload, dict):
            # Never trust caller-supplied internal dispatch authority metadata.
            payload.pop(EVENT_DISPATCH_AUTH_KEY, None)
            if "dispatch_operation" in payload and payload["dispatch_operation"] is not None:
                kind, req_scope = resolve_event_dispatch_scope(payload["dispatch_operation"])
                op_principal = self._authenticate(headers, req_scope, pid)  # type: ignore[attr-defined]
                op_payload = payload.get("operation_payload")
                if (
                    isinstance(op_payload, dict)
                    and "source_repo_path" in op_payload
                    and op_payload["source_repo_path"] is not None
                ):
                    raise ValidationError("source_repo_path must come from protected project config, not event payload")
                if "source_repo_path" in payload and payload["source_repo_path"] is not None:
                    raise ValidationError("source_repo_path must come from protected project config, not event payload")
                payload["dispatch_operation"] = kind
                payload[EVENT_DISPATCH_AUTH_KEY] = {
                    "principal": op_principal.name or principal.name,
                    "scope": req_scope,
                    "kind": kind,
                    "project_id": pid,
                }
        rec, created = self.inbox.enqueue(
            project_id=pid,
            event_id=str(body["event_id"]),
            aggregate_key=str(body["aggregate_key"]),
            coalesce_key=body.get("coalesce_key"),
            payload=payload,
            source="api",
        )
        return HttpResponse(202, {"created": created, "event": rec.to_dict()})

    def _handle_github_webhook(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        secret = self.webhook_secrets.get(pid)
        if not secret:
            raise AuthenticationError("webhook authentication failed")
        verify_github_hmac(raw_body, headers.get("x-hub-signature-256"), secret)
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        delivery_id = headers.get("x-github-delivery") or f"gh-{uuid.uuid4().hex}"
        gh_event = headers.get("x-github-event", "unknown")
        pr_obj = body.get("pull_request")
        pr_num = pr_obj.get("number") if isinstance(pr_obj, dict) else body.get("number")
        head_sha = (
            (pr_obj.get("head") or {}).get("sha")
            if isinstance(pr_obj, dict) and isinstance(pr_obj.get("head"), dict)
            else None
        )
        agg = f"pr:{pr_num}" if isinstance(pr_num, int) else f"repo:{gh_event}"
        payload: dict[str, Any] = {
            "event": gh_event,
            "action": body.get("action"),
            "pr": pr_num if isinstance(pr_num, int) else None,
            "head_sha": head_sha,
        }
        if isinstance(pr_num, int):
            payload["dispatch_operation"] = "observe_pr"
            payload["operation_payload"] = {"pr": pr_num, "head_sha": head_sha}
        rec, created = self.inbox.enqueue(
            project_id=pid,
            event_id=delivery_id,
            aggregate_key=agg,
            coalesce_key=f"gh-observe:{agg}",
            payload=payload,
            source="github_webhook",
        )
        return HttpResponse(202, {"created": created, "event": rec.to_dict()})

    def _handle_verify(self, params, raw_body, headers, query) -> HttpResponse:
        """Queue exact-commit verification through OperationEngine (never trust caller repo_path)."""
        pid = params["pid"]
        principal = self._authenticate(headers, "verify:run", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        if "source_repo_path" in body and body["source_repo_path"] is not None:
            raise ValidationError("source_repo_path must come from protected project config, not API payload")
        proj = self.projects.get(pid)
        if proj.state != "active":
            continuation_recovery.record_pause_and_raise(self.db, pid, body, op_kind="verify")
        mode = str(body.get("mode", "targeted"))
        raw_targeted = body.get("targeted_nodeids")
        targeted_lane = str(body.get("targeted_lane") or "").strip() or None
        targeted_nodeids: list[str] = []
        if raw_targeted is not None:
            from ...pipeline.targeted_rerun import validate_targeted_nodeids

            if not isinstance(raw_targeted, list):
                raise ValidationError("targeted_nodeids must be a list of strings")
            targeted_nodeids = list(validate_targeted_nodeids(raw_targeted))
            mode = "targeted_rerun"
        if mode not in ("targeted", "full", "precheck", "targeted_rerun"):
            raise ValidationError(f"unsupported verify mode: {mode}")
        if mode == "targeted_rerun" and not targeted_nodeids:
            raise ValidationError("targeted_rerun mode requires non-empty targeted_nodeids")
        agg = str(body["aggregate_key"])
        commit_sha = check_git_sha(body["commit_sha"], "commit_sha")
        base_sha = body.get("base_sha")
        if base_sha is not None:
            check_git_sha(base_sha, "base_sha")
        changed, _ = self._authoritative_changed_files(
            proj.spec, base_sha=base_sha, head_sha=commit_sha, require_pinned_diff=True
        )
        default_prefix = "verify" if mode == "targeted" else f"verify-{mode}"
        allow_reuse = False if mode == "targeted_rerun" else self._parse_strict_bool(body, "allow_reuse", True)
        op_id = body.get("operation_id")
        if op_id is None:
            op_id = f"{default_prefix}:{agg}:{commit_sha[:12]}" if allow_reuse else new_verify_attempt_id()
        op_payload: dict[str, Any] = {
            "commit_sha": commit_sha,
            "base_sha": base_sha,
            "changed_files": list(changed),
            "mode": mode,
            "allow_reuse": allow_reuse,
        }
        if targeted_nodeids:
            op_payload["targeted_nodeids"] = targeted_nodeids
            op_payload["targeted_lane"] = targeted_lane
        op, created = self.ops.submit(
            project_id=pid,
            operation_id=op_id,
            aggregate_key=agg,
            kind="verify",
            payload=op_payload,
            authority={"principal": principal.name},
        )
        return HttpResponse(
            202,
            {
                "created": created,
                "mode": mode,
                "changed_files": list(changed),
                "operation": op.to_dict(),
            },
        )

    def _handle_list_schedules(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        self.projects.get(pid)
        return HttpResponse(200, {"schedules": [s.to_dict() for s in self.schedules.list_schedules(pid)]})

    def _handle_upsert_schedule(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "projects:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        schedule_id = str(body["schedule_id"])
        kind = validate_schedule_kind(body["kind"])
        raw_payload = body.get("payload", {})
        if not isinstance(raw_payload, dict):
            raise ValidationError("schedule payload must be a JSON object")
        payload = dict(raw_payload)
        if kind == "patrol":
            if schedule_id != PATROL_SCHEDULE_ID:
                raise ValidationError(f"patrol schedule_id must be '{PATROL_SCHEDULE_ID}'")
            extra_keys = sorted(set(payload.keys()) - PATROL_ALLOWED_SCHEDULE_PAYLOAD_KEYS)
            if extra_keys:
                raise ValidationError(f"patrol schedule payload has disallowed keys: {extra_keys}")
            if bool(body.get("enabled", True)):
                proj = self.projects.get(pid)
                if not is_patrol_enabled(proj.spec.config):
                    raise ConflictError(
                        f"patrol is disabled for project '{pid}'; enable config.patrol.enabled first"
                    )
        rec = self.schedules.upsert(
            project_id=pid,
            schedule_id=schedule_id,
            kind=kind,
            interval_seconds=float(body["interval_seconds"]),
            payload=payload,
            enabled=bool(body.get("enabled", True)),
            next_run_at=float(body["next_run_at"]) if body.get("next_run_at") is not None else None,
        )
        return HttpResponse(200, {"schedule": rec.to_dict()})

    def _handle_delete_schedule(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        sid = params["sid"]
        self._authenticate(headers, "projects:write", pid)  # type: ignore[attr-defined]
        deleted = self.schedules.delete(pid, sid)
        if not deleted:
            raise NotFoundError(f"schedule not found: {pid}/{sid}")
        return HttpResponse(200, {"deleted": True, "project_id": pid, "schedule_id": sid})

    def _handle_gate(self, params, raw_body, headers, query) -> HttpResponse:
        """Strictly read-only readiness evaluation (never triggers write side effects)."""
        pid = params["pid"]
        self._authenticate(headers, "facts:read", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        plugin = self.plugins.get(proj.spec.adapter)
        agg = str(body["aggregate_key"])
        head = check_git_sha(body["commit_sha"], "commit_sha")
        base_sha = body.get("base_sha")
        changed, verified = self._authoritative_changed_files(proj.spec, base_sha=base_sha, head_sha=head)
        v = self.verifier.latest_for_head(pid, agg, head)
        # Only read persisted review observations stored by trusted collectors (never trust caller review_input!)
        kv = self.db.kv_get(pid, "review_observations", f"{agg}:{head}")
        review_input = kv[1] if kv is not None else {}
        decision = evaluate_gate(
            proj.spec,
            plugin,
            aggregate_key=agg,
            head_sha=head,
            changed_files=changed,
            changed_files_verified=verified,
            verification=v,
            review_input=review_input,
            merged=bool(body.get("merged", False)),
        )
        return HttpResponse(200, {"decision": decision.to_dict()})

    def _handle_deliver(self, params, raw_body, headers, query) -> HttpResponse:
        """Queue fenced delivery (verify + gate + CAS merge) through OperationEngine with lock_key."""
        pid = params["pid"]
        principal = self._authenticate(headers, "deliver:submit", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        if "source_repo_path" in body and body["source_repo_path"] is not None:
            raise ValidationError("source_repo_path must come from protected project config, not API payload")
        proj = self.projects.get(pid)
        if proj.state != "active":
            raise ConflictError(f"project '{pid}' is paused")
        if any(body.get(k) is not None for k in ("task_id", "claim_token", "ack_spec_rev")):
            raise ValidationError("task-linked deliveries require /land")
        agg = str(body["aggregate_key"])
        head = check_git_sha(body["commit_sha"], "commit_sha")
        expected_base = body.get("expected_base_sha")
        if expected_base is not None:
            check_git_sha(expected_base, "expected_base_sha")
        clean_commit_message = _normalize_commit_message(body.get("commit_message"))
        merge_cfg = proj.spec.config.get("merge") if isinstance(proj.spec.config.get("merge"), dict) else {}
        target_branch = str(merge_cfg.get("target_branch", proj.spec.default_branch))
        pr_number = body.get("pr_number")
        snapshot = {}
        if delivery_mode_for(proj.spec.provider, proj.spec.config) == "github_pr":
            snapshot = self._land_candidate_snapshot(proj.spec, head, target_branch, pr_number, expected_base)
        diff_base = snapshot.get("authoritative_base_sha") or expected_base
        if not diff_base and path_delivery.adaptive(proj.spec.config):
            diff_base = self._resolve_authoritative_base_sha(proj.spec, base_sha=None, head_sha=head)
        changed, verified = self._authoritative_changed_files(proj.spec, base_sha=diff_base, head_sha=head)
        catalog_governance = self._validate_and_attest_catalog_governance(
            proj.spec,
            headers=headers,
            principal=principal,
            body=body,
            changed=changed,
            base_sha=diff_base,
            head_sha=head,
            task_id=None,
        )

        if verified:
            path_delivery.check_unbound(self.db, proj.spec, changed, catalog_governance, diff_base, head)
        # Serialized resource locks serialize end-to-end; ordinary branch delivers verify in parallel
        # and serialize only during the narrow CAS merge critical section in worker.py.
        plugin = self.plugins.get(proj.spec.adapter)
        requires_serial_lock, merge_lock_key = resolve_merge_lock_key(
            plugin.merge,
            proj.spec,
            target_branch=target_branch,
            changed_files=changed,
        )
        serialize_verify = bool(merge_cfg.get("serialize_deliver_verify", False))
        lock_key = merge_lock_key if (requires_serial_lock or serialize_verify) else None
        op_id = str(body.get("operation_id") or f"deliver:{agg}:{head[:12]}")
        op, created = self.ops.submit(
            project_id=pid,
            operation_id=op_id,
            aggregate_key=agg,
            lock_key=lock_key,
            kind="deliver",
            payload={
                **snapshot,
                "target_branch": target_branch,
                "commit_sha": head,
                "expected_base_sha": expected_base,
                "changed_files": list(changed),
                "changed_files_verified": verified,
                "merge_lock_key": merge_lock_key,
                "owner_target": body.get("owner_target"),
                "pr_number": body.get("pr_number"),
                "allow_reuse": bool(body.get("allow_reuse", True)),
                "commit_message": clean_commit_message,
                "catalog_governance": catalog_governance,
            },
            authority={"principal": principal.name},
        )
        return HttpResponse(
            202,
            {
                "created": created,
                "operation": op.to_dict(),
                "lock_key": lock_key,
                "merge_lock_key": merge_lock_key,
                "catalog_governance": catalog_governance,
            },
        )

    def _handle_list_ops(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        try:
            limit = int(query.get("limit", 50))
        except ValueError as exc:
            raise ValidationError("limit must be an integer") from exc
        if not 1 <= limit <= 500:
            raise ValidationError("limit must be between 1 and 500")
        ops = self.ops.list(project_id=pid, state=query.get("state"), kind=query.get("kind"), limit=limit)
        return HttpResponse(200, {"operations": [op.to_dict() for op in ops]})

    def _handle_get_op(self, params, raw_body, headers, query) -> HttpResponse:
        pid, op_id = params["pid"], params["op_id"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        return HttpResponse(200, {"operation": self.ops.get(pid, op_id).to_dict()})

    def _handle_submit_op(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "operations:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        kind = str(body["kind"]).strip()
        restricted_routes = {
            "deliver": "/v1/projects/{pid}/deliver or /v1/projects/{pid}/land",
            "verify": "/v1/projects/{pid}/verify",
            "git_backup": "/v1/projects/{pid}/git-backup/sync",
            "flush_wakes": "dedicated wake endpoints",
        }
        if kind in restricted_routes:
            raise ValidationError(f"{kind} operations must be submitted via {restricted_routes[kind]}")
        aggregate_key = str(body["aggregate_key"])
        lock_key = body.get("lock_key")
        payload = body.get("payload", {})
        if kind == "patrol":
            if aggregate_key != PATROL_AGGREGATE_KEY:
                raise ValidationError(f"patrol operation aggregate_key must be '{PATROL_AGGREGATE_KEY}'")
            if lock_key is not None:
                raise ValidationError("patrol operations must not set lock_key")
            if not isinstance(payload, dict) or payload:
                raise ValidationError("patrol operation payload must be an empty JSON object")
            proj = self.projects.get(pid)
            if not is_patrol_enabled(proj.spec.config):
                raise ConflictError(
                    f"patrol is disabled for project '{pid}'; enable config.patrol.enabled first"
                )
        op, created = self.ops.submit(
            project_id=pid,
            operation_id=str(body["operation_id"]),
            aggregate_key=aggregate_key,
            lock_key=lock_key,
            kind=kind,
            payload=payload,
            authority={"principal": principal.name},
        )
        return HttpResponse(202, {"created": created, "operation": op.to_dict()})

    def _handle_cancel_op(self, params, raw_body, headers, query) -> HttpResponse:
        pid, op_id = params["pid"], params["op_id"]
        self._authenticate(headers, "operations:write", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body) if raw_body else {}  # type: ignore[attr-defined]
        op = self.ops.request_cancel(
            pid, op_id,
            cancel_source=body.get("cancel_source"),
            cancel_reason=body.get("cancel_reason"),
            on_cancelled=lambda conn, rec: self.coordination.notify_operation_cancelled_in_tx(conn, rec),
        )
        return HttpResponse(200, {"operation": op.to_dict()})

    def _handle_resolve_op(self, params, raw_body, headers, query) -> HttpResponse:
        pid, op_id = params["pid"], params["op_id"]
        self._authenticate(headers, "operations:resolve", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        version, outcome, evidence = body.get("expected_version"), body.get("outcome"), body.get("evidence", {})
        if type(version) is not int or not isinstance(evidence, dict):
            raise ValidationError("resolve requires an integer expected_version and an evidence object")
        if outcome not in ("succeeded", "failed", "cancelled", "queued"):
            raise ValidationError(f"invalid resolution outcome: {outcome}")
        return HttpResponse(200, self.delivery.resolve_uncertain_operation(pid, op_id, version, outcome, evidence))

    def _handle_prune(self, params, raw_body, headers, query) -> HttpResponse:
        """All-project admin maintenance endpoint with mandatory >= 3600s safety floor."""
        self._authenticate(headers, "projects:write", None)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        older = check_finite_number(body.get("older_than_seconds", 14 * 86400), "older_than_seconds")
        if older < 3600.0:
            raise ValidationError("older_than_seconds must be >= 3600")
        res = self.db.prune_terminal(older_than_seconds=older)
        res["stale_workspaces_removed"] = self.workspaces.cleanup_stale_runs()
        res["mirrors_gc_count"] = self.workspaces.gc_mirrors()
        res["caches_evicted"] = self.workspaces.evict_shared_caches()
        return HttpResponse(200, {"pruned": res})

    def _land_candidate_snapshot(
        self, spec: ProjectSpec, head_sha: str, target_branch: str, pr_number: int | None,
        expected_base_sha: str | None = None,
    ) -> dict[str, Any]:
        """Resolve immutable review inputs from the protected source and merge target."""
        snapshot = {}
        if delivery_mode_for(spec.provider, spec.config) == "github_pr":
            if type(pr_number) is not int or pr_number < 1:
                raise ValidationError("github_pr delivery requires a positive pr_number")
            pr = self.github.fetch_pr_snapshot(spec, pr_number)
            validate_pr_target(pr, target_branch, head_sha, expected_base_sha)
            snapshot = {"authoritative_base_sha": pr.base_sha, "target_branch": target_branch}
        repo_path = (spec.config.get("verify", {}).get("repo_path")
                     or spec.config.get("goal_catalog", {}).get("repo_path"))
        if not repo_path:
            return snapshot
        if not Path(repo_path).is_absolute():
            raise ValidationError("land requires an absolute configured repository path")
        repo = validate_local_repo_path(Path(repo_path), allowed_roots=self.workspaces.allowed_repo_roots)
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", f"{head_sha}^{{commit}}", f"{head_sha}^{{tree}}"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValidationError(f"Cannot check land commit {head_sha} in {repo}: {exc}") from exc
        oids = result.stdout.splitlines()
        if result.returncode or len(oids) != 2 or oids[0] != head_sha:
            raise ValidationError(
                f"authoritative_diff_unavailable: Cannot read land commit {head_sha} in {repo}: "
                f"{result.stderr.strip()}. Push the commit to a staging ref (refs/staging/...) "
                "on the canonical remote before running dcp land."
            )

        if not snapshot:
            base_sha = self._resolve_authoritative_base_sha(spec, base_sha=None, head_sha=None)
            if base_sha is None:
                return {}
            snapshot = {"authoritative_base_sha": base_sha, "target_branch": target_branch}
        return {**snapshot, "candidate_tree_oid": oids[1]}

    def _handle_land(self, params, raw_body, headers, query) -> HttpResponse:
        """Single-command declarative landing: exact-commit verify (or authorized skip-CI) + gate + CAS merge + task completion."""
        pid = params["pid"]
        principal = self._authenticate(headers, "deliver:submit", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        if "source_repo_path" in body and body["source_repo_path"] is not None:
            raise ValidationError("source_repo_path must come from protected project config, not API payload")
        proj = self.projects.get(pid)
        if proj.state != "active":
            continuation_recovery.record_pause_and_raise(self.db, pid, body, op_kind="land")
        head = check_git_sha(body["commit_sha"], "commit_sha")
        expected_base = body.get("expected_base_sha")
        if expected_base is not None:
            check_git_sha(expected_base, "expected_base_sha")
        clean_commit_message = _normalize_commit_message(body.get("commit_message"))
        task_id = body.get("task_id")
        if task_id is not None and not isinstance(task_id, str):
            raise ValidationError("task_id must be a string")
        clean_task_id = task_id.strip() or None if isinstance(task_id, str) else None
        target = delivery_supersede.requested_target(body, clean_task_id)
        raw_claim_token = body.get("claim_token")
        if raw_claim_token is not None and not isinstance(raw_claim_token, str):
            raise ValidationError("claim_token must be a string")
        clean_claim_token = raw_claim_token.strip() or None if isinstance(raw_claim_token, str) else None
        ack_spec_rev = body.get("ack_spec_rev")
        if ack_spec_rev is not None and (type(ack_spec_rev) is not int or ack_spec_rev < 1):
            raise ValidationError("ack_spec_rev must be an integer >= 1")
        raw_author_model = body.get("author_model")
        if raw_author_model is not None and not isinstance(raw_author_model, str):
            raise ValidationError("author_model must be a string")
        clean_author_model = raw_author_model.strip()[:128] or None if isinstance(raw_author_model, str) else None
        pr_number = body.get("pr_number")
        default_agg = f"task:{clean_task_id}" if clean_task_id else f"commit:{head[:12]}"
        if isinstance(pr_number, int):
            default_agg = f"pr:{pr_number}"
        agg = str(body.get("aggregate_key") or default_agg)
        # Compare caller inputs independently of the live branch, lease and attestations
        # which can legitimately change between submission and receipt retrieval.
        request_hash = sha256_json({k: v for k, v in body.items() if k != "operation_id" and v is not None})
        base_op_id = str(body.get("operation_id") or f"land:{agg}:{head[:12]}")
        op_id = base_op_id
        attempt = 1
        def replay_receipt(prev):
            if clean_task_id is None or prev.state not in ("queued", "running", "cancel_requested", "succeeded"):
                return None
            if (prev.kind != "deliver" or prev.authority.get("mode") != "declarative_land"
                    or prev.authority.get("principal") != principal.name
                    or prev.authority.get("land_request_hash", request_hash) != request_hash
                    or prev.payload.get("supersede_operation_id") != target
                    or prev.payload.get("claim_token") != clean_claim_token
                    or prev.aggregate_key != agg or prev.payload.get("task_id") != clean_task_id
                    or prev.payload.get("commit_sha") != head or prev.payload.get("pr_number") != pr_number):
                raise ConflictError(f"operation '{prev.operation_id}' already exists with different specification")
            if prev.payload.get("skip_ci_attestation"):
                self._authenticate(headers, "deliver:skip_ci", pid)  # type: ignore[attr-defined]
            return self._land_receipt(prev, created=False)

        while True:
            try:
                prev = self.ops.get(pid, op_id)
            except NotFoundError:
                break
            if prev.state in ("failed", "cancelled") and not body.get("operation_id"):
                attempt += 1
                op_id = f"{base_op_id}:{attempt}"
                continue
            receipt = replay_receipt(prev)
            if receipt:
                return receipt
            break
        merge_cfg = proj.spec.config.get("merge", {})
        target_branch = str(merge_cfg.get("target_branch", proj.spec.default_branch))
        review_cfg = review_pre_land_cfg(proj.spec.config)
        gated_task = bool(clean_task_id and review_cfg.get("mode") == "gated")
        require_diff = gated_task or bool(
            proj.spec.config.get("verify", {}).get("repo_path") and merge_cfg.get("frozen_migration_prefixes")
        )
        snapshot = self._land_candidate_snapshot(proj.spec, head, target_branch, pr_number, expected_base)
        review_enabled = review_cfg.get("mode") in ("shadow", "gated")
        diff_base = snapshot.get("authoritative_base_sha") or expected_base
        if require_diff and diff_base is None:
            raise ValidationError(
                f"authoritative_diff_unavailable: cannot resolve target branch {target_branch!r}. "
                "Check the target branch on the canonical remote before running dcp land."
            )
        if review_enabled and not snapshot:
            raise ValidationError(f"cannot resolve authoritative target branch {target_branch!r} for pre-land review")
        try:
            changed, verified = self._authoritative_changed_files(
                proj.spec, base_sha=diff_base, head_sha=head, require_pinned_diff=require_diff,
            )
        except ValidationError as exc:
            if not require_diff:
                raise
            raise ValidationError(
                f"authoritative_diff_unavailable: {exc}. Push the commit to the canonical remote "
                "before running dcp land."
            ) from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            return _candidate_diff_error(exc)
        if require_diff and not verified:
            raise ValidationError("authoritative_diff_unavailable: land requires a verified candidate diff")
        catalog_governance = self._validate_and_attest_catalog_governance(
            proj.spec,
            headers=headers,
            principal=principal,
            body=body,
            changed=changed,
            base_sha=diff_base,
            head_sha=head,
            task_id=clean_task_id,
        )
        added_files: tuple[str, ...] = ()
        if clean_task_id is not None:
            # Fail-fast ownership & state preflight before verification; authoritative transactional
            # delivery fencing still runs inside worker.py right before Git merge.
            task_rec = self.tasks.get(pid, clean_task_id)
            snapshot["expected_owner_gen"] = int(task_rec.context.get("owner_gen") or 0)
            snapshot["expected_task_state"] = task_rec.state
            if review_enabled:
                snapshot["pre_land_claim_generation"] = sha256_json(task_rec.claim_token)
            if review_cfg.get("mode") == "gated":
                snapshot["pre_land_gated"] = True
            delivery_supersede.check_task_state(task_rec, target, head)
            path_delivery.require_owner(proj.spec.config, task_rec, clean_claim_token)
            if clean_claim_token is not None:
                if task_rec.state not in ("claimed", "verifying") or task_rec.claim_token != clean_claim_token:
                    raise StaleClaimError(
                        f"stale or mismatched claim_token for {pid}/{clean_task_id} (state={task_rec.state})"
                    )
            elif task_rec.state not in ("ready", "claimed", "verifying"):
                raise ConflictError(
                    f"task '{clean_task_id}' is in state '{task_rec.state}' and cannot be landed"
                )
            if task_rec.state in ("claimed", "verifying"):
                cur_rev = get_task_spec_rev(task_rec.context)
                acked_rev = get_claim_spec_rev(task_rec.context)
                if ack_spec_rev is not None:
                    if clean_claim_token is None:
                        raise StaleClaimError(
                            f"claim_token is required to acknowledge spec_rev for claimed task {pid}/{clean_task_id}"
                        )
                    if ack_spec_rev != cur_rev:
                        return HttpResponse(
                            409,
                            {
                                "error": "task_spec_changed",
                                "message": (
                                    f"task '{clean_task_id}' is at spec_rev={cur_rev}, "
                                    f"but ack_spec_rev={ack_spec_rev}; reload task context before landing"
                                ),
                                "task_id": clean_task_id,
                                **build_spec_status(task_rec.context, state=task_rec.state),
                                "project_id": pid,
                            },
                        )
                elif cur_rev > acked_rev:
                    return HttpResponse(
                        409,
                        {
                            "error": "task_spec_changed",
                            "message": (
                                f"task '{clean_task_id}' spec changed to rev {cur_rev} (last acked rev {acked_rev}); "
                                f"read updated context/guidance and ack before landing"
                            ),
                            "task_id": clean_task_id,
                            **build_spec_status(task_rec.context, state=task_rec.state),
                            "project_id": pid,
                        },
                    )

            repo_path = (proj.spec.config.get("verify", {}).get("repo_path")
                         or proj.spec.config.get("goal_catalog", {}).get("repo_path"))
            if repo_path:
                live_base = snapshot.get("authoritative_base_sha")
                if not live_base:
                    raise ConflictError("cannot establish target branch ancestry for task-linked land")
                if is_commit_ancestor(Path(repo_path), head, live_base):
                    raise ConflictError(f"land head {head} is already contained in target branch {target_branch}")
            elif head == diff_base:
                raise ConflictError(f"land head {head} matches the expected base for target branch {target_branch}")

            if verified:
                paths = changed
                if changed and repo_path and diff_base:
                    # CI's name-only diff omits unchanged copy sources.
                    try:
                        paths, added_files = candidate_delivery_path_changes(Path(repo_path), diff_base, head)
                    except (subprocess.TimeoutExpired, OSError) as exc:
                        return _candidate_diff_error(exc)
                path_delivery.preflight(self, proj.spec, task_rec, paths, added_files)
                snapshot["delivery_sources"] = sorted(set(paths).difference(changed))
            if path_delivery.enforces_identity(proj.spec.config):
                snapshot["expected_path_spec_rev"] = get_task_spec_rev(task_rec.context)
        elif verified:
            path_delivery.check_unbound(self.db, proj.spec, changed, catalog_governance, diff_base, head)

        skip_reason = body.get("skip_ci_reason")
        if skip_reason is None and "local_checks" in body:
            raise ValidationError("local_checks requires skip_ci_reason")
        skip_attestation = None
        if skip_reason is not None:
            reason_text = str(skip_reason).strip()
            if not reason_text:
                raise ValidationError("skip_ci_reason must be non-empty when provided")
            if not proj.spec.config.get("merge", {}).get("allow_authorized_skip_ci", False):
                raise AuthorizationError(
                    f"project '{pid}' does not allow skip_ci_reason (set merge.allow_authorized_skip_ci=true in protected config)"
                )
            # Dedicated RBAC boundary: normal `deliver:submit` tokens cannot bypass CI without `deliver:skip_ci`.
            self._authenticate(headers, "deliver:skip_ci", pid)  # type: ignore[attr-defined]
            latest_v = self.verifier.latest_for_commit(pid, head)
            if latest_v is None:
                prior_verify: dict[str, Any] = {"status": "not_run", "run_id": None, "error": None}
            else:
                if latest_v.status == "passed":
                    pv_status = "passed"
                elif latest_v.status == "uncertain":
                    pv_status = "uncertain"
                elif latest_v.status == "running":
                    pv_status = "running"
                elif any(s.oom_killed is True for s in latest_v.steps):
                    pv_status = "oom_killed"
                elif any(s.timed_out or s.stop_reason == "timeout" for s in latest_v.steps):
                    pv_status = "timed_out"
                else:
                    pv_status = "failed"
                prior_verify = {
                    "status": pv_status,
                    "run_id": latest_v.run_id,
                    "error": latest_v.error,
                    "duration_seconds": round(latest_v.duration_seconds, 2),
                }
            skip_attestation = {
                "authorized": True,
                "principal": principal.name,
                "project_id": pid,
                "repository": proj.spec.repository_slug,
                "commit_sha": head,
                "expected_base_sha": expected_base,
                "changed_files": list(changed),
                "reason": reason_text[:500],
                "local_checks": local_checks(body.get("local_checks", []), head),
                "prior_verify": prior_verify,
                "attested_at": time.time(),
            }

        plugin = self.plugins.get(proj.spec.adapter)
        merge_cfg = proj.spec.config.get("merge") if isinstance(proj.spec.config.get("merge"), dict) else {}
        requires_serial_lock, merge_lock_key = resolve_merge_lock_key(
            plugin.merge,
            proj.spec,
            target_branch=target_branch,
            changed_files=changed,
        )
        serialize_verify = bool(merge_cfg.get("serialize_deliver_verify", False))
        lock_key = merge_lock_key if (requires_serial_lock or serialize_verify) else None

        def admit(conn, payload):
            current = delivery_supersede.admit(
                self.ops, conn, pid, op_id, payload, automatic_id=not body.get("operation_id"),
            )
            if clean_author_model and not current.context.get("author_model"):
                self.tasks.update_task_context(pid, clean_task_id, {"author_model": clean_author_model}, conn=conn)
            if retire := retire_older(pid, current, clean_claim_token, head, diff_base):
                retire(conn)

        try:
            op, created = self.ops.submit(
                project_id=pid,
                operation_id=op_id,
                aggregate_key=agg, lock_key=lock_key, kind="deliver",
                post_idempotency_hook=admit if clean_task_id else None,
                payload={
                    **snapshot,
                    **({"supersede_operation_id": target} if target else {}),
                    "target_branch": target_branch,
                    "commit_sha": head,
                    "expected_base_sha": expected_base,
                    "changed_files": list(changed),
                    "added_files": list(added_files),
                    "changed_files_verified": verified,
                    "merge_lock_key": merge_lock_key,
                    "owner_target": body.get("owner_target"),
                    "pr_number": pr_number,
                    "task_id": clean_task_id,
                    "claim_token": clean_claim_token,
                    "ack_spec_rev": ack_spec_rev,
                    "sync_github": self._parse_strict_bool(body, "sync_github", False) if "sync_github" in body else None,  # type: ignore[attr-defined]
                    "allow_reuse": self._parse_strict_bool(body, "allow_reuse", True),  # type: ignore[attr-defined]
                    "commit_message": clean_commit_message,
                    "skip_ci_attestation": skip_attestation,
                    "catalog_governance": catalog_governance,
                },
                authority={"principal": principal.name, "mode": "declarative_land", "land_request_hash": request_hash},
            )
        except ConflictError:
            # Two simultaneous submissions can compute different attestation timestamps.
            # The winning operation already owns the immutable receipt.
            try:
                concurrent = self.ops.get(pid, op_id)
            except NotFoundError:
                concurrent = None
            receipt = replay_receipt(concurrent) if concurrent else None
            if receipt:
                return receipt
            raise
        return self._land_receipt(op, created=created)

    @staticmethod
    def _land_receipt(op, *, created: bool) -> HttpResponse:
        return HttpResponse(202, {
            "created": created, "operation": op.to_dict(), "lock_key": op.lock_key,
            **({"superseded_operation_id": target} if (target := op.payload.get("supersede_operation_id")) else {}),
            "merge_lock_key": op.payload.get("merge_lock_key"),
            "changed_files": op.payload.get("changed_files", []),
            "skip_ci_attestation": op.payload.get("skip_ci_attestation"),
            "catalog_governance": op.payload.get("catalog_governance"),
        })

    # --- Pull-based Cross-Host Runner Protocol ---

    _build_runner_run_spec = build_runner_run_spec

    def _enqueue_uncertain_op_notification(self, pid, op, *, error=None):
        return notify_uncertain_operation(self, op, error=error)

    def _handle_runner_claim(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate(headers, "runner:execute", allow_scoped_list=True)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        runner_id = str(body.get("runner_id") or principal.name)
        lease_sec = check_finite_number(body.get("lease_seconds", 120.0), "lease_seconds")
        if not (0 < lease_sec <= 3600.0):
            raise ValidationError("lease_seconds must be in (0, 3600]")
        raw_kinds = ["verify"] if body.get("kinds") is None else body["kinds"]
        if not isinstance(raw_kinds, list) or any(not isinstance(k, str) or not k.strip() for k in raw_kinds):
            raise ValidationError("kinds must be a list of non-empty strings")
        requested_kinds = {k.strip() for k in raw_kinds}
        effective_kinds = requested_kinds & RUNNER_CLAIMABLE_KINDS

        raw_execs = body.get("supported_executors")
        if raw_execs is None:
            supported_executors = set(DEFAULT_RUNNER_SUPPORTED_EXECUTORS)
        else:
            if not isinstance(raw_execs, list) or any(not isinstance(e, str) or not e.strip() for e in raw_execs):
                raise ValidationError("supported_executors must be a list of non-empty strings")
            supported_executors = {e.strip() for e in raw_execs}

        pid_filter = body.get("project_id")
        pid_str: str | None = None
        if pid_filter is not None:
            pid_str = str(pid_filter)
            principal.require("runner:execute", pid_str)
        allowed_projects = None if "*" in principal.projects else principal.projects
        if not effective_kinds or not supported_executors:
            return HttpResponse(200, {"work": None})

        return HttpResponse(200, claim_runner_work(
            self, self._build_runner_run_spec, runner_id=runner_id, lease_sec=lease_sec, pid_str=pid_str,
            allowed_projects=allowed_projects, supported_executors=supported_executors, effective_kinds=effective_kinds,
        ))

    def _handle_runner_heartbeat(self, params, raw_body, headers, query) -> HttpResponse:
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        pid = str(body["project_id"])
        self._authenticate(headers, "runner:execute", pid)  # type: ignore[attr-defined]
        lease_sec = check_finite_number(body.get("lease_seconds", 120.0), "lease_seconds")
        if not (0 < lease_sec <= 3600.0):
            raise ValidationError("lease_seconds must be in (0, 3600]")
        until, cancel_req = self.ops.renew_lease(
            pid,
            str(body["operation_id"]),
            str(body["claim_token"]),
            lease_seconds=lease_sec,
        )
        return HttpResponse(200, {"lease_until": until, "cancel_requested": cancel_req})

    def _handle_runner_report(self, params, raw_body, headers, query) -> HttpResponse:
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        pid = str(body["project_id"])
        op_id = str(body["operation_id"])
        claim_token = str(body["claim_token"])
        raw_outcome = str(body["outcome"])
        reported_result = body.get("result")
        raw_error = body.get("error")
        principal = self._authenticate(headers, "runner:execute", pid)  # type: ignore[attr-defined]

        pre_op = self.ops.get(pid, op_id)
        if pre_op.claim_token != claim_token:
            raise StaleClaimError(f"stale claim for operation {pid}/{op_id}")

        outcome = raw_outcome
        error = str(raw_error) if raw_error is not None else None
        prepared = None
        on_finish = None
        op_result = reported_result
        mode = None
        with ExitStack() as publications:
            if pre_op.kind == "verify":
                snapshot = self.ops.attempt_snapshot(claim_token)
                if snapshot is None:
                    # A legacy attempt can still release a failed/cancelled lease or
                    # signal uncertainty. It has no identity from which to publish CI.
                    if outcome == "succeeded":
                        raise ConflictError("missing verification attempt snapshot")
                else:
                    run_spec = RunSpec.from_dict(snapshot["run_spec"])
                    mode = snapshot["mode"]
                    if (snapshot["resolved_commit_sha"] != run_spec.commit_sha
                            or snapshot["plan_digest"] != run_spec.plan_digest
                            or (run_spec.project_id, run_spec.aggregate_key) != (pid, pre_op.aggregate_key)):
                        raise ConflictError("inconsistent verification attempt snapshot")
                    result = dict(reported_result) if isinstance(reported_result, dict) else {}
                    for field in ("commit_sha", "plan_digest"):
                        if field in body:
                            if field in result and result[field] != body[field]:
                                raise ConflictError(f"conflicting runner report {field}")
                            result[field] = body[field]
                    prepared = publications.enter_context(self.verifier.staged_external_result(
                        run_spec, outcome=outcome, reported_result=result, error=error,
                        runner_id=pre_op.worker_id, operation_id=op_id, mode=mode,
                    ))
                    outcome = prepared.outcome
                    error = prepared.result.error
                    op_result = {**result, "status": prepared.result.status}
                    if mode == "precheck":
                        op_result.update(mode=mode, is_authoritative_ci=False)

                    def on_finish(conn):
                        self.verifier.insert_external_result(conn, prepared)
                        if prepared.outcome == "succeeded":
                            advance_cursor(conn, self.schedules, pre_op, prepared.result.to_dict(), mode)

            op = self.ops.finish(
                pid, op_id, claim_token, outcome=outcome, result=op_result, error=error, on_finish=on_finish,
            )
        if op.state == "uncertain":
            notify_uncertain_operation(self, op, error=error)
        resp_body: dict[str, Any] = {"operation": op.to_dict()}
        if prepared is not None:
            resp_body["verification"] = prepared.result.to_dict()
            if mode == "precheck":
                resp_body["verification"].update(mode=mode, is_authoritative_ci=False)
        self._record_patrol_event(pid, reason="runner_report")
        return HttpResponse(200, resp_body)


    # --- Canonical-to-Remote One-Way Git Backup Sync ---

    def _handle_git_backup_status(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        return HttpResponse(200, {"git_backup": get_git_backup_status(self.db, proj.spec)})

    def _handle_git_backup_sync(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "deliver:submit", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body) if raw_body and raw_body.strip() else {}  # type: ignore[attr-defined]
        force_check = self._parse_strict_bool(body, "force_check", True)  # type: ignore[attr-defined]
        allow_disabled = self._parse_strict_bool(body, "allow_disabled", False)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        res = sync_project_git_backup(
            self.db,
            proj.spec,
            force_check=force_check,
            allow_disabled=allow_disabled,
            reason="manual",
        )
        return HttpResponse(
            200,
            {
                "result": res.to_dict(),
                "git_backup": get_git_backup_status(self.db, proj.spec),
            },
        )
