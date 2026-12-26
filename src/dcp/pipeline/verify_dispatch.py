"""Execute an immutable verification plan on its host, independently of the control-plane database."""
from __future__ import annotations

import time
from collections.abc import Callable
from copy import copy
from dataclasses import replace

from ..core.contracts import RunSpec, StepResult, VerificationResult
from ..executors import DockerHostExecutor, GitHubActionsExecutor, LocalSandboxExecutor
from ..executors.capacity import CapacityRejected, CapacityUnavailable


def operation_outcome(result, cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        return "cancelled", "cancelled_by_request"
    if result.status == "passed":
        return "succeeded", None
    if result.status == "uncertain":
        return "uncertain", result.error or "verification_uncertain"
    return "failed", result.error or "verification_failed"


def dispatch_run_spec(run_id: str, run_spec: RunSpec, *, executors, repo_slug=None, capacity_gate=None,
                      capacity_priority: int = 0, cancel_event=None, cached_steps=None,
                      shared_venv_dir=None, pin_digests=None,
                      on_step_complete: Callable[[StepResult], None] | None = None):
    """Pin run-local artifacts through a caller-supplied hook, when running on the central host."""
    def stopped(status, reason):
        return VerificationResult(run_id=run_id, project_id=run_spec.project_id,
                                  aggregate_key=run_spec.aggregate_key, commit_sha=run_spec.commit_sha,
                                  executor=run_spec.executor, status=status, steps=(), duration_seconds=0, error=reason)

    executor = executors.get(run_spec.executor)
    if executor is None:
        return stopped("failed", f"unsupported_executor:{run_spec.executor}")
    if cancel_event is not None and cancel_event.is_set():
        return stopped("failed", "cancelled_by_request")
    try:
        if isinstance(executor, (LocalSandboxExecutor, DockerHostExecutor, GitHubActionsExecutor)):
            executor = copy(executor)
            if pin_digests:
                executor.cas = executor.cas.with_publication_pin(lambda digest: pin_digests([digest]))
            if capacity_gate is not None and run_spec.executor in ("docker_host", "local_sandbox"):
                executor.capacity_gate = capacity_gate
        if run_spec.executor == "github_actions":
            return executor.execute(run_id, run_spec, repo_slug=repo_slug, required_workflows=run_spec.required_workflows)

        is_builtin = isinstance(executor, (LocalSandboxExecutor, DockerHostExecutor))

        def invoke(plan, pre):
            kwargs = {"cancel_event": cancel_event}
            if on_step_complete is not None and is_builtin:
                kwargs["on_step_complete"] = on_step_complete
            if capacity_priority and is_builtin:
                kwargs["capacity_priority"] = capacity_priority
            if plan.executor == "local_sandbox" and (cached_steps is not None or shared_venv_dir is not None):
                kwargs["shared_venv_dir"] = shared_venv_dir
            if cached_steps is not None or pre:
                kwargs["precomputed_steps"] = pre
            return executor.execute(run_id, plan, **kwargs)

        result = _execute_stages(run_id, run_spec, cached_steps or {}, invoke, is_builtin, pin_digests)
        if cancel_event is not None and cancel_event.is_set():
            return replace(result, status="failed", error="cancelled_by_request")
        return result
    except (CapacityRejected, CapacityUnavailable) as exc:
        return stopped("failed", f"capacity_rejected: {exc}")
    except Exception as exc:
        return stopped("uncertain", f"{type(exc).__name__}: {exc}")


def _execute_stages(run_id, run_spec, cached_steps, invoke, is_builtin, pin_digests):
    stage_nums = sorted({c.stage for c in run_spec.commands})
    if is_builtin or not run_spec.fail_fast or len(stage_nums) <= 1:
        return invoke(run_spec, cached_steps)

    # Strict stage-by-stage fail-fast enforcement for custom/injected executors
    started = time.monotonic()
    results_by_name: dict[str, StepResult] = dict(cached_steps)
    prep_seconds = 0.0
    bytes_written = 0
    last_evidence: str | None = None
    last_error: str | None = None
    for st in stage_nums:
        stage_cmds = tuple(c for c in run_spec.commands if c.stage == st)
        stage_pre = {c.name: results_by_name[c.name] for c in stage_cmds if c.name in results_by_name}
        if len(stage_pre) == len(stage_cmds):
            continue
        sub_spec = replace(run_spec, commands=stage_cmds)
        stage_res = invoke(sub_spec, stage_pre)
        if pin_digests and (digests := stage_res.all_cas_digests()):
            pin_digests(digests)
        prep_seconds += stage_res.workspace_prep_seconds
        bytes_written += stage_res.workspace_bytes_written
        last_evidence = stage_res.evidence_cas_sha256 or last_evidence
        for s in stage_res.steps:
            results_by_name[s.name] = s
        if stage_res.status == "uncertain":
            return stage_res
        stage_failed = stage_res.status != "passed" or any(
            (c.name not in results_by_name) or (not results_by_name[c.name].passed) for c in stage_cmds
        )
        if stage_failed:
            last_error = stage_res.error
            break

    ordered_steps = tuple(results_by_name[c.name] for c in run_spec.commands if c.name in results_by_name)
    all_passed = (
        bool(ordered_steps)
        and len(ordered_steps) == len(run_spec.commands)
        and all(s.passed for s in ordered_steps)
    )
    status = "passed" if all_passed else "failed"
    err_summary = (
        last_error
        or "; ".join(s.failure_summary() for s in ordered_steps if not s.passed)
        or "verification_failed"
        if status == "failed"
        else None
    )
    return VerificationResult(
        run_id=run_id,
        project_id=run_spec.project_id,
        aggregate_key=run_spec.aggregate_key,
        commit_sha=run_spec.commit_sha,
        executor=run_spec.executor,
        status=status,
        steps=ordered_steps,
        duration_seconds=time.monotonic() - started,
        workspace_prep_seconds=prep_seconds,
        workspace_bytes_written=bytes_written,
        evidence_cas_sha256=last_evidence,
        error=err_summary,
    )
