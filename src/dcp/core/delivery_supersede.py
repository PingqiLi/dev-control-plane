"""Admission and late-worker guards for task-linked declarative deliveries."""

from __future__ import annotations

import shlex
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from .engine import OperationEngine, OperationRecord
from .errors import ConflictError, DetailedConflictError, ValidationError
from .path_wait import generation, task_at
from .schema import check_git_sha, check_text
from .tasks.models import TaskRecord, has_active_delivery_fence


def requested_target(body: dict, task_id: str | None) -> str | None:
    if "supersede_operation_id" not in body:
        return None
    target = check_text(body["supersede_operation_id"], "supersede_operation_id", allow_whitespace=False)
    if not task_id:
        raise ConflictError("supersede_operation_id requires a task-linked land")
    return target


def _status(pid: str, oid: str) -> str:
    return shlex.join(["dcp", "status", "--project", pid, "--operation", oid])


def check_task_state(task: TaskRecord, target: str | None, head: str) -> None:
    """Preserve terminal and already-merged preflight errors before the ancestry check."""
    pending = task.context.get("merged_pending_settlement")
    if task.state in ("done", "cancelled") or (target and task.state == "awaiting_acceptance"):
        reason = f"task '{task.task_id}' is already '{task.state}' and cannot be landed"
    elif isinstance(pending, dict) and pending.get("commit_sha") == head:
        reason = f"task '{task.task_id}' has merged_pending_settlement; settle it instead of re-landing"
        target = target or pending.get("operation_id")
    else:
        return
    if target:
        raise DetailedConflictError(reason, {
            "operation_id": target, "supersedable": False, "next_action": _status(task.project_id, target),
        })
    raise ConflictError(reason)


def _reject_revival(db, conn, pid, tid, head):
    # The default attempt suffix and even the aggregate can change on a retry.
    rows = conn.execute(
        "SELECT payload_inline,payload_cas_sha256,json_extract(authority_json,'$.superseded_by') AS successor "
        "FROM operations WHERE project_id=? AND kind='deliver' AND state IN ('failed','cancelled') "
        "AND json_extract(authority_json,'$.superseded_by') IS NOT NULL "
        "AND (payload_cas_sha256 IS NOT NULL OR (json_extract(payload_inline,'$.task_id')=? "
        "AND json_extract(payload_inline,'$.commit_sha')=?))",
        (pid, tid, head),
    )
    for row in rows:
        payload = db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
        if payload.get("task_id") == tid and payload.get("commit_sha") == head:
            successor = row["successor"]
            raise DetailedConflictError(f"delivery of {head} was superseded by {successor}", {
                "error": "delivery_superseded", "superseded_by": successor, "next_action": _status(pid, successor),
            })


def _conflicts(engine, conn, pid, tid, head):
    rows = conn.execute(
        "SELECT * FROM operations WHERE project_id=? AND kind='deliver' "
        "AND state IN ('queued','running','cancel_requested','uncertain') "
        "AND (json_extract(payload_inline,'$.task_id')=? OR payload_cas_sha256 IS NOT NULL) "
        "ORDER BY created_at,operation_id",
        (pid, tid),
    )
    for row in rows:
        payload = engine.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
        if not isinstance(payload, dict) or payload.get("task_id") != tid or payload.get("commit_sha") == head:
            continue
        result = engine.db.unpack_json(row["result_inline"], row["result_cas_sha256"])
        op = engine.row_to_op(row, loaded_content=(payload, result))
        # Only the queued inline wait receipts owned by _supersede_path_wait are exempt.
        if (op.state == "queued" and row["result_inline"] and op.authority.get("mode") == "declarative_land"
                and isinstance(result, dict) and result.get("task_id") == tid
                and isinstance(result.get("path_wait"), dict) and result["path_wait"].get("version") == 1):
            continue
        yield op


def _blocked(conn, task, payload, op):
    """Use the same SQLite writer as bind_delivery_attempt and the cancellation."""
    now = time.time()
    if op.state in ("succeeded", "uncertain"):
        return f"delivery is {op.state}"
    if reason := has_active_delivery_fence(task.context, now=now):
        return reason
    if conn.execute(
        "SELECT 1 FROM merge_intents WHERE project_id=? AND intent_id=?",
        (task.project_id, f"mi:{op.operation_id}"),
    ).fetchone():
        return "delivery has a merge intent"
    if isinstance(op.result, dict) and (op.result.get("settlement_status") == "merged_pending_settlement"
                                       or op.result.get("pending_settlement")):
        return "merged_pending_settlement"
    if op.authority.get("mode") != "declarative_land":
        return "delivery is not a declarative land candidate"
    try:
        check_git_sha(op.payload.get("commit_sha"), "commit_sha")
    except ValidationError:
        return "delivery has no valid candidate commit"
    token = payload.get("claim_token")
    if (task.state != "claimed" or not token or token != task.claim_token or op.payload.get("claim_token") != token
            or generation(task) != payload.get("expected_owner_gen")
            or generation(task) != op.payload.get("expected_owner_gen")
            or (task.claim_lease_until is not None and task.claim_lease_until <= now)):
        return "delivery requires the same active task claim and owner generation"
    return None


def _conflict(op, reason=None):
    oid = op.operation_id
    return DetailedConflictError(f"delivery '{oid}': {reason or 'active delivery for a different commit'}", {
        "error": "active_delivery", "operation_id": oid, "state": op.state,
        "commit_sha": op.payload.get("commit_sha"), "supersedable": reason is None,
        "next_action": _status(op.project_id, oid) if reason else f"Retry with --supersede {shlex.quote(oid)}",
    })


def admit(engine: OperationEngine, conn: sqlite3.Connection, pid: str, operation_id: str,
          payload: dict[str, Any], *, automatic_id: bool) -> TaskRecord:
    """Run after idempotency and before insertion, under the submit transaction."""
    tid, head = payload["task_id"], payload["commit_sha"]
    task = task_at(conn, pid, tid)
    if not task:
        raise ConflictError(f"task '{tid}' no longer exists")
    if automatic_id:
        _reject_revival(engine.db, conn, pid, tid, head)
    target = payload.get("supersede_operation_id")
    conflicts = {op.operation_id: op for op in _conflicts(engine, conn, pid, tid, head)}
    # The task context and KV fallback are independent durable settlement records.
    prefix = tid + ":"
    pending = conn.execute(
        "SELECT key FROM kv_state WHERE project_id=? AND namespace='merged_pending_settlement' "
        "AND substr(key,1,?)=? LIMIT 1", (pid, len(prefix), prefix),
    ).fetchone()
    if not target and not conflicts:
        if pending or isinstance(task.context.get("merged_pending_settlement"), dict):
            raise ConflictError(f"task '{tid}' has merged_pending_settlement; settle it instead of re-landing")
        return task
    if target:
        op = conflicts.get(target)
        if not op:
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id=? AND operation_id=? AND kind='deliver'", (pid, target),
            ).fetchone()
            op = engine.row_to_op(row) if row else None
        if (not op or not isinstance(op.payload, dict) or op.payload.get("task_id") != tid
                or op.authority.get("mode") != "declarative_land" or op.payload.get("commit_sha") == head):
            raise ConflictError("supersede_operation_id must identify a different declarative land for this task")
    else:
        op = next(iter(conflicts.values()))
    if conflicts.keys() - {op.operation_id}:
        raise _conflict(op, "another conflicting delivery exists for this task")
    reason = "merged_pending_settlement" if pending else _blocked(conn, task, payload, op)
    if reason or not target:
        raise _conflict(op, reason)
    # A worker can bind a merge fence only while its operation is still running.
    engine.request_cancel_in_tx(conn, pid, target, cancel_source="superseded", superseded_by=operation_id)
    return task


def guard_finish(op: OperationRecord, callback: Callable | None) -> Callable | None:
    """A worker may have claimed the operation before its replacement was admitted."""
    if callback is None or op.kind != "deliver":
        return callback

    def guarded(conn):
        row = conn.execute(
            "SELECT json_extract(authority_json,'$.superseded_by') FROM operations "
            "WHERE project_id=? AND operation_id=?", (op.project_id, op.operation_id),
        ).fetchone()
        if row and not row[0]:
            callback(conn)

    return guarded
