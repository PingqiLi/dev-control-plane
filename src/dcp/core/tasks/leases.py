"""Task scheduling, path leases, fencing tokens, and lifecycle transitions."""

from __future__ import annotations

import math
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from sqlite3 import Connection
import uuid
from typing import Any

from ..policy import resolve_path_mode
from ..review_policy import review_pre_land_cfg
from ..errors import ConflictError, NotFoundError, StaleClaimError, ValidationError
from ..projects import ProjectRegistry
from ..harness_policy import canonical_name
from ..schema import canonical_text, check_finite_number, check_git_sha, check_positive_int, check_text, loads_strict_json, require
from .fsm import (
    CompletionResolver,
    DEFAULT_BLOCK_KIND,
    OPTION_PROMOTABLE_DECISION_ACTIONS,
    PRE_LAND_WAIVER_ACTIONS,
    waiver_contract_fingerprint,
    waiver_policy_sha256,
    can_transition,
    evaluate_task_completion,
    get_effective_block_kind,
    get_escalation_source,
    is_claim_holding_task,
    normalize_block_kind,
    normalize_decision_action,
    normalize_decision_questions,
    normalize_escalation_kind,
    normalize_escalation_source,
)
from .models import (
    MAX_PATROL_GUIDANCE_ITEMS,
    TaskRecord,
    _linked_issue_num_for,
    _validate_required_harness,
    active_delivery_fence,
    bump_task_spec_rev,
    clear_claim_metadata,
    get_claim_spec_rev,
    get_task_spec_rev,
    has_active_delivery_fence,
    normalize_owned_paths,
    resolve_shared_non_exclusive_paths,
)
from .path_reservations import _PathReservations, bind_delivery_attempt, load_project_config, operation_snapshot
from .path_observations import discard_observations, invalidate_observations
from .selection import goal_critical, rank_candidates
from . import scheduling
from .path_scope import find_paths_outside_owned, resolve_path_scope_policy


DEFAULT_LEASE_SECONDS = 3600.0


def _clear_escalation_metadata(ctx: dict[str, Any]) -> None:
    for key in ("human_signoff_pending", "rework_arbitration_meta", "patrol_decision_meta",
                "decision_questions", "escalation_meta", "escalation_kind"):
        ctx.pop(key, None)


def _apply_decision_context_updates(ctx: dict[str, Any], updates: Mapping[str, Any] | None) -> None:
    for key, value in (updates or {}).items():
        if value is None:
            ctx.pop(key, None)
        else:
            ctx[key] = value


def _consume_pre_land_waiver(ctx, operation_id):
    """Consume only the operator decision fenced by this proven merge (including recovery)."""
    fence = ctx.get("delivery_fence") or {}
    waiver = ctx.get("pre_land_waiver")
    if (operation_id and operation_id == fence.get("operation_id") and isinstance(waiver, dict)
            and fence.get("waiver_decision_id") and fence["waiver_decision_id"] == waiver.get("decision_id")):
        ctx["pre_land_waiver"] = {**waiver, "consumed_operation_id": operation_id}


def _resolve_selected_decision_option(
    ctx: dict[str, Any],
    answers: list[dict[str, Any]],
) -> dict[str, str] | None:
    """Resolve the authoritative option (`id`, `label`, `action`, `detail`) from `decision_questions`."""
    q_list = ctx.get("decision_questions") if isinstance(ctx.get("decision_questions"), list) else []
    if not q_list or not answers:
        return None
    q_by_id: dict[str, dict[str, Any]] = {}
    all_opts: list[dict[str, Any]] = []
    for q in q_list:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("id") or "").strip()
        if qid:
            q_by_id[qid] = q
        for opt in q.get("options") or ():
            if isinstance(opt, dict):
                all_opts.append(opt)

    def _pack(opt: dict[str, Any]) -> dict[str, str]:
        return {
            "id": str(opt.get("id") or "").strip(),
            "label": str(opt.get("label") or "").strip(),
            "action": str(opt.get("action") or "").strip().lower(),
            "detail": str(opt.get("detail") or "").strip(),
        }

    for ans in answers:
        if not isinstance(ans, dict):
            continue
        qid = str(ans.get("question_id") or ans.get("id") or "").strip()
        cand_opts = (
            [o for o in (q_by_id[qid].get("options") or ()) if isinstance(o, dict)]
            if qid and qid in q_by_id
            else all_opts
        )
        # 1. Prefer explicit option IDs first (unambiguous across renamed labels)
        explicit_ids: list[str] = []
        raw_oid = ans.get("option_id")
        if isinstance(raw_oid, str) and raw_oid.strip():
            explicit_ids.append(raw_oid.strip())
        for sid in ans.get("selected_ids") or ():
            if isinstance(sid, str) and sid.strip():
                explicit_ids.append(sid.strip())
        for oid in explicit_ids:
            for opt in cand_opts:
                if str(opt.get("id") or "").strip() == oid:
                    return _pack(opt)
        # 2. Fallback to `selected` values matched by id -> label -> action
        selected_vals = [str(s).strip() for s in (ans.get("selected") or ()) if str(s).strip()]
        for sel in selected_vals:
            for opt in cand_opts:
                if sel == str(opt.get("id") or "").strip():
                    return _pack(opt)
        for sel in selected_vals:
            for opt in cand_opts:
                if sel == str(opt.get("label") or "").strip():
                    return _pack(opt)
        for sel in selected_vals:
            for opt in cand_opts:
                opt_act = str(opt.get("action") or "").strip().lower()
                if opt_act and sel.lower() == opt_act:
                    return _pack(opt)
    return None


def _release_all_paths(conn, project_id, task_id, ts):
    from ..coordination import CoordinationStore

    discard_observations(conn, project_id, task_id)
    conn.execute("DELETE FROM path_leases WHERE project_id = ? AND task_id = ?", (project_id, task_id))
    CoordinationStore.notify_released(conn, project_id, task_id, ts)


def _release_claim(conn: Connection, project_id: str, task_id: str, ts: float) -> None:
    conn.execute(
        "UPDATE tasks SET owner_thread = NULL, claim_token = NULL, claim_lease_until = NULL "
        "WHERE project_id = ? AND task_id = ?",
        (project_id, task_id),
    )
    _release_all_paths(conn, project_id, task_id, ts)


def _lease_duration(value: Any) -> float:
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValidationError("lease_seconds must be a positive finite number") from exc
    require(math.isfinite(seconds) and seconds > 0, "lease_seconds must be finite and > 0")
    return seconds


def _child_id(entry: Any) -> Any:
    return entry.get("task_id") if isinstance(entry, dict) else entry


def _extract_nonempty_findings(review: Any) -> list[Any]:
    if not isinstance(review, dict):
        return []
    raw = review.get("findings")
    if not isinstance(raw, list):
        return []
    return [f for f in raw if f]


def _has_decision_questions(ctx: dict[str, Any]) -> bool:
    raw = ctx.get("decision_questions")
    return isinstance(raw, list) and any(isinstance(q, dict) and q for q in raw)


def _is_infra_only_review(ctx: dict[str, Any]) -> bool:
    """Return True when the latest acceptance review reflects an infra/0-findings outcome, not code defects.

    True if `last_acceptance_review` has `infra_retryable == True`, OR
    (`verdict == "needs_human"` with empty `findings`, no substantive `review_feedback.findings`,
    and no pending `decision_questions` requiring human design arbitration).
    """
    last_rev = ctx.get("last_acceptance_review")
    if not isinstance(last_rev, dict):
        return False
    if bool(last_rev.get("infra_retryable")):
        return True
    last_findings = _extract_nonempty_findings(last_rev)
    verdict = str(last_rev.get("verdict") or "").strip().lower()
    if verdict == "needs_human" and not last_findings:
        fb_findings = _extract_nonempty_findings(ctx.get("review_feedback"))
        if not fb_findings and not _has_decision_questions(ctx):
            return True
    return False


def _forbids_rework_priority(ctx: dict[str, Any], *, has_human_answers: bool = False) -> bool:
    """Return True when `last_acceptance_review` must NOT grant `rework_priority = True`.

    Forbids `rework_priority = True` whenever `last_acceptance_review` is present and has
    `infra_retryable == True` or empty `findings`, except when a non-infra `needs_human`
    escalation with explicit `decision_questions` is resolved with human answers.
    """
    last_rev = ctx.get("last_acceptance_review")
    if not isinstance(last_rev, dict):
        return False
    if bool(last_rev.get("infra_retryable")):
        return True
    if _extract_nonempty_findings(last_rev):
        return False
    verdict = str(last_rev.get("verdict") or "").strip().lower()
    if verdict == "needs_human" and (has_human_answers or _has_decision_questions(ctx)):
        return False
    return True


def _requeue_has_rework_evidence(ctx: dict[str, Any], source: dict[str, Any] | None) -> bool:
    """Non-review decisions can resume existing rework, but cannot start it."""
    has_review = (
        isinstance(ctx.get("last_acceptance_review"), dict)
        or isinstance(ctx.get("rework_arbitration_meta"), dict)
        or ctx.get("escalation_kind") == "rework_arbitration"
        or bool(ctx.get("locked_rework_findings"))
        or bool(_extract_nonempty_findings(ctx.get("review_feedback")))
    )
    if not has_review:
        return False
    if isinstance(ctx.get("patrol_decision_meta"), dict) or (source and source.get("source_kind") != "acceptance"):
        snapshot = ctx.get("pre_escalation_snapshot")
        return isinstance(snapshot, dict) and bool(snapshot.get("rework_priority"))
    return True


def is_task_ready_for_claim(
    task: TaskRecord,
    *,
    done_ids: set[str] | frozenset[str],
    now_ts: float,
) -> bool:
    """Shared pre-lease eligibility predicate: ready, all deps done, no active fence or pending settlement."""
    return (
        task.state == "ready"
        and all(dep in done_ids for dep in task.depends_on)
        and active_delivery_fence(task.context, now_ts) is None
        and not task.context.get("pending_split_settlement")
        and not TaskLeasesMixin._has_pending_settlement(task.context)
    )


class TaskLeasesMixin:
    """Mixin handling deterministic task selection, claim leases, heartbeats, completion, and escalation."""

    db: Any

    _active_delivery_fence = staticmethod(active_delivery_fence)

    @staticmethod
    def _has_pending_settlement(ctx: dict[str, Any]) -> bool:
        return isinstance(ctx.get("merged_pending_settlement"), dict)

    @staticmethod
    def _apply_complete_context(
        ctx: dict[str, Any],
        *,
        task_id: str,
        prev_state: str,
        summary: dict[str, Any] | None,
        queue_github_close: bool | None,
        github_sync_explicit: bool,
        operation_id: str | None,
        ts: float,
    ) -> None:
        _consume_pre_land_waiver(ctx, operation_id)
        ctx.pop("delivery_fence", None)
        ctx.pop("merged_pending_settlement", None)
        clear_claim_metadata(ctx)
        ctx.pop("decision_id", None)
        _clear_escalation_metadata(ctx)
        ctx.pop("patrol_guidance", None)
        ctx.pop("block_kind", None)
        ctx.pop("blocked_since", None)
        ctx["rework_priority"] = False
        ctx.pop("locked_rework_findings", None)
        ctx.pop("pre_land_split_override", None)
        wait = ctx.get("evidence_wait")
        if prev_state != "done" or (isinstance(wait, dict) and summary and "commit_sha" in summary
                                    and summary["commit_sha"] != wait.get("commit_sha")):
            ctx.pop("evidence_wait", None)
        if operation_id:
            ctx["last_settled_operation_id"] = operation_id
        if summary:
            ctx["completion_summary"] = summary
        prev_gen = int(ctx.get("completion_gen") or 0)
        gen = prev_gen if (prev_state == "done" and prev_gen > 0) else (prev_gen + 1)
        ctx["completion_gen"] = gen
        ctx.pop("reopened_locally", None)
        if queue_github_close is not None:
            issue_num = _linked_issue_num_for(task_id, ctx)
            deferred = issue_num is None and (ctx.get("local_edit_drift") or {}).get("pending_issue_create")
            if issue_num is not None or deferred:
                intent_key = "pending_close_after_bind" if deferred else "github_pending_close"
                want_close = bool(queue_github_close)
                already_closed_this_gen = (
                    ctx.get("github_synced_done_gen") == gen
                    or (
                        bool(ctx.get("github_synced_done"))
                        and ctx.get("github_synced_done_gen") is None
                        and prev_state == "done"
                    )
                )
                already_commented_gen = ctx.get("github_synced_comment_gen") == gen
                existing_pending = (
                    ctx.get(intent_key)
                    if isinstance(ctx.get(intent_key), dict)
                    else None
                )
                if already_closed_this_gen:
                    ctx.pop(intent_key, None)
                elif not want_close and already_commented_gen:
                    ctx.pop(intent_key, None)
                elif (
                    existing_pending is not None
                    and existing_pending.get("generation") == gen
                    and existing_pending.get("issue_number") == issue_num
                ):
                    if github_sync_explicit:
                        existing_pending["sync_explicit"] = True
                    # Upgrade comment-only intent to close_issue if requested, preserving comment_posted state.
                    if want_close and not existing_pending.get("close_issue"):
                        existing_pending["close_issue"] = True
                        if existing_pending.get("state") == "permanent_error":
                            existing_pending["state"] = "pending"
                        existing_pending["next_attempt_at"] = ts
                        ctx[intent_key] = existing_pending
                else:
                    ctx[intent_key] = {
                        "generation": gen,
                        "sync_explicit": github_sync_explicit,
                        "issue_number": issue_num,
                        "close_issue": want_close,
                        "comment_posted": bool(already_commented_gen),
                        "comment_attempted": False,
                        "issue_closed": False,
                        "close_attempted": False,
                        "state": "pending",
                        "in_flight_token": None,
                        "in_flight_until": None,
                        "attempts": 0,
                        "queued_at": ts,
                        "next_attempt_at": ts,
                        "last_error": None,
                        "error_kind": None,
                    }

    @staticmethod
    def _apply_awaiting_acceptance_context(
        ctx: dict[str, Any],
        *,
        summary: dict[str, Any] | None,
        note: str | None,
        sync_github_on_complete: bool | None,
        operation_id: str | None,
        ts: float,
    ) -> None:
        _consume_pre_land_waiver(ctx, operation_id)
        ctx.pop("delivery_fence", None)
        ctx.pop("merged_pending_settlement", None)
        clear_claim_metadata(ctx)
        ctx.pop("decision_id", None)
        ctx.pop("patrol_decision_meta", None)
        ctx.pop("patrol_guidance", None)
        ctx.pop("block_kind", None)
        ctx.pop("blocked_since", None)
        ctx.pop("escalation_kind", None)
        ctx.pop("escalation_meta", None)
        if operation_id:
            ctx["last_settled_operation_id"] = operation_id
        ctx.pop("github_pending_close", None)
        ctx.pop("github_synced_done", None)
        wait = ctx.get("evidence_wait")
        if isinstance(wait, dict) and wait.get("commit_sha") and summary and "commit_sha" in summary and summary["commit_sha"] != wait["commit_sha"]:
            ctx.pop("evidence_wait", None)
        # Fresh commit entering awaiting_acceptance clears prior rework priority & stale infra backoff.
        # Only a real code-defect rejection (with non-empty findings) should set rework_priority = True.
        ctx["rework_priority"] = False
        ctx.pop("acceptance_infra_backoff", None)
        ctx.pop("requeued_for_immediate_rereview", None)
        ctx["awaiting_acceptance_since"] = ts
        if sync_github_on_complete is not None:
            ctx["sync_github_on_complete"] = bool(sync_github_on_complete)
        if summary:
            existing_sum = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
            ctx["completion_summary"] = {**existing_sum, **summary}
        if note and note.strip():
            notes = list(ctx.get("human_notes", []))
            notes.append({"at": ts, "note": note.strip()[:500]})
            ctx["human_notes"] = notes[-10:]

    def active_leases(self, project_id: str) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT path_prefix, task_id, owner_thread, acquired_at FROM path_leases WHERE project_id=? "
                "UNION ALL SELECT f.value,t.task_id,coalesce(t.owner_thread,'delivery'),"
                "json_extract(t.context_json,'$.delivery_fence.acquired_at') FROM tasks t,"
                "json_each(t.context_json,'$.delivery_fence.exclusive_paths') f "
                "WHERE t.project_id=? AND t.state IN ('ready','claimed','verifying','escalated') "
                "AND json_extract(t.context_json,'$.delivery_fence.delivery_attempt')>0 ORDER BY path_prefix",
                (project_id, project_id),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _is_infra_only_review(ctx: dict[str, Any]) -> bool:
        return _is_infra_only_review(ctx)

    @staticmethod
    def _forbids_rework_priority(ctx: dict[str, Any], *, has_human_answers: bool = False) -> bool:
        return _forbids_rework_priority(ctx, has_human_answers=has_human_answers)

    @staticmethod
    def _is_effective_rework_priority(ctx: dict[str, Any]) -> bool:
        """Defensive guard: never grant rework priority boost to infra-only / 0-findings legacy rows."""
        if not bool(ctx.get("rework_priority")):
            return False
        last_rev = ctx.get("last_acceptance_review")
        if isinstance(last_rev, dict):
            last_findings = _extract_nonempty_findings(last_rev)
            if bool(last_rev.get("infra_retryable")) and not last_findings:
                return False
            if _is_infra_only_review(ctx) and not ctx.get("human_decisions"):
                return False
        return True

    def next_ready_tasks(
        self,
        project_id: str,
        *,
        limit: int = 5,
        env_tag: str | None = None,
        exclude_env_tags: tuple[str, ...] = (),
        match_labels: tuple[str, ...] = (),
        avoid_labels: tuple[str, ...] = (),
        max_awaiting_acceptance: int | None = None,
        urgent_priority_cutoff: int = 15,
        allowed_task_ids: frozenset[str] | None = None,
        conn: Connection | None = None,
    ) -> list[TaskRecord]:
        """Select conflict-free work from one snapshot of the queue and its waiting dependents."""
        if limit <= 0 or (allowed_task_ids is not None and not allowed_task_ids):
            return []
        with (self.db.read() if conn is None else nullcontext(conn)) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            ready_rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND state = 'ready'",
                (project_id,),
            ).fetchall()
            done_ids = {
                str(r["task_id"])
                for r in conn.execute(
                    "SELECT task_id FROM tasks WHERE project_id = ? AND state = 'done'",
                    (project_id,),
                ).fetchall()
            }
            reservations = _PathReservations(conn, project_id)
            dependents: dict[str, set[str]] = defaultdict(set)
            goal_ids: set[str] = set()
            for row in conn.execute(
                "SELECT task_id, depends_on_json, context_json FROM tasks "
                "WHERE project_id = ? AND state IN ('pending', 'blocked')", (project_id,),
            ):
                ctx = loads_strict_json(row["context_json"])
                if goal_critical(ctx.get("goal_alignment")):
                    goal_ids.add(row["task_id"])
                deps = loads_strict_json(row["depends_on_json"])
                if ctx.get("consolidated_into"):
                    deps.append(ctx["consolidated_into"])
                for dep in deps:
                    dependents[dep].add(row["task_id"])
            backpressure = False
            if max_awaiting_acceptance is not None and max_awaiting_acceptance > 0:
                count = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE project_id = ? AND state = 'awaiting_acceptance'",
                    (project_id,),
                ).fetchone()[0]
                backpressure = count >= max_awaiting_acceptance
            now_ts = time.time()
            impact = None
            if scheduling.enabled(reservations.config):
                since = {r["task_id"]: r["updated_at"] for r in ready_rows
                         if allowed_task_ids is None or r["task_id"] in allowed_task_ids}
                impact = scheduling.impacts(conn, project_id, since, now_ts)
        candidates = (TaskRecord.from_row(row) for row in ready_rows
                      if allowed_task_ids is None or row["task_id"] in allowed_task_ids)
        ranked = rank_candidates(
            (t for t in candidates if is_task_ready_for_claim(t, done_ids=done_ids, now_ts=now_ts)),
            dependents, goal_ids, is_rework=self._is_effective_rework_priority, impacts=impact,
            backpressure=backpressure, urgent_priority_cutoff=urgent_priority_cutoff,
            match_labels=match_labels, avoid_labels=avoid_labels, env_tag=env_tag, exclude_env_tags=exclude_env_tags,
        )
        selected: list[TaskRecord] = []
        for task in ranked:
            paths = reservations.claim_paths(task, ())
            if reservations.conflict(paths):
                continue
            selected.append(task)
            reservations.reserve(paths, task.task_id, "")
            if len(selected) >= limit:
                break
        return selected

    def claim_task(
        self,
        project_id: str,
        task_id: str,
        *,
        owner_thread: str,
        harness: str | None = None,
        author_model: str | None = None,
        author_principal: str | None = None,
        lease_seconds: float | None = None,
        now: float | None = None,
        exclusive_paths: Sequence[str] = (),
        _dispatch_limit: int | None = None,
    ) -> TaskRecord:
        """Atomically claim a ready task (re-verifying DAG deps) with required `harness`, fencing `claim_token`, and optional lease."""
        check_text(owner_thread, "owner_thread", allow_whitespace=False)
        clean_harness = _validate_required_harness(harness)
        ts = time.time() if now is None else now
        claim_token = f"ct-{uuid.uuid4().hex[:16]}"
        lease_until = ts + _lease_duration(lease_seconds) if lease_seconds is not None else None
        lease_conflict: tuple[str, str, str, str] | None = None
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            task = TaskRecord.from_row(row)
            if task.context.get("pending_split_settlement"):
                raise ConflictError(f"task {task_id} has a pending split settlement")
            if task.state != "ready":
                raise ConflictError(f"task {task_id} is '{task.state}', not 'ready'")
            if not self._deps_satisfied(conn, project_id, task.depends_on):  # type: ignore[attr-defined]
                raise ConflictError(f"task {task_id} has unsatisfied upstream dependencies")

            if _dispatch_limit is not None:
                active = conn.execute("SELECT count(*) FROM tasks WHERE project_id = ? "
                                      "AND state IN ('claimed','verifying')", (project_id,)).fetchone()[0]
                if active >= _dispatch_limit:
                    raise ConflictError("worker concurrency limit reached")
            reservations = _PathReservations(conn, project_id, now=ts)
            clean_harness = canonical_name(clean_harness, reservations.config.get("harnesses"))
            requested = reservations.claim_paths(task, exclusive_paths)
            explicit = reservations.policy.parallel_paths
            lease_conflict = reservations.conflict(requested, exclusive=explicit)
            if lease_conflict is None:
                ctx = loads_strict_json(row["context_json"])
                active_fence = self._active_delivery_fence(ctx, ts)
                if active_fence is not None:
                    raise ConflictError(
                        f"task {task_id} is fenced for active delivery by operation '{active_fence['operation_id']}'"
                    )
                if self._has_pending_settlement(ctx):
                    raise ConflictError(
                        f"task {task_id} has merged_pending_settlement and must be settled before re-claiming"
                    )
                ctx.pop("delivery_fence", None)
                ctx["owner_gen"] = int(ctx.get("owner_gen") or 0) + 1
                ctx.pop("released_claim_paths", None)
                if explicit:
                    ctx["claim_exclusive_paths"] = list(requested)
                else:
                    ctx.pop("claim_exclusive_paths", None)
                ctx["claimed_at"] = ts
                ctx.pop("last_heartbeat_at", None)
                cur_spec_rev = get_task_spec_rev(ctx)
                ctx["spec_rev"] = cur_spec_rev
                ctx["claim_spec_rev"] = cur_spec_rev
                ctx["last_owner_thread"] = owner_thread
                ctx["last_owner_harness"] = clean_harness
                ctx.pop("author_principal", None)
                if author_principal:
                    ctx["author_principal"] = author_principal
                if author_model and str(author_model).strip():
                    ctx["author_model"] = str(author_model).strip()
                conn.execute(
                    "UPDATE tasks SET state = 'claimed', owner_thread = ?, claim_token = ?, "
                    "claim_lease_until = ?, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state = 'ready'",
                    (owner_thread, claim_token, lease_until, canonical_text(ctx), ts, project_id, task_id),
                )
                discard_observations(conn, project_id, task_id)
                reservations.write_leases(conn, project_id, task_id, owner_thread, requested, ts, exclusive=explicit)
                updated = conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, task_id),
                ).fetchone()
                return TaskRecord.from_row(updated)
            error = reservations.conflict_error(conn, project_id, task_id, lease_conflict, requested,
                                                exclusive=explicit)

        req_p, held_p, holder_tid, holder_owner = lease_conflict
        try:
            with self.db.write() as cconn:
                self.db.append_audit(
                    project_id=project_id,
                    entity_type="task",
                    entity_id=task_id,
                    action="task.claim_conflict",
                    actor=owner_thread,
                    reason=f"path lease conflict with {holder_tid}",
                    diff={
                        "requested_path": req_p,
                        "holder_path": held_p,
                        "holder_task_id": holder_tid,
                        "holder_owner": holder_owner,
                    },
                    now=ts,
                    conn=cconn,
                )
                self.db.bump_patrol_event_seq(project_id, reason="claim_conflict", now=ts, conn=cconn)
        except Exception:
            pass
        raise error

    def heartbeat_task(
        self,
        project_id: str,
        task_id: str,
        *,
        claim_token: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        now: float | None = None,
    ) -> TaskRecord:
        """Renew a held claim under the write lock after checking its fencing token."""
        check_text(claim_token, "claim_token", allow_whitespace=False)
        ts = time.time() if now is None else now
        new_until = ts + _lease_duration(lease_seconds)
        with self.db.write() as conn:
            task = self.get(project_id, task_id, conn=conn)
            if task.context.get("pending_split_settlement"):
                raise ConflictError(f"task {task_id} has a pending split settlement")
            holds_claim = is_claim_holding_task(
                task.state, task.context, owner_thread=task.owner_thread, claim_token=task.claim_token,
            )
            if not can_transition("heartbeat", task.state) or not holds_claim or task.claim_token != claim_token:
                raise StaleClaimError(f"stale or mismatched claim_token for {project_id}/{task_id}")
            if (task.claim_lease_until is not None and task.claim_lease_until <= ts
                    and resolve_path_mode(load_project_config(conn, project_id)) == "adaptive"):
                raise StaleClaimError(f"task claim expired for {project_id}/{task_id}")
            updated = conn.execute(
                "UPDATE tasks SET claim_lease_until = ?, updated_at = ?, "
                "context_json = json_set(context_json, '$.last_heartbeat_at', ?) "
                "WHERE project_id = ? AND task_id = ? AND claim_token = ? RETURNING *",
                (new_until, ts, ts, project_id, task_id, claim_token),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def ack_task_spec(
        self,
        project_id: str,
        task_id: str,
        *,
        claim_token: str,
        expected_rev: int,
        now: float | None = None,
    ) -> TaskRecord:
        """Atomically acknowledge an exact `spec_rev` for the active claim (never swallows unseen revisions)."""
        check_text(claim_token, "claim_token", allow_whitespace=False)
        require(type(expected_rev) is int and expected_rev >= 1, "expected_rev must be an integer >= 1")
        ts = time.time() if now is None else float(now)
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            state = str(row["state"])
            if state not in ("claimed", "verifying") or row["claim_token"] != claim_token:
                raise StaleClaimError(f"stale or mismatched claim_token for {project_id}/{task_id} (state={state})")
            ctx = loads_strict_json(row["context_json"])
            cur_rev = get_task_spec_rev(ctx)
            if cur_rev != expected_rev:
                raise ConflictError(
                    f"spec_rev mismatch for {project_id}/{task_id}: expected {expected_rev}, current is {cur_rev}; reload task context"
                )
            ctx["spec_rev"] = cur_rev
            ctx["claim_spec_rev"] = cur_rev
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ? AND claim_token = ?",
                (canonical_text(ctx), ts, project_id, task_id, claim_token),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def release_task_paths(
        self,
        project_id: str,
        task_id: str,
        *,
        claim_token: str,
        paths: Iterable[str],
        reason: str | None = None,
        actor: str = "agent",
        now: float | None = None,
        conn: Connection | None = None,
    ) -> tuple[TaskRecord, list[str]]:
        """Surrender reservations for this claim while retaining its approved delivery scope."""
        check_text(claim_token, "claim_token", allow_whitespace=False)
        req_paths = normalize_owned_paths(list(paths))
        require(bool(req_paths), "at least one path is required for release_task_paths")
        clean_actor = check_text(str(actor or "agent").strip(), "actor", max_len=128)
        clean_reason = str(reason or "").strip()[:500] or "Claiming agent released finished paths"
        ts = time.time() if now is None else float(now)

        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            cur = TaskRecord.from_row(row)
            if cur.state != "claimed" or cur.claim_token != claim_token:
                raise StaleClaimError(
                    f"stale or mismatched claim_token for {project_id}/{task_id} (state={cur.state})"
                )
            if cur.claim_lease_until is not None and cur.claim_lease_until <= ts:
                raise StaleClaimError(f"task claim expired for {project_id}/{task_id}")
            fence = has_active_delivery_fence(cur.context, now=ts)
            if fence:
                raise ConflictError(f"cannot release paths on {task_id} while {fence} is active")

            req_set = set(req_paths)
            held = cur.reserved_paths
            released = [p for p in held if p in req_set]
            if not released:
                raise ValidationError(
                    f"none of the requested paths are owned by {task_id}: {list(req_paths)}"
                )
            remaining = [p for p in held if p not in req_set]

            ctx = dict(cur.context)
            ctx["released_claim_paths"] = [*ctx.get("released_claim_paths", ()), *released]
            invalidate_observations(conn, project_id, task_id, ts)
            # Surrender changes only this claim. Neither revise the task nor
            # acknowledge an unrelated change made by another author.
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ? AND state = 'claimed' AND claim_token = ?",
                (canonical_text(ctx), ts, project_id, task_id, claim_token),
            )
            for p in released:
                conn.execute(
                    "DELETE FROM path_leases WHERE project_id = ? AND task_id = ? AND path_prefix = ?",
                    (project_id, task_id, p),
                )
            from ..coordination import CoordinationStore
            CoordinationStore.notify_released(conn, project_id, task_id, ts)
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.release_paths",
                actor=clean_actor,
                reason=clean_reason,
                diff={
                    "reserved_paths": {"before": list(held), "after": remaining},
                    "released_paths": released,
                },
                now=ts,
                conn=conn,
            )
            self.db.bump_patrol_event_seq(project_id, reason="release_paths", now=ts, conn=conn)
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated).reservation_snapshot(), released

    def find_paths_outside_task_scope(
        self, project_id: str, task_id: str, changed_paths: Iterable[str], *, owned_paths: Iterable[str],
        added_paths: Iterable[str] = (), project_config: Mapping[str, Any] | None = None, conn: Connection | None = None,
    ) -> list[str]:
        """Query declared permission only. Use validate_delivery_paths before a write."""
        changed = tuple(changed_paths)
        if not changed:
            return []
        with (nullcontext(conn) if conn is not None else self.db.read()) as active_conn:
            try:
                scope = self.get(project_id, task_id, conn=active_conn).delivery_scope
            except NotFoundError:
                scope = None
            # A release receipt reports remaining reservations, including after a partial release.
            owned = scope if scope is not None else tuple(owned_paths)
            res = _PathReservations(active_conn, project_id, excluding=task_id)
        policy = resolve_path_scope_policy(project_config if project_config is not None else res.config)
        return find_paths_outside_owned(
            changed, owned, added_paths=added_paths, policy=policy,
            other_exclusive_paths=res.exclusive.keys(), other_shared_paths=res.shared.keys())

    def validate_delivery_paths(
        self, project_id: str, task_id: str, changed_paths: Iterable[str], *, added_paths: Iterable[str] = (),
        conn: Connection | None = None, now: float | None = None,
        project_config: Mapping[str, Any] | None = None,
    ) -> dict:
        """Read scope, live policy and all reservations from one project snapshot."""
        with (nullcontext(conn) if conn is not None else self.db.read()) as snapshot:
            if not snapshot.in_transaction:
                snapshot.execute("BEGIN")
            task = self.get(project_id, task_id, conn=snapshot)
            reservations = _PathReservations(snapshot, project_id, excluding=task_id, now=now)
            holds = reservations.validate_delivery(task, tuple(changed_paths), tuple(added_paths))
            if project_config is not None and (
                resolve_path_scope_policy(project_config) != resolve_path_scope_policy(reservations.config)
                or resolve_shared_non_exclusive_paths(project_config)[0] != reservations.patterns
            ):
                raise ConflictError("project path policy changed during delivery, retry land")
            return holds

    def acquire_delivery_fence(
        self, project_id: str, task_id: str, *, claim_token: str | None = None, operation_id: str, commit_sha: str,
        lease_seconds: float = 300.0, require_claim_token_for_claimed: bool = False,
        expected_owner_gen: int | None = None, expected_task_state: str | None = None,
        expected_spec_rev: int | None = None, operation_claim_token: str | None = None,
        changed_paths: tuple[str, ...] = (), added_paths: tuple[str, ...] = (),
        project_config: Mapping[str, Any] | None = None, ack_spec_rev: int | None = None, now: float | None = None,
    ) -> TaskRecord:
        """Atomically verify task delivery ownership & extend lease/fence inside BEGIN IMMEDIATE before Git merge."""
        clean_op = check_text(operation_id, "operation_id", allow_whitespace=False)
        clean_sha = check_text(commit_sha, "commit_sha", allow_whitespace=False)
        require(float(lease_seconds) > 0, "lease_seconds must be > 0")
        clean_ct: str | None = None
        if claim_token is not None:
            clean_ct = str(claim_token).strip() or None
        snapshot = operation_snapshot(self.db, project_id, clean_op)
        with self.db.write() as conn:
            ts = time.time() if now is None else float(now)
            fence_until = ts + float(lease_seconds)
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            state = str(row["state"])
            current_ct = row["claim_token"]
            ctx = loads_strict_json(row["context_json"])

            if expected_spec_rev is not None and (
                type(expected_spec_rev) is not int or get_task_spec_rev(ctx) != expected_spec_rev
            ):
                raise StaleClaimError(f"task revision changed before delivery for {project_id}/{task_id}")
            authenticated = resolve_path_mode(load_project_config(conn, project_id)) in ("strict", "adaptive")
            if authenticated and (state not in ("claimed", "verifying") or not clean_ct or clean_ct != current_ct):
                raise StaleClaimError(f"active claim_token required for delivery of {project_id}/{task_id}")
            attempt = bind_delivery_attempt(conn, TaskRecord.from_row(row), snapshot, clean_op, clean_sha, ts,
                                            worker_token=operation_claim_token, authenticated=authenticated)
            if state in ("done", "cancelled"):
                raise ConflictError(f"task {project_id}/{task_id} is already '{state}' and cannot be delivered")
            if ctx.get("pending_split_settlement"):
                raise ConflictError(f"task {task_id} has a pending split settlement")
            if self._has_pending_settlement(ctx):
                raise ConflictError(
                    f"task {project_id}/{task_id} already has merged_pending_settlement and cannot be re-merged"
                )

            active_fence = self._active_delivery_fence(ctx, ts)
            if active_fence is not None and active_fence["operation_id"] != clean_op:
                raise ConflictError(
                    f"task {project_id}/{task_id} is already fenced for delivery by operation '{active_fence['operation_id']}'"
                )

            if (expected_owner_gen is not None and int(ctx.get("owner_gen") or 0) != expected_owner_gen
                    or expected_task_state is not None and state != expected_task_state):
                raise StaleClaimError(f"task claim changed for {project_id}/{task_id}")
            if (state in ("claimed", "verifying") and row["claim_lease_until"] is not None
                    and row["claim_lease_until"] <= ts):
                raise StaleClaimError(f"task claim expired for {project_id}/{task_id}")

            if clean_ct is not None:
                if state not in ("claimed", "verifying") or current_ct != clean_ct:
                    raise StaleClaimError(
                        f"stale or mismatched claim_token for {project_id}/{task_id} (state={state})"
                    )
            else:
                if state in ("claimed", "verifying") and require_claim_token_for_claimed:
                    raise StaleClaimError(
                        f"claim_token is required to deliver claimed task {project_id}/{task_id}"
                    )
                if state not in ("ready", "claimed", "verifying"):
                    raise ConflictError(
                        f"task {project_id}/{task_id} is in state '{state}' and cannot be fenced for delivery"
                    )

            if state in ("claimed", "verifying"):
                cur_rev = get_task_spec_rev(ctx)
                acked_rev = get_claim_spec_rev(ctx)
                if ack_spec_rev is not None:
                    if clean_ct is None:
                        raise StaleClaimError(
                            f"claim_token is required to acknowledge spec_rev for claimed task {project_id}/{task_id}"
                        )
                    require(
                        type(ack_spec_rev) is int and ack_spec_rev >= 1,
                        "ack_spec_rev must be an integer >= 1",
                    )
                    if ack_spec_rev != cur_rev:
                        raise ConflictError(
                            f"task_spec_changed: task {project_id}/{task_id} is at spec_rev={cur_rev}, "
                            f"but ack_spec_rev={ack_spec_rev}; reload task context before landing"
                        )
                    ctx["spec_rev"] = cur_rev
                    ctx["claim_spec_rev"] = cur_rev
                elif cur_rev > acked_rev:
                    raise ConflictError(
                        f"task_spec_changed: task {project_id}/{task_id} spec changed to rev {cur_rev} "
                        f"(last acked rev {acked_rev}); read task context and ack before landing"
                    )

            effective_fence_until = (
                max(float(active_fence.get("expires_at") or 0.0), fence_until)
                if active_fence is not None
                else fence_until
            )
            effective_ct = clean_ct if clean_ct is not None else (str(current_ct) if current_ct else None)
            # The same write transaction publishes the exact additional paths
            # until settlement or release, closing the check-to-ref-update gap.
            holds = self.validate_delivery_paths(
                project_id, task_id, changed_paths, added_paths=added_paths, conn=conn, now=ts,
                project_config=project_config,
            )
            if active_fence and (active_fence.get("commit_sha") != clean_sha or any(
                set(active_fence.get(k, ())) - set(holds.get(k, ())) for k in ("exclusive_paths", "shared_paths")
            )):
                raise ConflictError(f"cannot change the active delivery candidate for {project_id}/{task_id}")
            ctx["delivery_fence"] = {
                **holds, **attempt,
                "operation_id": clean_op,
                "fence_token": uuid.uuid4().hex,
                "claim_token": effective_ct,
                "commit_sha": clean_sha,
                "acquired_at": float(active_fence.get("acquired_at", ts)) if active_fence is not None else ts,
                "expires_at": effective_fence_until,
            }

            cur_lease = row["claim_lease_until"]
            if state in ("claimed", "verifying"):
                new_lease_until = (
                    effective_fence_until
                    if cur_lease is None
                    else max(float(cur_lease), effective_fence_until)
                )
            else:
                new_lease_until = cur_lease

            if clean_ct is not None:
                res = conn.execute(
                    "UPDATE tasks SET claim_lease_until = ?, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state IN ('claimed', 'verifying') AND claim_token = ?",
                    (new_lease_until, canonical_text(ctx), ts, project_id, task_id, clean_ct),
                )
                if res.rowcount == 0:
                    raise StaleClaimError(f"stale or mismatched claim_token for {project_id}/{task_id}")
            else:
                res = conn.execute(
                    "UPDATE tasks SET claim_lease_until = ?, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state = ?",
                    (new_lease_until, canonical_text(ctx), ts, project_id, task_id, state),
                )
                if res.rowcount == 0:
                    raise ConflictError(f"task {project_id}/{task_id} changed state concurrently")

            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def release_delivery_fence(
        self,
        project_id: str,
        task_id: str,
        *,
        operation_id: str,
        fence_token: str | None = None,
        now: float | None = None,
    ) -> TaskRecord | None:
        """Release a delivery fence owned by `operation_id` (no-op if not held by that operation)."""
        clean_op = check_text(operation_id, "operation_id", allow_whitespace=False)
        ts = time.time() if now is None else float(now)
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                return None
            ctx = loads_strict_json(row["context_json"])
            fence = ctx.get("delivery_fence")
            if (isinstance(fence, dict) and fence.get("operation_id") == clean_op
                    and not fence.get("delivery_attempt") and not ctx.get("merged_pending_settlement")
                    and (fence_token is None or fence.get("fence_token") == fence_token)):
                ctx.pop("delivery_fence", None)
                conn.execute(
                    "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                    (canonical_text(ctx), ts, project_id, task_id),
                )
                from ..coordination import CoordinationStore

                CoordinationStore.notify_released(conn, project_id, task_id, ts)
                row = conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, task_id),
                ).fetchone()
            return TaskRecord.from_row(row)

    @staticmethod
    def validate_settlement_owner(
        task: TaskRecord, receipt: dict[str, Any], *, require_active: bool = False, strict: bool = False,
    ) -> None:
        """Bind settlement (including explicit recovery) to the original claim and fence."""
        fence = task.context.get("delivery_fence") or {}
        if strict and (
            not isinstance(fence, dict) or type(receipt.get("expected_owner_gen")) is not int
            or receipt.get("expected_task_state") not in ("claimed", "verifying", "ready")
            or not receipt.get("fence_token") or "claim_token" not in receipt
            or fence.get("commit_sha") != receipt.get("commit_sha")
        ):
            raise StaleClaimError(f"incomplete or stale delivery ownership receipt for {task.task_id}")
        if "expected_owner_gen" not in receipt:
            return  # Historical pending-settlement receipts predate generation fencing.
        if (int(task.context.get("owner_gen") or 0) != receipt["expected_owner_gen"]
                or task.state != receipt["expected_task_state"]
                or fence.get("operation_id") != receipt["operation_id"]
                or fence.get("fence_token") != receipt["fence_token"]
                or fence.get("claim_token") != task.claim_token):
            raise StaleClaimError(f"delivery fence or claim changed before settling {task.task_id}")
        if require_active:
            now = time.time()
            if fence["expires_at"] <= now or (task.claim_lease_until is not None and task.claim_lease_until <= now):
                raise StaleClaimError(f"delivery fence or claim expired before settling {task.task_id}")

    def record_merged_pending_settlement(
        self,
        project_id: str,
        task_id: str,
        pending: dict[str, Any],
        *,
        now: float | None = None,
    ) -> TaskRecord:
        """Durably record that Git merge succeeded while task settlement failed, preventing premature re-claim."""
        ts = time.time() if now is None else float(now)
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            self.validate_settlement_owner(TaskRecord.from_row(row), pending)
            ctx["merged_pending_settlement"] = dict(pending)
            conn.execute(
                "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def pending_merged_settlement(
        self, conn: Connection, task: TaskRecord, operation_id: str,
    ) -> dict[str, Any] | None:
        """Read the worker's receipt from either durable copy, rejecting conflicting evidence."""
        pending = task.context.get("merged_pending_settlement")
        kv = conn.execute(
            "SELECT value_inline, value_cas_sha256 FROM kv_state "
            "WHERE project_id = ? AND namespace = 'merged_pending_settlement' AND key = ?",
            (task.project_id, f"{task.task_id}:{operation_id}"),
        ).fetchone()
        if kv is not None:
            fallback = self.db.unpack_json(kv["value_inline"], kv["value_cas_sha256"])
            if not isinstance(fallback, dict) or (pending is not None and pending != fallback):
                raise ConflictError(f"inconsistent merged_pending_settlement records for {task.task_id}")
            pending = fallback
        if pending is not None and (
            not isinstance(pending, dict) or pending.get("operation_id") != operation_id
            or pending.get("task_id", task.task_id) != task.task_id
        ):
            raise ConflictError(
                f"merged_pending_settlement for {task.task_id} belongs to operation or task "
                f"other than {task.task_id}/{operation_id}"
            )
        return pending

    def settle_pending_merged_task(
        self,
        project_id: str,
        task_id: str,
        *,
        operation_id: str,
        target_state: str | None = None,
        summary: dict[str, Any] | None = None,
        note: str | None = None,
        expected_claim_token: str | None = None,
        queue_github_close: bool | None = None,
        sync_github_on_complete: bool | None = None,
        completion_resolver: CompletionResolver | None = None,
        strict: bool = False,
        conn: Connection | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Idempotently replay ONLY task settlement for a merged commit without re-running Git merge."""
        clean_op = check_text(operation_id, "operation_id", allow_whitespace=False)
        ts = time.time() if now is None else float(now)
        kv_key = f"{task_id}:{clean_op}"

        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            task = self.get(project_id, task_id, conn=conn)
            cur_state = task.state
            ctx = task.context
            pending = self.pending_merged_settlement(conn, task, clean_op)
            if pending is None:
                if ctx.get("last_settled_operation_id") == clean_op and cur_state in ("done", "awaiting_acceptance"):
                    return {
                        "task": task, "task_id": task_id, "state": cur_state, "already_settled": True,
                        "unblocked": [], "operation_id": clean_op,
                    }
                # Trusted in-process callers can explicitly supply an entire settlement.
                # Public recovery always requires the worker's persisted target and summary.
                if strict or target_state is None or summary is None:
                    raise ConflictError(f"no merged_pending_settlement record found for {project_id}/{task_id}")
                eff_target, eff_summary = target_state, summary
            else:
                self.validate_settlement_owner(task, pending, strict=strict)
                eff_target = pending.get("target_state")
                eff_summary = pending.get("summary")
                if strict:
                    merged = check_git_sha(pending.get("merged_commit_sha"), "merged_commit_sha")
                    if eff_summary is None:
                        eff_summary = {}
                    if not isinstance(eff_summary, dict) or eff_summary.get("commit_sha", merged) != merged:
                        raise ConflictError("pending settlement summary does not match the merged commit")
                    eff_summary = {**eff_summary, "commit_sha": merged}
                if pending.get("claim_token") is not None and pending["claim_token"] != task.claim_token:
                    raise StaleClaimError(f"stale claim_token on settle_pending_merged_task for {project_id}/{task_id}")

            if eff_target not in ("done", "awaiting_acceptance"):
                raise ValidationError(f"invalid persisted target_state for settle_pending_merged_task: {eff_target!r}")
            if expected_claim_token is not None and expected_claim_token != task.claim_token:
                raise StaleClaimError(f"stale claim_token on settle_pending_merged_task for {project_id}/{task_id}")

            if eff_target == "done":
                decision = evaluate_task_completion(conn, self, project_id, task_id, resolve=completion_resolver)
                if decision.blockers:
                    eff_target = "awaiting_acceptance"
                    eff_summary = {**(eff_summary or {}), **decision.summary()}

            unblocked: list[str] = []
            if eff_target == "awaiting_acceptance":
                eff_sync_gh = sync_github_on_complete
                if eff_sync_gh is None and isinstance(pending, dict) and isinstance(pending.get("sync_github"), bool):
                    eff_sync_gh = bool(pending.get("sync_github"))
                self._apply_awaiting_acceptance_context(
                    ctx,
                    summary=eff_summary,
                    note=note,
                    sync_github_on_complete=eff_sync_gh,
                    operation_id=clean_op,
                    ts=ts,
                )
                conn.execute(
                    "UPDATE tasks SET state = 'awaiting_acceptance', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, escalation_reason = NULL, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (canonical_text(ctx), ts, project_id, task_id),
                )
                _release_all_paths(conn, project_id, task_id, ts)
                self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
                conn.execute(
                    "DELETE FROM kv_state WHERE project_id = ? AND namespace = 'merged_pending_settlement' AND key = ?",
                    (project_id, kv_key),
                )
            else:
                eff_queue_gh = queue_github_close
                if eff_queue_gh is None and isinstance(pending, dict) and pending.get("sync_github"):
                    eff_queue_gh = True
                sync_explicit = queue_github_close is not None or bool((pending or {}).get("github_sync_explicit"))
                self._finish_task_row(
                    conn, project_id, task_id, ctx, prev_state=cur_state, summary=eff_summary,
                    queue_github_close=eff_queue_gh, github_sync_explicit=sync_explicit, operation_id=clean_op, ts=ts,
                )
                self._complete_consolidated_children(
                    conn, project_id, task_id, ctx, summary=eff_summary, queue_github_close=eff_queue_gh,
                    github_sync_explicit=sync_explicit, operation_id=clean_op, actor="local", ts=ts,
                )
                unblocked = self._unblock_dependents(conn, project_id, ts)  # type: ignore[attr-defined]

            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return {
                "task": TaskRecord.from_row(updated),
                "task_id": task_id,
                "state": eff_target,
                "already_settled": False,
                "unblocked": unblocked,
                "operation_id": clean_op,
            }

    def _finish_task_row(
        self, conn: Connection, project_id: str, task_id: str, ctx: dict[str, Any], *,
        prev_state: str, summary: dict[str, Any] | None, queue_github_close: bool | None,
        github_sync_explicit: bool, operation_id: str | None, ts: float, expected_claim_token: str | None = None,
    ) -> None:
        self._apply_complete_context(
            ctx, task_id=task_id, prev_state=prev_state, summary=summary, queue_github_close=queue_github_close,
            github_sync_explicit=github_sync_explicit, operation_id=operation_id, ts=ts,
        )
        ctx.pop("pre_escalation_snapshot", None)
        updated = conn.execute(
            "UPDATE tasks SET state = 'done', owner_thread = NULL, claim_token = NULL, claim_lease_until = NULL, "
            "blocked_reason = NULL, defer_until = NULL, escalation_reason = NULL, context_json = ?, updated_at = ? "
            "WHERE project_id = ? AND task_id = ? AND (? IS NULL OR claim_token = ?)",
            (canonical_text(ctx), ts, project_id, task_id, expected_claim_token, expected_claim_token),
        )
        if updated.rowcount != 1:
            raise StaleClaimError(f"stale claim_token on complete for {project_id}/{task_id}")
        _release_all_paths(conn, project_id, task_id, ts)
        if operation_id:
            conn.execute(
                "DELETE FROM kv_state WHERE project_id = ? AND namespace = 'merged_pending_settlement' AND key = ?",
                (project_id, f"{task_id}:{operation_id}"),
            )

    def _consolidated_children(
        self, conn: Connection, project_id: str, umbrella_id: str, ctx: dict[str, Any],
    ) -> Iterator[TaskRecord]:
        children = ctx.get("consolidated_children")
        if not isinstance(children, list) or not children:
            return
        ids = [child_id for child in children if isinstance(child_id := _child_id(child), str)]
        for row in conn.execute(
            "SELECT * FROM tasks WHERE project_id = ? AND task_id IN (SELECT value FROM json_each(?)) "
            "AND state NOT IN ('done', 'cancelled') AND json_extract(context_json, '$.consolidated_into') = ?",
            (project_id, canonical_text(ids), umbrella_id),
        ).fetchall():
            yield TaskRecord.from_row(row)

    def _complete_consolidated_children(
        self, conn: Connection, project_id: str, task_id: str, ctx: dict[str, Any], *,
        summary: dict[str, Any] | None, queue_github_close: bool | None, github_sync_explicit: bool,
        operation_id: str | None, actor: str, ts: float,
    ) -> None:
        for child in self._consolidated_children(conn, project_id, task_id, ctx):
            child_ctx = child.context
            if has_active_delivery_fence(child_ctx, now=ts, allowed_operation_id=operation_id):
                continue
            child_ctx["completed_via_consolidation"] = task_id
            self._finish_task_row(
                conn, project_id, child.task_id, child_ctx, prev_state=child.state,
                summary={**(summary or {}), "completed_via_consolidation": task_id},
                queue_github_close=queue_github_close, github_sync_explicit=github_sync_explicit,
                operation_id=operation_id, ts=ts,
            )
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=child.task_id, action="task.complete_consolidated",
                actor=actor, reason=task_id, diff={"state": {"before": child.state, "after": "done"}},
                now=ts, conn=conn,
            )

    def complete_task(
        self,
        project_id: str,
        task_id: str,
        *,
        summary: dict[str, Any] | None = None,
        expected_claim_token: str | None = None,
        expected_decision_id: str | None = None,
        expected_updated_at: float | None = None,
        queue_github_close: bool | None = None,
        github_sync_explicit: bool = True,
        operation_id: str | None = None,
        actor: str = "local",
        now: float | None = None,
        conn: Connection | None = None,
    ) -> tuple[TaskRecord, list[str]]:
        """Mark task done, release its path leases (fenced by claim_token when supplied), and unblock dependents.

        When `queue_github_close` is True (close issue) or False (comment only), records an authorized
        `github_pending_close` intent atomically in the SAME transaction as transitioning to `done`.
        """
        ts = time.time() if now is None else now
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            if expected_claim_token is not None and row["claim_token"] != expected_claim_token:
                raise StaleClaimError(f"stale claim_token on complete for {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            if expected_decision_id is not None and str(expected_decision_id).strip():
                clean_did = str(expected_decision_id).strip()
                cur_did = str(ctx.get("decision_id") or "").strip()
                if str(row["state"]) != "escalated" or cur_did != clean_did:
                    raise ConflictError(
                        f"decision '{clean_did}' for {task_id} is stale or already settled (state={row['state']})"
                    )
            if expected_updated_at is not None and abs(float(row["updated_at"]) - check_finite_number(expected_updated_at, "expected_updated_at")) > 1e-3:
                raise ConflictError(
                    f"task {task_id} changed concurrently; reload board before completing"
                )
            if row["state"] == "cancelled":
                raise ConflictError(f"task {task_id} is cancelled; requeue first")
            fence_msg = has_active_delivery_fence(ctx, now=ts, allowed_operation_id=operation_id)
            if fence_msg:
                raise ConflictError(f"cannot complete task {task_id} while {fence_msg} is active")
            prev_state = str(row["state"])
            self._finish_task_row(
                conn, project_id, task_id, ctx, prev_state=prev_state, summary=summary,
                queue_github_close=queue_github_close, github_sync_explicit=github_sync_explicit,
                expected_claim_token=expected_claim_token, operation_id=operation_id, ts=ts,
            )
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.complete",
                actor=actor, reason=None, diff={"state": {"before": prev_state, "after": "done"}},
                now=ts, conn=conn,
            )
            self._complete_consolidated_children(
                conn, project_id, task_id, ctx, summary=summary, queue_github_close=queue_github_close,
                github_sync_explicit=github_sync_explicit, operation_id=operation_id, actor=actor, ts=ts,
            )
            unblocked = self._unblock_dependents(conn, project_id, ts)  # type: ignore[attr-defined]
            done_row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(done_row), unblocked

    def mark_awaiting_acceptance(
        self,
        project_id: str,
        task_id: str,
        *,
        summary: dict[str, Any] | None = None,
        note: str | None = None,
        expected_claim_token: str | None = None,
        sync_github_on_complete: bool | None = None,
        operation_id: str | None = None,
        now: float | None = None,
        conn: Connection | None = None,
    ) -> TaskRecord:
        """Mark code landed and release path leases while waiting for verified business/runtime acceptance."""
        ts = time.time() if now is None else now
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            if expected_claim_token is not None and row["claim_token"] != expected_claim_token:
                raise StaleClaimError(f"stale claim_token on mark_awaiting_acceptance for {project_id}/{task_id}")
            ctx = loads_strict_json(row["context_json"])
            if row["state"] == "cancelled":
                raise ConflictError(f"task {task_id} is cancelled; requeue first")
            fence_msg = has_active_delivery_fence(ctx, now=ts, allowed_operation_id=operation_id)
            if fence_msg:
                raise ConflictError(f"cannot mark task {task_id} awaiting acceptance while {fence_msg} is active")
            self._apply_awaiting_acceptance_context(
                ctx,
                summary=summary,
                note=note,
                sync_github_on_complete=sync_github_on_complete,
                operation_id=operation_id,
                ts=ts,
            )
            if expected_claim_token is not None:
                res = conn.execute(
                    "UPDATE tasks SET state = 'awaiting_acceptance', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, escalation_reason = NULL, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND claim_token = ?",
                    (canonical_text(ctx), ts, project_id, task_id, expected_claim_token),
                )
                if res.rowcount == 0:
                    raise StaleClaimError(f"stale claim_token on mark_awaiting_acceptance for {project_id}/{task_id}")
            else:
                conn.execute(
                    "UPDATE tasks SET state = 'awaiting_acceptance', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, escalation_reason = NULL, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (canonical_text(ctx), ts, project_id, task_id),
                )
            _release_all_paths(conn, project_id, task_id, ts)
            if operation_id:
                conn.execute(
                    "DELETE FROM kv_state WHERE project_id = ? AND namespace = 'merged_pending_settlement' AND key = ?",
                    (project_id, f"{task_id}:{operation_id}"),
                )
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def record_failure(
        self,
        project_id: str,
        task_id: str,
        *,
        reason: str,
        expected_claim_token: str | None = None,
        now: float | None = None,
        conn: Connection | None = None,
    ) -> TaskRecord:
        """Increment failure count (fenced by claim_token when supplied); escalate once retry budget exhausts."""
        ts = time.time() if now is None else now
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            if str(row["state"]) in ("done", "cancelled"):
                raise ConflictError(f"cannot record failure on terminal task {task_id} (state={row['state']})")
            ctx = loads_strict_json(row["context_json"])
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot record failure on task {task_id} while {fence_msg} is active")
            if expected_claim_token is not None and row["claim_token"] != expected_claim_token:
                raise StaleClaimError(f"stale claim_token on record_failure for {project_id}/{task_id}")
            fails = int(row["failure_count"]) + 1
            max_r = int(row["max_auto_retries"])
            if fails >= max_r:
                prev_st = str(row["state"])
                cur_owner = str(row["owner_thread"] or "").strip()
                raw_sys_meta: dict[str, Any] = {
                    "source_kind": "system",
                    "actor": "system",
                    "escalated_at": ts,
                }
                if cur_owner:
                    raw_sys_meta["session_id"] = cur_owner
                    if str(ctx.get("last_owner_thread") or "").strip() == cur_owner:
                        last_h = str(ctx.get("last_owner_harness") or "").strip()
                        if last_h:
                            raw_sys_meta["harness"] = last_h
                resolved_sys_meta = normalize_escalation_source(
                    raw_sys_meta,
                    default_source_kind="system",
                    default_actor="system",
                    escalated_at=ts,
                )
                clear_claim_metadata(ctx)
                ctx.pop("github_pending_close", None)
                ctx.pop("github_synced_done", None)
                ctx.pop("block_kind", None)
                ctx.pop("blocked_since", None)
                new_fail_decision_id = f"dec-{uuid.uuid4().hex[:12]}"
                _clear_escalation_metadata(ctx)
                snapshot = ctx.get("pre_escalation_snapshot")
                if isinstance(snapshot, dict) and snapshot.get("preserve_claim") is True:
                    snapshot["preserve_claim"] = False
                ctx["escalation_kind"] = "retry_exhausted"
                ctx["escalation_meta"] = resolved_sys_meta
                ctx["decision_id"] = new_fail_decision_id
                esc_reason = f"retry_budget_exhausted({fails}/{max_r}): {reason[:300]}"
                conn.execute(
                    "UPDATE tasks SET state = 'escalated', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                    "failure_count = ?, escalation_reason = ?, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (
                        fails,
                        esc_reason,
                        canonical_text(ctx),
                        ts,
                        project_id,
                        task_id,
                    ),
                )
                _release_all_paths(conn, project_id, task_id, ts)
                self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
                self.db.append_audit(
                    project_id=project_id,
                    entity_type="task",
                    entity_id=task_id,
                    action="task.escalate",
                    actor="system",
                    reason=esc_reason[:500],
                    diff={
                        "state": {"before": prev_st, "after": "escalated"},
                        "escalation_kind": "retry_exhausted",
                        "decision_id": new_fail_decision_id,
                        "escalation_source": dict(resolved_sys_meta),
                    },
                    now=ts,
                    conn=conn,
                )
            else:
                conn.execute(
                    "UPDATE tasks SET failure_count = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (fails, ts, project_id, task_id),
                )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def escalate_task(
        self,
        project_id: str,
        task_id: str,
        *,
        reason: str,
        questions: list[dict[str, Any]] | None = None,
        signoff_pending: dict[str, Any] | None = None,
        patrol_decision_meta: dict[str, Any] | None = None,
        escalation_kind: str | None = None,
        escalation_meta: dict[str, Any] | None = None,
        allowed_states: tuple[str, ...] | None = None,
        allow_replace_decision: bool = True,
        preserve_claim: bool = False,
        expected_spec_rev: int | None = None,
        expected_claim_token: str | None = None,
        expected_claimed_at: float | None = None,
        actor: str = "local",
        receipt: dict[str, Any] | None = None,
        now: float | None = None,
        conn: Connection | None = None,
    ) -> TaskRecord:
        """Explicitly escalate a non-terminal task requiring human decision with in-tx guards & optional receipt."""
        ts = time.time() if now is None else float(now)
        clean_reason = check_text(str(reason or "").strip(), "escalation_reason", max_len=500)
        norm_questions = normalize_decision_questions(questions) if questions is not None else None
        if signoff_pending is not None:
            eff_esc_kind = "human_signoff"
        elif patrol_decision_meta is not None:
            eff_esc_kind = "patrol_decision"
        else:
            eff_esc_kind = normalize_escalation_kind(escalation_kind)
        with (self.db.write() if conn is None else nullcontext(conn)) as conn:
            if isinstance(receipt, dict) and receipt.get("action_key"):
                prior = self.db.get_patrol_action_receipt(project_id, str(receipt["action_key"]), conn=conn)
                if prior is not None:
                    row = conn.execute(
                        "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                        (project_id, task_id),
                    ).fetchone()
                    if row is None:
                        raise NotFoundError(f"task not found: {project_id}/{task_id}")
                    return TaskRecord.from_row(row)

            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            cur_state = str(row["state"])
            if not can_transition("escalate", cur_state):
                raise ConflictError(f"cannot escalate terminal task {task_id} (state={cur_state})")
            if allowed_states is not None and cur_state not in allowed_states:
                raise ConflictError(
                    f"cannot escalate task {task_id} in state '{cur_state}' (allowed={list(allowed_states)})"
                )
            ctx = loads_strict_json(row["context_json"])
            if not allow_replace_decision and cur_state == "escalated" and str(ctx.get("decision_id") or "").strip():
                raise ConflictError(
                    f"task {task_id} already has active decision '{ctx.get('decision_id')}'"
                )
            if expected_spec_rev is not None and get_task_spec_rev(ctx) != int(expected_spec_rev):
                raise ConflictError(
                    f"spec_rev_changed: task {task_id} spec_rev is {get_task_spec_rev(ctx)}, expected {expected_spec_rev}"
                )
            if expected_claim_token is not None and row["claim_token"] != expected_claim_token:
                raise ConflictError(
                    f"claim_epoch_changed: task {task_id} claim_token changed before escalation"
                )
            if expected_claimed_at is not None:
                cur_claimed_at = ctx.get("claimed_at")
                try:
                    same_epoch = cur_claimed_at is not None and abs(float(cur_claimed_at) - float(expected_claimed_at)) <= 1e-3
                except (TypeError, ValueError):
                    same_epoch = False
                if not same_epoch:
                    raise ConflictError(
                        f"claim_epoch_changed: task {task_id} claimed_at changed before escalation"
                    )
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot escalate task {task_id} while {fence_msg} is active")
            reserved = cur_state == "escalated" and is_claim_holding_task(
                cur_state, ctx, owner_thread=row["owner_thread"], claim_token=row["claim_token"],
            )
            keep_claim = preserve_claim and (
                reserved or bool(cur_state == "claimed" and row["owner_thread"] and row["claim_token"])
            )
            if cur_state != "escalated":
                ctx["pre_escalation_snapshot"] = {
                    "state": cur_state,
                    "blocked_reason": row["blocked_reason"],
                    "defer_until": row["defer_until"],
                    "block_kind": get_effective_block_kind(ctx) if cur_state == "blocked" else None,
                    "blocked_since": ctx.get("blocked_since") if cur_state == "blocked" else None,
                    "rework_priority": bool(ctx.get("rework_priority")),
                    "had_locked_rework_findings": bool(ctx.get("locked_rework_findings")),
                }
                if cur_state == "claimed":
                    ctx["pre_escalation_snapshot"]["preserve_claim"] = keep_claim
            else:
                _clear_escalation_metadata(ctx)
                snapshot = ctx.get("pre_escalation_snapshot")
                if isinstance(snapshot, dict) and "preserve_claim" in snapshot:
                    snapshot["preserve_claim"] = keep_claim
            if not keep_claim:
                _release_claim(conn, project_id, task_id, ts)
                clear_claim_metadata(ctx)
            ctx.pop("github_pending_close", None)
            ctx.pop("github_synced_done", None)
            ctx.pop("block_kind", None)
            ctx.pop("blocked_since", None)
            new_decision_id = f"dec-{uuid.uuid4().hex[:12]}"
            ctx["decision_id"] = new_decision_id
            ctx["escalation_kind"] = eff_esc_kind
            raw_esc_meta: dict[str, Any] = dict(escalation_meta) if isinstance(escalation_meta, dict) else {}
            if patrol_decision_meta is not None:
                default_source_kind = "patrol"
                raw_esc_meta.setdefault("source_kind", "patrol")
                for k in ("profile_id", "rule", "finding_id"):
                    if patrol_decision_meta.get(k) and not raw_esc_meta.get(k):
                        raw_esc_meta[k] = patrol_decision_meta[k]
            elif signoff_pending is not None:
                default_source_kind = "acceptance"
                raw_esc_meta.setdefault("source_kind", "acceptance")
                if signoff_pending.get("reviewers") and not raw_esc_meta.get("reviewers"):
                    raw_esc_meta["reviewers"] = list(signoff_pending["reviewers"])
            elif eff_esc_kind == "rework_arbitration":
                default_source_kind = "acceptance"
                raw_esc_meta.setdefault("source_kind", "acceptance")
            elif str(actor or "").strip().lower() == "system":
                default_source_kind = "system"
            elif raw_esc_meta.get("session_id") or raw_esc_meta.get("harness"):
                default_source_kind = "session"
            else:
                default_source_kind = "api"
            # When the caller proved ownership with a matching active claim_token and did not pass
            # an explicit session_id, safely attribute the escalation to the current claiming session.
            cur_owner = str(row["owner_thread"] or "").strip()
            eff_sk = str(raw_esc_meta.get("source_kind") or default_source_kind).strip().lower()
            if (
                expected_claim_token is not None
                and cur_owner
                and eff_sk in ("api", "session")
                and not str(raw_esc_meta.get("session_id") or "").strip()
            ):
                raw_esc_meta["source_kind"] = "session"
                raw_esc_meta["session_id"] = cur_owner
                if (
                    not str(raw_esc_meta.get("harness") or "").strip()
                    and str(ctx.get("last_owner_thread") or "").strip() == cur_owner
                    and str(ctx.get("last_owner_harness") or "").strip()
                ):
                    raw_esc_meta["harness"] = str(ctx["last_owner_harness"]).strip()
            resolved_meta = normalize_escalation_source(
                raw_esc_meta,
                default_source_kind=default_source_kind,
                default_actor=str(actor or "local"),
                escalated_at=ts,
            )
            ctx["escalation_meta"] = resolved_meta
            if norm_questions is not None:
                ctx["decision_questions"] = norm_questions
            if signoff_pending is not None:
                ctx["human_signoff_pending"] = signoff_pending
            if patrol_decision_meta is not None:
                ctx["patrol_decision_meta"] = dict(patrol_decision_meta)
            conn.execute(
                "UPDATE tasks SET state = 'escalated', blocked_reason = NULL, defer_until = NULL, "
                "escalation_reason = ?, context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (clean_reason, canonical_text(ctx), ts, project_id, task_id),
            )
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.escalate",
                actor=str(actor or "local"),
                reason=clean_reason,
                diff={
                    "state": {"before": cur_state, "after": "escalated"},
                    "escalation_kind": eff_esc_kind,
                    "decision_id": new_decision_id,
                    "escalation_source": dict(resolved_meta),
                },
                now=ts,
                conn=conn,
            )
            if isinstance(receipt, dict) and receipt.get("action_key"):
                rec_res = dict(receipt.get("result") or {})
                rec_res.update({"task_id": task_id, "decision_id": new_decision_id})
                self.db.record_patrol_action_receipt(
                    conn,
                    project_id=project_id,
                    action_key=str(receipt["action_key"]),
                    dossier_sha256=str(receipt.get("dossier_sha256") or ""),
                    finding_id=str(receipt.get("finding_id") or ""),
                    action_kind=str(receipt.get("action_kind") or "escalate_decision"),
                    target_task_id=task_id,
                    claim_epoch=receipt.get("claim_epoch"),
                    evidence_fingerprint=receipt.get("evidence_fingerprint"),
                    status="applied",
                    result=rec_res,
                    actor=str(actor or "patrol"),
                    now=ts,
                )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def _record_pre_land_waiver(
        self, conn, task, action, actor, note, commit_sha, base_sha, tree_oid, ttl, ts, extra_context_updates=None,
    ):
        if task.state not in ("ready", "claimed", "escalated"):
            raise ConflictError(f"cannot waive pre-land review in state {task.state}")
        ctx = dict(task.context)
        if task.state == "escalated" and isinstance(ctx.get("human_signoff_pending"), dict):
            raise ConflictError("cannot waive pre-land review while awaiting human signoff")
        require(isinstance(note, str) and note.strip(), "waiver requires a non-empty note")
        reason = note.strip()
        require(isinstance(actor, str) and actor.strip(), "waiver requires an operator")
        feedback = ctx.get("review_feedback") or {}
        commit = check_git_sha(commit_sha if commit_sha is not None else feedback.get("commit_sha"),
                               "expected_commit_sha")
        row = conn.execute("SELECT * FROM projects WHERE project_id=?", (task.project_id,)).fetchone()
        spec = ProjectRegistry._row_to_project(row).spec
        cfg = review_pre_land_cfg(spec.config)
        if cfg.get("mode") not in ("gated", "shadow"):
            raise ConflictError("pre-land waiver requires an enabled pre-land review")
        ttl = cfg.get("waiver_ttl_seconds", 86400) if ttl is None else ttl
        check_positive_int(ttl, "waiver ttl_seconds", maximum=2**53)
        findings = [*(ctx.get("locked_rework_findings") or []), *(feedback.get("findings") or [])]
        ids = {f["finding_id"] for f in findings if isinstance(f, dict) and f.get("finding_id")}
        ids.update(feedback.get("open_finding_ids") or [])
        waiver = {
            "decision_id": ctx.get("decision_id") or f"dec-{uuid.uuid4().hex}",
            "action": action, "actor": actor, "note": reason, "waived_finding_ids": sorted(ids),
            "expected_commit_sha": commit, "created_at": ts, "expires_at": ts + ttl,
            "contract_fingerprint": waiver_contract_fingerprint(task), "policy_sha256": waiver_policy_sha256(spec),
        }
        for key, value in (("expected_base_sha", base_sha), ("expected_tree_oid", tree_oid)):
            if value is not None:
                waiver[key] = check_git_sha(value, key)
        failure_count = task.failure_count
        if task.state == "escalated":
            _release_claim(conn, task.project_id, task.task_id, ts)
            clear_claim_metadata(ctx)
            next_state = "ready" if self._deps_satisfied(conn, task.project_id, task.depends_on) else "pending"
            self.transition_internal(task.project_id, task.task_id, task.state, next_state, conn=conn, now=ts)
            failure_count = 0
            _clear_escalation_metadata(ctx)
            ctx.pop("decision_id", None)
            ctx.pop("pre_escalation_snapshot", None)
        ctx.pop("pre_land_split_override", None)
        ctx.pop("pre_land_auto_split_ready", None)
        history = list(ctx.get("human_decisions") or [])
        history.append({"at": ts, "action": action, "decision_id": waiver["decision_id"],
                        "actor": actor, "custom_note": reason})
        ctx["human_decisions"] = history[-10:]
        seq = self.db.append_audit(project_id=task.project_id, entity_type="task", entity_id=task.task_id,
                                   action="task.pre_land_waiver", actor=actor, reason=reason, diff=waiver, now=ts, conn=conn)
        ctx["pre_land_waiver"] = {**waiver, "audit_seq": seq}
        _apply_decision_context_updates(ctx, extra_context_updates)
        conn.execute("UPDATE tasks SET failure_count=?, escalation_reason=NULL, context_json=?, updated_at=? "
                     "WHERE project_id=? AND task_id=?",
                     (failure_count, canonical_text(ctx), ts, task.project_id, task.task_id))
        return self.get(task.project_id, task.task_id, conn=conn)

    def submit_decision(
        self,
        project_id: str,
        task_id: str,
        *,
        answers: list[dict[str, Any]] | None = None,
        custom_note: str = "",
        rework_priority: bool = True,
        action: str = "requeue",
        defer_until: float | None = None,
        block_kind: str | None = None,
        expected_decision_id: str | None = None,
        expected_updated_at: float | None = None,
        commit_sha: str | None = None,
        expected_base_sha: str | None = None,
        expected_tree_oid: str | None = None,
        ttl_seconds: int | None = None,
        extra_context_updates: Mapping[str, Any] | None = None,
        actor: str = "operator",
        now: float | None = None,
    ) -> TaskRecord:
        """Record structured human decision answers and settle task transition atomically."""
        ts = time.time() if now is None else now
        clean_action = normalize_decision_action(action, default="requeue")
        clean_answers = [a for a in (answers or []) if isinstance(a, dict)]
        norm_block_kind = (
            normalize_block_kind(block_kind, default=DEFAULT_BLOCK_KIND)
            if (block_kind is not None or clean_action == "block_and_release_lease")
            else None
        )

        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            task = TaskRecord.from_row(row)
            if not can_transition("submit_decision", task.state):
                raise ConflictError(f"cannot submit decision for {task_id} in state '{task.state}'; requeue first")
            ctx = dict(task.context)
            cur_did = str(ctx.get("decision_id") or "").strip()
            is_patrol_decision = isinstance(ctx.get("patrol_decision_meta"), dict)
            if expected_decision_id is not None:
                clean_exp_did = str(expected_decision_id).strip()
                if clean_exp_did:
                    if task.state != "escalated" or cur_did != clean_exp_did:
                        raise ConflictError(
                            f"decision '{clean_exp_did}' for {task_id} is stale or already settled (state={task.state})"
                        )
            elif is_patrol_decision and cur_did:
                raise ConflictError(
                    f"decision_id is required to settle patrol decision '{cur_did}' on {task_id}"
                )
            if is_patrol_decision and task.state != "escalated":
                raise ConflictError(
                    f"task {task_id} is in state '{task.state}', not 'escalated'"
                )
            if expected_updated_at is not None and abs(float(row["updated_at"]) - check_finite_number(expected_updated_at, "expected_updated_at")) > 1e-3:
                raise ConflictError(
                    f"task {task_id} changed concurrently; reload board before submitting decision"
                )
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot submit decision on task {task_id} while {fence_msg} is active")

            if clean_action in PRE_LAND_WAIVER_ACTIONS:
                return self._record_pre_land_waiver(conn, task, clean_action, actor, custom_note, commit_sha,
                                                    expected_base_sha, expected_tree_oid, ttl_seconds, ts,
                                                    extra_context_updates)

            matched_opt = _resolve_selected_decision_option(ctx, clean_answers)
            if matched_opt and clean_action == "requeue" and matched_opt.get("action") in OPTION_PROMOTABLE_DECISION_ACTIONS:
                clean_action = matched_opt["action"]
                if clean_action == "block_and_release_lease" and norm_block_kind is None:
                    norm_block_kind = normalize_block_kind(block_kind, default=DEFAULT_BLOCK_KIND)

            summary_parts: list[str] = []
            for idx, ans in enumerate(clean_answers, 1):
                q_txt = str(ans.get("question") or ans.get("id") or f"Q{idx}").strip()
                selected = [str(s).strip() for s in (ans.get("selected") or []) if str(s).strip()]
                if not selected and matched_opt and matched_opt.get("label"):
                    selected = [matched_opt["label"]]
                custom = str(ans.get("custom") or "").strip()
                pieces = []
                if selected:
                    pieces.append(" / ".join(selected))
                if custom:
                    pieces.append(f"补充: {custom}")
                if pieces:
                    summary_parts.append(f"Q{idx}({q_txt[:48]}): {'; '.join(pieces)}")
            if matched_opt and matched_opt.get("detail") and clean_action in (
                "apply_guidance_and_requeue",
                "approve_and_unblock",
                "requeue",
                "lock_rework_checklist",
            ):
                summary_parts.append(matched_opt["detail"][:400])
            if custom_note and custom_note.strip():
                summary_parts.append(custom_note.strip())
            if clean_action == "rerun_acceptance":
                default_note = "Operator requested immediate acceptance re-review."
            elif clean_action == "block_and_release_lease":
                default_note = "Operator parked task and released path leases."
            elif clean_action == "approve_and_unblock":
                default_note = "Operator approved and unblocked task."
            elif clean_action == "cancel_task":
                default_note = "Operator cancelled task via decision."
            elif clean_action == "allow_land_and_split_followup":
                default_note = "Operator authorized pre-land bypass through authoritative CI + CAS merge with P2 follow-up split."
            else:
                default_note = "Operator confirmed to proceed."
            note_text = " | ".join(summary_parts)[:1000] if summary_parts else default_note

            forbids_rework = _forbids_rework_priority(ctx, has_human_answers=bool(clean_answers))
            decisions = list(ctx.get("human_decisions") or [])
            esc_source = get_escalation_source(ctx, escalation_reason=task.escalation_reason)
            if clean_action in ("requeue", "apply_guidance_and_requeue"):
                rework_priority = rework_priority and _requeue_has_rework_evidence(ctx, esc_source)
            decision_entry: dict[str, Any] = {
                "at": ts,
                "action": clean_action,
                "decision_id": ctx.get("decision_id"),
                "answers": clean_answers,
                "custom_note": custom_note.strip()[:500] if custom_note else "",
                "summary": note_text,
            }
            if esc_source:
                decision_entry["escalation_source"] = dict(esc_source)
            if matched_opt:
                decision_entry["selected_option"] = dict(matched_opt)
            decisions.append(decision_entry)
            ctx["human_decisions"] = decisions[-10:]
            notes = list(ctx.get("human_notes") or [])
            notes.append({"at": ts, "note": note_text})
            ctx["human_notes"] = notes[-10:]

            # Persist concrete option `detail` into `patrol_guidance` before clearing `decision_questions`
            # so the next claiming agent reliably sees the approved execution directive!
            if clean_action in ("apply_guidance_and_requeue", "approve_and_unblock", "allow_land_and_split_followup") or (
                clean_action in ("requeue", "lock_rework_checklist") and matched_opt and matched_opt.get("detail")
            ):
                directive_parts: list[str] = []
                if matched_opt and matched_opt.get("detail"):
                    directive_parts.append(matched_opt["detail"])
                if custom_note and custom_note.strip():
                    directive_parts.append(custom_note.strip())
                directive_txt = " | ".join(directive_parts).strip()[:600] or note_text[:600]
                g_summary = (
                    (matched_opt.get("label") if matched_opt else "") or note_text
                ).strip()[:240]
                patrol_meta = ctx.get("patrol_decision_meta") if isinstance(ctx.get("patrol_decision_meta"), dict) else {}
                existing_guid = [dict(g) for g in (ctx.get("patrol_guidance") or ()) if isinstance(g, dict)]
                existing_guid.append(
                    {
                        "guidance_id": f"decg-{cur_did or uuid.uuid4().hex[:8]}",
                        "finding_id": str(patrol_meta.get("finding_id") or f"decision:{cur_did or task_id}"),
                        "kind": "human_decision_guidance",
                        "summary": g_summary,
                        "directive": directive_txt,
                        "paths": [],
                        "evidence_refs": [f"decision:{cur_did}"] if cur_did else [],
                        "actor": str(actor or "operator"),
                        "advisory_only_boundary": "Approved human decision guidance recorded during escalation settlement.",
                        "created_at": ts,
                    }
                )
                ctx["patrol_guidance"] = existing_guid[-MAX_PATROL_GUIDANCE_ITEMS:]

            pre_snap = ctx.pop("pre_escalation_snapshot", None)
            keep_claim = (
                clean_action == "keep_current_plan" and task.state == "escalated"
                and isinstance(pre_snap, dict) and pre_snap.get("state") == "claimed"
                and is_claim_holding_task(
                    task.state, task.context, owner_thread=task.owner_thread, claim_token=task.claim_token,
                )
            )
            lease_until = task.claim_lease_until if keep_claim else None
            if keep_claim and (lease_until is None or lease_until <= ts):
                lease_until = ts + DEFAULT_LEASE_SECONDS
            if keep_claim:
                self._replace_task_paths(conn, task, task.owned_paths, ctx, ts)
            else:
                _release_claim(conn, project_id, task_id, ts)
                clear_claim_metadata(ctx)
            ctx.pop("decision_id", None)
            _clear_escalation_metadata(ctx)
            ctx.pop("github_pending_close", None)
            ctx.pop("github_synced_done", None)
            ctx.pop("block_kind", None)
            ctx.pop("blocked_since", None)
            if clean_action != "allow_land_and_split_followup":
                ctx.pop("pre_land_split_override", None)
            next_blocked_reason: str | None = None
            next_defer_until: float | None = None
            if clean_action == "rerun_acceptance":
                ctx.pop("acceptance_infra_backoff", None)
                ctx["rework_priority"] = False
                ctx["requeued_for_immediate_rereview"] = True
                ctx.setdefault("awaiting_acceptance_since", ts)
                last_rev = ctx.get("last_acceptance_review")
                if isinstance(last_rev, dict) and not bool(last_rev.get("infra_retryable")):
                    ctx["last_acceptance_review"] = None
                next_state = "awaiting_acceptance"
            elif clean_action == "block_and_release_lease":
                ctx.pop("requeued_for_immediate_rereview", None)
                ctx["rework_priority"] = False
                next_blocked_reason = note_text[:500]
                next_defer_until = defer_until
                ctx["block_kind"] = norm_block_kind or DEFAULT_BLOCK_KIND
                ctx["blocked_since"] = ts
                next_state = "blocked"
            elif clean_action == "cancel_task":
                ctx.pop("requeued_for_immediate_rereview", None)
                ctx.pop("locked_rework_findings", None)
                ctx.pop("patrol_guidance", None)
                ctx["rework_priority"] = False
                ctx["cancel_reason"] = note_text[:500]
                ctx["cancelled_at"] = ts
                ctx["cancelled_by"] = str(actor or "operator")
                next_state = "cancelled"
            elif clean_action == "keep_current_plan":
                ctx.pop("requeued_for_immediate_rereview", None)
                if custom_note and custom_note.strip():
                    bump_task_spec_rev(
                        ctx,
                        actor=actor,
                        source="human_decision",
                        fields=["human_decisions"],
                        summary=custom_note.strip()[:240],
                        now=ts,
                        state=task.state,
                    )
                if keep_claim:
                    next_state = "claimed"
                    ctx["last_keep_plan_at"] = ts
                elif isinstance(pre_snap, dict) and pre_snap.get("state") == "blocked" and pre_snap.get("blocked_reason"):
                    next_state = "blocked"
                    next_blocked_reason = str(pre_snap["blocked_reason"])[:500]
                    raw_def = pre_snap.get("defer_until")
                    next_defer_until = float(raw_def) if isinstance(raw_def, (int, float)) else None
                    ctx["block_kind"] = normalize_block_kind(pre_snap.get("block_kind"), default=DEFAULT_BLOCK_KIND)
                    raw_bs = pre_snap.get("blocked_since")
                    ctx["blocked_since"] = (
                        float(raw_bs)
                        if isinstance(raw_bs, (int, float)) and not isinstance(raw_bs, bool) and math.isfinite(float(raw_bs))
                        else ts
                    )
                    ctx["rework_priority"] = False
                else:
                    ctx["rework_priority"] = (
                        bool(pre_snap.get("rework_priority")) if isinstance(pre_snap, dict) else False
                    )
                    next_state = "ready" if self._deps_satisfied(conn, project_id, task.depends_on) else "pending"  # type: ignore[attr-defined]
            elif clean_action == "approve_and_unblock":
                ctx.pop("requeued_for_immediate_rereview", None)
                ctx["rework_priority"] = False
                bump_task_spec_rev(
                    ctx,
                    actor=actor,
                    source="human_decision",
                    fields=["human_decisions"],
                    summary=note_text[:240],
                    now=ts,
                    state=task.state,
                )
                next_state = "ready" if self._deps_satisfied(conn, project_id, task.depends_on) else "pending"  # type: ignore[attr-defined]
            else:
                ctx.pop("requeued_for_immediate_rereview", None)
                if task.state == "done" or ctx.get("github_state") == "closed":
                    ctx["reopened_locally"] = True
                ctx["rework_priority"] = False if forbids_rework else bool(rework_priority)
                bump_task_spec_rev(
                    ctx,
                    actor=actor,
                    source="human_decision",
                    fields=["human_decisions"],
                    summary=note_text[:240],
                    now=ts,
                    state=task.state,
                )
                next_state = "ready" if self._deps_satisfied(conn, project_id, task.depends_on) else "pending"  # type: ignore[attr-defined]
            _apply_decision_context_updates(ctx, extra_context_updates)
            conn.execute(
                "UPDATE tasks SET state = ?, blocked_reason = ?, defer_until = ?, "
                "claim_lease_until = ?, failure_count = 0, escalation_reason = NULL, context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (next_state, next_blocked_reason, next_defer_until, lease_until, canonical_text(ctx), ts, project_id, task_id),
            )
            if next_state == "cancelled":
                for child in self._consolidated_children(conn, project_id, task_id, ctx):
                    if child.state != "blocked":
                        continue
                    child.context.pop("consolidated_into", None)
                    child.context.pop("block_kind", None)
                    child.context.pop("blocked_since", None)
                    c_state = "ready" if self._deps_satisfied(conn, project_id, child.depends_on) else "pending"  # type: ignore[attr-defined]
                    conn.execute(
                        "UPDATE tasks SET state = ?, blocked_reason = NULL, defer_until = NULL, "
                        "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                        (c_state, canonical_text(child.context), ts, project_id, child.task_id),
                    )
                    self.db.append_audit(
                        project_id=project_id,
                        entity_type="task",
                        entity_id=child.task_id,
                        action="task.unconsolidate_on_cancel",
                        actor=str(actor or "operator"),
                        reason=task_id,
                        diff={"state": {"before": "blocked", "after": c_state}},
                        now=ts,
                        conn=conn,
                    )
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.decision",
                actor=str(actor or "operator"),
                reason=note_text[:500],
                diff={
                    "state": {"before": task.state, "after": next_state},
                    "decision_action": clean_action,
                    **({"decision_id": cur_did} if cur_did else {}),
                },
                now=ts,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def requeue_task(
        self,
        project_id: str,
        task_id: str,
        *,
        note: str | None = None,
        reset_failures: bool = True,
        expected_claim_token: str | None = None,
        force_code_rework: bool = False,
        allow_bypass_arbitration: bool = False,
        preserve_locked_findings: bool = True,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord:
        """Return an escalated/claimed/blocked task to ready (or pending if deps unsatisfied) and release leases.

        Infra-only / 0-findings `awaiting_acceptance` tasks stay in `awaiting_acceptance` with backoff cleared
        for immediate re-review (unless `force_code_rework=True`), never entering Ready rework priority.
        Tasks escalated with a pending `rework_arbitration` require structured `submit_decision` unless
        `allow_bypass_arbitration=True` is explicitly provided (in which case locked findings are preserved).
        """
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            if expected_claim_token is not None and row["claim_token"] != expected_claim_token:
                raise StaleClaimError(f"stale claim_token on requeue for {project_id}/{task_id}")
            task = TaskRecord.from_row(row)
            ctx = dict(task.context)
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot requeue task {task_id} while {fence_msg} is active")
            last_rev = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
            rev_fb = ctx.get("review_feedback") if isinstance(ctx.get("review_feedback"), dict) else None
            last_findings = _extract_nonempty_findings(last_rev)
            decision_qs = ctx.get("decision_questions") if isinstance(ctx.get("decision_questions"), list) else []
            has_pending_arbitration = (
                task.state == "escalated"
                and (
                    ctx.get("escalation_kind") == "rework_arbitration"
                    or isinstance(ctx.get("rework_arbitration_meta"), dict)
                    or any(
                        isinstance(q, dict) and str(q.get("id") or "").strip() == "rework_arbitration"
                        for q in decision_qs
                    )
                )
            )
            if has_pending_arbitration and not allow_bypass_arbitration:
                raise ConflictError(
                    f"task {task_id} is escalated awaiting rework_arbitration; settle via /decision or "
                    f"use `dcp task decision --id {task_id} --action lock_rework_checklist` "
                    f"(or `--action accept_and_split_followup`) instead of bypassing arbitration with requeue"
                )
            if task.state == "escalated" and not allow_bypass_arbitration and (
                isinstance(ctx.get("patrol_decision_meta"), dict) or isinstance(ctx.get("human_signoff_pending"), dict)
            ):
                raise ConflictError(f"task {task_id} has a pending decision; settle it via /decision")
            prior_locked = (
                list(ctx["locked_rework_findings"])
                if isinstance(ctx.get("locked_rework_findings"), list) and ctx["locked_rework_findings"]
                else []
            )
            inherited_locked: list[Any] = []
            if has_pending_arbitration and allow_bypass_arbitration and preserve_locked_findings:
                inherited_locked = prior_locked or last_findings or _extract_nonempty_findings(rev_fb)
                inherited_locked = inherited_locked[:10]
            is_infra_awaiting = (
                task.state == "awaiting_acceptance"
                and not force_code_rework
                and _is_infra_only_review(ctx)
                and not last_findings
            )
            ctx.pop("pre_escalation_snapshot", None)
            clear_claim_metadata(ctx)
            ctx.pop("decision_id", None)
            _clear_escalation_metadata(ctx)
            ctx.pop("block_kind", None)
            ctx.pop("blocked_since", None)
            if force_code_rework or task.state in ("done", "cancelled", "escalated"):
                ctx.pop("locked_rework_findings", None)
            ctx.pop("pre_land_split_override", None)
            if inherited_locked:
                ctx["locked_rework_findings"] = inherited_locked
                ctx["lock_rework_rounds"] = int(ctx.get("lock_rework_rounds") or 0) + 1
            if is_infra_awaiting:
                ctx.pop("acceptance_infra_backoff", None)
                if isinstance(last_rev, dict) and not bool(last_rev.get("infra_retryable")):
                    ctx["last_acceptance_review"] = None
                ctx["rework_priority"] = False
                ctx["requeued_for_immediate_rereview"] = True
                notes = list(ctx.get("human_notes", []))
                note_msg = (
                    note.strip()[:500]
                    if (note and note.strip())
                    else "验收基础设施故障重排队：已清除退避并保留在 awaiting_acceptance 等待立即重跑验收"
                )
                notes.append({"at": ts, "note": note_msg})
                ctx["human_notes"] = notes[-10:]
                next_state = "awaiting_acceptance"
            else:
                ctx.pop("evidence_wait", None)
                if isinstance(last_rev, dict) and last_rev.get("verdict") == "pass":
                    ctx.pop("last_acceptance_review", None)
                    ctx.pop("human_signoff_approved", None)
                ctx.pop("github_pending_close", None)
                ctx.pop("github_synced_done", None)
                ctx.pop("requeued_for_immediate_rereview", None)
                if force_code_rework:
                    ctx.pop("acceptance_infra_backoff", None)
                if _forbids_rework_priority(ctx):
                    ctx["rework_priority"] = False
                if task.state == "done" or ctx.get("github_state") == "closed":
                    ctx["reopened_locally"] = True
                if note and note.strip():
                    notes = list(ctx.get("human_notes", []))
                    notes.append({"at": ts, "note": note.strip()[:500]})
                    ctx["human_notes"] = notes[-10:]
                next_state = "ready" if self._deps_satisfied(conn, project_id, task.depends_on) else "pending"  # type: ignore[attr-defined]
            ctx["owner_gen"] = int(ctx.get("owner_gen") or 0) + 1
            fails = 0 if reset_failures else task.failure_count
            conn.execute(
                "UPDATE tasks SET state = ?, owner_thread = NULL, claim_token = NULL, "
                "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                "failure_count = ?, escalation_reason = NULL, context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (next_state, fails, canonical_text(ctx), ts, project_id, task_id),
            )
            _release_all_paths(conn, project_id, task_id, ts)
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            audit_diff: dict[str, Any] = {"state": {"before": task.state, "after": next_state}}
            if has_pending_arbitration and allow_bypass_arbitration:
                audit_diff["bypassed_arbitration"] = True
                audit_diff["preserved_locked_findings_count"] = len(inherited_locked)
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.requeue",
                actor=actor, reason=note[:500] if note else None, diff=audit_diff,
                now=ts, conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def _block_consolidated_member(
        self, conn: Connection, project_id: str, member: TaskRecord, umbrella_id: str, actor: str, ts: float,
    ) -> None:
        """Block a ready member under the same lock that validated the consolidation plan."""
        reason = f"consolidated_into:{umbrella_id}"
        ctx = {**member.context, "consolidated_into": umbrella_id}
        if not conn.execute(
            "UPDATE tasks SET state = 'blocked', blocked_reason = ?, defer_until = NULL, "
            "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ? AND state = 'ready'",
            (reason, canonical_text(ctx), ts, project_id, member.task_id),
        ).rowcount:
            raise ConflictError(f"consolidation member is no longer ready: {member.task_id}")
        _release_all_paths(conn, project_id, member.task_id, ts)
        self.db.append_audit(
            project_id=project_id, entity_type="task", entity_id=member.task_id, action="task.consolidate",
            actor=actor, reason=reason, diff={"state": {"before": "ready", "after": "blocked"}},
            now=ts, conn=conn,
        )

    def block_task(
        self,
        project_id: str,
        task_id: str,
        *,
        reason: str,
        block_kind: str = DEFAULT_BLOCK_KIND,
        defer_until: float | None = None,
        expected_claim_token: str | None = None,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord:
        """Park a pending/ready/claimed task in `blocked` state (`external_wait` or `parked`), releasing leases cleanly.

        An escalated task can be parked directly only when the decision reserved its claim.
        """
        clean_reason = check_text(reason, "blocked_reason", max_len=500)
        norm_kind = normalize_block_kind(block_kind, default=DEFAULT_BLOCK_KIND)
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            cur_state = str(row["state"])
            ctx = loads_strict_json(row["context_json"])
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot block task {task_id} while {fence_msg} is active")
            reserved = cur_state == "escalated" and is_claim_holding_task(
                cur_state, ctx, owner_thread=row["owner_thread"], claim_token=row["claim_token"],
            )
            if expected_claim_token is not None and (
                (cur_state != "claimed" and not reserved) or row["claim_token"] != expected_claim_token
            ):
                raise StaleClaimError(f"stale claim_token on block for {project_id}/{task_id}")
            if not reserved and not can_transition("block", cur_state):
                raise ConflictError(
                    f"cannot block task {task_id} in state '{cur_state}' "
                    "(requires a pending, ready, claimed, or claim-preserving escalated task)"
                )
            if reserved:
                _clear_escalation_metadata(ctx)
                ctx.pop("decision_id", None)
                ctx.pop("pre_escalation_snapshot", None)
            clear_claim_metadata(ctx)
            ctx["block_kind"] = norm_kind
            ctx["blocked_since"] = ts
            if cur_state == "claimed" and expected_claim_token is not None:
                res = conn.execute(
                    "UPDATE tasks SET state = 'blocked', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, blocked_reason = ?, defer_until = ?, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state = 'claimed' AND claim_token = ?",
                    (clean_reason, defer_until, canonical_text(ctx), ts, project_id, task_id, expected_claim_token),
                )
                if res.rowcount == 0:
                    raise StaleClaimError(f"stale claim_token on block for {project_id}/{task_id}")
            else:
                conn.execute(
                    "UPDATE tasks SET state = 'blocked', owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, escalation_reason = NULL, blocked_reason = ?, defer_until = ?, "
                    "context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ?",
                    (clean_reason, defer_until, canonical_text(ctx), ts, project_id, task_id),
                )
            _release_all_paths(conn, project_id, task_id, ts)
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.block",
                actor=actor,
                reason=clean_reason,
                diff={
                    "state": {"before": cur_state, "after": "blocked"},
                    "block_kind": norm_kind,
                    **({"defer_until": defer_until} if defer_until is not None else {}),
                },
                now=ts,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def cancel_task(
        self,
        project_id: str,
        task_id: str,
        *,
        reason: str | None = None,
        expected_claim_token: str | None = None,
        actor: str = "local",
        now: float | None = None,
    ) -> TaskRecord:
        """Cancel a non-terminal task, releasing any path leases and recording an audit entry."""
        clean_actor = check_text(str(actor or "local").strip(), "actor", max_len=128)
        clean_reason: str | None = None
        if reason is not None:
            r_txt = str(reason).strip()
            if r_txt:
                clean_reason = check_text(r_txt, "cancel_reason", max_len=500)
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            cur_state = str(row["state"])
            if not can_transition("cancel", cur_state):
                raise ConflictError(f"cannot cancel task {task_id} in terminal state '{cur_state}'")
            ctx = loads_strict_json(row["context_json"])
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot cancel task {task_id} while {fence_msg} is active")
            if expected_claim_token is not None and (
                cur_state not in ("claimed", "escalated") or row["claim_token"] != expected_claim_token
            ):
                raise StaleClaimError(f"stale claim_token on cancel for {project_id}/{task_id}")
            ctx.pop("pre_escalation_snapshot", None)
            clear_claim_metadata(ctx)
            ctx.pop("decision_id", None)
            _clear_escalation_metadata(ctx)
            ctx.pop("block_kind", None)
            ctx.pop("blocked_since", None)
            ctx.pop("locked_rework_findings", None)
            ctx.pop("pre_land_split_override", None)
            ctx.pop("github_pending_close", None)
            if clean_reason:
                ctx["cancel_reason"] = clean_reason
            ctx["cancelled_at"] = ts
            ctx["cancelled_by"] = clean_actor
            ctx.pop("patrol_guidance", None)
            conn.execute(
                "UPDATE tasks SET state = 'cancelled', owner_thread = NULL, claim_token = NULL, "
                "claim_lease_until = NULL, blocked_reason = NULL, defer_until = NULL, "
                "escalation_reason = NULL, context_json = ?, updated_at = ? "
                "WHERE project_id = ? AND task_id = ?",
                (canonical_text(ctx), ts, project_id, task_id),
            )
            _release_all_paths(conn, project_id, task_id, ts)
            for child in self._consolidated_children(conn, project_id, task_id, ctx):
                if child.state != "blocked":
                    continue
                child.context.pop("consolidated_into")
                child.context.pop("block_kind", None)
                child.context.pop("blocked_since", None)
                state = "ready" if self._deps_satisfied(conn, project_id, child.depends_on) else "pending"
                conn.execute(
                    "UPDATE tasks SET state = ?, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                    (state, canonical_text(child.context), ts, project_id, child.task_id),
                )
                self.db.append_audit(
                    project_id=project_id, entity_type="task", entity_id=child.task_id,
                    action="task.unconsolidate_on_cancel", actor=clean_actor, reason=task_id,
                    diff={"state": {"before": "blocked", "after": state}}, now=ts, conn=conn,
                )
            self._demote_unsatisfied_ready_tasks(conn, project_id, ts)  # type: ignore[attr-defined]
            self.db.append_audit(
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                action="task.cancel",
                actor=clean_actor,
                reason=clean_reason,
                diff={"state": {"before": cur_state, "after": "cancelled"}},
                now=ts,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def unblock_task(
        self,
        project_id: str,
        task_id: str,
        *,
        note: str | None = None,
        actor: str = "local",
        now: float | None = None,
        force_unconsolidate: bool = False,
    ) -> TaskRecord:
        """Return a `blocked` task to `ready`/`pending` based on current dependencies, preserving failure_count."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_id}")
            task = TaskRecord.from_row(row)
            if not can_transition("unblock", task.state):
                raise ConflictError(f"task {task_id} is '{task.state}', not 'blocked'")
            ctx = dict(task.context)
            fence_msg = has_active_delivery_fence(ctx, now=ts)
            if fence_msg:
                raise ConflictError(f"cannot unblock task {task_id} while {fence_msg} is active")
            umbrella_id = ctx.get("consolidated_into")
            if umbrella_id:
                umbrella = conn.execute(
                    "SELECT state, context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, umbrella_id),
                ).fetchone()
                if umbrella is not None:
                    if umbrella["state"] not in ("done", "cancelled") and not force_unconsolidate:
                        raise ConflictError(f"task {task_id} is consolidated into {umbrella_id}")
                    parent_ctx = loads_strict_json(umbrella["context_json"])
                    parent_ctx["consolidated_children"] = [
                        child for child in parent_ctx.get("consolidated_children") or () if _child_id(child) != task_id
                    ]
                    conn.execute(
                        "UPDATE tasks SET context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ?",
                        (canonical_text(parent_ctx), ts, project_id, umbrella_id),
                    )
                ctx.pop("consolidated_into")
            ctx.pop("block_kind", None)
            ctx.pop("blocked_since", None)
            if note and note.strip():
                notes = list(ctx.get("human_notes", []))
                notes.append({"at": ts, "note": note.strip()[:500]})
                ctx["human_notes"] = notes[-10:]
            next_state = "ready" if self._deps_satisfied(conn, project_id, task.depends_on) else "pending"  # type: ignore[attr-defined]
            conn.execute(
                "UPDATE tasks SET state = ?, blocked_reason = NULL, defer_until = NULL, "
                "context_json = ?, updated_at = ? WHERE project_id = ? AND task_id = ? AND state = 'blocked'",
                (next_state, canonical_text(ctx), ts, project_id, task_id),
            )
            self.db.append_audit(
                project_id=project_id, entity_type="task", entity_id=task_id, action="task.unblock",
                actor=actor, reason=note[:500] if note else None, diff={"state": {"before": task.state, "after": next_state}},
                now=ts, conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                (project_id, task_id),
            ).fetchone()
            return TaskRecord.from_row(updated)

    def unblock_due_tasks(
        self,
        *,
        project_id: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, str]]:
        """Atomically wake `blocked` tasks whose `defer_until` has elapsed inside one write transaction."""
        ts = time.time() if now is None else now
        woke: list[dict[str, str]] = []
        with self.db.write() as conn:
            if project_id:
                due = conn.execute(
                    "SELECT project_id, task_id, depends_on_json, context_json FROM tasks "
                    "WHERE project_id = ? AND state = 'blocked' AND defer_until IS NOT NULL AND defer_until <= ?",
                    (project_id, ts),
                ).fetchall()
            else:
                due = conn.execute(
                    "SELECT project_id, task_id, depends_on_json, context_json FROM tasks "
                    "WHERE state = 'blocked' AND defer_until IS NOT NULL AND defer_until <= ?",
                    (ts,),
                ).fetchall()
            for drow in due:
                pid_i = str(drow["project_id"])
                tid_i = str(drow["task_id"])
                deps = tuple(loads_strict_json(drow["depends_on_json"]))
                dctx = loads_strict_json(drow["context_json"])
                dctx.pop("block_kind", None)
                dctx.pop("blocked_since", None)
                nxt = "ready" if self._deps_satisfied(conn, pid_i, deps) else "pending"  # type: ignore[attr-defined]
                res = conn.execute(
                    "UPDATE tasks SET state = ?, blocked_reason = NULL, defer_until = NULL, "
                    "context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state = 'blocked' "
                    "AND defer_until IS NOT NULL AND defer_until <= ? "
                    "AND json_extract(context_json, '$.pending_split_settlement') IS NULL",
                    (nxt, canonical_text(dctx), ts, pid_i, tid_i, ts),
                )
                if res.rowcount > 0:
                    woke.append({"project_id": pid_i, "task_id": tid_i, "state": nxt})
        return woke

    def expire_task_leases(
        self,
        *,
        project_id: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, str]]:
        """Release expired claims, leaving outstanding escalation decisions open."""
        ts = time.time() if now is None else now
        expired: list[dict[str, str]] = []
        with self.db.write() as conn:
            query = (
                "SELECT project_id, task_id, state, owner_thread, claim_token, depends_on_json, context_json FROM tasks "
                "WHERE state IN ('claimed', 'verifying', 'escalated') AND claim_lease_until <= ?"
            )
            if project_id:
                query += " AND project_id = ?"
            rows = conn.execute(query, (ts, project_id) if project_id else (ts,)).fetchall()
            for r in rows:
                pid_i = str(r["project_id"])
                tid_i = str(r["task_id"])
                old_owner = str(r["owner_thread"] or "unknown")
                ctx = loads_strict_json(r["context_json"])
                if not is_claim_holding_task(r["state"], ctx, owner_thread=r["owner_thread"], claim_token=r["claim_token"]):
                    continue
                if has_active_delivery_fence(ctx, now=ts):
                    # Respect active delivery fencing & post-merge pending settlement: never reap mid-merge!
                    continue
                ctx.pop("delivery_fence", None)
                clear_claim_metadata(ctx)
                if r["state"] == "escalated":
                    ctx["pre_escalation_snapshot"]["preserve_claim"] = False
                    nxt = "escalated"
                    outcome = "自动释放，等待人工决策"
                else:
                    deps = tuple(loads_strict_json(r["depends_on_json"]))
                    nxt = "ready" if self._deps_satisfied(conn, pid_i, deps) else "pending"  # type: ignore[attr-defined]
                    outcome = "自动释放并放回队列"
                notes = list(ctx.get("human_notes", []))
                notes.append({"at": ts, "note": f"领取租约已过期（原执行者：{old_owner}），{outcome}"})
                ctx["human_notes"] = notes[-10:]
                res = conn.execute(
                    "UPDATE tasks SET state = ?, owner_thread = NULL, claim_token = NULL, "
                    "claim_lease_until = NULL, context_json = ?, updated_at = ? "
                    "WHERE project_id = ? AND task_id = ? AND state = ? "
                    "AND claim_lease_until IS NOT NULL AND claim_lease_until <= ?",
                    (nxt, canonical_text(ctx), ts, pid_i, tid_i, r["state"], ts),
                )
                if res.rowcount > 0:
                    _release_all_paths(conn, pid_i, tid_i, ts)
                    expired.append({"project_id": pid_i, "task_id": tid_i, "previous_owner": old_owner, "state": nxt})
        return expired

    def dispatch_ready(self, project_id, *, registry, harness="codex", max_concurrent=3,
                       workdir=None, timeout_sec=600, request):
        """Claim independent work and send the author view through workspace-write headless execution."""
        from .dispatch import dispatch_workers

        check_positive_int(max_concurrent, "max_concurrent")
        host = registry.resolve(harness)
        active = sum(len(self.list_tasks(project_id, state=s)) for s in ("claimed", "verifying"))
        slots = max(0, max_concurrent - active)
        candidates = self.next_ready_tasks(project_id, limit=slots) if slots else []
        return dispatch_workers(self, project_id, host, candidates, request=request, workdir=workdir,
                                timeout_sec=timeout_sec, max_concurrent=max_concurrent)
