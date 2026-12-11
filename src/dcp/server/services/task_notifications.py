from __future__ import annotations

import logging
from sqlite3 import Connection
from typing import Any

from dcp.core.tasks import get_escalation_kind, get_escalation_source


def enqueue_task_operator_notification(
    app,
    project_id: str,
    task: Any,
    *,
    event_kind: str = "task_escalated",
    extra_payload: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    with app.db.write() as conn:
        return enqueue_task_operator_notification_in_tx(app,
            conn, project_id, task, event_kind=event_kind, extra_payload=extra_payload, now=now,
        )


def enqueue_task_operator_notification_in_tx(
    app,
    conn: Connection,
    project_id: str,
    task: Any,
    *,
    event_kind: str = "task_escalated",
    extra_payload: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    proj = app.projects.get(project_id)
    ctx = task.context if isinstance(task.context, dict) else {}
    did = str(ctx.get("decision_id") or "").strip()
    esc_kind = get_escalation_kind(ctx, escalation_reason=task.escalation_reason)
    dedupe = f"{event_kind}:{task.task_id}:{did or esc_kind}"
    reason = str(task.escalation_reason or task.blocked_reason or "").strip()
    payload: dict[str, Any] = {
        "task_id": task.task_id,
        "title": task.title,
        "state": task.state,
        "reason": reason,
        "escalation_kind": esc_kind if task.state == "escalated" else None,
        "escalation_source": (
            get_escalation_source(ctx, escalation_reason=task.escalation_reason)
            if task.state == "escalated"
            else None
        ),
        "decision_id": did or None,
        "decision_questions": list(ctx.get("decision_questions") or []),
        **(extra_payload or {}),
    }
    headline = f"{task.task_id}：{task.title}"
    return app.notifications.enqueue_in_tx(
        conn,
        proj.spec,
        event_kind=event_kind,
        dedupe_key=dedupe,
        headline=headline,
        payload=payload,
        task_id=task.task_id,
        now=now,
    )


def suppress_task_operator_notifications(
    app,
    project_id: str,
    task_id: str,
    *,
    reason: str = "task_resolved",
    now: float | None = None,
) -> int:
    try:
        return app.notifications.suppress_pending_for_task(project_id, task_id, reason=reason, now=now)
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to suppress pending operator notifications for %s/%s", project_id, task_id
        )
        return 0


def notify_uncertain_operation(
    app,
    op,
    *,
    result: Any = None,
    error: str | None = None,
) -> None:
    """Best-effort enqueue of an `uncertain_operation` operator alert (never breaks worker loop)."""
    try:
        proj = app.projects.get(op.project_id)
        payload_dict = op.payload if isinstance(op.payload, dict) else {}
        raw_tid = payload_dict.get("task_id")
        task_id = str(raw_tid).strip() if isinstance(raw_tid, str) and raw_tid.strip() else None
        res_dict = result if isinstance(result, dict) else {}
        settlement_status = res_dict.get("settlement_status")
        reason = str(error or settlement_status or "operation_outcome_uncertain").strip()[:400]
        headline = f"操作 {op.operation_id} 结果待核实（{op.kind}）"
        app.notifications.enqueue(
            proj.spec,
            event_kind="uncertain_operation",
            dedupe_key=f"uncertain_operation:{op.operation_id}",
            headline=headline,
            payload={
                "operation_id": op.operation_id,
                "operation_kind": op.kind,
                "aggregate_key": op.aggregate_key,
                "task_id": task_id,
                "settlement_status": settlement_status,
                "reason": reason,
            },
            task_id=task_id,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "failed to enqueue uncertain_operation notification for %s/%s",
            op.project_id,
            op.operation_id,
            exc_info=True,
        )
