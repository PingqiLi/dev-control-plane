"""Preview eligible verification plans outside the writer and atomically claim an exact offer."""
from __future__ import annotations

import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from .scheduled_verify import unchanged_head
from ...core import NotFoundError, ProjectSpec, ValidationError
from ...core.contracts import RunSpec
from ...core.verify_policy import VerificationSkipped, verify_executor


def build_runner_run_spec(
    app,
    spec: ProjectSpec,
    op: Any,
) -> RunSpec | None:
    if op.kind != "verify" or not isinstance(op.payload, dict):
        return None
    p = op.payload
    raw_commit = str(p.get("commit_sha") or "").strip()
    if not raw_commit or raw_commit == "HEAD":
        branch = str(
            p.get("branch")
            or spec.config.get("merge", {}).get("target_branch")
            or spec.default_branch
        )
        repo_path = spec.config.get("verify", {}).get("repo_path")
        resolved_sha: str | None = None
        if repo_path and Path(str(repo_path)).exists():
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--verify", f"refs/heads/{branch}"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                resolved_sha = proc.stdout.strip()
        if not resolved_sha:
            return None
        commit_sha = resolved_sha
    else:
        commit_sha = raw_commit
    plugin = app.plugins.get(spec.adapter)
    return app.verifier.build_run_spec(
        spec,
        plugin,
        aggregate_key=op.aggregate_key,
        commit_sha=commit_sha,
        changed_files=tuple(p.get("changed_files", ())),
        mode=str(p.get("mode", "targeted")),
        targeted_nodeids=tuple(p.get("targeted_nodeids") or ()),
        targeted_lane=p.get("targeted_lane"),
    )


def _preview_snapshot(app, build_plan, project, candidate, supported_executors):
    try:
        plan = build_plan(project.spec, candidate)
    except ValidationError as exc:
        provider = app.plugins.get(project.spec.adapter).verify
        executor = verify_executor(project.spec.config.get("verify", {}),
                                   default=getattr(provider, "default_executor", "local_sandbox"))
        if executor in supported_executors:
            return {"status": "skipped" if isinstance(exc, VerificationSkipped) else "failed", "reason": str(exc)}
    except Exception:
        return None
    else:
        if plan is not None and plan.executor in supported_executors:
            return {"resolved_commit_sha": plan.commit_sha, "run_spec": plan.to_dict(),
                    "plan_digest": plan.plan_digest, "mode": str(candidate.payload.get("mode", "targeted"))}
    return None


def _runner_candidates(app, projects):
    # Give each project two pages before yielding to the next. Retain its cursor
    # so a long prefix of unplannable operations cannot hide later work forever.
    now = time.time()
    ordered = sorted(projects, key=lambda project: app.ops.project_claim_priority(project.spec.project_id))
    pages = deque((project, app.ops.runner_candidates(project.spec.project_id, now=now))
                  for project in ordered if project.state == "active")
    while pages:
        project, candidates = pages.popleft()
        for _ in range(64):
            candidate = next(candidates, None)
            if candidate is None:
                break
            yield project, candidate
        else:
            pages.append((project, candidates))


def claim_runner_work(app, build_plan, *, runner_id, lease_sec, pid_str, allowed_projects,
                      supported_executors, effective_kinds):
    if pid_str is not None:
        try:
            candidate_projects = [app.projects.get(pid_str)]
        except NotFoundError:
            return {"work": None}
    else:
        candidate_projects = [
            p
            for p in app.projects.list()
            if p.state == "active" and (allowed_projects is None or p.spec.project_id in allowed_projects)
        ]

    attempts = 0
    for project, candidate in _runner_candidates(app, candidate_projects):
        snapshot = _preview_snapshot(app, build_plan, project, candidate, supported_executors)
        if snapshot is None:
            continue
        pid = candidate.project_id
        key = (pid, candidate.operation_id, candidate.version, project.updated_at)
        op = app.ops.claim_next(worker_id=runner_id, lease_seconds=lease_sec, kinds=effective_kinds,
                                project_id=pid, attempt_snapshots={key: app.db.cas.put_json(snapshot).sha256})
        if op is not None:
            break
        attempts += 1
        if attempts == 3:
            return {"work": None}
    else:
        return {"work": None}
    spec = project.spec
    if "run_spec" not in snapshot:
        skipped = snapshot["status"] == "skipped"
        settled = app.ops.finish(op.project_id, op.operation_id, op.claim_token,
                                  outcome="succeeded" if skipped else "failed", result=snapshot,
                                  error=None if skipped else snapshot["reason"])
        return {"work": None, "settled": settled.operation_id}
    if skipped := unchanged_head(app.schedules, op, snapshot["resolved_commit_sha"]):
        settled = app.ops.finish(pid, op.operation_id, op.claim_token, outcome="succeeded", result=skipped)
        return {"work": None, "settled": settled.operation_id}
    return {"work": {
        "operation": op.to_dict(), "claim_token": op.claim_token, "project": spec.to_dict(),
        "commit_sha": snapshot["resolved_commit_sha"], "run_spec": snapshot["run_spec"],
        "plan_digest": snapshot["plan_digest"],
    }}
