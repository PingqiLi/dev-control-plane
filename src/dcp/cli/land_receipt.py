"""Report the observed delivery state without replaying a submitted operation."""
import time

from .client import InvalidResponse, _q, _with_request_timeout
from .errors import BOUNDARY_ERRORS, emit_error, report_exception
from .hints import command


_PENDING = ("queued", "running", "cancel_requested")
_TERMINAL = ("succeeded", "failed", "cancelled", "uncertain")


def describe_operation(args, pid, receipt):
    """Project the same task completion and recovery fields on land and status receipts."""
    op = receipt.get("operation")
    if not isinstance(op, dict) or not op.get("operation_id") or op.get("state") not in (*_PENDING, *_TERMINAL):
        raise InvalidResponse("Invalid operation ID or state in the operation receipt")
    result = op.get("result")
    if isinstance(result, dict):
        # Verified recovery stores the delivery's settlement under task_settlement.
        if op.get("kind") == "deliver" and op["state"] == "succeeded" and "task_settlement" in result:
            receipt["task_completion"] = result["task_settlement"]
        for key in ("task_completion", "pre_land_review"):
            if key in result:
                receipt[key] = result[key]
        if op.get("kind") == "deliver" and op["state"] == "failed" and result.get("delivered") is False:
            recovery = result.get("recovery")
            if (result.get("error_code") == "merge_conflict" and isinstance(recovery, dict)
                    and recovery.get("kind") == "resolve_merge_conflict" and recovery.get("task_id")):
                receipt["recovery"] = recovery
                receipt["next_action"] = command(args, "task", "context", "--project", pid,
                                                  "--id", recovery["task_id"])
            elif result.get("error_code") == "requires_rebase" and result.get("task_id"):
                receipt["recovery"] = {"kind": "refresh_candidate", "task_id": result["task_id"],
                                       "next_action": "Preserve local work, update the candidate against the current "
                                                      "target, rerun checks and submit a new commit."}
                receipt["next_action"] = command(args, "task", "context", "--project", pid,
                                                  "--id", result["task_id"])
    if op["state"] == "uncertain":
        receipt["resolve_command"] = command(args, "recover", "resolve", "--project", pid, "--operation",
                                             op["operation_id"], "--version", op.get("version", "<version>"),
                                             "--outcome", "<verified-outcome>", "--evidence", '{"verified":"<evidence>"}')
    return op


def finish_land(client, args, pid, receipt, emit, *, clock=time):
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
                return emit_error("wait_timeout", "Delivery continues. Check the operation receipt.",
                                  retryable=True, next_action=status, details=receipt)
            clock.sleep(min(remaining, 0.5))
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                continue
            try:
                poll = _with_request_timeout(client, remaining)
                observed = poll.request("GET", f"/v1/projects/{_q(pid)}/operations/{_q(oid)}")
                op = describe_operation(args, pid, observed)
                if op["operation_id"] != oid:
                    raise InvalidResponse("Unexpected operation ID in delivery poll")
                receipt.update(observed)
            except BOUNDARY_ERRORS as exc:
                receipt["follow_up_command"] = status
                return report_exception(exc, args, receipt=receipt, follow_up=status)
    state = op["state"]
    if state == "uncertain":
        return emit_error(state, "Read the operation receipt, verify external side effects, then use resolve_command.",
                          next_action=status, details=receipt)
    if state in ("failed", "cancelled"):
        recovery = receipt.get("recovery") or {}
        return emit_error(state, recovery.get("next_action") or f"Delivery {state}",
                          next_action=receipt.get("next_action") or status, details=receipt)
    emit(receipt)
    return 0
