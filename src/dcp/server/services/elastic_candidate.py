"""Offer an immutable candidate to an optional, owner-only local CI broker."""
from __future__ import annotations

import json
import logging
import os
import select
import socket
import stat
import time
import uuid
from pathlib import Path

from ...core.contracts import StepResult
from ...core.errors import ValidationError
from ...core.schema import loads_strict_json

_LOG = logging.getLogger(__name__)
_LIMIT = 2 * 1024 * 1024


def _endpoint(db, project_id):
    if not hasattr(socket, "AF_UNIX") or not getattr(db, "path", None):
        return None
    parent = Path(db.path).parent / "elastic-candidates"
    path = parent / f"{project_id}.sock"
    try:
        directory, entry = parent.lstat(), path.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(directory.st_mode) or not stat.S_ISSOCK(entry.st_mode):
        return None
    if any(s.st_uid != os.geteuid() or s.st_mode & 0o077 for s in (directory, entry)):
        return None
    return path


def _receive(peer, cancel, seconds):
    """One line per frame. A stalled broker cannot hold a worker indefinitely."""
    deadline = time.monotonic() + seconds
    idle = min(deadline, time.monotonic() + 20)
    buf = bytearray()
    while not cancel.is_set():
        remaining = min(deadline, idle) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("elastic candidate timed out")
        if not select.select([peer], [], [], min(0.5, remaining))[0]:
            continue
        data = peer.recv(65536)
        if not data:
            return None
        buf.extend(data)
        if len(buf) > _LIMIT:
            raise ValueError("oversized broker message")
        while b"\n" in buf:
            raw, _, buf = buf.partition(b"\n")
            if raw == b".":
                idle = time.monotonic() + 20
                continue
            return loads_strict_json(bytes(raw), max_bytes=_LIMIT)
    return None


def _outcome(plan, report):
    if not isinstance(report, dict) or any(report.get(key) != getattr(plan, key)
            for key in ("commit_sha", "plan_digest", "project_id", "aggregate_key", "executor")):
        return None
    expected = {cmd.name: list(cmd.argv) for cmd in plan.commands}
    seen = set()
    failing = False
    for data in report.get("steps") or ():
        if not isinstance(data, dict) or type(data.get("exit_code")) is not int:
            return None
        step = StepResult.from_dict(data)
        if step.name in seen or data.get("argv") != expected.get(step.name):
            return None
        if step.cancelled or step.cached or step.oom_killed or step.exit_code in (125, 126, 127, 137):
            return None
        if step.passed and step.stop_reason:
            return None
        failing |= not step.passed
        seen.add(step.name)
    if report.get("status") == "passed" and not failing and seen == expected.keys() and not report.get("error"):
        return "succeeded"
    if report.get("status") == "failed" and failing:
        return "failed"
    return None


def try_candidate(app, spec, plugin, op, cancel):
    """Return None to keep ordinary local delivery. Never send the operation or its claim."""
    payload = op.payload
    if (not payload.get("task_id") or payload.get("mode", "targeted") != "targeted"
            or not payload.get("changed_files_verified") or cancel.is_set()
            or spec.config.get("verify", {}).get("executor") != "docker_host"):
        return None
    endpoint = _endpoint(getattr(app, "db", None), spec.project_id)
    if endpoint is None:
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(1)
        try:
            peer.connect(str(endpoint))
            if peer.recv(1) != b"1":
                return None
        except OSError:
            return None
        plan = app.verifier.build_run_spec(
            spec, plugin, aggregate_key=op.aggregate_key, commit_sha=payload["commit_sha"],
            changed_files=tuple(payload.get("changed_files", ())), mode="targeted",
        )
        if plan.executor != "docker_host" or cancel.is_set():
            return None
        if payload.get("allow_reuse", True):
            fields = {"commit_sha": plan.commit_sha, "plan_digest": plan.plan_digest}
            previous = app.verifier.find_passing(spec.project_id, **fields)
            if previous:
                return previous.reused_for(plan.aggregate_key, "exact_plan")
            if app.verifier.find_running(spec.project_id, **fields):
                return None
        request = plan.to_dict()
        request.pop("source_repo_path", None)
        nonce = uuid.uuid4().hex
        try:
            frame = json.dumps(dict(nonce=nonce, plan=request, digest=plan.plan_digest)).encode()
            if len(frame) > _LIMIT:
                return None
            peer.sendall(frame + b"\n")
            reply = _receive(peer, cancel, 120 + sum(c.timeout_seconds for c in plan.commands))
            if not isinstance(reply, dict) or reply.get("nonce") != nonce or cancel.is_set():
                return None
            report = reply.get("result")
            outcome = _outcome(plan, report)
            if not outcome:
                return None
        except (OSError, ValidationError, TypeError, ValueError, KeyError, OverflowError) as exc:
            _LOG.warning("Elastic candidate %s returning to local CI: %s", op.operation_id, type(exc).__name__)
            return None
        return app.verifier.record_external_result(
            spec, plan, outcome=outcome, reported_result=report, runner_id="elastic-local-broker",
            operation_id=op.operation_id, mode="targeted",
        )
