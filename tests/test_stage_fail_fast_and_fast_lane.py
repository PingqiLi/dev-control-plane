"""Regression tests for same-stage fail_fast cancellation, capacity cancel, and fast-lane workers."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.executors import DockerHostExecutor, HostBudget, HostCapacityGate, LocalSandboxExecutor, WorkspaceManager
from dcp.pipeline.verify_dispatch import dispatch_run_spec, operation_outcome
from dcp.server import ControlPlaneApp, WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app
from test_verify_cache_and_runner import _init_repo


def _wait_until(predicate, *, timeout: float = 5.0, step: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met before timeout")
        time.sleep(step)


def test_local_sandbox_same_stage_fail_fast_cancels_sibling_and_keeps_lane_cache_clean(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        app = ControlPlaneApp(db)
        spec = ProjectSpec.from_dict({"id": "demo"})
        app.projects.register(spec)

        slow_started = tmp_path / "slow_started"
        slow_code = (
            "from pathlib import Path; import time; "
            f"Path({str(slow_started)!r}).touch(); time.sleep(30)"
        )
        fail_code = (
            "from pathlib import Path; import sys, time; "
            f"p = Path({str(slow_started)!r}); "
            "deadline = time.monotonic() + 10\n"
            "while not p.exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
            "raise SystemExit(1)"
        )
        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:FF-1",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("shard-slow", (sys.executable, "-c", slow_code), stage=0, input_paths=("frontend",)),
                CheckCommand("shard-fail", (sys.executable, "-c", fail_code), stage=0, input_paths=("backend",)),
                CheckCommand("stage1-downstream", ("true",), stage=1, input_paths=("backend",)),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )

        outer_cancel = threading.Event()
        t0 = time.monotonic()
        result = app.verifier.execute_spec(spec, plan, cancel_event=outer_cancel)
        elapsed = time.monotonic() - t0

        assert elapsed < 5.0, f"sibling lane was not cancelled quickly ({elapsed:.2f}s)"
        assert not outer_cancel.is_set()
        assert result.status == "failed"
        assert operation_outcome(result, outer_cancel) == ("failed", result.error)
        assert result.error is not None
        assert result.error.startswith("failed:shard-fail(")
        assert "cancelled_by_request" not in result.error

        by_name = {s.name: s for s in result.steps}
        assert set(by_name) == {"shard-slow", "shard-fail"}
        assert by_name["shard-fail"].exit_code == 1
        assert by_name["shard-fail"].cancelled is False
        assert by_name["shard-fail"].stop_reason is None

        assert by_name["shard-slow"].cancelled is True
        assert by_name["shard-slow"].stop_reason == "fail_fast"
        assert by_name["shard-slow"].passed is False
        assert by_name["shard-slow"].duration_seconds < 5.0

        with db.read() as conn:
            cached = conn.execute("SELECT lane_name FROM lane_cache").fetchall()
        assert cached == []
    finally:
        db.close()


def test_local_sandbox_fail_fast_false_lets_sibling_finish(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        executor = LocalSandboxExecutor(ws, db.cas, max_parallel_lanes=2)
        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:FF-0",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("fast-fail", (sys.executable, "-c", "raise SystemExit(1)"), stage=0),
                CheckCommand("sibling-ok", (sys.executable, "-c", "import time; time.sleep(0.15)"), stage=0),
            ),
            source_repo_path=str(repo),
            fail_fast=False,
        )
        res = executor.execute("vr-no-ff", plan)
        by_name = {s.name: s for s in res.steps}
        assert res.status == "failed"
        assert by_name["fast-fail"].exit_code == 1
        assert by_name["sibling-ok"].passed is True
        assert by_name["sibling-ok"].cancelled is False
    finally:
        db.close()


def test_local_sandbox_single_worker_fail_fast_skips_queued_sibling_before_callback(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        executor = LocalSandboxExecutor(ws, db.cas, max_parallel_lanes=1)
        lane2_ran = tmp_path / "lane2_ran"
        callback_order: list[tuple[str, bool]] = []

        def slow_callback(step) -> None:
            callback_order.append((step.name, step.passed))
            if step.name == "lane-1":
                time.sleep(0.1)

        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:FF-SOLO",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("lane-1", (sys.executable, "-c", "raise SystemExit(1)"), stage=0),
                CheckCommand(
                    "lane-2",
                    (sys.executable, "-c", f"from pathlib import Path; Path({str(lane2_ran)!r}).touch()"),
                    stage=0,
                ),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )
        res = executor.execute("vr-solo-ff", plan, on_step_complete=slow_callback)
        by_name = {s.name: s for s in res.steps}
        assert res.status == "failed"
        assert by_name["lane-1"].exit_code == 1
        assert by_name["lane-2"].cancelled is True
        assert by_name["lane-2"].stop_reason == "fail_fast"
        assert not lane2_ran.exists(), "queued sibling started before fail_fast took effect"
        assert callback_order[0] == ("lane-1", False)
    finally:
        db.close()


def test_run_stages_exception_cancels_sibling_and_preserves_prior_stage_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        executor = LocalSandboxExecutor(ws, db.cas, max_parallel_lanes=2)
        slow_started = tmp_path / "exc_slow_started"
        real_run_one = executor._run_one

        def run_with_boom(cmd, **kwargs):
            if cmd.name == "stage1-boom":
                _wait_until(lambda: slow_started.exists(), timeout=5.0)
                raise RuntimeError("injected lane crash")
            return real_run_one(cmd, **kwargs)

        monkeypatch.setattr(executor, "_run_one", run_with_boom)
        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:EXC-PRESERVE",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("stage0-ok", ("true",), stage=0),
                CheckCommand(
                    "stage1-slow",
                    (
                        sys.executable,
                        "-c",
                        f"from pathlib import Path; import time; Path({str(slow_started)!r}).touch(); time.sleep(30)",
                    ),
                    stage=1,
                ),
                CheckCommand("stage1-boom", ("true",), stage=1),
            ),
            source_repo_path=str(repo),
            fail_fast=False,
        )
        t0 = time.monotonic()
        res = executor.execute("vr-exc", plan)
        elapsed = time.monotonic() - t0
        assert elapsed < 4.0, f"sibling was not cancelled on exception ({elapsed:.2f}s)"
        assert res.status == "uncertain"
        assert "injected lane crash" in (res.error or "")
        assert [s.name for s in res.steps] == ["stage0-ok"]
        assert res.steps[0].passed is True
    finally:
        db.close()


def test_capacity_gate_cancel_exits_promptly_under_default_poll_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=1.0, max_memory_mb=1024))
    holder = gate.acquire("holder", owner="busy", cpu_cores=1.0, memory_mb=1024)
    cancel = threading.Event()
    box: dict[str, object] = {}
    usage_calls = 0
    timeouts: list[float] = []
    real_usage = gate._active_usage
    real_wait = gate._wait_cond.wait

    def count_usage(*args, **kwargs):
        nonlocal usage_calls
        usage_calls += 1
        return real_usage(*args, **kwargs)

    def record_wait(timeout=None):
        if timeout is not None:
            timeouts.append(timeout)
        return real_wait(timeout)

    monkeypatch.setattr(gate, "_active_usage", count_usage)
    monkeypatch.setattr(gate._wait_cond, "wait", record_wait)

    def _wait() -> None:
        box["res"] = gate.acquire_blocking(
            "waiter", owner="w", cpu_cores=1.0, memory_mb=512, cancel_event=cancel
        )

    th = threading.Thread(target=_wait, daemon=True)
    th.start()
    _wait_until(lambda: len(gate._waiters) == 1 and len(timeouts) >= 1)
    # Wait past one 0.2s cancel slice: SQLite must NOT be re-queried before the 2.0s poll_interval.
    time.sleep(0.28)
    assert len(timeouts) >= 2 and all(0 < t <= 0.2 for t in timeouts)
    assert usage_calls == 1, f"expected single SQLite usage query before poll_interval, got {usage_calls}"

    t0 = time.monotonic()
    cancel.set()
    th.join(timeout=1.0)
    elapsed = time.monotonic() - t0

    assert not th.is_alive(), "waiter stayed blocked past default poll interval"
    assert elapsed < 0.4, f"cancel wake took {elapsed:.3f}s"
    assert box["res"][0] is None
    assert len(gate._waiters) == 0
    assert gate.summary()["active_leases"] == 1
    gate.release(holder.lease_id, cleanup_verified=True)
    assert gate.summary()["active_leases"] == 0

    # Pre-cancelled over-budget request returns (None, 0.0) instead of raising CapacityRejected.
    pre_cancelled = threading.Event()
    pre_cancelled.set()
    assert gate.acquire_blocking(
        "oversized", owner="w", cpu_cores=99.0, memory_mb=999999, cancel_event=pre_cancelled
    ) == (None, 0.0)


def test_exception_aborts_before_lease_release_preventing_capacity_queued_sibling_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=1.0, max_memory_mb=1024))
        executor = LocalSandboxExecutor(ws, db.cas, max_parallel_lanes=2)
        executor.capacity_gate = gate

        started: list[str] = []
        real_run_one = executor._run_one

        def run_with_crash(cmd, **kwargs):
            started.append(cmd.name)
            if len(started) == 1:
                _wait_until(lambda: len(gate._waiters) == 1, timeout=5.0)
                raise RuntimeError("boom while holding capacity")
            return real_run_one(cmd, **kwargs)

        monkeypatch.setattr(executor, "_run_one", run_with_crash)
        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:EXC-CAP",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("lane-1", ("true",), stage=0, cpus="1", memory="512m"),
                CheckCommand("lane-2", ("true",), stage=0, cpus="1", memory="512m"),
            ),
            source_repo_path=str(repo),
            fail_fast=False,
        )
        res = executor.execute("vr-exc-cap", plan)
        assert res.status == "uncertain"
        assert "boom while holding capacity" in (res.error or "")
        assert len(started) == 1, f"queued sibling stole freed lease after crash: {started}"
        assert len(gate._waiters) == 0
        assert gate.summary()["active_leases"] == 0
    finally:
        db.close()


def test_local_sandbox_fail_fast_cancels_capacity_queued_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=1.0, max_memory_mb=1024))
        executor = LocalSandboxExecutor(ws, db.cas, max_parallel_lanes=2)
        executor.capacity_gate = gate

        real_acquire = gate.acquire_blocking
        lane1_acquired = threading.Event()

        def ordered_acquire(lease_id, *, owner="", **kwargs):
            if owner.endswith(":lane-queued"):
                assert lane1_acquired.wait(timeout=5.0)
            res = real_acquire(lease_id, owner=owner, **kwargs)
            if owner.endswith(":lane-running") and res[0] is not None:
                lane1_acquired.set()
            return res

        monkeypatch.setattr(gate, "acquire_blocking", ordered_acquire)

        lane2_ran = tmp_path / "lane2_ran"
        fail_gate = tmp_path / "release_fail"
        lane1_code = (
            "from pathlib import Path; import time; "
            f"p = Path({str(fail_gate)!r}); "
            "deadline = time.monotonic() + 10\n"
            "while not p.exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
            "raise SystemExit(1)"
        )
        lane2_code = f"from pathlib import Path; Path({str(lane2_ran)!r}).touch()"

        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:CAP-FF",
            commit_sha=head,
            executor="local_sandbox",
            commands=(
                CheckCommand("lane-running", (sys.executable, "-c", lane1_code), stage=0, cpus="1", memory="512m"),
                CheckCommand("lane-queued", (sys.executable, "-c", lane2_code), stage=0, cpus="1", memory="512m"),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )

        box: dict[str, object] = {}

        def _exec() -> None:
            box["res"] = executor.execute("vr-cap-ff", plan)

        th = threading.Thread(target=_exec, daemon=True)
        th.start()
        _wait_until(lambda: gate.summary()["active_leases"] == 1 and len(gate._waiters) == 1)

        t0 = time.monotonic()
        fail_gate.touch()
        th.join(timeout=3.0)
        elapsed = time.monotonic() - t0

        assert not th.is_alive()
        assert elapsed < 1.5
        res = box["res"]
        by_name = {s.name: s for s in res.steps}
        assert res.status == "failed"
        assert by_name["lane-running"].exit_code == 1
        assert by_name["lane-queued"].cancelled is True
        assert by_name["lane-queued"].stop_reason == "fail_fast"
        assert not lane2_ran.exists()
        assert len(gate._waiters) == 0
        assert gate.summary()["active_leases"] == 0
    finally:
        db.close()


class _FakeDockerProc:
    def __init__(
        self,
        *,
        exit_code: int | None,
        gate_event: threading.Event | None = None,
        stdout_text: str = "",
        stderr_text: str = "",
    ) -> None:
        self._exit_code = exit_code
        self._gate = gate_event
        self._killed = threading.Event()
        self._stdout_text = stdout_text
        self._stderr_text = stderr_text
        self.stdout = io.BytesIO(stdout_text.encode())
        self.stderr = io.BytesIO(stderr_text.encode())

    @property
    def returncode(self) -> int | None:
        return self.poll()

    def poll(self) -> int | None:
        if self._killed.is_set():
            return -9
        if self._gate is not None and not self._gate.is_set():
            return None
        return self._exit_code

    def terminate(self) -> None:
        self._killed.set()
        if self._gate is not None:
            self._gate.set()

    def kill(self) -> None:
        self._killed.set()
        if self._gate is not None:
            self._gate.set()

    def wait(self, timeout: float | None = None) -> int:
        if self._killed.is_set():
            return -9
        if self._gate is not None:
            self._gate.wait(timeout=timeout)
        return -9 if self._killed.is_set() else int(self._exit_code or 0)

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if not self._killed.is_set() and self._gate is not None:
            if not self._gate.wait(timeout=timeout):
                raise subprocess.TimeoutExpired("docker", timeout or 0)
        return self._stdout_text, self._stderr_text


def test_docker_host_fail_fast_kills_sibling_and_distinguishes_outer_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=4.0, max_memory_mb=16384))
        executor = DockerHostExecutor(ws, db.cas, max_parallel_lanes=2, capacity_gate=gate)

        slow_started = threading.Event()
        killed_containers: list[str] = []
        removed_containers: list[str] = []

        real_popen = subprocess.Popen
        real_run = subprocess.run

        def fake_popen(argv, *args, **kwargs):
            if not argv or argv[0] != "docker":
                return real_popen(argv, *args, **kwargs)
            lane = next(a.split("=", 1)[1] for a in argv if a.startswith("dcp.lane="))
            if lane == "shard-slow":
                slow_started.set()
                return _FakeDockerProc(exit_code=0, gate_event=threading.Event())
            assert slow_started.wait(timeout=3.0)
            return _FakeDockerProc(exit_code=1)

        def fake_run(argv, **kwargs):
            if not argv or argv[0] != "docker":
                return real_run(argv, **kwargs)
            if len(argv) >= 3 and argv[1] == "kill":
                killed_containers.append(argv[2])
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if len(argv) >= 4 and argv[1] == "rm":
                removed_containers.append(argv[3])
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if len(argv) >= 3 and argv[1] == "inspect":
                return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("dcp.executors.docker_host.subprocess.Popen", fake_popen)
        monkeypatch.setattr("dcp.executors.docker_host.subprocess.run", fake_run)

        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:DK-FF",
            commit_sha=head,
            executor="docker_host",
            commands=(
                CheckCommand("shard-slow", ("pytest", "a"), stage=0, cpus="1.0", memory="1g"),
                CheckCommand("shard-fail", ("pytest", "b"), stage=0, cpus="1.0", memory="1g"),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )
        outer_cancel = threading.Event()
        res = dispatch_run_spec(
            "vr-dk-ff", plan, executors={"docker_host": executor}, cancel_event=outer_cancel
        )
        by_name = {s.name: s for s in res.steps}
        assert res.status == "failed"
        assert res.error and res.error.startswith("failed:shard-fail(")
        assert "cancelled_by_request" not in res.error
        assert operation_outcome(res, outer_cancel) == ("failed", res.error)
        assert by_name["shard-fail"].exit_code == 1
        assert by_name["shard-slow"].cancelled is True
        assert by_name["shard-slow"].stop_reason == "fail_fast"
        assert len(killed_containers) == 1
        assert len(removed_containers) == 2
        assert gate.summary()["active_leases"] == 0
        assert gate.summary()["unclean_releases"] == 0

        # Outer cancel must still be reported as cancelled_by_request (not fail_fast).
        both_started = threading.Barrier(2, timeout=3.0)

        def fake_popen_outer(argv, *args, **kwargs):
            if not argv or argv[0] != "docker":
                return real_popen(argv, *args, **kwargs)
            both_started.wait()
            return _FakeDockerProc(exit_code=0, gate_event=threading.Event())

        monkeypatch.setattr("dcp.executors.docker_host.subprocess.Popen", fake_popen_outer)
        outer2 = threading.Event()

        def _trigger_outer() -> None:
            time.sleep(0.08)
            outer2.set()

        threading.Thread(target=_trigger_outer, daemon=True).start()
        res2 = dispatch_run_spec(
            "vr-dk-outer", plan, executors={"docker_host": executor}, cancel_event=outer2
        )
        assert res2.status == "failed" and res2.error == "cancelled_by_request"
        assert operation_outcome(res2, outer2) == ("cancelled", "cancelled_by_request")
        assert all(s.stop_reason == "cancelled" for s in res2.steps)
        assert gate.summary()["active_leases"] == 0
    finally:
        db.close()


def test_docker_host_fail_fast_cancels_capacity_queued_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=1.0, max_memory_mb=1024))
        executor = DockerHostExecutor(ws, db.cas, max_parallel_lanes=2, capacity_gate=gate)
        spawned: list[str] = []

        real_popen = subprocess.Popen
        real_run = subprocess.run

        def fake_popen(argv, *args, **kwargs):
            if not argv or argv[0] != "docker":
                return real_popen(argv, *args, **kwargs)
            lane = next(a.split("=", 1)[1] for a in argv if a.startswith("dcp.lane="))
            spawned.append(lane)
            _wait_until(lambda: len(gate._waiters) == 1)
            return _FakeDockerProc(exit_code=1)

        def fake_run(argv, **kwargs):
            if not argv or argv[0] != "docker":
                return real_run(argv, **kwargs)
            if len(argv) >= 3 and argv[1] == "inspect":
                return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("dcp.executors.docker_host.subprocess.Popen", fake_popen)
        monkeypatch.setattr("dcp.executors.docker_host.subprocess.run", fake_run)

        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:DK-CAP",
            commit_sha=head,
            executor="docker_host",
            commands=(
                CheckCommand("lane-a", ("pytest", "a"), stage=0, cpus="1.0", memory="1024m"),
                CheckCommand("lane-b", ("pytest", "b"), stage=0, cpus="1.0", memory="1024m"),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )
        t0 = time.monotonic()
        res = executor.execute("vr-dk-cap", plan)
        assert time.monotonic() - t0 < 1.5
        assert len(spawned) == 1
        by_name = {s.name: s for s in res.steps}
        queued_name = "lane-b" if spawned[0] == "lane-a" else "lane-a"
        assert by_name[spawned[0]].exit_code == 1
        assert by_name[queued_name].cancelled is True
        assert by_name[queued_name].stop_reason == "fail_fast"
        assert len(gate._waiters) == 0
        assert gate.summary()["active_leases"] == 0
    finally:
        db.close()


def test_docker_host_fail_fast_cancels_pg_sidecar_readiness_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    try:
        ws = WorkspaceManager(tmp_path / "ws")
        gate = HostCapacityGate(tmp_path / "cap.db", HostBudget("h", max_cpu_cores=8.0, max_memory_mb=16384))
        executor = DockerHostExecutor(ws, db.cas, max_parallel_lanes=2, capacity_gate=gate)

        pg_polling = threading.Event()
        removed_containers: list[str] = []
        spawned_test_lanes: list[str] = []
        real_popen = subprocess.Popen
        real_run = subprocess.run

        def fake_popen(argv, *args, **kwargs):
            if not argv or argv[0] != "docker":
                return real_popen(argv, *args, **kwargs)
            if len(argv) >= 3 and argv[1] == "run" and "-d" in argv:
                return _FakeDockerProc(exit_code=0, stdout_text="pg-cid\n")
            if len(argv) >= 4 and argv[1] == "exec" and argv[3] == "pg_isready":
                pg_polling.set()
                return _FakeDockerProc(exit_code=1, gate_event=threading.Event(), stderr_text="not ready")
            if len(argv) >= 3 and argv[1] == "inspect":
                return _FakeDockerProc(exit_code=0, stdout_text="false\n")
            lane = next(a.split("=", 1)[1] for a in argv if a.startswith("dcp.lane="))
            spawned_test_lanes.append(lane)
            assert pg_polling.wait(timeout=3.0)
            return _FakeDockerProc(exit_code=1)

        def fake_run(argv, **kwargs):
            if not argv or argv[0] != "docker":
                return real_run(argv, **kwargs)
            if len(argv) >= 4 and argv[1] == "rm":
                removed_containers.append(argv[3])
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if len(argv) >= 3 and argv[1] == "inspect":
                return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("dcp.executors.docker_host.subprocess.Popen", fake_popen)
        monkeypatch.setattr("dcp.executors.docker_host.subprocess.run", fake_run)

        plan = RunSpec(
            project_id="demo",
            aggregate_key="task:DK-PG-FF",
            commit_sha=head,
            executor="docker_host",
            commands=(
                CheckCommand(
                    "shard-pg", ("pytest", "integ"), stage=0, needs_postgres=True, cpus="1.0", memory="1g",
                    pg_cpus="1.0", pg_memory="1g",
                ),
                CheckCommand("shard-fail", ("pytest", "unit"), stage=0, cpus="1.0", memory="1g"),
            ),
            source_repo_path=str(repo),
            fail_fast=True,
        )
        t0 = time.monotonic()
        res = executor.execute("vr-dk-pg-ff", plan)
        elapsed = time.monotonic() - t0

        assert elapsed < 2.0, f"PG sidecar readiness did not abort promptly ({elapsed:.2f}s)"
        by_name = {s.name: s for s in res.steps}
        assert res.status == "failed"
        assert by_name["shard-fail"].exit_code == 1
        assert by_name["shard-pg"].cancelled is True
        assert by_name["shard-pg"].stop_reason == "fail_fast"
        assert spawned_test_lanes == ["shard-fail"]
        assert any("pg" in name for name in removed_containers)
        assert gate.summary()["active_leases"] == 0
        assert gate.summary()["unclean_releases"] == 0
    finally:
        db.close()


def test_run_cancellable_drains_large_stderr_without_pipe_deadlock() -> None:
    from dcp.executors._stage_runner import run_cancellable

    cancel = threading.Event()
    res = run_cancellable(
        [sys.executable, "-c", "import sys; sys.stderr.write('x' * (1024 * 1024))"],
        timeout=5.0,
        cancel_event=cancel,
    )
    assert res is not None
    assert res.returncode == 0
    assert len(res.stderr) == 1024 * 1024


def test_run_cancellable_timeout_does_not_hang_on_grandchild_inheriting_pipes() -> None:
    from dcp.executors._stage_runner import run_cancellable

    script = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)']); "
        "time.sleep(3)"
    )
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_cancellable([sys.executable, "-c", script], timeout=0.25, cancel_event=threading.Event())
    elapsed = time.monotonic() - t0
    assert elapsed < 1.2, f"timeout waited on grandchild pipe ({elapsed:.2f}s)"


def test_run_cancellable_partial_utf8_on_cancel_and_timeout_does_not_decode_error(tmp_path: Path) -> None:
    from dcp.executors._stage_runner import run_cancellable

    marker = tmp_path / "partial_written"
    script = (
        "from pathlib import Path; import sys, time; "
        "sys.stdout.buffer.write(b'\\xe4'); sys.stdout.buffer.flush(); "
        f"Path({str(marker)!r}).touch(); time.sleep(10)"
    )

    cancel = threading.Event()

    def _cancel_when_written() -> None:
        _wait_until(lambda: marker.exists(), timeout=5.0)
        cancel.set()

    th = threading.Thread(target=_cancel_when_written, daemon=True)
    th.start()
    assert run_cancellable([sys.executable, "-c", script], timeout=5.0, cancel_event=cancel) is None
    th.join(timeout=2.0)

    marker.unlink()
    with pytest.raises(subprocess.TimeoutExpired):
        run_cancellable([sys.executable, "-c", script], timeout=0.3, cancel_event=threading.Event())


def test_claim_next_lightweight_filter_cas_legacy_locks_fairness_and_query_plan(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    try:
        app = ControlPlaneApp(db)
        app.projects.register(ProjectSpec.from_dict({"id": "alpha"}))
        app.projects.register(ProjectSpec.from_dict({"id": "beta"}))

        # Heavy ops must never be claimed by lightweight_only=True.
        app.ops.submit(
            project_id="alpha", operation_id="heavy-verify", aggregate_key="task:V1",
            kind="verify", payload={"commit_sha": "a" * 40}, authority={}, now=10.0,
        )
        app.ops.submit(
            project_id="alpha", operation_id="heavy-deliver", aggregate_key="task:D1",
            kind="deliver", payload={"commit_sha": "a" * 40, "skip_ci_attestation": None}, authority={}, now=11.0,
        )
        app.ops.submit(
            project_id="alpha", operation_id="unauth-skip", aggregate_key="task:D2",
            kind="deliver", payload={"commit_sha": "a" * 40, "skip_ci_attestation": {"authorized": False}},
            authority={}, now=12.0,
        )
        assert app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=20.0) is None

        # Large (>2 KiB) CAS-offloaded skip_ci deliver gets authority.fast_lane=True at submit time.
        big_skip, _ = app.ops.submit(
            project_id="alpha",
            operation_id="cas-skip-deliver",
            aggregate_key="task:FAST-CAS",
            kind="deliver",
            payload={
                "commit_sha": "b" * 40,
                "changed_files": [f"docs/file_{i}.md" for i in range(180)],
                "skip_ci_attestation": {"authorized": True, "commit_sha": "b" * 40, "reason": "docs"},
            },
            authority={"principal": "dev"},
            now=13.0,
        )
        assert big_skip.authority.get("fast_lane") is True
        with db.read() as conn:
            raw_row = conn.execute(
                "SELECT payload_inline, payload_cas_sha256 FROM operations WHERE operation_id='cas-skip-deliver'"
            ).fetchone()
            assert raw_row["payload_inline"] is None and raw_row["payload_cas_sha256"] is not None

        # Legacy inline skip_ci row without authority.fast_lane remains claimable.
        app.ops.submit(
            project_id="beta",
            operation_id="legacy-skip-deliver",
            aggregate_key="task:FAST-LEG",
            kind="deliver",
            payload={
                "commit_sha": "c" * 40,
                "skip_ci_attestation": {"authorized": True, "commit_sha": "c" * 40, "reason": "legacy"},
            },
            authority={"principal": "dev"},
            now=14.0,
        )
        with db.write() as conn:
            conn.execute(
                "UPDATE operations SET authority_json = json_remove(authority_json, '$.fast_lane') "
                "WHERE operation_id = 'legacy-skip-deliver'"
            )
        app.ops.submit(
            project_id="alpha",
            operation_id="alpha-patrol",
            aggregate_key="patrol:alpha",
            kind="patrol",
            payload={},
            authority={},
            now=15.0,
        )

        # Cross-project fairness: alpha -> beta -> alpha.
        c1 = app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=30.0)
        c2 = app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=31.0)
        c3 = app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=32.0)
        assert [c.operation_id for c in (c1, c2, c3)] == [
            "cas-skip-deliver",
            "legacy-skip-deliver",
            "alpha-patrol",
        ]
        assert app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=33.0) is None

        # Lightweight claims on alpha must NOT depress alpha's normal-queue fairness against beta.
        app.ops.submit(
            project_id="beta", operation_id="beta-verify", aggregate_key="task:BV1",
            kind="verify", payload={"commit_sha": "9" * 40}, authority={}, now=10.5,
        )
        assert app.ops.project_claim_priority("alpha", lightweight_only=False) == 0.0
        assert app.ops.project_claim_priority("alpha", lightweight_only=True) == 32.0
        normal_first = app.ops.claim_next(worker_id="worker-0", now=34.0)
        assert normal_first is not None and normal_first.operation_id == "heavy-verify"

        # Mutual exclusion on lock_key and aggregate_key with running heavy ops.
        app.ops.submit(
            project_id="alpha", operation_id="heavy-locked", aggregate_key="task:LOCKED",
            lock_key="branch:main", kind="deliver", payload={"commit_sha": "d" * 40}, authority={}, now=40.0,
        )
        held = app.ops.claim_next(worker_id="worker-0", project_id="alpha", operation_id="heavy-locked", now=41.0)
        assert held is not None

        app.ops.submit(
            project_id="alpha", operation_id="light-same-lock", aggregate_key="task:OTHER-1",
            lock_key="branch:main", kind="deliver",
            payload={
                "commit_sha": "e" * 40,
                "skip_ci_attestation": {"authorized": True, "commit_sha": "e" * 40, "reason": "docs"},
            },
            authority={}, now=42.0,
        )
        app.ops.submit(
            project_id="alpha", operation_id="light-same-agg", aggregate_key="task:LOCKED",
            lock_key=None, kind="deliver",
            payload={
                "commit_sha": "f" * 40,
                "skip_ci_attestation": {"authorized": True, "commit_sha": "f" * 40, "reason": "docs"},
            },
            authority={}, now=43.0,
        )
        assert app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=44.0) is None

        app.ops.finish("alpha", held.operation_id, held.claim_token, outcome="succeeded", result={}, now=45.0)
        u1 = app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=46.0)
        u2 = app.ops.claim_next(worker_id="fast-lane-0", lightweight_only=True, now=47.0)
        assert {u1.operation_id, u2.operation_id} == {"light-same-lock", "light-same-agg"}

        # Query plan must continue using idx_ops_local_queue with no TEMP B-TREE.
        with db.read() as conn:
            plan_rows = conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT o.*, p.updated_at AS project_updated_at FROM operations o "
                "CROSS JOIN projects p ON o.project_id=p.project_id "
                f"WHERE p.state='active' AND {app.ops._RUNNABLE} AND o.project_id=?{app.ops._LIGHTWEIGHT_FILTER} "
                "ORDER BY o.created_at, o.operation_id LIMIT 1",
                (50.0, "alpha"),
            ).fetchall()
        plan_text = "\n".join(str(r["detail"]) for r in plan_rows)
        assert "idx_ops_local_queue" in plan_text and "TEMP B-TREE" not in plan_text, plan_text
    finally:
        db.close()


def test_worker_pool_fast_lane_bypasses_saturated_heavy_workers_and_respects_locks(tmp_path: Path) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"src/a.py": "a = 0\n", "docs/note.md": "v0\n"}, "seed")
    release_heavy = tmp_path / "release_heavy"
    heavy_started = tmp_path / "heavy_started"
    heavy_script = (
        "from pathlib import Path; import time, uuid; "
        f"Path({str(heavy_started)!r}).mkdir(exist_ok=True); "
        f"(Path({str(heavy_started)!r}) / uuid.uuid4().hex).touch(); "
        f"rel = Path({str(release_heavy)!r}); "
        "deadline = time.monotonic() + 20\n"
        "while not rel.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
        "assert rel.exists()"
    )
    app = _setup_app(
        tmp_path,
        bare,
        extra_cfg={
            "merge": {"allow_authorized_skip_ci": True},
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(bare),
                "commands": [{"name": "slow-ci", "cmd": [sys.executable, "-c", heavy_script]}],
            },
        },
    )
    try:
        # concurrency=1 must NOT launch a fast-lane thread.
        solo = WorkerPool(app, concurrency=1, poll_interval=0.02)
        solo.start()
        try:
            assert all(t.name != "dcp-fast-lane" for t in solo._threads)
        finally:
            solo.stop(timeout=2.0)

        # Fresh lifecycle for concurrency=2 pool.
        db_path = app.db.path
        app.db.close()
        app = ControlPlaneApp(StateDB(db_path))

        head_a = _push_branch_commit(work, base, "heavy-a", {"src/a.py": "a = 1\n"}, "heavy a")
        head_b = _push_branch_commit(work, base, "heavy-b", {"src/b.py": "b = 1\n"}, "heavy b")
        head_fast = _push_branch_commit(work, base, "fast-docs", {"docs/note.md": "v1\n"}, "docs hotfix")

        app.tasks.add_task("demo", TaskSpec("FAST-1", "Fast docs hotfix", owned_paths=("docs/note.md",)))
        fast_claim = app.tasks.claim_task("demo", "FAST-1", owner_thread="dev", harness="codex")

        # Saturate both normal workers with heavy verify ops (one holding lock_key='res:shared').
        app.ops.submit(
            project_id="demo", operation_id="heavy-1", aggregate_key="task:H1",
            lock_key="res:shared", kind="verify",
            payload={"commit_sha": head_a, "changed_files": ["src/a.py"], "mode": "targeted", "allow_reuse": False},
            authority={"principal": "dev"},
        )
        app.ops.submit(
            project_id="demo", operation_id="heavy-2", aggregate_key="task:H2",
            kind="verify",
            payload={"commit_sha": head_b, "changed_files": ["src/b.py"], "mode": "targeted", "allow_reuse": False},
            authority={"principal": "dev"},
        )

        pool = WorkerPool(app, concurrency=2, poll_interval=0.02, maintenance_tick_seconds=60.0)
        pool.start()
        try:
            assert any(t.name == "dcp-fast-lane" for t in pool._threads)
            _wait_until(
                lambda: heavy_started.is_dir() and len(list(heavy_started.iterdir())) == 2,
                timeout=8.0,
            )
            assert app.ops.get("demo", "heavy-1").state == "running"
            assert app.ops.get("demo", "heavy-2").state == "running"

            # Submit a conflicting lightweight op sharing heavy-1's lock_key AND a non-conflicting skip_ci land.
            app.ops.submit(
                project_id="demo", operation_id="light-locked", aggregate_key="task:LL1",
                lock_key="res:shared", kind="flush_wakes", payload={}, authority={},
            )
            land_reply = _land(app, fast_claim, head_fast, skip_ci_reason="urgent docs hotfix")
            assert land_reply.status == 202, land_reply.body
            fast_op_id = land_reply.body["operation"]["operation_id"]

            # Fast-lane claims & completes the skip_ci land WHILE both normal workers remain blocked!
            _wait_until(lambda: app.ops.get("demo", fast_op_id).state == "succeeded", timeout=8.0)
            assert app.ops.get("demo", "heavy-1").state == "running"
            assert app.ops.get("demo", "heavy-2").state == "running"
            assert app.ops.get("demo", "light-locked").state == "queued"
            assert _git(bare, "show", "main:docs/note.md") == "v1"
            assert app.tasks.get("demo", "FAST-1").state == "done"

            # Releasing heavy workers allows both heavy ops and the lock-blocked lightweight op to finish.
            release_heavy.touch()
            _wait_until(
                lambda: all(
                    app.ops.get("demo", oid).state == "succeeded"
                    for oid in ("heavy-1", "heavy-2", "light-locked")
                ),
                timeout=10.0,
            )
        finally:
            release_heavy.touch()
            pool.stop(timeout=5.0)

        assert not pool._threads
        assert pool.stats.snapshot()["operations_succeeded"] == 4
    finally:
        app.db.close()


def test_fast_lane_demotes_deliver_when_skip_ci_disabled_or_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcp.pipeline.review_policy import PreLandCI

    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"docs/note.md": "v0\n"}, "seed")
    ci_marker = tmp_path / "ci_ran"
    app = _setup_app(
        tmp_path,
        bare,
        extra_cfg={
            "merge": {"allow_authorized_skip_ci": True},
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(bare),
                "commands": [
                    {
                        "name": "unit",
                        "cmd": [sys.executable, "-c", f"from pathlib import Path; Path({str(ci_marker)!r}).touch()"],
                    }
                ],
            },
        },
    )
    try:
        head = _push_branch_commit(work, base, "docs-change", {"docs/note.md": "v1\n"}, "docs")
        app.tasks.add_task("demo", TaskSpec("DEM-1", "Docs change", owned_paths=("docs/note.md",)))
        claim = app.tasks.claim_task("demo", "DEM-1", owner_thread="dev", harness="codex")

        # Enqueue while allow_authorized_skip_ci=True -> gets fast_lane hint.
        reply = _land(app, claim, head, skip_ci_reason="docs")
        assert reply.status == 202, reply.body
        op_id = reply.body["operation"]["operation_id"]
        assert app.ops.get("demo", op_id).authority.get("fast_lane") is True

        # Disable allow_authorized_skip_ci BEFORE fast-lane executes it.
        spec = app.projects.get("demo").spec
        spec.config["merge"]["allow_authorized_skip_ci"] = False
        app.projects.update_config(spec)

        # Verify single PreLandCI evaluation per fast-lane attempt (no pre-check vs execute TOCTOU).
        eval_calls = 0
        orig_for_candidate = PreLandCI.for_candidate

        def count_for_candidate(spec_arg, payload_arg):
            nonlocal eval_calls
            eval_calls += 1
            return orig_for_candidate(spec_arg, payload_arg)

        monkeypatch.setattr(PreLandCI, "for_candidate", classmethod(lambda cls, s, p: count_for_candidate(s, p)))

        pool = WorkerPool(app)
        assert pool.run_once(worker_id="fast-lane-0", run_maintenance=False, lightweight_only=True)
        assert eval_calls == 1
        demoted = app.ops.get("demo", op_id)
        assert demoted.state == "queued"
        assert demoted.authority.get("fast_lane") is False
        assert demoted.worker_id is None and demoted.claim_token is None
        assert not ci_marker.exists()

        # Fast-lane must NOT re-claim the demoted op even though payload_inline keeps skip_ci_attestation.
        assert not pool.run_once(worker_id="fast-lane-0", run_maintenance=False, lightweight_only=True)

        # Normal worker claims it and runs full CI verification instead of skipping.
        assert pool.run_once(worker_id="worker-0", run_maintenance=False, lightweight_only=False)
        finished = app.ops.get("demo", op_id)
        assert finished.state == "succeeded", finished.error
        assert finished.result["ci_mode"] == "verified"
        assert ci_marker.exists()
        assert _git(bare, "show", "main:docs/note.md") == "v1"

        # Legacy inline row with incomplete attestation (mismatched commit_sha) is also demoted cleanly.
        app.ops.submit(
            project_id="demo",
            operation_id="legacy-bad-att",
            aggregate_key="task:BAD-ATT",
            kind="deliver",
            payload={
                "commit_sha": "a" * 40,
                "skip_ci_attestation": {"authorized": True, "commit_sha": "b" * 40, "reason": "stale"},
            },
            authority={"principal": "dev"},
        )
        assert app.ops.get("demo", "legacy-bad-att").authority.get("fast_lane") is None
        eval_calls = 0
        assert pool.run_once(worker_id="fast-lane-0", run_maintenance=False, lightweight_only=True)
        assert eval_calls == 1
        bad_demoted = app.ops.get("demo", "legacy-bad-att")
        assert bad_demoted.state == "queued" and bad_demoted.authority.get("fast_lane") is False
        assert not pool.run_once(worker_id="fast-lane-0", run_maintenance=False, lightweight_only=True)
    finally:
        app.db.close()
