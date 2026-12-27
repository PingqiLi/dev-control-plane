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
from ...pipeline.checkpoint_resume import ELASTIC_WITHDRAW_ERROR
from ...pipeline.verification_reuse import ci_rows, lookup_lane_cache

_LOG = logging.getLogger(__name__)
_LIMIT = 2 * 1024 * 1024


def _endpoints(db, project_id):
    if not hasattr(socket, "AF_UNIX") or not getattr(db, "path", None):
        return []
    parent = Path(db.path).parent / "elastic-candidates"
    uid = os.geteuid()
    try:
        directory = parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid or directory.st_mode & 0o077:
            return []
        paths = [parent / f"{project_id}.sock", *parent.glob(f"{project_id}-*.sock")]
    except OSError:
        return []
    endpoints = []
    for path in sorted(paths):
        try:
            entry = path.lstat()
        except OSError:
            continue
        if stat.S_ISSOCK(entry.st_mode) and entry.st_uid == uid and not entry.st_mode & 0o077:
            endpoints.append(path)
    return endpoints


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
    if report.get("status") == "withdrawn":
        return "withdrawn"
    expected = {cmd.name: list(cmd.argv) for cmd in plan.commands}
    seen = set()
    failing = cancelled = False
    for data in report.get("steps") or ():
        if not isinstance(data, dict) or type(data.get("exit_code")) is not int:
            return None
        step = StepResult.from_dict(data)
        if step.name in seen or data.get("argv") != expected.get(step.name):
            return None
        if step.cached or step.oom_killed or data.get("passed", step.passed) is not step.passed:
            return None
        if step.cancelled and plan.fail_fast and step.stop_reason == "fail_fast":
            # A cancelled sibling is neither a passing step nor a reason to repeat a real failure.
            cancelled = True
        elif step.cancelled or step.exit_code in (125, 126, 127, 137) or (step.passed and step.stop_reason):
            return None
        else:
            failing |= not step.passed
        seen.add(step.name)
    if report.get("status") == "passed" and not (failing or cancelled) and seen == expected.keys() and not report.get("error"):
        return "succeeded"
    if report.get("status") == "failed" and failing:
        return "failed"
    return None


def _withdraw(app, spec, plan, report, trees, **metadata):
    verifier, db = app.verifier, app.db
    expected = {cmd.name: list(cmd.argv) for cmd in plan.commands}
    passed = []
    for data in report.get("steps") or ():
        if not isinstance(data, dict) or data.get("passed") is not True or type(data.get("exit_code")) is not int:
            continue
        try:
            step = StepResult.from_dict(data)
        except (ValidationError, KeyError, TypeError, ValueError, OverflowError):
            continue
        if (step.passed and step.exit_code == 0 and not step.cancelled and not step.cached
                and not step.oom_killed and not step.stop_reason and trees.get(step.name)
                and data.get("argv") == expected.get(step.name)):
            passed.append(dict(data, tree_sha=trees[step.name]))

    owner = uuid.uuid4().hex
    with db.publication_scope(owner) as writer:
        checkpoints = {}
        raw = report.get("resume_checkpoints")
        if not isinstance(raw, dict):
            raw = {}
        for cmd in plan.commands:
            cp = raw.get(cmd.name)
            if not isinstance(cp, dict) or cp.get("cmd_digest") != cmd.cmd_digest:
                continue
            events = cp.get("events_ndjson")
            if not isinstance(events, str) or not events:
                continue
            payload = events.encode()
            if len(payload) > 512 * 1024:
                continue
            checkpoints[cmd.name] = {
                "lane": cmd.name, "cmd_digest": cmd.cmd_digest, "tree_sha": trees.get(cmd.name),
                "env_key": verifier._lane_env_key(spec, plan, cmd),
                "completed_test_files": cp.get("completed_test_files"),
                "remaining_test_files": cp.get("remaining_test_files"),
                "collected_count": cp.get("collected_count"),
                "completed_nodeids_count": cp.get("completed_nodeids_count"),
                "events_cas_sha256": writer.put_bytes(payload).sha256,
            }
        if not passed and not checkpoints:
            return
        digests = [cp["events_cas_sha256"] for cp in checkpoints.values()]
        partial = dict(commit_sha=plan.commit_sha, plan_digest=plan.plan_digest, steps=passed)
        with verifier.staged_external_result(
            plan, outcome="failed", reported_result=partial, error=ELASTIC_WITHDRAW_ERROR,
            resume_checkpoints=checkpoints, **metadata,
        ) as prepared:
            result, now = prepared.result, prepared.timestamp
            # Missing lanes are unfinished, so leave their existing cache entries alone.
            completed = {step.name: trees[step.name] for step in result.steps}
            with db.write() as conn:
                db.transfer_publication(conn, owner, digests)
                verifier.insert_external_result(conn, prepared)
                db.pin_cas(conn, "verification_run", f"{plan.project_id}:{result.run_id}", digests, now=now)
                verifier._record_lane_cache(conn, spec, plan, result, completed, now)


def try_plan(app, spec, plan, cancel, *, operation_id=None, mode="targeted", allow_reuse=True,
             task_id=None, base_sha=None, integration_tree_sha=None):
    """Offer a resolved plan once, falling back locally if no broker accepts or completes it."""
    if spec.project_id != plan.project_id:
        raise ValidationError("external RunSpec project mismatch")
    if mode != "targeted" or plan.executor != "docker_host" or cancel.is_set():
        return None
    endpoints = _endpoints(app.db, spec.project_id)
    if not endpoints:
        return None
    verifier = app.verifier
    fields = {"commit_sha": plan.commit_sha, "plan_digest": plan.plan_digest}
    prior = verifier._latest_ci_row(spec.project_id, **fields)
    if allow_reuse:
        previous, sources = verifier._reuse_from_row(plan, prior)
        if previous:
            return previous if previous.status == "passed" else None
    trees = verifier._lane_tree_shas(spec, plan)
    if allow_reuse and sources and trees:
        # The broker runs whole plans. Prefer the normal incremental executor when
        # a lane can be recovered. Never import arbitrary hits into a merge proof.
        with app.db.read() as conn:
            if lookup_lane_cache(verifier, conn, spec, plan, trees, None, time.time(),
                                 sources=sources, exact_commit_only=bool(integration_tree_sha)):
                return None
    request = plan.to_dict()
    request.pop("source_repo_path", None)
    nonce = uuid.uuid4().hex
    frame = json.dumps(dict(nonce=nonce, plan=request, digest=plan.plan_digest)).encode()
    if len(frame) > _LIMIT:
        return None
    metadata = dict(runner_id="elastic-local-broker", operation_id=operation_id, mode=mode,
                    task_id=task_id, base_sha=base_sha, integration_tree_sha=integration_tree_sha)
    for endpoint in endpoints:
        if cancel.is_set():
            return None
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            try:
                peer.connect(str(endpoint))
                if peer.recv(1) != b"1":
                    continue
            except OSError:
                continue
            if cancel.is_set():
                return None
            try:
                peer.sendall(frame + b"\n")
                reply = _receive(peer, cancel, 120 + sum(c.timeout_seconds for c in plan.commands))
                if not isinstance(reply, dict) or reply.get("nonce") != nonce or cancel.is_set():
                    return None
                report = reply.get("result")
                outcome = _outcome(plan, report)
                if outcome == "withdrawn":
                    _withdraw(app, spec, plan, report, trees, **metadata)
                    return None
                if not outcome:
                    return None
            except (OSError, ValidationError, TypeError, ValueError, KeyError, OverflowError) as exc:
                _LOG.warning("Elastic candidate %s returning to local CI: %s", operation_id, type(exc).__name__)
                return None
            # Only validated owner-broker reports may populate the central lane cache.
            # Stage large evidence before publishing it atomically with these entries.
            with verifier.staged_external_result(
                plan, outcome=outcome, reported_result=report, retry_passed_lanes=allow_reuse, **metadata,
            ) as prepared:
                with app.db.write() as conn:
                    latest = ci_rows(conn, spec.project_id, **fields).fetchone()
                    if cancel.is_set() or (latest and latest["run_id"]) != (prior and prior["run_id"]):
                        return None
                    verifier.insert_external_result(conn, prepared)
                    if allow_reuse or outcome == "failed":
                        verifier._record_lane_cache(conn, spec, plan, prepared.result, trees, prepared.timestamp)
                return prepared.result
    return None


def try_candidate(app, spec, plugin, op, cancel, *, planning=None):
    """Return None to keep ordinary local delivery. Never send the operation or its claim."""
    payload = op.payload
    if (not payload.get("task_id") or payload.get("mode", "targeted") != "targeted"
            or not payload.get("changed_files_verified") or cancel.is_set()
            or spec.config.get("verify", {}).get("executor") != "docker_host"
            or not _endpoints(app.db, spec.project_id)):
        return None
    plan = app.verifier.build_run_spec(
        spec, plugin, aggregate_key=op.aggregate_key, commit_sha=payload["commit_sha"],
        changed_files=tuple(payload.get("changed_files", ())), mode="targeted", planning=planning,
    )
    return try_plan(app, spec, plan, cancel, operation_id=op.operation_id,
                    base_sha=payload.get("authoritative_base_sha"), task_id=payload["task_id"],
                    allow_reuse=bool(payload.get("allow_reuse", True)))
