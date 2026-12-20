"""Report the observed delivery state without replaying a submitted operation."""
import time

from ..core.tasks.author_packet import release_args
from .client import InvalidResponse, _q, _with_request_timeout
from .errors import BOUNDARY_ERRORS, emit_error, report_exception
from .hints import command
from .output_views import format_operation_receipt


_PENDING = ("queued", "running", "cancel_requested")
_TERMINAL = ("succeeded", "failed", "cancelled", "uncertain")


def _path_progress(args, pid, receipt, op, result):
    """Offer a read-only follow-up. A CLI deadline is independent of the queue's budget."""
    if op.get("kind") != "deliver" or op["state"] in ("uncertain", "succeeded", "cancel_requested"):
        return
    wait = result.get("path_wait")
    code = result.get("error_code")
    tid = result.get("task_id") or (op.get("payload") or {}).get("task_id")
    oid = op["operation_id"]
    if not tid:
        return
    current = command(args, "status", "--project", pid, "--operation", oid)
    follow = command(args, "task", "show", "--project", pid, "--id", tid)
    if op["state"] == "queued" and isinstance(wait, dict) and wait.get("status") in ("waiting", "ready"):
        kind = "path_wait"
        action = ("DCP will retry when the path is released. Follow this operation without resubmitting."
                  if wait["status"] == "waiting" else "The path is available. DCP will recheck the same operation.")
        follow = current
    elif op["state"] == "failed" and code == "path_wait_timeout":
        kind = code
        action = "The path wait ended. Check the current holder and coordinate release before a new land attempt."
    elif op["state"] == "cancelled" and code == "path_wait_superseded":
        kind = code
        action = "A newer candidate replaced this one. Follow the current task and do not replay the old commit."
    elif op["state"] == "cancelled" and code == "path_wait_cancelled":
        kind = code
        action = "The wait was cancelled. Check the current task and owner before continuing."
    elif op["state"] == "failed" and code == "path_wait_stale":
        kind = code
        action = "The task or claim changed while waiting. Recheck ownership and the current requirements."
    else:
        return
    receipt.update(operation_id=oid, next_action=follow,
                   recovery={"kind": kind, "operation_id": oid, "task_id": tid, "next_action": action})
    if isinstance(wait, dict):
        receipt["path_wait"] = wait
    conflict = result.get("path_conflict")
    if isinstance(conflict, dict):
        receipt["path_conflict"] = conflict
        explicit_wait = kind == "path_wait" and conflict.get("explicit") and wait.get("status") == "waiting"
        if ((kind == "path_wait_timeout" or explicit_wait) and conflict.get("path") and conflict.get("holder_task_id")
                and not (wait or {}).get("truncated")):
            packet = {"project_id": pid, "task_id": tid}
            receipt["recovery"]["coordination_command"] = command(args, *release_args(packet, conflict))


def describe_operation(args, pid, receipt):
    """Project the same task completion and recovery fields on land and status receipts."""
    op = receipt.get("operation")
    if not isinstance(op, dict) or not op.get("operation_id") or op.get("state") not in (*_PENDING, *_TERMINAL):
        raise InvalidResponse("Invalid operation ID or state in the operation receipt")
    result = op.get("result")
    if isinstance(result, dict):
        _path_progress(args, pid, receipt, op, result)
        # Verified recovery stores the delivery's settlement under task_settlement.
        if op.get("kind") == "deliver" and op["state"] == "succeeded" and "task_settlement" in result:
            receipt["task_completion"] = result["task_settlement"]
        for key in ("task_completion", "pre_land_review"):
            if key in result:
                receipt[key] = result[key]
        if op.get("kind") == "deliver" and op["state"] == "failed" and result.get("delivered") is False:
            recovery = result.get("recovery")
            conflict_ctx = result.get("conflict_context")
            if isinstance(conflict_ctx, dict):
                receipt["conflict_context"] = conflict_ctx
            if (result.get("error_code") == "merge_conflict" and isinstance(recovery, dict)
                    and recovery.get("kind") == "resolve_merge_conflict" and recovery.get("task_id")):
                receipt["operation_id"] = op["operation_id"]
                receipt["recovery"] = recovery
                receipt["next_action"] = command(args, "task", "context", "--project", pid,
                                                  "--id", recovery["task_id"])
            elif result.get("error_code") == "integration_check_failed" and result.get("task_id"):
                receipt["operation_id"] = op["operation_id"]
                receipt["recovery"] = {
                    "kind": "resolve_integration_conflict",
                    "task_id": result["task_id"],
                    "base_sha": result.get("base_sha"),
                    "commit_sha": result.get("commit_sha"),
                    "next_action": (
                        conflict_ctx.get("resolution_guidance")
                        if isinstance(conflict_ctx, dict) and conflict_ctx.get("resolution_guidance")
                        else "Combined integration verification failed against the latest target. Read both "
                             "your contract and intervening task contracts, reconcile the behavior in the "
                             "original worktree, retest and submit a new commit."
                    ),
                }
                receipt["next_action"] = command(args, "task", "context", "--project", pid,
                                                  "--id", result["task_id"])
            elif result.get("error_code") == "requires_rebase" and result.get("task_id"):
                receipt["operation_id"] = op["operation_id"]
                receipt["recovery"] = {"kind": "refresh_candidate", "task_id": result["task_id"],
                                       "next_action": (
                                           conflict_ctx.get("resolution_guidance")
                                           if isinstance(conflict_ctx, dict) and conflict_ctx.get("resolution_guidance")
                                           else "Preserve local work, update the candidate against the current "
                                                "target, rerun checks and submit a new commit."
                                       )}
                receipt["next_action"] = command(args, "task", "context", "--project", pid,
                                                  "--id", result["task_id"])
    if op["state"] == "uncertain":
        receipt["resolve_command"] = command(args, "recover", "resolve", "--project", pid, "--operation",
                                             op["operation_id"], "--version", op.get("version", "<version>"),
                                             "--outcome", "<verified-outcome>", "--evidence", '{"verified":"<evidence>"}')
    return op


def finish_land(client, args, pid, receipt, emit, *, clock=time):
    raw = bool(getattr(args, "raw", False))
    op = describe_operation(args, pid, receipt)
    oid = op["operation_id"]
    status = command(args, "status", "--project", pid, "--operation", oid)
    if args.wait is not None:
        deadline = clock.monotonic() + args.wait
        while op["state"] in _PENDING:
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                receipt.update(wait_timed_out=True, server_still_running=True, operation_id=oid,
                               operation_state=op["state"], pre_land_phase=op.get("pre_land_phase") or op["state"],
                               follow_up_command=status)
                message = (receipt.get("recovery") or {}).get("next_action") or "Delivery continues. Check the operation receipt."
                return emit_error("wait_timeout", message, retryable=True, next_action=status,
                                  details=format_operation_receipt(args, pid, receipt, raw=raw))
            waiting = (receipt.get("path_wait") or {}).get("status") == "waiting"
            clock.sleep(min(remaining, 2.0 if waiting else 0.5))
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                continue
            try:
                poll = _with_request_timeout(client, remaining)
                observed = poll.request("GET", f"/v1/projects/{_q(pid)}/operations/{_q(oid)}")
                op = describe_operation(args, pid, observed)
                if op["operation_id"] != oid:
                    raise InvalidResponse("Unexpected operation ID in delivery poll")
                # A retry can succeed, be cancelled or find a Git conflict.
                # Never leak a previous poll's wait guidance into that receipt.
                for key in ("path_wait", "path_conflict", "conflict_context", "recovery", "next_action"):
                    receipt.pop(key, None)
                receipt.update(observed)
            except BOUNDARY_ERRORS as exc:
                receipt["follow_up_command"] = status
                return report_exception(exc, args, receipt=format_operation_receipt(args, pid, receipt, raw=raw),
                                        follow_up=status)
    state = op["state"]
    view = format_operation_receipt(args, pid, receipt, raw=raw)
    if state == "uncertain":
        return emit_error(state, "Read the operation receipt, verify external side effects, then use resolve_command.",
                          next_action=status, details=view)
    if state in ("failed", "cancelled"):
        recovery = view.get("recovery") or {}
        return emit_error(state, recovery.get("next_action") or f"Delivery {state}",
                          next_action=view.get("next_action") or status, details=view)
    if state == "succeeded":
        from .worktree_gc import mark_landed_worktree

        landed_sha = (
            (op.get("payload") or {}).get("commit_sha")
            or (op.get("result") or {}).get("commit_sha")
            or getattr(args, "commit", None)
        )
        if landed_sha:
            mark_landed_worktree(pid, str(landed_sha), task_id=getattr(args, "task_id", None))
    emit(view)
    return 0
