"""Machine-readable CLI errors. Successful receipts use stdout, errors use stderr."""
import argparse
import http.client
import json
import sqlite3
import sys
import urllib.error

from ..core import ControlPlaneError, ValidationError
from .hints import ack_command, command, task_command
from .receipt_safety import public_receipt


class UsageError(ValidationError):
    code = "usage_error"
    http_status = None


NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
BOUNDARY_ERRORS = (ControlPlaneError, OSError, ValueError, sqlite3.Error, *NETWORK_ERRORS)


def emit_error(code, message, *, status=None, retryable=False, next_action=None, details=None):
    body = {**(details or {}), "code": code, "http_status": status, "message": message,
            "retryable": retryable, "next_action": next_action}
    print(json.dumps(public_receipt(body, error=True), ensure_ascii=False), file=sys.stderr)
    if code == "usage_error":
        return 2
    if status in (401, 403):
        return 3
    if code == "uncertain":
        return 6
    if status in (409, 412):
        return 4
    if status in (408, 504) or code in ("connection_error", "request_timeout", "wait_timeout"):
        return 5
    return 1


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        emit_error("usage_error", message)
        self.exit(2)


def report_exception(exc, args, *, receipt=None, follow_up=None):
    body = {"detail": exc.detail} if hasattr(exc, "detail") else {}
    status = getattr(exc, "http_status", None)
    code = getattr(exc, "code", "validation_error")
    message = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        status = exc.code
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            raw = str(exc.reason)
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        body = parsed if isinstance(parsed, dict) else {}
        message = raw or str(exc)
        code = f"http_{status}"
    elif isinstance(exc, NETWORK_ERRORS):
        reason = getattr(exc, "reason", exc)
        timed_out = isinstance(reason, TimeoutError)
        pid = getattr(args, "project", None) or getattr(args, "project_id", None)
        target = ["--project", pid] if pid else []
        oid = getattr(args, "operation_id", None) or getattr(args, "operation", None)
        if pid and oid:
            target.extend(["--operation", oid])
        follow_up = follow_up or command(args, "status", *target)
        if getattr(args, "command", None) == "land":
            receipt = {**(receipt or {}), "follow_up_command": follow_up}
        return emit_error("request_timeout" if timed_out else "connection_error",
                          str(reason) or "Request timed out", retryable=True,
                          next_action=follow_up, details=receipt)
    elif isinstance(getattr(exc, "body", None), dict):
        body = dict(exc.body)
    code = body.pop("error", body.get("code", code))
    message = body.pop("message", message)
    next_action = body.pop("next_action", None)
    pid = getattr(args, "project", None) or body.get("project_id")
    tid = body.get("task_id") or getattr(args, "task_id", None)
    if code == "task_spec_changed" and pid and tid and body.get("spec_rev") is not None:
        next_action = ack_command(args, pid, tid, body["spec_rev"])
    detail = body.get("detail") or {}
    if next_action is None and isinstance(detail, dict) and isinstance(detail.get("next_action"), str):
        next_action = detail["next_action"]
    if isinstance(detail, dict) and detail.get("candidate_tracks") and pid:
        tid = detail["task_id"]
        next_action = task_command(args, pid, tid, "update", "--track", detail["candidate_tracks"][0],
                                   "--reason", "<reason>")
    retryable = body.get("retryable", getattr(exc, "retryable", status in (408, 504)))
    return emit_error(code, message, status=status, retryable=retryable,
                      next_action=follow_up or next_action, details={**(receipt or {}), **body})


def report_receipt(receipt, rc):
    """Render the batch runner's final outcome, retaining batch and domain diagnostics."""
    body = dict(receipt)
    last = (body.get("batches") or [{}])[-1]
    code = body.pop("error", None) or last.get("error") or "acceptance_batch_failed"
    status = body.get("http_status") or last.get("http_status")
    message = body.get("message") or body.get("reason") or last.get("message") or code
    mapped = emit_error(code, message, status=status, details=body,
                        retryable=body.get("retryable", last.get("retryable", False)))
    return 130 if rc == 130 else mapped
