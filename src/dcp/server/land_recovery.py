"""Recover interrupted local lands from the original intent, without executing a merge."""
from typing import NamedTuple

from ..core.engine import OperationRecord
from .services.acceptance_service import notify_pre_land_reject, settle_unconsumed_pre_land_reject
from .services.task_notifications import notify_uncertain_operation
from ..core.errors import ConflictError, ControlPlaneError


class SettledOperation(NamedTuple):
    """The delivery transaction has already published this operation result."""
    outcome: str
    result: dict | None
    error: str | None


def recover_interrupted_land(app, op, observations=None):
    if op.kind != "deliver" or not isinstance(op.payload, dict):
        return None
    pid, tid = op.project_id, op.payload.get("task_id")
    key = (pid, f"mi:{op.operation_id}")
    query = "SELECT * FROM merge_intents WHERE project_id=? AND intent_id=?"
    with app.db.read() as conn:
        intent = conn.execute(query, key).fetchone()
    if not intent or intent["state"] == "failed":
        return None
    evidence = {"task_id": tid, "intent_id": intent["intent_id"]}
    if not tid:
        return "uncertain", evidence, "merge_requires_reconciliation"
    try:
        task = app.tasks.get(pid, tid)
        fence = task.context.get("delivery_fence") or {}
        gated = op.payload.get("pre_land_gated") or fence.get("waiver_decision_id")
        if not gated:
            worker_claim = None if op.state == "uncertain" else op.claim_token
            if worker_claim:
                evidence.update(delivered=True, **(observations or {}))
            response = app.delivery.resolve_uncertain_operation(
                pid, op.operation_id, op.version, "succeeded", evidence, worker_claim=worker_claim,
            )
            return SettledOperation("succeeded", response["operation"]["result"], None)

        # A gated land retains its explicit settlement step.
        project = app.projects.get(pid)
        with app.delivery.verified_merge(op, intent, project.spec) as merged, app.db.write() as conn:
            if (conn.execute(query, key).fetchone() != intent or app.projects.get(pid, conn=conn) != project):
                return "uncertain", evidence, "merge_outcome_unknown"
            task = app.tasks.get(pid, tid, conn=conn)
            if task.context.get("last_settled_operation_id") == op.operation_id:
                return "uncertain", evidence, "merge_requires_reconciliation"
            pending = app.tasks.pending_merged_settlement(conn, task, op.operation_id)
            if pending is None:
                pending = app.delivery.restore_merge_settlement(conn, op, task, intent, merged)
        return "uncertain", {
            **evidence, "delivered": True, "merged_commit_sha": merged,
            "settlement_status": pending["status"], "pending_settlement": pending,
        }, pending["status"]
    except (ControlPlaneError, OSError) as exc:
        return "uncertain", evidence, f"merge_requires_reconciliation: {exc}"


def save_settlement_copy(app, op, receipt):
    """Persist the same receipt as the task, including after a failed context update."""
    pid, tid = op.project_id, receipt["task_id"]
    task = app.tasks.get(pid, tid)
    pending = task.context.get("merged_pending_settlement")
    saved = pending or receipt
    packed = app.db.pack_json(saved)
    with app.db.write() as conn:
        current = app.tasks.get(pid, tid, conn=conn)
        if saved.get("operation_id") != op.operation_id or current.context.get("merged_pending_settlement") != pending:
            raise ConflictError("pending task receipt changed during settlement")
        # A superseded claim still needs its operation-scoped evidence. Strict
        # settlement checks ownership before touching the replacement task.
        if current.context.get("last_settled_operation_id") == op.operation_id:
            return
        app.db.put_packed_kv_in_tx(conn, pid, "merged_pending_settlement", f"{tid}:{op.operation_id}", packed)


def expire_operation_leases(app) -> list[OperationRecord]:
    expired = app.ops.expire_leases()
    for index, op in enumerate(expired):
        if op.kind == "deliver" and isinstance(op.payload, dict) and op.payload.get("pre_land_gated"):
            with app.db.write() as conn:
                notify = settle_unconsumed_pre_land_reject(app, conn, op)
            if notify:
                notify_pre_land_reject(app, *notify)
        recovered = recover_interrupted_land(app, op)
        if recovered and recovered[0] == "succeeded":
            expired[index] = app.ops.get(op.project_id, op.operation_id)
            continue
        if op.state == "uncertain" or (recovered is not None and recovered[0] == "uncertain"):
            rec_res = recovered[1] if recovered is not None else None
            rec_err = recovered[2] if recovered is not None else (op.error or "lease_expired_unverified")
            notify_uncertain_operation(app, op, result=rec_res, error=rec_err)
    return expired
