"""Safe, generation-fenced automatic continuation and recovery wakes.

Reuses the coordination mailbox (`task_messages`) and SQLite persistence to wake owning
sessions only when live ownership, task state, and operation provenance permit safe
re-verification and continuation:
- Acceptance / conditional completion dependency unblock
- Project resume (`paused` -> `active`) after a pause-rejected land/verify
- Recoverable managed delivery failure or non-user cancellation (maintenance/shutdown)
- Uncertain operation (`reconcile_only` — NEVER blind auto-retry)
- Idle owning session with live, actionable claimed work
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from .errors import ValidationError
from .schema import canonical_text, check_text, loads_strict_json, sha256_json
from .tasks.fsm import TERMINAL_TASK_STATES, get_effective_block_kind
from .tasks.models import TaskRecord, has_active_delivery_fence
from .tasks.typed_dependencies import evaluate_completion_dependencies, start_dependencies_satisfied

SENDER = "dcp:continuation"
MAX_NOTICES_PER_WINDOW = 4
MAX_CONTINUATION_ATTEMPTS_PER_GEN = 6
_WINDOW = 3600
IDLE_WAKE_COOLDOWN_SECONDS = 900

ALLOWED_CANCEL_SOURCES: tuple[str, ...] = (
    "user_stop",
    "author_stop",
    "maintenance",
    "operator_cancel",
    "shutdown",
    "worker_restart",
)
ALLOWED_CANCEL_SOURCE_SET: frozenset[str] = frozenset(ALLOWED_CANCEL_SOURCES)
INTERNAL_CANCEL_SOURCES = frozenset({"superseded"})
USER_STOP_SOURCES: frozenset[str] = frozenset({"user_stop", "author_stop"})
RECOVERABLE_CANCEL_SOURCES: frozenset[str] = frozenset(
    {"maintenance", "operator_cancel", "shutdown", "worker_restart"}
)

RECOVERABLE_DELIVERY_ERRORS: frozenset[str] = frozenset({
    "base_branch_moved",
    "requires_rebase",
    "authoritative_diff_timeout",
    "authoritative_diff_unavailable",
    "infra_failure",
    "transient_error",
    "timeout",
    "capacity_timeout",
    "runner_lost",
})
NON_RECOVERABLE_POLICY_ERRORS: frozenset[str] = frozenset({
    "merge_conflict",  # Handled separately by merge_recovery.py
    "pre_land_rejected",
    "gate_rejected",
    "policy_rejected",
    "requires_human_signoff",
    "manual_acceptance",
    "permission_denied",
    "authorization_error",
    "validation_error",
    "path_scope_violation",
    "protected_path_requires_approval",
})

# Exactly one `?` bind parameter (`now`), mirroring `merge_recovery.LIVE_NOTICE`.
LIVE_NOTICE = (
    f"(from_principal != '{SENDER}' OR ("
    "EXISTS (SELECT 1 FROM projects p WHERE p.project_id=task_messages.project_id "
    "AND (p.state='active' OR (json_valid(task_messages.body) AND json_extract(task_messages.body,'$.action')='reconcile_only'))) "
    "AND EXISTS (SELECT 1 FROM tasks t WHERE t.project_id=task_messages.project_id "
    "AND t.task_id=task_messages.target_task_id AND t.state NOT IN ('done','cancelled','escalated') "
    "AND NOT (t.state='blocked' AND COALESCE(json_extract(t.context_json,'$.block_kind'),'external_wait')='parked') "
    "AND COALESCE(json_extract(t.context_json,'$.owner_gen'),0)=task_messages.target_owner_gen "
    "AND ((json_valid(task_messages.body) AND json_extract(task_messages.body,'$.trigger')='acceptance_dependency_unblocked' "
    "AND t.state IN ('claimed','awaiting_acceptance')) "
    "OR (t.state='claimed' AND t.claim_token IS NOT NULL AND t.owner_thread=task_messages.target_owner_thread "
    "AND json_extract(t.context_json,'$.last_owner_harness')=task_messages.target_harness "
    "AND (t.claim_lease_until IS NULL OR t.claim_lease_until>?)))) "
    "AND ((json_valid(task_messages.body) AND json_extract(task_messages.body,'$.action')='reconcile_only' "
    "AND EXISTS (SELECT 1 FROM operations o WHERE o.project_id=task_messages.project_id "
    "AND o.operation_id=json_extract(task_messages.body,'$.operation_id') AND o.state='uncertain')) "
    "OR ((NOT json_valid(task_messages.body) OR COALESCE(json_extract(task_messages.body,'$.action'),'')!='reconcile_only') "
    "AND NOT EXISTS (SELECT 1 FROM operations o WHERE o.project_id=task_messages.project_id "
    "AND o.kind IN ('deliver','verify') AND o.state IN ('queued','running','cancel_requested','uncertain') "
    "AND (json_extract(o.payload_inline,'$.task_id')=task_messages.target_task_id "
    "OR o.aggregate_key='task:' || task_messages.target_task_id))))))"
)

_REVERIFY_INSTRUCTIONS = (
    "Re-read live task context (`dcp task context`) and verify the latest operation status before taking action. "
    "Do not blindly resubmit if an operation already succeeded, is in flight, or is uncertain."
)
_RECONCILE_INSTRUCTIONS = (
    "Operation outcome is uncertain. Verify actual repository/remote side effects and settle via "
    "`dcp recover resolve`; NEVER blind retry or resubmit a duplicate delivery."
)


def normalize_cancel_provenance(
    cancel_source: Any = None,
    cancel_reason: Any = None,
) -> tuple[str, str | None]:
    """Validate optional operation cancel provenance (defaults fail-closed to `user_stop`)."""
    if cancel_source is None:
        source = "user_stop"
    else:
        if not isinstance(cancel_source, str) or not cancel_source.strip():
            raise ValidationError("cancel_source must be a non-empty string")
        source = cancel_source.strip().lower()
        if source not in ALLOWED_CANCEL_SOURCE_SET:
            raise ValidationError(
                f"invalid cancel_source {cancel_source!r}; choose one of: {', '.join(ALLOWED_CANCEL_SOURCES)}"
            )
    reason: str | None = None
    if cancel_reason is not None:
        if not isinstance(cancel_reason, str):
            raise ValidationError("cancel_reason must be a string")
        cleaned = cancel_reason.strip()
        if cleaned:
            reason = check_text(cleaned, "cancel_reason", max_len=300)
    return source, reason


def _extract_task_id_from_op(op: Any) -> str | None:
    payload = op.payload if isinstance(op.payload, Mapping) else {}
    raw_tid = payload.get("task_id")
    if isinstance(raw_tid, str) and raw_tid.strip():
        return raw_tid.strip()
    agg = getattr(op, "aggregate_key", "") or ""
    if isinstance(agg, str) and agg.startswith("task:"):
        return agg.removeprefix("task:").strip() or None
    return None


def _has_active_task_operation(conn: Any, pid: str, tid: str, *, exclude_op_id: str | None = None) -> bool:
    row = conn.execute(
        "SELECT 1 FROM operations WHERE project_id=? AND kind IN ('deliver','verify') "
        "AND state IN ('queued','running','cancel_requested','uncertain') "
        "AND (json_extract(payload_inline,'$.task_id')=? OR aggregate_key=?) "
        "AND (? IS NULL OR operation_id != ?) LIMIT 1",
        (pid, tid, f"task:{tid}", exclude_op_id, exclude_op_id),
    ).fetchone()
    return bool(row)


def _within_continuation_budget(conn: Any, pid: str, tid: str, owner_gen: int, now: float) -> bool:
    recent = conn.execute(
        "SELECT count(*) FROM task_messages WHERE project_id=? AND target_task_id=? "
        "AND target_owner_gen=? AND from_principal=? AND created_at>?",
        (pid, tid, owner_gen, SENDER, now - _WINDOW),
    ).fetchone()[0]
    if recent >= MAX_NOTICES_PER_WINDOW:
        return False
    total_gen = conn.execute(
        "SELECT count(*) FROM task_messages WHERE project_id=? AND target_task_id=? "
        "AND target_owner_gen=? AND from_principal=?",
        (pid, tid, owner_gen, SENDER),
    ).fetchone()[0]
    return total_gen < MAX_CONTINUATION_ATTEMPTS_PER_GEN


_PAUSE_NS = "continuation_pause"
_USER_STOP_NS = "continuation_user_stop"


def _is_user_stopped_gen(conn: Any, db: Any, pid: str, tid: str, owner_gen: int) -> bool:
    kv = db.kv_get_in_tx(conn, pid, _USER_STOP_NS, tid)
    marker = kv[1] if kv and isinstance(kv[1], Mapping) else None
    return isinstance(marker, Mapping) and marker.get("owner_gen") == owner_gen


def get_pause_interruption(db: Any, pid: str, tid: str) -> dict[str, Any] | None:
    """Read persisted secret-free pause-interruption marker for a task (or None)."""
    kv = db.kv_get(pid, _PAUSE_NS, tid)
    return dict(kv[1]) if kv and isinstance(kv[1], Mapping) else None


def _emit_continuation_notice(
    conn: Any,
    enqueue: Callable[..., dict[str, Any]],
    *,
    pid: str,
    tid: str,
    owner_gen: int,
    target_thread: str | None,
    target_harness: str | None,
    message_id: str,
    subject: str,
    payload: dict[str, Any],
    claim_token: str | None,
    now: float,
    bypass_budget: bool = False,
) -> bool:
    if conn.execute("SELECT 1 FROM task_messages WHERE message_id=?", (message_id,)).fetchone():
        return False
    if not bypass_budget and not _within_continuation_budget(conn, pid, tid, owner_gen, now):
        return False
    body = canonical_text(payload)
    if claim_token and claim_token in body:
        return False
    msg = enqueue(
        conn,
        pid,
        target_task_id=tid,
        target_thread=None,
        target_harness=None,
        body=body,
        kind="note",
        from_principal=SENDER,
        from_task_id=None,
        from_harness=None,
        from_thread=None,
        subject=subject,
        in_reply_to=None,
        message_id=message_id,
        ttl_seconds=_WINDOW,
        commitment=None,
        now=now,
    )
    if target_thread and target_harness and not msg.get("target_owner_thread"):
        conn.execute(
            "UPDATE task_messages SET target_owner_thread=?, target_harness=? WHERE seq=?",
            (target_thread, target_harness, msg["seq"]),
        )
    return True


def record_pause_interruption(
    db: Any,
    pid: str,
    *,
    task_id: str | None,
    claim_token: str | None = None,
    commit_sha: str | None = None,
    op_kind: str = "land",
    now: float | None = None,
) -> bool:
    """Persist a bounded, secret-free pause marker when an owned task hits 409 project paused."""
    if not task_id or not isinstance(task_id, str) or not task_id.strip():
        return False
    tid = task_id.strip()
    ts = time.time() if now is None else float(now)
    with db.write() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
        if row is None:
            return False
        task = TaskRecord.from_row(row)
        if (
            task.state != "claimed"
            or not task.claim_token
            or not task.owner_thread
            or not task.context.get("last_owner_harness")
            or (task.claim_lease_until is not None and task.claim_lease_until <= ts)
            or (claim_token is not None and claim_token != task.claim_token)
        ):
            return False
        clean_sha = commit_sha if isinstance(commit_sha, str) and re.fullmatch(r"[0-9a-f]{40}", commit_sha) else None
        marker = {
            "op_kind": str(op_kind or "land")[:32],
            "commit_sha": clean_sha,
            "owner_gen": int(task.context.get("owner_gen") or 0),
            "owner_thread": task.owner_thread,
            "harness": str(task.context["last_owner_harness"]),
            "recorded_at": ts,
        }
        db.kv_cas_put_in_tx(conn, pid, _PAUSE_NS, tid, marker, now=ts)
        return True


def record_pause_and_raise(
    db: Any,
    pid: str,
    body: Mapping[str, Any],
    *,
    op_kind: str = "land",
) -> None:
    """Record a secret-free pause interruption for a task-linked request and raise ConflictError."""
    from .errors import ConflictError

    tid = body.get("task_id")
    if not tid and op_kind == "verify":
        agg = str(body.get("aggregate_key") or "")
        if agg.startswith("task:"):
            tid = agg.removeprefix("task:")
    record_pause_interruption(
        db,
        pid,
        task_id=tid if isinstance(tid, str) else None,
        claim_token=body.get("claim_token") if isinstance(body.get("claim_token"), str) else None,
        commit_sha=body.get("commit_sha") if isinstance(body.get("commit_sha"), str) else None,
        op_kind=op_kind,
    )
    raise ConflictError(f"project '{pid}' is paused")


def notify_project_resumed(
    conn: Any,
    db: Any,
    enqueue: Callable[..., dict[str, Any]],
    pid: str,
    *,
    now: float | None = None,
) -> list[str]:
    """Inside a project resume transition (`paused` -> `active`), wake pause-interrupted live owners once."""
    ts = time.time() if now is None else float(now)
    kv = db.kv_get_in_tx(conn, pid, "continuation", "resume_seq")
    prev_seq = int((kv[1] or {}).get("seq", 0)) if kv and isinstance(kv[1], Mapping) else 0
    resume_seq = prev_seq + 1
    db.kv_cas_put_in_tx(conn, pid, "continuation", "resume_seq", {"seq": resume_seq, "resumed_at": ts}, now=ts)

    woken: list[str] = []
    marker_rows = conn.execute(
        "SELECT key, value_inline, value_cas_sha256 FROM kv_state WHERE project_id=? AND namespace=?",
        (pid, _PAUSE_NS),
    ).fetchall()
    for mrow in marker_rows:
        tid = str(mrow["key"])
        marker = db.unpack_json(mrow["value_inline"], mrow["value_cas_sha256"])
        if not isinstance(marker, Mapping):
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", (pid, _PAUSE_NS, tid))
            continue
        row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
        if row is None:
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", (pid, _PAUSE_NS, tid))
            continue
        task = TaskRecord.from_row(row)
        owner_gen = int(task.context.get("owner_gen") or 0)
        harness = str(task.context.get("last_owner_harness") or "").strip()
        if (
            task.state != "claimed"
            or not task.claim_token
            or not task.owner_thread
            or not harness
            or marker.get("owner_gen") != owner_gen
            or marker.get("owner_thread") != task.owner_thread
            or marker.get("harness") != harness
            or (task.claim_lease_until is not None and task.claim_lease_until <= ts)
            or has_active_delivery_fence(task.context, now=ts)
            or _is_user_stopped_gen(conn, db, pid, task.task_id, owner_gen)
            or _has_active_task_operation(conn, pid, task.task_id)
        ):
            continue
        mid = "cont-resume-" + sha256_json([pid, task.task_id, owner_gen, resume_seq])
        payload = {
            "kind": "continuation",
            "trigger": "project_resumed",
            "action": "reverify_and_continue",
            "task_id": task.task_id,
            "owner_gen": owner_gen,
            "resume_seq": resume_seq,
            "interrupted_op_kind": marker.get("op_kind"),
            "commit_sha": marker.get("commit_sha"),
            "next_action": _REVERIFY_INSTRUCTIONS,
        }
        sent = _emit_continuation_notice(
            conn,
            enqueue,
            pid=pid,
            tid=task.task_id,
            owner_gen=owner_gen,
            target_thread=task.owner_thread,
            target_harness=harness,
            message_id=mid,
            subject=f"Project '{pid}' resumed — continue {task.task_id}",
            payload=payload,
            claim_token=task.claim_token,
            now=ts,
        )
        # Clear marker atomically so repeated resume/restart never emits duplicate wakes.
        conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", (pid, _PAUSE_NS, tid))
        if sent:
            woken.append(task.task_id)
    return woken


def recovery_for_operation(
    op: Any,
    outcome: str,
    result: Any,
    error: str | None = None,
) -> dict[str, Any] | None:
    """Classify a finished delivery/verify operation for safe continuation or reconcile-only notice."""
    if op.kind not in ("deliver", "verify") or not isinstance(op.payload, Mapping):
        return None
    tid = _extract_task_id_from_op(op)
    if not tid:
        return None
    res = result if isinstance(result, Mapping) else {}
    head = op.payload.get("commit_sha")
    commit_sha = head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head) else None
    owner_gen = op.payload.get("expected_owner_gen")

    auth = op.authority if isinstance(op.authority, Mapping) else {}
    source = str(auth.get("cancel_source") or "").strip().lower()
    if source in INTERNAL_CANCEL_SOURCES or auth.get("superseded_by"):
        return None

    if outcome == "uncertain":
        return {
            "kind": "continuation",
            "trigger": "operation_uncertain",
            "action": "reconcile_only",
            "task_id": tid,
            "operation_id": op.operation_id,
            "operation_kind": op.kind,
            "commit_sha": commit_sha,
            "owner_gen": owner_gen,
            "next_action": _RECONCILE_INSTRUCTIONS,
        }

    if outcome == "cancelled":
        err_text = str(error or "").strip().lower()
        if source in USER_STOP_SOURCES:
            return None
        if source in RECOVERABLE_CANCEL_SOURCES or err_text == "shutdown_before_execution":
            eff_source = source or "shutdown"
            return {
                "kind": "continuation",
                "trigger": "delivery_cancelled_recoverable",
                "action": "reverify_and_continue",
                "task_id": tid,
                "operation_id": op.operation_id,
                "operation_kind": op.kind,
                "cancel_source": eff_source,
                "cancel_reason": auth.get("cancel_reason") or (error[:240] if error else None),
                "commit_sha": commit_sha,
                "owner_gen": owner_gen,
                "next_action": _REVERIFY_INSTRUCTIONS,
            }
        return None

    if outcome == "failed":
        if op.kind != "deliver":
            return None
        err_code = str(res.get("error_code") or "").strip().lower()
        if err_code in NON_RECOVERABLE_POLICY_ERRORS:
            return None
        is_recoverable = err_code in RECOVERABLE_DELIVERY_ERRORS or (
            res.get("retryable") is True and not err_code.startswith(("policy_", "gate_", "pre_land_"))
        )
        if not is_recoverable:
            return None
        return {
            "kind": "continuation",
            "trigger": "delivery_recoverable_failure",
            "action": "reverify_and_continue",
            "task_id": tid,
            "operation_id": op.operation_id,
            "operation_kind": op.kind,
            "error_code": err_code or "retryable_failure",
            "commit_sha": commit_sha,
            "owner_gen": owner_gen,
            "next_action": _REVERIFY_INSTRUCTIONS,
        }

    return None


def mark_user_stopped_delivery(conn: Any, db: Any, op: Any, *, now: float) -> None:
    """Record explicit user stop on the current task generation so idle sweeps never auto-wake it."""
    auth = op.authority if isinstance(op.authority, Mapping) else {}
    if str(auth.get("cancel_source") or "").strip().lower() not in USER_STOP_SOURCES:
        return
    tid = _extract_task_id_from_op(op)
    if not tid:
        return
    row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (op.project_id, tid)).fetchone()
    if row is None:
        return
    task = TaskRecord.from_row(row)
    if task.state != "claimed":
        return
    owner_gen = int(task.context.get("owner_gen") or 0)
    expected_gen = op.payload.get("expected_owner_gen") if isinstance(op.payload, Mapping) else None
    if expected_gen is not None and expected_gen != owner_gen:
        return
    db.kv_cas_put_in_tx(
        conn,
        op.project_id,
        _USER_STOP_NS,
        tid,
        {
            "owner_gen": owner_gen,
            "operation_id": op.operation_id,
            "cancel_source": auth.get("cancel_source"),
            "at": now,
        },
        now=now,
    )


def queue_operation_recovery_in_tx(
    conn: Any,
    db: Any,
    enqueue: Callable[..., dict[str, Any]],
    op: Any,
    recovery: Mapping[str, Any],
    now: float,
) -> bool:
    """Enqueue a fenced continuation or reconcile-only notice inside the caller's write transaction."""
    pid = op.project_id
    tid = str(recovery["task_id"])
    raw_task = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
    if raw_task is None:
        return False
    task = TaskRecord.from_row(raw_task)
    owner_gen = int(task.context.get("owner_gen") or 0)
    harness = str(task.context.get("last_owner_harness") or "").strip()
    is_reconcile = recovery.get("action") == "reconcile_only"

    if (
        task.state != "claimed"
        or not task.claim_token
        or not task.owner_thread
        or not harness
        or (task.claim_lease_until is not None and task.claim_lease_until <= now)
    ):
        return False
    payload_token = op.payload.get("claim_token") if isinstance(op.payload, Mapping) else None
    if payload_token and payload_token != task.claim_token:
        return False
    expected_gen = recovery.get("owner_gen")
    if expected_gen is not None and expected_gen != owner_gen:
        return False
    if not is_reconcile:
        proj_row = conn.execute("SELECT state FROM projects WHERE project_id=?", (pid,)).fetchone()
        if proj_row is None or proj_row["state"] != "active":
            return False
        if has_active_delivery_fence(task.context, now=now) or task.context.get("merged_pending_settlement"):
            return False
        if _is_user_stopped_gen(conn, db, pid, tid, owner_gen):
            return False
        if _has_active_task_operation(conn, pid, tid, exclude_op_id=op.operation_id):
            return False
        # Do not wake for a superseded delivery if a newer deliver op already exists for this task/gen.
        op_row = conn.execute("SELECT rowid FROM operations WHERE project_id=? AND operation_id=?", (pid, op.operation_id)).fetchone()
        if op_row is not None:
            newer = conn.execute(
                "SELECT 1 FROM operations WHERE project_id=? AND rowid>? AND kind='deliver' "
                "AND (json_extract(payload_inline,'$.task_id')=? OR aggregate_key=?) LIMIT 1",
                (pid, op_row[0], tid, f"task:{tid}"),
            ).fetchone()
            if newer:
                return False

    mid = "cont-op-" + sha256_json([pid, tid, owner_gen, op.operation_id, recovery["trigger"]])
    subject = (
        f"Reconcile uncertain operation {op.operation_id} ({tid})"
        if is_reconcile
        else f"Continue {tid} after {recovery['trigger']}"
    )
    return _emit_continuation_notice(
        conn,
        enqueue,
        pid=pid,
        tid=tid,
        owner_gen=owner_gen,
        target_thread=task.owner_thread,
        target_harness=harness,
        message_id=mid,
        subject=subject,
        payload={**recovery, "owner_gen": owner_gen},
        claim_token=task.claim_token,
        now=now,
        bypass_budget=is_reconcile,
    )


def notice_callback(
    db: Any,
    enqueue: Callable[..., dict[str, Any]],
    op: Any,
    recovery: Mapping[str, Any],
    previous: Callable[[Any], None] | None = None,
) -> Callable[[Any], None]:
    """Attach continuation wake to `OperationEngine.finish` inside a SAVEPOINT so wakes never roll back ops."""
    def finish(conn: Any) -> None:
        if previous:
            previous(conn)
        conn.execute("SAVEPOINT continuation_notice")
        try:
            queue_operation_recovery_in_tx(conn, db, enqueue, op, recovery, time.time())
        except Exception as exc:
            conn.execute("ROLLBACK TO continuation_notice")
            logging.getLogger(__name__).warning(
                "Continuation notice unavailable for %s/%s (%s)",
                op.project_id, op.operation_id, type(exc).__name__,
            )
        finally:
            conn.execute("RELEASE continuation_notice")
    return finish


def notify_acceptance_unblocked(
    conn: Any,
    enqueue: Callable[..., dict[str, Any]],
    pid: str,
    now: float,
) -> list[str]:
    """Wake tasks whose `acceptance` or `acceptance`-phase `conditional` completion deps just cleared."""
    proj_row = conn.execute("SELECT state FROM projects WHERE project_id=?", (pid,)).fetchone()
    if proj_row is None or proj_row["state"] != "active":
        return []
    rows = conn.execute(
        "SELECT * FROM tasks WHERE project_id=? AND state IN ('claimed','awaiting_acceptance') "
        "AND json_type(context_json,'$.dependency_links')='array' "
        "AND json_array_length(context_json,'$.dependency_links')>0",
        (pid,),
    ).fetchall()
    woken: list[str] = []
    for row in rows:
        task = TaskRecord.from_row(row)
        links = task.dependency_links
        completion_targets = sorted({
            lnk["task_id"] for lnk in links
            if lnk["kind"] == "acceptance" or (lnk["kind"] == "conditional" and lnk.get("gate_phase") == "acceptance")
        })
        if not completion_targets:
            continue
        dep_eval = evaluate_completion_dependencies(conn, pid, task)
        if dep_eval["unsatisfied_acceptance"] or dep_eval["unsatisfied_conditional"]:
            continue
        owner_gen = int(task.context.get("owner_gen") or 0)
        harness = str(task.context.get("last_owner_harness") or "").strip()
        thread = task.owner_thread or str(task.context.get("last_owner_thread") or "").strip() or None
        if not thread or not harness:
            continue
        if task.state == "claimed" and (task.claim_lease_until is not None and task.claim_lease_until <= now):
            continue
        if has_active_delivery_fence(task.context, now=now) or _has_active_task_operation(conn, pid, task.task_id):
            continue
        mid = "cont-acc-" + sha256_json([pid, task.task_id, owner_gen, completion_targets])
        payload = {
            "kind": "continuation",
            "trigger": "acceptance_dependency_unblocked",
            "action": "recheck_and_continue",
            "task_id": task.task_id,
            "owner_gen": owner_gen,
            "satisfied_dependencies": completion_targets,
            "next_action": (
                "All acceptance/conditional completion dependencies are now satisfied. "
                "Re-read live task context and proceed with formal completion/acceptance (required signoffs still apply)."
            ),
        }
        if _emit_continuation_notice(
            conn,
            enqueue,
            pid=pid,
            tid=task.task_id,
            owner_gen=owner_gen,
            target_thread=thread,
            target_harness=harness,
            message_id=mid,
            subject=f"Acceptance dependencies satisfied for {task.task_id}",
            payload=payload,
            claim_token=task.claim_token,
            now=now,
        ):
            woken.append(task.task_id)
    return woken


def sweep_idle_owned_tasks(
    db: Any,
    enqueue: Callable[..., dict[str, Any]],
    *,
    project_id: str | None = None,
    cooldown_seconds: float = IDLE_WAKE_COOLDOWN_SECONDS,
    now: float | None = None,
) -> list[str]:
    """Safely wake registered idle sessions that still hold live, unblocked, actionable claims."""
    ts = time.time() if now is None else float(now)
    woken: list[str] = []
    with db.write() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='coord_endpoints'").fetchone():
            return []
        params: list[Any] = [ts, ts]
        proj_filter = ""
        if project_id is not None:
            proj_filter = " AND t.project_id = ?"
            params.append(project_id)
        rows = conn.execute(
            "SELECT t.* FROM tasks t "
            "JOIN projects p ON p.project_id = t.project_id AND p.state = 'active' "
            "JOIN coord_endpoints e ON e.project_id = t.project_id "
            "AND lower(e.harness) = lower(json_extract(t.context_json, '$.last_owner_harness')) "
            "AND e.session_id = t.owner_thread AND e.expires_at > ? "
            "AND e.runtime_state = 'idle' AND COALESCE(e.active_subagents, 0) = 0 "
            "WHERE t.state = 'claimed' AND t.claim_token IS NOT NULL AND t.owner_thread IS NOT NULL "
            "AND (t.claim_lease_until IS NULL OR t.claim_lease_until > ?)"
            + proj_filter,
            params,
        ).fetchall()
        for row in rows:
            task = TaskRecord.from_row(row)
            pid, tid = task.project_id, task.task_id
            owner_gen = int(task.context.get("owner_gen") or 0)
            harness = str(task.context.get("last_owner_harness") or "").strip()
            if (
                not harness
                or has_active_delivery_fence(task.context, now=ts)
                or task.context.get("merged_pending_settlement")
                or _is_user_stopped_gen(conn, db, pid, tid, owner_gen)
                or _has_active_task_operation(conn, pid, tid)
                or not start_dependencies_satisfied(conn, pid, task.depends_on, task.context)
            ):
                continue
            # Do not duplicate if an active continuation/conflict notice is pending or cooldown not elapsed.
            existing = conn.execute(
                "SELECT 1 FROM task_messages WHERE project_id=? AND target_task_id=? AND target_owner_gen=? "
                "AND from_principal IN (?, 'dcp:merge-conflict') "
                "AND ((state IN ('pending','delivered') AND expires_at>?) OR created_at>?) LIMIT 1",
                (pid, tid, owner_gen, SENDER, ts, ts - cooldown_seconds),
            ).fetchone()
            if existing:
                continue
            bucket = int(ts // max(1.0, cooldown_seconds))
            mid = "cont-idle-" + sha256_json([pid, tid, owner_gen, bucket])
            payload = {
                "kind": "continuation",
                "trigger": "idle_owner_actionable",
                "action": "reverify_and_continue",
                "task_id": tid,
                "owner_gen": owner_gen,
                "next_action": _REVERIFY_INSTRUCTIONS,
            }
            if _emit_continuation_notice(
                conn,
                enqueue,
                pid=pid,
                tid=tid,
                owner_gen=owner_gen,
                target_thread=task.owner_thread,
                target_harness=harness,
                message_id=mid,
                subject=f"Idle session owns actionable task {tid}",
                payload=payload,
                claim_token=task.claim_token,
                now=ts,
            ):
                woken.append(f"{pid}/{tid}")
    return woken


def retire_older_in_tx(conn: Any, pid: str, task: TaskRecord | None, *, now: float | None = None) -> None:
    """Suppress unconsumed non-reconcile continuation notices and clear pause/stop markers on new submission."""
    if task is None:
        return
    ts = time.time() if now is None else float(now)
    owner_gen = int(task.context.get("owner_gen") or 0)
    conn.execute(
        "UPDATE task_messages SET state='suppressed', delivery_state=CASE WHEN delivery_state='delivering' "
        "THEN 'uncertain' WHEN delivery_state IN ('unclaimed','failed') THEN 'suppressed' ELSE delivery_state END, "
        "delivery_claim_token=NULL, delivery_claimed_by=NULL, delivery_lease_until=NULL, updated_at=? "
        "WHERE project_id=? AND target_task_id=? AND target_owner_gen=? AND from_principal=? "
        "AND state IN ('pending','delivered') "
        "AND (NOT json_valid(body) OR COALESCE(json_extract(body,'$.action'),'') != 'reconcile_only')",
        (ts, pid, task.task_id, owner_gen, SENDER),
    )
    conn.execute(
        "DELETE FROM kv_state WHERE project_id=? AND namespace IN (?, ?) AND key=?",
        (pid, _PAUSE_NS, _USER_STOP_NS, task.task_id),
    )


def metadata(conn: Any, message: Mapping[str, Any], now: float) -> dict[str, Any]:
    """Re-verify a continuation notice at read time against live ownership, task, and operation state."""
    body_data: dict[str, Any] = {}
    raw_body = message.get("body")
    if isinstance(raw_body, str) and raw_body.startswith("{"):
        try:
            parsed = loads_strict_json(raw_body)
            if isinstance(parsed, dict):
                body_data = parsed
        except Exception:
            body_data = {}
    trigger = body_data.get("trigger")
    action = body_data.get("action") or "reverify_and_continue"
    base = {
        "kind": "continuation",
        "trigger": trigger,
        "action": action,
        "operation_id": body_data.get("operation_id"),
        "reverified": True,
    }
    if message["expires_at"] <= now:
        return {**base, "status": "expired"}
    if message["state"] == "suppressed":
        return {**base, "status": "stale"}
    live = conn.execute(
        f"SELECT 1 FROM task_messages WHERE project_id=? AND message_id=? AND {LIVE_NOTICE}",
        (message["project_id"], message["message_id"], now),
    ).fetchone()
    if not live:
        return {**base, "status": "stale"}
    return {**base, "status": "reconcile_only" if action == "reconcile_only" else "recheck"}
