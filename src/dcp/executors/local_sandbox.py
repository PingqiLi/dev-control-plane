"""Local sandbox executor with stage parallelism, streaming CAS logs, cancel & shared venvs.

Fixes all v2 adversarial findings:
- Executes commands grouped by `cmd.stage` IN PARALLEL via ThreadPoolExecutor.
- Streams stdout/stderr with bounded memory (`cas.put_stream`), eliminating OOM on >16 MiB logs.
- Properly wires `shared_venv_dir` into `VIRTUAL_ENV`, `PATH`, and `PYTHONPATH=<source_dir>/src:<source_dir>`
  so tests always import the checked-out commit rather than stale host editable paths.
- Supports cooperative `cancel_event` and unconditionally kills process groups in `finally`.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Callable

from ..core.cas import ContentStore
from ..core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from ._output import ProcessOutput
from ._step_completion import run_step
from .capacity import CapacityRejected, CapacityUnavailable, acquire_capacity, parse_cpus, parse_memory_mb
from .pytest_events_runtime import PytestEventCapture
from .workspace import WorkspaceManager


def _terminate_pg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    time.sleep(0.15)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class LocalSandboxExecutor:
    """Runs verification lanes in parallel inside a clean worktree with streaming logs."""

    name = "local_sandbox"

    def __init__(
        self,
        workspaces: WorkspaceManager,
        cas: ContentStore,
        *,
        max_parallel_lanes: int = 4,
    ) -> None:
        self.capacity_gate = None
        self.workspaces = workspaces
        self.cas = cas
        self.max_parallel_lanes = max(1, max_parallel_lanes)

    def _run_admitted(self, cmd, *, run_id, source_dir, base_env, cancel_event, capacity_priority=0):
        gate = self.capacity_gate
        if gate is None:
            return self._run_one(
                cmd, run_id=run_id, source_dir=source_dir, base_env=base_env, cancel_event=cancel_event
            )
        lease, waited = acquire_capacity(
            gate, f"local:{uuid.uuid4().hex}", capacity_priority=capacity_priority,
            owner=f"{self.workspaces.owner_id}:{run_id}:{cmd.name}",
            cpu_cores=parse_cpus(cmd.cpus or "1"), memory_mb=parse_memory_mb(cmd.memory or "512m"),
            lease_seconds=cmd.timeout_seconds + 60, cancel_event=cancel_event,
        )
        if lease is None:
            return StepResult(name=cmd.name, argv=cmd.argv, exit_code=-9, duration_seconds=0.0,
                              cancelled=True, stop_reason="cancelled", queue_wait_seconds=waited), 0
        try:
            result, size = self._run_one(
                cmd, run_id=run_id, source_dir=source_dir, base_env=base_env, cancel_event=cancel_event
            )
            return replace(result, queue_wait_seconds=waited), size
        finally:
            gate.release(lease.lease_id, cleanup_verified=True)

    def _run_one(
        self,
        cmd: CheckCommand,
        *,
        run_id: str | None = None,
        source_dir: Path,
        base_env: dict[str, str],
        cancel_event: threading.Event | None,
    ) -> tuple[StepResult, int]:
        cwd = (source_dir / cmd.cwd_rel).resolve()
        if source_dir.resolve() not in (cwd, *cwd.parents):
            raise ValueError(f"command cwd escapes workspace: {cmd.cwd_rel}")
        env = {**base_env, **cmd.env}
        for key in ("HOME", "UV_CACHE_DIR", "XDG_CACHE_HOME"):
            if key in base_env:
                env[key] = base_env[key]
        t0 = time.monotonic()
        timed_out = False
        cancelled = False
        stop_reason: str | None = None

        with ExitStack() as stack:
            # A configured parent chooses the volume, never a shared command workspace.
            if parent := cmd.env.get("TMPDIR"):
                if not Path(parent).is_absolute():
                    raise ValueError("local verification TMPDIR must be an absolute directory")
                private_tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="dcp-check-", dir=parent))
                env.update(TMPDIR=private_tmp, PYTEST_BASETEMP=str(Path(private_tmp) / "pytest"))
            elif "TMPDIR" in base_env:
                env["TMPDIR"] = base_env["TMPDIR"]
            ev_root = (
                self.workspaces.live_events_dir(run_id, cmd.name)
                if run_id and hasattr(self.workspaces, "live_events_dir")
                else None
            )
            ev_cap = stack.enter_context(PytestEventCapture(
                cmd, event_root=ev_root, preserve_on_cancel=self.workspaces.should_preserve_live_events,
            ))
            ev_cap.apply_local_env(env)
            proc = subprocess.Popen(
                list(cmd.argv),
                cwd=str(cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            output = ProcessOutput(self.cas, proc)

            try:
                deadline = time.monotonic() + cmd.timeout_seconds
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        stop_reason = "cancelled"
                        _terminate_pg(proc.pid)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        stop_reason = "timeout"
                        _terminate_pg(proc.pid)
                        break
                    time.sleep(0.05)
                exit_code = proc.wait(timeout=5.0)
                elapsed = time.monotonic() - t0
            finally:
                # Always clean up any orphaned child processes in the process group
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

            out_ref, err_ref, truncated, tail = output.finish()
            if exit_code == 0 and cmd.argv[1:4] == ("-m", "unittest", "discover"):
                counts = re.findall(r"^Ran (\d+) tests? in [\d.]+s$", tail, re.MULTILINE)
                if counts and counts[-1] == "0":
                    exit_code = 5  # No tests collected, including on interpreters that exit zero.
            stopped = timed_out or cancelled
            final_exit_code = -9 if stopped and exit_code == 0 else exit_code
            ev_sha, test_summary, ev_bytes = ev_cap.finalize(
                self.cas,
                exit_code=final_exit_code,
                timed_out=timed_out,
                cancelled=cancelled,
                oom_killed=None,
            )
        bytes_written = (
            (out_ref.stored_bytes if out_ref else 0)
            + (err_ref.stored_bytes if err_ref else 0)
            + ev_bytes
        )
        return (
            StepResult(
                name=cmd.name,
                argv=cmd.argv,
                exit_code=final_exit_code,
                duration_seconds=elapsed,
                timed_out=timed_out,
                cancelled=cancelled,
                stop_reason=stop_reason,
                timeout_seconds=cmd.timeout_seconds,
                truncated=truncated,
                stdout_cas_sha256=out_ref.sha256 if out_ref else None,
                stderr_cas_sha256=err_ref.sha256 if err_ref else None,
                tail_excerpt=tail,
                test_events_cas_sha256=ev_sha,
                test_summary=test_summary,
            ),
            bytes_written,
        )

    def execute(
        self,
        run_id: str,
        spec: RunSpec,
        *,
        shared_venv_dir: Path | None = None,
        cancel_event: threading.Event | None = None,
        precomputed_steps: dict[str, StepResult] | None = None,
        on_step_complete: Callable[[StepResult], None] | None = None,
        capacity_priority: int = 0,
    ) -> VerificationResult:
        if not spec.source_repo_path:
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor=self.name,
                status="uncertain",
                steps=(),
                duration_seconds=0.0,
                error="source_repo_path_missing",
            )

        started = time.monotonic()
        pre = precomputed_steps or {}
        results_by_name: dict[str, StepResult] = dict(pre)
        prep_seconds = 0.0
        bytes_written = 0

        to_run = [c for c in spec.commands if c.name not in results_by_name]
        if to_run:
            try:
                with self.workspaces.ephemeral_checkout(
                    project_id=spec.project_id,
                    source_repo=Path(spec.source_repo_path),
                    commit_sha=spec.commit_sha,
                    shared_cache_key=spec.shared_cache_key,
                ) as ws, tempfile.TemporaryDirectory(prefix="job-", dir=ws.work_dir) as job_dir:
                    prep_seconds = ws.prep_seconds
                    tmp_dir = Path(job_dir) / "tmp"
                    tmp_dir.mkdir()
                    cache_dir = Path(job_dir) / "cache"
                    (cache_dir / "uv").mkdir(parents=True)
                    path_env = os.environ.get("PATH", "/usr/bin:/bin")
                    base_env: dict[str, str] = {
                        "PATH": path_env,
                        "HOME": job_dir,
                        "XDG_CACHE_HOME": str(cache_dir),
                        "UV_CACHE_DIR": str(cache_dir / "uv"),
                        "TMPDIR": str(tmp_dir),
                        "PYTEST_BASETEMP": str(tmp_dir / "pytest"),
                        "PYTHONDONTWRITEBYTECODE": "1",
                        # Always prioritize the checked-out commit's source over host editable installs!
                        "PYTHONPATH": f"{ws.source_dir / 'src'}:{ws.source_dir}",
                    }
                    if ws.shared_cache_dir is not None:
                        base_env["DCP_RO_CACHE"] = str(ws.shared_cache_dir)
                    if shared_venv_dir is not None and shared_venv_dir.is_dir():
                        base_env["VIRTUAL_ENV"] = str(shared_venv_dir)
                        base_env["PATH"] = f"{shared_venv_dir / 'bin'}:{path_env}"

                    by_stage: dict[int, list[CheckCommand]] = defaultdict(list)
                    for c in to_run:
                        by_stage[c.stage].append(c)

                    for stage_num in sorted(by_stage.keys()):
                        stage_cmds = by_stage[stage_num]
                        workers = min(self.max_parallel_lanes, len(stage_cmds))
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            futs = {
                                pool.submit(
                                    run_step, self._run_admitted, on_step_complete,
                                    cmd, run_id=run_id,
                                    source_dir=ws.source_dir,
                                    base_env=base_env,
                                    cancel_event=cancel_event,
                                    capacity_priority=capacity_priority,
                                ): cmd
                                for cmd in stage_cmds
                            }
                            stage_failed = False
                            for fut, cmd in futs.items():
                                sres, bw = fut.result()
                                results_by_name[cmd.name] = sres
                                bytes_written += bw
                                if not sres.passed:
                                    stage_failed = True
                        if stage_failed and spec.fail_fast:
                            break
            except (CapacityRejected, CapacityUnavailable):
                raise
            except Exception as exc:
                ordered = tuple(results_by_name[c.name] for c in spec.commands if c.name in results_by_name)
                return VerificationResult(
                    run_id=run_id,
                    project_id=spec.project_id,
                    aggregate_key=spec.aggregate_key,
                    commit_sha=spec.commit_sha,
                    executor=self.name,
                    status="uncertain",
                    steps=ordered,
                    duration_seconds=time.monotonic() - started,
                    workspace_prep_seconds=prep_seconds,
                    workspace_bytes_written=bytes_written,
                    error=f"{type(exc).__name__}: {exc}",
                )

        ordered_steps = tuple(
            results_by_name[c.name] for c in spec.commands if c.name in results_by_name
        )
        all_passed = bool(ordered_steps) and len(ordered_steps) == len(spec.commands) and all(
            s.passed for s in ordered_steps
        )
        status = "passed" if all_passed else "failed"
        err_summary = (
            "; ".join(s.failure_summary() for s in ordered_steps if not s.passed) or "verification_failed"
            if status == "failed"
            else None
        )
        evidence_ref = self.cas.put_json(
            {
                "run_id": run_id,
                "plan": spec.to_dict(),
                "status": status,
                "error": err_summary,
                "steps": [s.to_dict() for s in ordered_steps],
            }
        )
        bytes_written += evidence_ref.stored_bytes
        return VerificationResult(
            run_id=run_id,
            project_id=spec.project_id,
            aggregate_key=spec.aggregate_key,
            commit_sha=spec.commit_sha,
            executor=self.name,
            status=status,
            steps=ordered_steps,
            duration_seconds=time.monotonic() - started,
            workspace_prep_seconds=prep_seconds,
            workspace_bytes_written=bytes_written,
            evidence_cas_sha256=evidence_ref.sha256,
            error=err_summary,
        )
