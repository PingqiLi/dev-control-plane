"""GitHub sync drift tracking, pending-close compensation state machine, and external upsert."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from sqlite3 import Connection
from typing import Any

from ..errors import ConflictError, NotFoundError
from ..schema import canonical_text, check_text, loads_strict_json, require
from .fsm import CompletionResolver, evaluate_task_completion
from .models import (
    GITHUB_SYNCED_TASK_FIELDS,
    TaskRecord,
    TaskSpec,
    _linked_issue_num_for,
    bump_task_spec_rev,
    changed_spec_fields,
    clear_claim_metadata,
    has_active_delivery_fence,
    github_create_snapshot,
    normalize_owned_paths,
    normalize_task_text,
)
from .path_reservations import load_project_config
from .path_observations import discard_observations


def _imported_context(spec: TaskSpec) -> dict[str, Any]:
    """A tracker can edit the plan but cannot change claim or delivery holds."""
    return {k: v for k, v in spec.context.items()
            if k not in ("claim_exclusive_paths", "released_claim_paths", "delivery_fence")}


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware `datetime`, or return None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _max_iso_utc(first: Any, second: Any) -> str | None:
    """Return the newer of two ISO-8601 timestamp strings without regressing on unparseable/older inputs."""
    dt1 = _parse_iso_utc(first)
    dt2 = _parse_iso_utc(second)
    if dt1 is not None and dt2 is not None:
        return str(second) if dt2 >= dt1 else str(first)
    if dt2 is not None:
        return str(second)
    if dt1 is not None:
        return str(first)
    if isinstance(second, str) and second.strip():
        return second
    if isinstance(first, str) and first.strip():
        return first
    return None


class TaskSyncStateMixin:
    """Mixin managing GitHub drift/writeback state, pending-close leases, and external issue upserts."""

    db: Any

    def clear_github_drift_fields(
        self,
        project_id: str,
        task_id: str,
        *,
        synced_fields: Iterable[str],
        max_revision: int,
        github_updated_at: str | None = None,
        issue_body: str | None = None,
        now: float | None = None,
    ) -> TaskRecord:
        """Clear ONLY drift fields whose revision <= `max_revision`, preserving concurrent local edits."""
        ts = time.time() if now is None else now
        synced_set = {str(f) for f in synced_fields if str(f)}
        body_staged: tuple[str | None, int, str] | None = None
        if issue_body is not None:
            norm_body = normalize_task_text(issue_body, "issue_body") if issue_body else ""
            body_staged = self._stage_task_text(norm_body)  # type: ignore[attr-defined]

        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            drift = ctx.get("local_edit_drift")
            if isinstance(drift, dict) and not drift.get("synced_to_github"):
                prev_rev = int(drift.get("revision") or 0)
                ctx["local_edit_drift_seq"] = max(int(ctx.get("local_edit_drift_seq") or 0), prev_rev, int(max_revision))
                raw_fr = drift.get("field_revisions")
                field_revs: dict[str, int] = {}
                if isinstance(raw_fr, dict):
                    for k, v in raw_fr.items():
                        if isinstance(k, str) and isinstance(v, int):
                            field_revs[k] = v
                for f in drift.get("fields") or ():
                    if isinstance(f, str) and f not in field_revs:
                        field_revs[f] = prev_rev
                remaining = {
                    f: r for f, r in field_revs.items() if not (f in synced_set and r <= max_revision)
                }
                if remaining:
                    ctx["local_edit_drift"] = {
                        "fields": sorted(remaining.keys()),
                        "field_revisions": remaining,
                        "revision": max(prev_rev, max(remaining.values())),
                        "at": drift.get("at", ts),
                        "synced_to_github": False,
                    }
                else:
                    ctx["local_edit_drift"] = None
            ctx["github_sync_generation"] = int(ctx.get("github_sync_generation") or 0) + 1
            ctx["last_github_writeback_at"] = ts
            if github_updated_at:
                ctx["github_updated_at"] = _max_iso_utc(ctx.get("github_updated_at"), github_updated_at) or github_updated_at
                ctx["last_push_github_updated_at"] = (
                    _max_iso_utc(ctx.get("last_push_github_updated_at"), github_updated_at) or github_updated_at
                )
            if body_staged is not None:
                b_sha, b_bytes, b_excerpt = body_staged
                self._apply_text_slot_meta(  # type: ignore[attr-defined]
                    ctx, "issue_body", b_sha, b_bytes, b_excerpt, mark_synced_empty=(b_sha is None)
                )
                self._apply_task_text_pin(conn, project_id, task_id, "issue_body", b_sha, ts)  # type: ignore[attr-defined]

            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def record_github_drift_error(
        self,
        project_id: str,
        task_id: str,
        *,
        error: str,
        now: float | None = None,
    ) -> None:
        """Atomically record a GitHub writeback failure on active `local_edit_drift` without clobbering concurrent edits."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return
            ctx = loads_strict_json(row["context_json"])
            drift = ctx.get("local_edit_drift")
            if isinstance(drift, dict) and not drift.get("synced_to_github"):
                drift["last_error"] = str(error)[:240]
                drift["last_error_at"] = ts
                ctx["local_edit_drift"] = drift
                conn.execute(
                    "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                    (canonical_text(ctx), ts, project_id, task_id),
                )

    @staticmethod
    def _verify_issue_create_claim(ctx: dict, token: str | None, ts: float) -> None:
        claim = ctx.get("issue_create_claim") or {}
        if token != claim.get("token") or (token and ts >= claim["expires_at"]):
            raise ConflictError("GitHub issue creation claim changed or expired")

    def prepare_issue_post(
        self, project_id: str, task_id: str, token: str, snapshot: dict[str, str | None], *, now: float,
    ) -> None:
        """Renew the claim and freeze the outbound payload before the remote mutation."""
        with self.db.write() as conn:
            task = self.get(project_id, task_id, conn=conn)
            self._verify_issue_create_claim(task.context, token, now)
            claim = {**task.context["issue_create_claim"], "expires_at": now + 300}
            self.update_task_context(project_id, task_id, {
                "issue_create_claim": claim, "github_create_snapshot": snapshot,
            }, now=now, conn=conn)

    def bind_github_issue(
        self,
        project_id: str,
        task_id: str,
        *,
        issue_number: int,
        issue_url: str,
        claim_token: str | None = None,
        sent_snapshot: dict[str, str | None] | None = None,
        github_state: str = "open",
        source: str = "dcp_local_synced",
        github_updated_at: str | None = None,
        issue_body: str | None = None,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord:
        """Atomically bind an existing local task to a newly created GitHub Issue, keeping `task_id` intact."""
        require(isinstance(issue_number, int) and not isinstance(issue_number, bool) and issue_number > 0, "issue_number must be positive")
        clean_actor = check_text(str(actor or "local").strip(), "actor", max_len=128)
        ts = time.time() if now is None else now
        body_staged: tuple[str | None, int, str] | None = None
        if issue_body is not None:
            norm_body = normalize_task_text(issue_body, "issue_body") if issue_body else ""
            body_staged = self._stage_task_text(norm_body)  # type: ignore[attr-defined]

        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            existing = _linked_issue_num_for(task_id, ctx)
            if existing is not None and existing != issue_number:
                raise ConflictError(f"task {task_id} already bound to issue {existing}")
            self._verify_issue_create_claim(ctx, claim_token, ts)
            ctx.pop("issue_create_claim", None)
            intent = ctx.pop("pending_close_after_bind", None)
            if intent and row["state"] == "done" and intent["generation"] == ctx.get("completion_gen"):
                ctx["github_pending_close"] = {**intent, "issue_number": issue_number}
            ctx["issue_number"] = int(issue_number)
            ctx["issue_url"] = str(issue_url or "")
            ctx["github_state"] = str(github_state or "open").lower()
            ctx["source"] = str(source or "dcp_local_synced")
            ctx["github_synced_at"] = ts
            ctx["synced_at"] = ts
            ctx["github_sync_generation"] = int(ctx.get("github_sync_generation") or 0) + 1
            ctx["last_github_writeback_at"] = ts
            if github_updated_at:
                ctx["github_updated_at"] = _max_iso_utc(ctx.get("github_updated_at"), github_updated_at) or github_updated_at
                ctx["last_push_github_updated_at"] = (
                    _max_iso_utc(ctx.get("last_push_github_updated_at"), github_updated_at) or github_updated_at
                )
            drift = ctx.get("local_edit_drift")
            snapshot = ctx.pop("github_create_snapshot", None)
            if sent_snapshot is not None:
                snapshot = sent_snapshot
            if snapshot is not None:
                live = github_create_snapshot(TaskRecord.from_row(row))
                remaining = sorted(key for key in live if live[key] != snapshot.get(key))
                ctx["local_edit_drift"] = None
                if remaining:
                    revision = int(ctx.get("local_edit_drift_seq") or 0) + 1
                    ctx["local_edit_drift_seq"] = revision
                    ctx["local_edit_drift"] = {
                        "fields": remaining, "field_revisions": {key: revision for key in remaining},
                        "revision": revision, "at": ts, "synced_to_github": False,
                    }
            elif isinstance(drift, dict):
                drift.pop("pending_issue_create", None)
            if body_staged is not None:
                b_sha, b_bytes, b_excerpt = body_staged
                self._apply_text_slot_meta(  # type: ignore[attr-defined]
                    ctx, "issue_body", b_sha, b_bytes, b_excerpt, mark_synced_empty=(b_sha is None)
                )
                self._apply_task_text_pin(conn, project_id, task_id, "issue_body", b_sha, ts)  # type: ignore[attr-defined]
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.sync_github_create",
                actor=clean_actor,
                reason="created linked GitHub Issue for local task",
                diff={
                    "issue_number": int(issue_number),
                    "issue_url": str(issue_url or ""),
                    "source": ctx["source"],
                },
                now=ts,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def mark_github_create_drift(
        self,
        project_id: str,
        task_id: str,
        *,
        error: str,
        actor: str = "local",
        retryable: bool = True,
        claim_token: str | None = None,
        now: float | None = None,
    ) -> TaskRecord:
        """Record `local_edit_drift` when optional GitHub Issue creation fails for a locally created task."""
        clean_actor = check_text(str(actor or "local").strip(), "actor", max_len=128)
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            self._verify_issue_create_claim(ctx, claim_token, ts)
            ctx.pop("issue_create_claim", None)
            prev_seq = int(ctx.get("local_edit_drift_seq") or 0)
            prev_drift = ctx.get("local_edit_drift")
            prev_rev = int(prev_drift.get("revision") or 0) if isinstance(prev_drift, dict) else 0
            new_rev = max(prev_seq, prev_rev) + 1
            ctx["local_edit_drift_seq"] = new_rev
            first_attempt = ts
            attempts = 0
            if isinstance(prev_drift, dict) and prev_drift.get("pending_issue_create"):
                first_attempt = prev_drift.get("first_create_attempt_at") or row["created_at"]
                attempts = int(prev_drift.get("create_attempts") or 0)
            fields = sorted(GITHUB_SYNCED_TASK_FIELDS)
            ctx["local_edit_drift"] = {
                "fields": fields,
                "field_revisions": {f: new_rev for f in fields},
                "revision": new_rev,
                "at": ts,
                "synced_to_github": False,
                "pending_issue_create": True,
                "create_retryable": retryable,
                "first_create_attempt_at": first_attempt,
                "create_attempts": attempts + 1,
                "last_error": str(error)[:240],
                "last_error_at": ts,
            }
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.sync_github_create_failed",
                actor=clean_actor,
                reason=str(error)[:500],
                diff={"pending_issue_create": True, "error": str(error)[:240]},
                now=ts,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def claim_github_pending_close(
        self,
        project_id: str,
        task_id: str,
        *,
        expected_generation: int | None = None,
        close_issue: bool = True,
        require_explicit_sync: bool = False,
        lease_seconds: float = 120.0,
        now: float | None = None,
    ) -> tuple[TaskRecord | None, dict[str, Any] | None, str]:
        """Atomically claim exclusive execution ownership of a `done` task's GitHub completion sync."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return None, None, "not_found"
            task = TaskRecord.from_row(row)
            ctx = dict(task.context)
            issue_num = _linked_issue_num_for(task_id, ctx)
            if issue_num is None:
                return task, None, "no_linked_issue"
            pending = ctx.get("github_pending_close") if isinstance(ctx.get("github_pending_close"), dict) else None
            cur_gen = int(ctx.get("completion_gen") or 1)

            if task.state != "done":
                if pending is not None:
                    ctx.pop("github_pending_close", None)
                    conn.execute(
                        "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                        (canonical_text(ctx), ts, project_id, task_id),
                    )
                return task, None, "not_done"

            if expected_generation is not None:
                if cur_gen != expected_generation:
                    return task, None, "stale_generation"
                if pending is None:
                    already_done_same_gen = (
                        (close_issue and ctx.get("github_synced_done_gen") == cur_gen)
                        or (not close_issue and ctx.get("github_synced_comment_gen") == cur_gen)
                    )
                    return task, None, ("already_synced" if already_done_same_gen else "stale_generation")
                if int(pending.get("generation") or 0) != expected_generation:
                    return task, None, "stale_generation"

            if require_explicit_sync and not (
                (pending or {}).get("sync_explicit", ctx.get("sync_github_on_complete")) is True
            ):
                return task, None, "auto_close_disabled"

            if pending is not None:
                p_gen = int(pending.get("generation") or 0)
                if p_gen and p_gen != cur_gen:
                    ctx.pop("github_pending_close", None)
                    conn.execute(
                        "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                        (canonical_text(ctx), ts, project_id, task_id),
                    )
                    return task, None, "stale_generation"
                in_flight_until = pending.get("in_flight_until")
                if pending.get("in_flight_token") and isinstance(in_flight_until, (int, float)) and in_flight_until > ts:
                    return task, None, "in_flight"
                effective_close = bool(pending.get("close_issue", close_issue)) or bool(close_issue)
                if effective_close and ctx.get("github_synced_done_gen") == cur_gen:
                    ctx.pop("github_pending_close", None)
                    conn.execute(
                        "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                        (canonical_text(ctx), ts, project_id, task_id),
                    )
                    return task, None, "already_synced"
                claim_obj = dict(pending)
                claim_obj["generation"] = cur_gen
                claim_obj["issue_number"] = issue_num
                claim_obj["close_issue"] = effective_close
            else:
                effective_close = bool(close_issue)
                if effective_close and (
                    ctx.get("github_synced_done_gen") == cur_gen
                    or (bool(ctx.get("github_synced_done")) and ctx.get("github_synced_done_gen") is None)
                ):
                    return task, None, "already_synced"
                if not effective_close and ctx.get("github_synced_comment_gen") == cur_gen:
                    return task, None, "already_synced"
                claim_obj = {
                    "generation": cur_gen,
                    "issue_number": issue_num,
                    "close_issue": effective_close,
                    "comment_posted": ctx.get("github_synced_comment_gen") == cur_gen,
                    "comment_attempted": False,
                    "issue_closed": False,
                    "close_attempted": False,
                    "state": "pending",
                    "attempts": 0,
                    "queued_at": ts,
                    "next_attempt_at": ts,
                    "last_error": None,
                    "error_kind": None,
                }

            token = uuid.uuid4().hex
            # If a previous in_flight lease expired after attempting a remote write, force uncertain verification.
            if (
                claim_obj.get("comment_attempted") and not claim_obj.get("comment_posted")
            ) or (
                claim_obj.get("close_attempted") and not claim_obj.get("issue_closed")
            ):
                claim_obj["state"] = "uncertain"
            claim_obj["in_flight_token"] = token
            claim_obj["in_flight_until"] = ts + float(lease_seconds)
            ctx["github_pending_close"] = claim_obj
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated), dict(claim_obj), "claimed"

    def advance_github_pending_close(
        self,
        project_id: str,
        task_id: str,
        *,
        expected_generation: int,
        in_flight_token: str,
        pending_update: dict[str, Any] | None = None,
        clear_pending: bool = False,
        extra_ctx: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically update or settle `github_pending_close` ONLY if task is still `done` on the same gen + lease token."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT state, context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return False
            ctx = loads_strict_json(row["context_json"])
            cur_gen = int(ctx.get("completion_gen") or 0)
            pending = ctx.get("github_pending_close") if isinstance(ctx.get("github_pending_close"), dict) else None
            if (
                str(row["state"]) != "done"
                or cur_gen != expected_generation
                or pending is None
                or int(pending.get("generation") or 0) != expected_generation
                or pending.get("in_flight_token") != in_flight_token
            ):
                return False
            if extra_ctx:
                for k, v in extra_ctx.items():
                    if v is None:
                        ctx.pop(k, None)
                    else:
                        ctx[k] = v
            if clear_pending:
                ctx.pop("github_pending_close", None)
            elif pending_update is not None:
                merged = dict(pending)
                merged.update(pending_update)
                ctx["github_pending_close"] = merged
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            return True

    def reconcile_external_close(
        self,
        project_id: str,
        task_id: str,
        *,
        expected_state: str,
        expected_claim_token: str | None,
        has_unaccepted_goal: bool = False,
        completion_resolver: CompletionResolver | None = None,
        summary: dict[str, Any],
        now: float | None = None,
    ) -> tuple[TaskRecord | None, str]:
        """Atomically settle an externally closed GitHub issue ONLY if live state & claim_token still match."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return None, "not_found"
            live_state = str(row["state"])
            live_token = row["claim_token"]
            if live_state != expected_state or live_token != expected_claim_token:
                return None, "state_changed"
            ctx = loads_strict_json(row["context_json"])
            if ctx.get("pending_split_settlement"):
                observed = self._observe_reserved_close(conn, TaskRecord.from_row(row), ts)
                return observed, "delivery_protected"
            if has_active_delivery_fence(ctx, now=ts):
                return TaskRecord.from_row(row), "delivery_protected"
            if live_state in ("cancelled", "done"):
                return TaskRecord.from_row(row), "unchanged"
            if ctx.get("reopened_locally") or (
                ctx.get("github_state") == "closed" and not ctx.get("decision_id")
                and (ctx.get("rework_priority") or live_state == "escalated")
            ):
                return TaskRecord.from_row(row), "rework_protected"
            return self._settle_external_close(
                conn, project_id, task_id, summary=summary, ts=ts,
                resolve=completion_resolver, has_unaccepted_goal=has_unaccepted_goal,
            )

    def _observe_reserved_close(self, conn: Connection, task: TaskRecord, ts: float) -> TaskRecord:
        """Record the remote state without invalidating the split's reserved version or contract."""
        summary = {**(task.context.get("completion_summary") or {}),
                   "closed_externally_on_github": True, "acceptance_blocker": "split_reservation"}
        return self.update_task_context(
            task.project_id, task.task_id, {"github_state": "closed", "synced_at": ts, "completion_summary": summary},
            conn=conn, now=task.updated_at,
        )

    def _settle_external_close(
        self, conn: Connection, project_id: str, task_id: str, *, summary: dict[str, Any],
        ts: float, resolve: CompletionResolver | None, has_unaccepted_goal: bool,
        initial_import: bool = False,
    ) -> tuple[TaskRecord, str]:
        """Apply a verified close after local fields, including imported ACs, are visible."""
        task = self.get(project_id, task_id, conn=conn)
        decision = evaluate_task_completion(
            conn, self, project_id, task_id, resolve=resolve, source="closed_import" if initial_import else "external_close",
            has_unaccepted_goal=has_unaccepted_goal,
        )
        ctx = task.context
        ctx.update(github_state="closed", synced_at=ts)
        clear_claim_metadata(ctx)
        ctx.pop("github_pending_close", None)
        comp = {**(ctx.get("completion_summary") or {}), **summary}
        if decision.blockers:
            comp.update(decision.summary())
            ctx.setdefault("awaiting_acceptance_since", ts)
            # An active decision card can only be settled from escalated.
            state = "escalated" if task.state == "escalated" else "awaiting_acceptance"
            action = "awaiting_acceptance"
        else:
            state = "done"
            action = "completed"
            ctx["completion_gen"] = int(ctx.get("completion_gen") or 0) + 1
            ctx.pop("reopened_locally", None)
            comp.pop("acceptance_blocker", None)
        ctx["completion_summary"] = comp
        conn.execute(
            "UPDATE tasks SET state = ?, owner_thread = NULL, claim_token = NULL, claim_lease_until = NULL, "
            "blocked_reason = NULL, defer_until = NULL, escalation_reason = ?, context_json = ?, updated_at = ? "
            "WHERE project_id = ? AND task_id = ?",
            (state, task.escalation_reason if state == "escalated" else None,
             canonical_text(ctx), ts, project_id, task_id),
        )
        discard_observations(conn, project_id, task_id)
        conn.execute("DELETE FROM path_leases WHERE project_id = ? AND task_id = ?", (project_id, task_id))
        from ..coordination import CoordinationStore
        CoordinationStore.notify_released(conn, project_id, task_id, ts)
        if state == "done":
            self._unblock_dependents(conn, project_id, ts)
        return self.get(project_id, task_id, conn=conn), action

    def upsert_external_task(
        self,
        project_id: str,
        spec: TaskSpec,
        *,
        external_state: str = "open",
        issue_body: str | None = None,
        has_unaccepted_goal: bool = False,
        apply_external_close: bool = True,
        completion_resolver: CompletionResolver | None = None,
        explicit_clear_fields: frozenset[str] = frozenset(),
        expected_sync_generation: int | None = None,
        snapshot_fetched_at: float | None = None,
        out_meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecord, str]:
        """Idempotently import/update a task from an external tracker (e.g., GitHub Issues).

        Preserves active local claims/leases, versioned `local_edit_drift` fields, and runtime
        context keys (`completion_summary`, `human_notes`, `github_synced_done`). Validates DAG
        acyclicity & path-lease conflicts before applying remote updates, and caches `issue_body`
        in compressed CAS with explicit `cas_pins`.
        """
        check_text(project_id, "project_id", allow_whitespace=False)
        check_text(spec.task_id, "task_id", allow_whitespace=False)
        clean_title = check_text(spec.title, "title", max_len=300)
        norm_paths = normalize_owned_paths(spec.owned_paths)
        imported = _imported_context(spec)
        ts = time.time() if now is None else now
        is_closed = external_state.lower() == "closed"

        # Stage cold issue_body in CAS BEFORE acquiring the SQLite write lock.
        body_staged: tuple[str | None, int, str] | None = None
        if issue_body is not None:
            norm_body = normalize_task_text(issue_body, "issue_body") if issue_body else ""
            body_staged = self._stage_task_text(norm_body)  # type: ignore[attr-defined]

        meta_warnings: list[str] = []
        preserved_fields: list[str] = []

        with self.db.write() as conn:
            proj = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"project not found: {project_id}")

            existing = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, spec.task_id),
            ).fetchone()

            if existing is None:
                init_ctx = dict(imported)
                if body_staged is not None:
                    b_sha, b_bytes, b_excerpt = body_staged
                    self._apply_text_slot_meta(  # type: ignore[attr-defined]
                        init_ctx, "issue_body", b_sha, b_bytes, b_excerpt, mark_synced_empty=(b_sha is None)
                    )
                init_deps = spec.depends_on
                if init_deps and self._has_dependency_cycle(conn, project_id, spec.task_id, init_deps):  # type: ignore[attr-defined]
                    meta_warnings.append(
                        f"stripped cyclic depends_on on initial import for {spec.task_id}"
                    )
                    init_deps = ()
                init_paths = norm_paths
                # Preserve the full plan. The project decides which paths to reserve on claim.
                state = "ready" if self._deps_satisfied(conn, project_id, init_deps) else "pending"
                conn.execute(
                    "INSERT INTO tasks("
                    "project_id, task_id, title, priority, state, depends_on_json, owned_paths_json, "
                    "acceptance_json, context_json, max_auto_retries, local_number, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                    (
                        project_id,
                        spec.task_id,
                        clean_title,
                        int(spec.priority),
                        state,
                        canonical_text(list(init_deps)),
                        canonical_text(list(init_paths)),
                        canonical_text(list(spec.acceptance)),
                        canonical_text(init_ctx),
                        int(spec.max_auto_retries),
                        ts,
                        ts,
                    ),
                )
                if body_staged is not None:
                    self._apply_task_text_pin(conn, project_id, spec.task_id, "issue_body", body_staged[0], ts)  # type: ignore[attr-defined]
                if is_closed:
                    self._settle_external_close(
                        conn, project_id, spec.task_id, summary={"closed_externally_on_github": True},
                        ts=ts, resolve=completion_resolver, has_unaccepted_goal=has_unaccepted_goal,
                        initial_import=True,
                    )
                if out_meta is not None:
                    out_meta["preserved_drift_fields"] = []
                    out_meta["stale_snapshot_skipped"] = False
                    out_meta["warnings"] = list(meta_warnings)
                return self.get(project_id, spec.task_id, conn=conn), "created"  # type: ignore[attr-defined]

            cur = TaskRecord.from_row(existing)

            # Guard against stale in-flight pull snapshots overwriting freshly pushed local edits.
            incoming_gh_updated_at = spec.context.get("github_updated_at")
            stored_gh_updated_at = cur.context.get("github_updated_at")
            last_push_gh_updated_at = cur.context.get("last_push_github_updated_at")
            incoming_dt = _parse_iso_utc(incoming_gh_updated_at)
            stored_dt = _parse_iso_utc(stored_gh_updated_at)
            last_push_dt = _parse_iso_utc(last_push_gh_updated_at)
            floor_dt = stored_dt
            if last_push_dt is not None and (floor_dt is None or last_push_dt > floor_dt):
                floor_dt = last_push_dt

            cur_sync_gen = int(cur.context.get("github_sync_generation") or 0)
            last_writeback_at = cur.context.get("last_github_writeback_at")
            strictly_newer_remote = incoming_dt is not None and floor_dt is not None and incoming_dt > floor_dt

            stale_reason: str | None = None
            incoming_issue = spec.context.get("issue_number")
            bound_issue = _linked_issue_num_for(cur.task_id, cur.context)
            if bound_issue is not None and incoming_issue is not None and incoming_issue != bound_issue:
                stale_reason = "issue_binding_changed"
            elif incoming_dt is not None and floor_dt is not None and incoming_dt < floor_dt:
                stale_reason = "older_github_updated_at"
            elif (
                expected_sync_generation is not None
                and cur_sync_gen > expected_sync_generation
                and not strictly_newer_remote
            ):
                stale_reason = "stale_sync_generation"
            elif (
                snapshot_fetched_at is not None
                and isinstance(last_writeback_at, (int, float))
                and float(last_writeback_at) > float(snapshot_fetched_at)
                and not strictly_newer_remote
            ):
                stale_reason = "writeback_after_snapshot"
            elif cur.context.get("pending_split_settlement"):
                stale_reason = "pending_split_settlement"
                if is_closed:
                    cur = self._observe_reserved_close(conn, cur, ts)

            if stale_reason is not None:
                if out_meta is not None:
                    out_meta["preserved_drift_fields"] = []
                    out_meta["stale_snapshot_skipped"] = True
                    out_meta["stale_snapshot_reason"] = stale_reason
                    out_meta["warnings"] = [
                        f"skipped stale GitHub snapshot for {spec.task_id} ({stale_reason})"
                    ]
                return cur, "stale_skipped"

            drift = cur.context.get("local_edit_drift")
            if isinstance(drift, dict) and drift.get("pending_issue_create"):
                # The create/recovery path binds the marker against the exact create payload.
                if out_meta is not None:
                    out_meta["stale_snapshot_skipped"] = True
                return cur, "stale_skipped"
            protected: set[str] = set()
            if isinstance(drift, dict) and not drift.get("synced_to_github"):
                for f in drift.get("fields") or ():
                    if isinstance(f, str) and f in GITHUB_SYNCED_TASK_FIELDS:
                        protected.add(f)

            merged_ctx = dict(cur.context)
            merged_ctx.update(imported)
            if merged_ctx.get("github_updated_at") is None and cur.context.get("github_updated_at") is not None:
                merged_ctx["github_updated_at"] = cur.context["github_updated_at"]
            if "labels" in protected:
                merged_ctx["labels"] = list(cur.context.get("labels") or ())
                preserved_fields.append("labels")

            if body_staged is not None:
                b_sha, b_bytes, b_excerpt = body_staged
                self._apply_text_slot_meta(  # type: ignore[attr-defined]
                    merged_ctx, "issue_body", b_sha, b_bytes, b_excerpt, mark_synced_empty=(b_sha is None)
                )

            if "title" in protected:
                final_title = cur.title
                preserved_fields.append("title")
            else:
                final_title = clean_title

            if "priority" in protected:
                final_priority = cur.priority
                preserved_fields.append("priority")
            else:
                final_priority = int(spec.priority)

            fence = has_active_delivery_fence(cur.context, now=ts)
            if "owned_paths" in protected or fence:
                final_paths = cur.owned_paths
                preserved_fields.append("owned_paths")
            elif "owned_paths" in explicit_clear_fields:
                final_paths = ()
            else:
                # Keep existing owned_paths if the external issue omits them so manual path edits stay intact
                final_paths = norm_paths if norm_paths else cur.owned_paths

            if "depends_on" in protected:
                final_deps = cur.depends_on
                preserved_fields.append("depends_on")
            elif "depends_on" in explicit_clear_fields:
                final_deps = ()
            else:
                final_deps = spec.depends_on if spec.depends_on else cur.depends_on

            if "acceptance" in protected:
                final_ac = cur.acceptance
                preserved_fields.append("acceptance")
            else:
                final_ac = spec.acceptance if spec.acceptance else cur.acceptance

            dependency_cycle = final_deps != cur.depends_on and self._has_dependency_cycle(  # type: ignore[attr-defined]
                conn, project_id, spec.task_id, final_deps
            )
            if dependency_cycle:
                meta_warnings.append(
                    f"skipped remote depends_on update for {spec.task_id}: dependency cycle detected"
                )
                final_deps = cur.depends_on

            if final_paths != cur.owned_paths:
                try:
                    self._replace_task_paths(conn, cur, final_paths, merged_ctx, ts,
                                             check_unclaimed_conflicts=dependency_cycle)
                except ConflictError as exc:
                    meta_warnings.append(f"skipped remote owned_paths update for {cur.task_id}: {exc}")
                    final_paths = cur.owned_paths

            new_state = cur.state
            action = "unchanged"
            rework_reopened = (
                bool(cur.context.get("reopened_locally"))
                or (
                    cur.context.get("github_state") == "closed"
                    and not cur.context.get("decision_id")
                    and (bool(cur.context.get("rework_priority")) or cur.state == "escalated")
                )
            )
            settle_close = (is_closed and apply_external_close and cur.state not in ("done", "cancelled")
                            and not rework_reopened and not fence)
            if (
                not is_closed
                and cur.state == "done"
                and cur.context.get("github_state") == "closed"
                and cur.context.get("github_pending_close") is None
            ):
                # Remote GitHub issue was genuinely reopened after previously being closed -> reopen locally.
                new_state = "ready" if self._deps_satisfied(conn, project_id, final_deps) else "pending"  # type: ignore[attr-defined]
                action = "updated"
                merged_ctx.pop("github_synced_done", None)
                merged_ctx.pop("github_pending_close", None)
            elif not is_closed and cur.state == "pending" and self._deps_satisfied(conn, project_id, final_deps):  # type: ignore[attr-defined]
                new_state = "ready"
                action = "updated"
            elif not is_closed and cur.state == "ready" and not self._deps_satisfied(conn, project_id, final_deps):  # type: ignore[attr-defined]
                new_state = "pending"
                action = "updated"

            pin_missing = False
            if body_staged is not None and body_staged[0]:
                owner_id = f"{project_id}:{spec.task_id}:issue_body"
                pin_row = conn.execute(
                    "SELECT 1 FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ? AND sha256 = ?",
                    (owner_id, body_staged[0]),
                ).fetchone()
                pin_missing = pin_row is None

            sync_spec_fields: list[str] = []
            if cur.title != final_title:
                sync_spec_fields.append("title")
            if cur.priority != final_priority:
                sync_spec_fields.append("priority")
            if cur.depends_on != final_deps:
                sync_spec_fields.append("depends_on")
            if cur.owned_paths != final_paths:
                sync_spec_fields.append("owned_paths")
            if cur.acceptance != final_ac:
                sync_spec_fields.append("acceptance")
            if cur.context.get("description_cas_sha256") != merged_ctx.get("description_cas_sha256"):
                sync_spec_fields.append("description")
            if cur.context.get("issue_body_cas_sha256") != merged_ctx.get("issue_body_cas_sha256"):
                sync_spec_fields.append("issue_body")
            old_labels = cur.context.get("labels") or []
            new_labels = merged_ctx.get("labels") or []
            if new_labels != old_labels:
                sync_spec_fields.extend(changed_spec_fields(
                    {"labels": {"before": old_labels, "after": new_labels}},
                    project_config=load_project_config(conn, project_id),
                ))
            if sync_spec_fields and new_state not in ("done", "cancelled"):
                if fence:
                    # Keep the snapshot retryable after the delivery fence clears.
                    if out_meta is not None:
                        out_meta.update(stale_snapshot_skipped=True, stale_snapshot_reason=fence,
                                        warnings=[f"deferred GitHub spec update for {cur.task_id}: {fence}"])
                    return cur, "stale_skipped"
                bump_task_spec_rev(
                    merged_ctx,
                    actor="github_sync",
                    source="github_sync",
                    fields=sync_spec_fields,
                    summary=f"Synced {', '.join(sync_spec_fields)} from GitHub",
                    now=ts,
                    state=cur.state,
                )

            changed_meta = (
                cur.title != final_title
                or cur.priority != final_priority
                or cur.depends_on != final_deps
                or cur.owned_paths != final_paths
                or cur.acceptance != final_ac
                or cur.context != merged_ctx
                or pin_missing
            )
            if changed_meta and action == "unchanged":
                action = "updated"

            if action != "unchanged":
                conn.execute(
                    "UPDATE tasks SET title = ?, priority = ?, state = ?, depends_on_json = ?, "
                    "acceptance_json = ?, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (
                        final_title,
                        final_priority,
                        new_state,
                        canonical_text(list(final_deps)),
                        canonical_text(list(final_ac)),
                        canonical_text(merged_ctx),
                        ts,
                        project_id,
                        spec.task_id,
                    ),
                )
                if body_staged is not None:
                    self._apply_task_text_pin(conn, project_id, spec.task_id, "issue_body", body_staged[0], ts)  # type: ignore[attr-defined]

            if settle_close:
                _, close_action = self._settle_external_close(
                    conn, project_id, spec.task_id, summary={"closed_externally_on_github": True},
                    ts=ts, resolve=completion_resolver, has_unaccepted_goal=has_unaccepted_goal,
                )
                action = "completed" if close_action == "completed" else "updated"
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, spec.task_id),
            ).fetchone()
            if out_meta is not None:
                out_meta["preserved_drift_fields"] = sorted(set(preserved_fields))
                out_meta["stale_snapshot_skipped"] = False
                out_meta["warnings"] = meta_warnings
            return TaskRecord.from_row(row), action

    @staticmethod
    def _record_local_edit_drift(
        ctx: dict[str, Any],
        task_id: str,
        diff: dict[str, dict[str, Any]],
        track_github_drift_fields: frozenset[str] | None,
        ts: float,
    ) -> None:
        """Record versioned `local_edit_drift` atomically using a monotonic per-task sequence."""
        prev_drift = ctx.get("local_edit_drift")
        if not (
            track_github_drift_fields
            and (
                _linked_issue_num_for(task_id, ctx)
                or (isinstance(prev_drift, dict) and prev_drift.get("pending_issue_create"))
            )
        ):
            return
        touched_gh = sorted(set(diff.keys()) & set(track_github_drift_fields))
        if not touched_gh:
            return
        is_active_drift = isinstance(prev_drift, dict) and not prev_drift.get("synced_to_github")
        prev_drift_rev = int(prev_drift.get("revision") or 0) if isinstance(prev_drift, dict) else 0
        prev_seq = int(ctx.get("local_edit_drift_seq") or 0)
        new_rev = max(prev_seq, prev_drift_rev) + 1
        ctx["local_edit_drift_seq"] = new_rev
        field_revs: dict[str, int] = {}
        if is_active_drift:
            raw_fr = prev_drift.get("field_revisions")
            if isinstance(raw_fr, dict):
                for k, v in raw_fr.items():
                    if isinstance(k, str) and isinstance(v, int):
                        field_revs[k] = v
            for old_f in prev_drift.get("fields") or ():
                if isinstance(old_f, str) and old_f in track_github_drift_fields and old_f not in field_revs:
                    field_revs[old_f] = prev_drift_rev or (new_rev - 1)
        for f in touched_gh:
            field_revs[f] = new_rev
        ctx["local_edit_drift"] = {
            **(prev_drift if is_active_drift else {}),
            "fields": sorted(field_revs.keys()),
            "field_revisions": field_revs,
            "revision": new_rev,
            "at": ts,
            "synced_to_github": False,
        }
