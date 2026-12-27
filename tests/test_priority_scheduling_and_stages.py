"""Lane admission priority, fractional CPU leases and monorepo stage propagation."""

import threading
from unittest.mock import Mock

import pytest

from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand, ServiceSpec
from dcp.core.errors import ConflictError
from dcp.executors import DockerHostExecutor, LocalSandboxExecutor, WorkspaceManager
from dcp.executors.capacity import HostBudget, HostCapacityGate, effective_lane_priority
from dcp.plugins import PythonMonorepoVerifyProvider
from test_capacity_gate import _start_waiter, _wait_until
from test_python_monorepo_cache_and_sharding import _commit, _init_repo, _make_spec


@pytest.mark.parametrize(
    ("base", "stage", "timeout", "cpu", "memory", "options", "expected"),
    [
        (0, 0, 600, 2, 2048, {}, 0),
        (0, 0, 1, 0.25, 512, {}, 20),
        (0, 0, 60, 1, 1024, {}, 20),
        (0, 0, 61, 1, 1024, {}, 0),
        (0, 0, 60, 1.01, 1024, {}, 0),
        (0, 0, 60, 1, 1025, {}, 0),
        (0, 0, 60, 1, 1024, {"needs_postgres": True}, 0),
        (0, 0, 60, 1, 1024, {"services": (ServiceSpec("cache"),)}, 0),
        (0, 1, 600, 2, 2048, {}, 5),
        (0, 2, 600, 2, 2048, {}, 10),
        (0, 4, 600, 2, 2048, {}, 15),
        (10, 2, 60, 1, 512, {"needs_postgres": True}, 20),
        (10, 1, 1, 0.25, 512, {}, 35),
    ],
)
def test_effective_lane_priority(base, stage, timeout, cpu, memory, options, expected):
    cmd = CheckCommand("check", ("true",), stage=stage, timeout_seconds=timeout, **options)
    assert effective_lane_priority(base, cmd, req_cpus=cpu, req_mem_mb=memory) == expected


@pytest.mark.parametrize(
    ("aging", "passes", "expected"),
    [
        (60, 4, ["lint", "late", "first"]),
        (60, 1, ["lint", "first", "late"]),
        (0, 4, ["first", "late", "lint"]),
    ],
)
def test_micro_and_late_lanes_respect_head_reservations(tmp_path, aging, passes, expected):
    gate = HostCapacityGate(
        tmp_path / "capacity.db",
        HostBudget("host", 1, 2048, backfill_aging_seconds=aging, max_backfill_passes=passes),
    )
    gate.acquire("holder", owner="busy", cpu_cores=1, memory_mb=512)
    order = []
    waiters = {}
    cancel = threading.Event()
    try:
        for name, cpu, priority in [("first", 1, 0), ("late", 1, 5), ("lint", 0.25, 20)]:
            waiters[name] = _start_waiter(
                gate, name, cpu_cores=cpu, memory_mb=512, priority=priority,
                cancel_event=cancel, on_acquire=order,
            )
            _wait_until(lambda: len(gate._waiters) == len(waiters))

        gate.release("holder", cleanup_verified=True)
        for name in expected:
            _, box = waiters[name]
            assert box["acquired"].wait(timeout=2), order
            gate.release(name, cleanup_verified=True)
        assert order == expected
    finally:
        cancel.set()
        gate.wake_waiters()
        for thread, _ in waiters.values():
            thread.join(timeout=2)


@pytest.mark.parametrize(
    ("budget", "slots"),
    [(1, [0.25] * 4), (0.3, [0.1, 0.2]), (0.3, [0.1 + 0.2])],
)
def test_fractional_leases_fill_cpu_budget(tmp_path, budget, slots):
    gate = HostCapacityGate(tmp_path / "capacity.db", HostBudget("host", budget, 4096))
    cancel = threading.Event()
    for index, cpu in enumerate(slots):
        thread, box = _start_waiter(
            gate, str(index), cpu_cores=cpu, memory_mb=512, cancel_event=cancel,
        )
        try:
            assert box["acquired"].wait(timeout=2), box
        finally:
            cancel.set()
            thread.join(timeout=2)
            cancel.clear()
    assert gate.summary()["used_cpu_cores"] == pytest.approx(budget)
    with pytest.raises(ConflictError):
        gate.acquire("extra", owner="extra", cpu_cores=0.01, memory_mb=512)


@pytest.mark.parametrize("executor_type", [DockerHostExecutor, LocalSandboxExecutor])
@pytest.mark.parametrize(("stage", "timeout", "priority"), [(0, 1, 30), (2, 600, 20)])
def test_executor_forwards_effective_priority_and_micro_slot(tmp_path, executor_type, stage, timeout, priority):
    executor = executor_type(WorkspaceManager(tmp_path / "ws"), ContentStore(tmp_path / "cas"))
    gate = Mock(spec=HostCapacityGate)
    gate.acquire_blocking.return_value = (None, 0.0)
    executor.capacity_gate = gate
    cmd = CheckCommand("check", ("true",), timeout_seconds=timeout, stage=stage, cpus="0.25", memory="512m")
    if isinstance(executor, DockerHostExecutor):
        executor._run_one(
            "run", 0, cmd, default_image=executor.default_image, source_dir=tmp_path,
            shared_cache_dir=None, cancel_event=None, capacity_priority=10,
        )
        argv = executor.build_docker_argv(
            image=executor.default_image, source_dir=tmp_path, shared_cache_dir=None,
            cmd=cmd, container_name="check", run_id="run",
        )
        assert argv[argv.index("--cpus") + 1] == "0.25"
        assert argv[argv.index("--memory") + 1] == "512m"
    else:
        executor._run_admitted(
            cmd, run_id="run", source_dir=tmp_path, base_env={}, cancel_event=None, capacity_priority=10,
        )
    gate.acquire_blocking.assert_called_once()
    request = gate.acquire_blocking.call_args.kwargs
    assert request["priority"] == priority
    assert request["cpu_cores"] == 0.25
    assert request["memory_mb"] == 512


def test_monorepo_lint_precedes_shards_and_integration(tmp_path):
    files = {
        "tests/unit/test_a.py": "def test_a(): pass",
        "tests/unit/test_b.py": "def test_b(): pass",
        "tests/integration/test_db.py": "import psycopg",
        "tests/integration/test_plain.py": "def test_plain(): pass",
        "tests/governance/test_rules.py": "def test_rules(): pass",
        "apps/web/main.ts": "",
    }
    _init_repo(tmp_path)
    sha = _commit(tmp_path, files, "seed")
    spec = _make_spec(tmp_path, {
        "incremental_lint_argv": ["ruff", "check"],
        "lane_timeouts": {"lint": 1},
        "lane_resources": {"lint": {"cpus": "0.25", "memory": "512m"}},
        "targeted_fast_shard_threshold": 1,
        "max_targeted_fast_shards": 2,
        "governance_dir": "tests/governance",
        "split_non_pg_integration": True,
        "lane_stages": {
            "lint": 0, "fast": 1, "governance": 1, "integration-nopg": 1, "frontend": 1, "integration": 2,
        },
    })
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="task:stages", commit_sha=sha, changed_files=tuple(files),
    )
    assert {cmd.name: cmd.stage for cmd in plan.commands} == {
        "lint": 0, "fast-shard-1": 1, "fast-shard-2": 1, "governance": 1,
        "integration-nopg": 1, "frontend": 1, "integration": 2,
    }
    lint = next(cmd for cmd in plan.commands if cmd.name == "lint")
    assert (lint.timeout_seconds, lint.cpus, lint.memory) == (1, "0.25", "512m")


@pytest.mark.parametrize(
    ("paths", "threshold", "expected"),
    [
        (["tests/unit/test_a.py"], 0, {"fast": 1}),
        (["tests/unit/test_a.py", "tests/unit/test_b.py"], 1, {"fast-shard-1": 1, "fast-shard-2": 0}),
        (["domains/a/tests/test_a.py", "domains/b/tests/test_b.py"], 1, {"fast-domain-a": 1, "fast-domain-b": 3}),
    ],
)
def test_fast_stage_inheritance_and_exact_overrides(tmp_path, paths, threshold, expected):
    _init_repo(tmp_path)
    sha = _commit(tmp_path, dict.fromkeys(paths, "def test_ok(): pass"), "seed")
    spec = _make_spec(tmp_path, {
        "targeted_fast_shard_threshold": threshold,
        "lane_stages": {"fast": 1, "fast-shard-2": 0, "fast-domain-b": 3},
    })
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="task:stages", commit_sha=sha, changed_files=tuple(paths),
    )
    assert {cmd.name: cmd.stage for cmd in plan.commands} == expected
