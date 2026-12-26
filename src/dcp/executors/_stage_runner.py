"""Stage-parallel lane execution with fail-fast sibling cancellation."""

from __future__ import annotations

import subprocess
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ..core.contracts import CheckCommand, StepResult
from ._step_completion import run_step


class StageCancelEvent:
    """Stage-scoped cancel signal bridged to an optional outer cancel_event."""

    def __init__(
        self,
        outer: threading.Event | None = None,
        *,
        fail_fast: bool = False,
        capacity_gate: Any = None,
    ) -> None:
        self._outer = outer
        self._fail_fast = fail_fast
        self._stage = threading.Event()
        self._capacity_gate = capacity_gate

    def trigger_fail_fast(self) -> None:
        if self._fail_fast:
            self.abort()

    def abort(self) -> None:
        if not self._stage.is_set():
            self._stage.set()
            if self._capacity_gate is not None and hasattr(self._capacity_gate, "wake_waiters"):
                self._capacity_gate.wake_waiters()

    def is_set(self) -> bool:
        return self._stage.is_set() or (self._outer is not None and self._outer.is_set())

    def stop_reason(self) -> str:
        if self._outer is not None and self._outer.is_set():
            return "cancelled"
        if self._stage.is_set():
            return "fail_fast"
        return "cancelled"

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._outer is None:
            return self._stage.wait(timeout)
        if timeout is None:
            while not self.is_set():
                if self._stage.wait(0.05):
                    return True
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            if self._stage.wait(min(0.05, remaining)):
                return True
        return True


def trigger_fail_fast(cancel_event: Any) -> None:
    if isinstance(cancel_event, StageCancelEvent):
        cancel_event.trigger_fail_fast()


def abort_stage(cancel_event: Any) -> None:
    if isinstance(cancel_event, StageCancelEvent):
        cancel_event.abort()


def run_cancellable(
    argv: list[str],
    *,
    timeout: float,
    cancel_event: Any,
) -> subprocess.CompletedProcess[str] | None:
    """Run a control subprocess while polling cancel_event, returning None when cancelled."""
    if cancel_event is None:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if cancel_event.is_set():
        return None
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                out, err = proc.communicate(timeout=min(0.2, remaining))
                return subprocess.CompletedProcess(argv, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def cancel_stop_reason(cancel_event: Any) -> str:
    if cancel_event is not None and hasattr(cancel_event, "stop_reason"):
        return str(cancel_event.stop_reason())
    return "cancelled"


def cancelled_step(
    cmd: CheckCommand,
    cancel_event: Any,
    *,
    queue_wait_seconds: float = 0.0,
    tail_excerpt: str = "",
) -> StepResult:
    return StepResult(
        name=cmd.name,
        argv=cmd.argv,
        exit_code=-9,
        duration_seconds=0.0,
        timed_out=False,
        cancelled=True,
        stop_reason=cancel_stop_reason(cancel_event),
        queue_wait_seconds=queue_wait_seconds,
        timeout_seconds=cmd.timeout_seconds,
        tail_excerpt=tail_excerpt,
    )


def format_failure_summary(steps: tuple[StepResult, ...]) -> str:
    failed = [s for s in steps if not s.passed]
    failed.sort(key=lambda s: 1 if s.stop_reason == "fail_fast" else 0)
    return "; ".join(s.failure_summary() for s in failed) or "verification_failed"


def run_stages(
    commands: list[CheckCommand],
    results_by_name: dict[str, StepResult],
    *,
    max_parallel_lanes: int,
    fail_fast: bool,
    cancel_event: threading.Event | None,
    on_step_complete: Callable[[StepResult], None] | None,
    run_lane: Callable[[int, CheckCommand, Any], tuple[StepResult, int]],
    capacity_gate: Any = None,
) -> int:
    bytes_written = 0
    by_stage: dict[int, list[tuple[int, CheckCommand]]] = defaultdict(list)
    for idx, cmd in enumerate(commands):
        by_stage[cmd.stage].append((idx, cmd))

    def _run_checked(idx: int, cmd: CheckCommand, lane_cancel: Any) -> tuple[StepResult, int]:
        try:
            sres, bw = run_lane(idx, cmd, lane_cancel)
        except BaseException:
            abort_stage(lane_cancel)
            raise
        if not sres.passed:
            trigger_fail_fast(lane_cancel)
        return sres, bw

    for stage_num in sorted(by_stage):
        if cancel_event is not None and cancel_event.is_set():
            break
        stage_items = by_stage[stage_num]
        stage_cancel: Any = (
            StageCancelEvent(cancel_event, fail_fast=fail_fast, capacity_gate=capacity_gate)
            if len(stage_items) > 1
            else cancel_event
        )
        workers = min(max_parallel_lanes, len(stage_items))
        stage_failed = False
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(run_step, _run_checked, on_step_complete, idx, cmd, stage_cancel): cmd
                for idx, cmd in stage_items
            }
            try:
                for fut in as_completed(futs):
                    cmd = futs[fut]
                    sres, bw = fut.result()
                    results_by_name[cmd.name] = sres
                    bytes_written += bw
                    if not sres.passed:
                        stage_failed = True
                        trigger_fail_fast(stage_cancel)
            except BaseException:
                abort_stage(stage_cancel)
                raise
        if stage_failed and fail_fast:
            break
    return bytes_written
