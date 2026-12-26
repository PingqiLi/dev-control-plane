"""Concurrency, bounded-backfill, anti-starvation, and budget invariant tests for HostCapacityGate."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dcp.core.errors import ConflictError, ValidationError
from dcp.executors.capacity import CapacityRejected, HostBudget, HostCapacityGate


def _wait_until(predicate, *, timeout: float = 3.0, step: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met before timeout")
        time.sleep(step)


def _start_waiter(
    gate: HostCapacityGate,
    lease_id: str,
    *,
    cpu_cores: float,
    memory_mb: int,
    cancel_event: threading.Event | None = None,
    poll_interval: float = 0.05,
    priority: int = 0,
    on_acquire: list[str] | None = None,
    order_lock: threading.Lock | None = None,
    hold_event: threading.Event | None = None,
) -> tuple[threading.Thread, dict[str, object]]:
    box: dict[str, object] = {"done": threading.Event(), "acquired": threading.Event()}

    def _run() -> None:
        try:
            lease, waited = gate.acquire_blocking(
                lease_id,
                owner=f"owner:{lease_id}",
                cpu_cores=cpu_cores,
                memory_mb=memory_mb,
                cancel_event=cancel_event,
                poll_interval=poll_interval,
                priority=priority,
            )
            box["lease"] = lease
            box["waited"] = waited
            if lease is not None:
                if on_acquire is not None:
                    if order_lock is not None:
                        with order_lock:
                            on_acquire.append(lease_id)
                    else:
                        on_acquire.append(lease_id)
                box["acquired"].set()
                if hold_event is not None:
                    hold_event.wait(timeout=5.0)
                    gate.release(lease.lease_id, cleanup_verified=True)
        except Exception as exc:
            box["error"] = exc
        finally:
            box["done"].set()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    return th, box


def test_gate_closes_connections_and_sets_wal_only_at_startup(tmp_path, monkeypatch):
    connect = sqlite3.connect
    connections = []

    def track_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)
        statements = []
        conn.set_trace_callback(statements.append)
        connections.append((conn, statements))  # Keep GC from masking leaks.
        return conn

    monkeypatch.setattr(sqlite3, "connect", track_connection)
    gate = HostCapacityGate(tmp_path / "capacity.db", HostBudget("h", 1, 1024))
    gate.acquire("one", owner="worker", cpu_cores=1, memory_mb=512)
    with pytest.raises(ConflictError):
        gate.acquire("two", owner="worker", cpu_cores=1, memory_mb=512)
    assert gate.renew("one")
    assert gate._active_usage() == (1, 512)
    gate.release("one", cleanup_verified=True)
    assert gate.clear_stale_leases() == 0
    assert gate.summary()["active_leases"] == 0
    gate.prune_released_leases()

    assert len(connections) > 1
    for index, (conn, sql) in enumerate(connections):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
        pragmas = [s.lower().rstrip(";") for s in sql if s.lower().startswith("pragma")]
        expected = ["pragma busy_timeout=30000", "pragma synchronous=normal"]
        if index == 0:
            expected.append("pragma journal_mode=wal")
        assert pragmas == expected


@pytest.mark.parametrize("clear_stale", [False, True])
def test_contended_gate_wakes_before_default_poll(tmp_path, monkeypatch, clear_stale):
    gate = HostCapacityGate(tmp_path / "capacity.db", HostBudget("h", 2, 1024))
    gate.acquire("holder", owner="old", cpu_cores=2, memory_mb=1024)
    acquired = threading.Event()
    cancel = threading.Event()
    wait = gate._wait_cond.wait
    timeouts = []

    def record_wait(timeout):
        timeouts.append(timeout)
        return wait(timeout)

    monkeypatch.setattr(gate._wait_cond, "wait", record_wait)

    def contend(worker):
        for turn in range(4):
            lease, _ = gate.acquire_blocking(
                f"{worker}-{turn}", owner="new", cpu_cores=1, memory_mb=512, cancel_event=cancel
            )
            assert lease is not None
            acquired.set()
            try:
                assert 1 <= gate.summary()["active_leases"] <= 2
            finally:
                gate.release(lease.lease_id, cleanup_verified=True)

    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(contend, worker) for worker in range(16)]
        try:
            _wait_until(lambda: len(timeouts) >= 16)
            assert set(timeouts) == {2.0}
            if clear_stale:
                assert gate.clear_stale_leases(owner_prefix="old") == 1
            else:
                gate.release("holder", cleanup_verified=True)
            assert acquired.wait(timeout=1.0)
            for future in futures:
                future.result(timeout=10)
        finally:
            cancel.set()
    assert gate.summary()["active_leases"] == 0


@pytest.mark.parametrize(
    ("aging", "passes", "expected"),
    [
        (60, 4, ["urgent-1", "urgent-2", "first", "second"]),
        (60, 1, ["urgent-1", "first", "second", "urgent-2"]),
        (0, 4, ["first", "second", "urgent-1", "urgent-2"]),
    ],
)
def test_priority_fifo_and_bounded_bypasses(tmp_path, aging, passes, expected):
    gate = HostCapacityGate(
        tmp_path / "capacity.db",
        HostBudget("h", 2, 1024, backfill_aging_seconds=aging, max_backfill_passes=passes),
    )
    # Only one slot becomes available, even though two waiters fit the total budget.
    gate.acquire("background", owner="busy", cpu_cores=1, memory_mb=512)
    gate.acquire("holder", owner="old", cpu_cores=1, memory_mb=512)
    order = []
    waiters = {}
    for name, priority in [("first", 0), ("second", 0), ("urgent-1", 10), ("urgent-2", 10)]:
        waiters[name] = _start_waiter(
            gate, name, cpu_cores=1, memory_mb=512, priority=priority, on_acquire=order
        )
        _wait_until(lambda: len(gate._waiters) == len(waiters))

    gate.release("holder", cleanup_verified=True)
    for name in expected:
        thread, box = waiters[name]
        assert box["acquired"].wait(timeout=2), order
        thread.join(timeout=2)
        gate.release(name, cleanup_verified=True)
    assert order == expected
    gate.release("background", cleanup_verified=True)


def test_small_lanes_backfill_past_blocked_large_head_without_exceeding_budget(tmp_path: Path) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(host_id="shared", max_cpu_cores=10.0, max_memory_mb=24576),
    )
    holder = gate.acquire("fast-1", owner="w-fast", cpu_cores=4.0, memory_mb=12288)

    big_th, big = _start_waiter(gate, "integ-head", cpu_cores=6.0, memory_mb=19456)
    _wait_until(lambda: len(gate._waiters) == 1)

    s1_hold = threading.Event()
    s2_hold = threading.Event()
    s1_th, s1 = _start_waiter(gate, "small-pytest", cpu_cores=1.0, memory_mb=512, hold_event=s1_hold)
    s2_th, s2 = _start_waiter(gate, "small-gov", cpu_cores=2.0, memory_mb=3072, hold_event=s2_hold)

    assert s1["acquired"].wait(timeout=2.0), "small pytest lane should backfill immediately"
    assert s2["acquired"].wait(timeout=2.0), "small governance lane should backfill immediately"
    assert not big["acquired"].is_set()

    snap = gate.summary()
    assert snap["active_leases"] == 3
    assert snap["used_cpu_cores"] == 7.0
    assert snap["used_memory_mb"] == 15872

    # Releasing holder lets big acquire immediately even while both co-runnable small lanes still run.
    gate.release(holder.lease_id, cleanup_verified=True)
    assert big["acquired"].wait(timeout=2.0)
    big_th.join(timeout=2.0)
    assert big["lease"] is not None

    snap_peak = gate.summary()
    assert snap_peak["used_cpu_cores"] == 9.0 <= 10.0
    assert snap_peak["used_memory_mb"] == 23040 <= 24576

    s1_hold.set()
    s2_hold.set()
    s1_th.join(timeout=2.0)
    s2_th.join(timeout=2.0)
    gate.release(big["lease"].lease_id, cleanup_verified=True)

    final = gate.summary()
    assert final["active_leases"] == 0 and final["unclean_releases"] == 0


def test_reserved_large_head_blocks_conflicting_backfills_while_allowing_corunnable_lanes(
    tmp_path: Path,
) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(
            host_id="shared",
            max_cpu_cores=10.0,
            max_memory_mb=24576,
            backfill_aging_seconds=60.0,
            max_backfill_passes=1,
        ),
    )
    holder = gate.acquire("fast-0", owner="w0", cpu_cores=4.0, memory_mb=12288)
    order: list[str] = []
    lock = threading.Lock()

    big_th, big = _start_waiter(
        gate, "integ-head", cpu_cores=6.0, memory_mb=19456, on_acquire=order, order_lock=lock
    )
    _wait_until(lambda: len(gate._waiters) == 1)

    # First conflicting medium lane is allowed before max_backfill_passes=1 is reached.
    m1_th, m1 = _start_waiter(
        gate, "fast-1", cpu_cores=2.0, memory_mb=12288, on_acquire=order, order_lock=lock
    )
    assert m1["acquired"].wait(timeout=2.0)
    m1_th.join(timeout=2.0)
    gate.release(m1["lease"].lease_id, cleanup_verified=True)

    # Head has now locked reservation: second conflicting 12 GiB lane must wait behind head.
    m2_th, m2 = _start_waiter(
        gate, "fast-2", cpu_cores=2.0, memory_mb=12288, on_acquire=order, order_lock=lock
    )
    _wait_until(lambda: len(gate._waiters) == 2)
    time.sleep(0.15)
    assert not m2["acquired"].is_set()

    # Co-runnable small lane (512 MiB + 19456 MiB <= 24576 MiB) STILL backfills without delaying head!
    tiny_th, tiny = _start_waiter(
        gate, "tiny-pytest", cpu_cores=1.0, memory_mb=512, on_acquire=order, order_lock=lock
    )
    assert tiny["acquired"].wait(timeout=2.0)
    tiny_th.join(timeout=2.0)
    assert not m2["acquired"].is_set()

    # Releasing holder admits big_head before m2 even while tiny is still held.
    gate.release(holder.lease_id, cleanup_verified=True)
    assert big["acquired"].wait(timeout=2.0)
    big_th.join(timeout=2.0)
    assert not m2["acquired"].is_set()

    gate.release(tiny["lease"].lease_id, cleanup_verified=True)
    gate.release(big["lease"].lease_id, cleanup_verified=True)
    assert m2["acquired"].wait(timeout=2.0)
    m2_th.join(timeout=2.0)
    gate.release(m2["lease"].lease_id, cleanup_verified=True)

    assert order.index("integ-head") < order.index("fast-2")
    assert order.index("tiny-pytest") < order.index("integ-head")
    assert gate.summary()["active_leases"] == 0


def test_full_host_waiter_is_not_starved_by_continuous_small_arrivals(tmp_path: Path) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(
            host_id="shared",
            max_cpu_cores=4.0,
            max_memory_mb=4096,
            backfill_aging_seconds=60.0,
            max_backfill_passes=2,
        ),
    )
    holder = gate.acquire("init", owner="init", cpu_cores=1.0, memory_mb=1024)
    order: list[str] = []
    lock = threading.Lock()

    full_th, full = _start_waiter(
        gate, "full-host", cpu_cores=4.0, memory_mb=4096, on_acquire=order, order_lock=lock
    )
    _wait_until(lambda: len(gate._waiters) == 1)

    # First two small lanes backfill and release; third onwards must wait for full_head.
    for i in range(2):
        th, box = _start_waiter(
            gate, f"pre-{i}", cpu_cores=1.0, memory_mb=1024, on_acquire=order, order_lock=lock
        )
        assert box["acquired"].wait(timeout=2.0)
        th.join(timeout=2.0)
        gate.release(box["lease"].lease_id, cleanup_verified=True)

    blocked: list[tuple[threading.Thread, dict[str, object]]] = []
    for i in range(4):
        blocked.append(
            _start_waiter(
                gate, f"post-{i}", cpu_cores=1.0, memory_mb=1024, on_acquire=order, order_lock=lock
            )
        )
    _wait_until(lambda: len(gate._waiters) == 5)
    time.sleep(0.15)
    assert all(not box["acquired"].is_set() for _, box in blocked)

    gate.release(holder.lease_id, cleanup_verified=True)
    assert full["acquired"].wait(timeout=2.0)
    full_th.join(timeout=2.0)
    assert all(not box["acquired"].is_set() for _, box in blocked)

    gate.release(full["lease"].lease_id, cleanup_verified=True)
    for th, box in blocked:
        assert box["acquired"].wait(timeout=2.0)
        th.join(timeout=2.0)
        gate.release(box["lease"].lease_id, cleanup_verified=True)

    full_pos = order.index("full-host")
    for i in range(4):
        assert full_pos < order.index(f"post-{i}")
    assert gate.summary()["active_leases"] == 0


@pytest.mark.parametrize("priority", [0, 10])
def test_aging_window_triggers_reservation_even_with_zero_prior_bypasses(tmp_path: Path, priority: int) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(
            host_id="shared",
            max_cpu_cores=4.0,
            max_memory_mb=4096,
            backfill_aging_seconds=0.1,
            max_backfill_passes=10,
        ),
    )
    holder = gate.acquire("init", owner="init", cpu_cores=2.0, memory_mb=2048)
    order: list[str] = []
    lock = threading.Lock()

    full_th, full = _start_waiter(
        gate, "aged-head", cpu_cores=4.0, memory_mb=4096, on_acquire=order, order_lock=lock
    )
    _wait_until(lambda: len(gate._waiters) == 1)
    time.sleep(0.15)

    small_th, small = _start_waiter(
        gate, "late-small", cpu_cores=1.0, memory_mb=1024, on_acquire=order, order_lock=lock,
        priority=priority,
    )
    _wait_until(lambda: len(gate._waiters) == 2)
    time.sleep(0.12)
    assert not small["acquired"].is_set()

    gate.release(holder.lease_id, cleanup_verified=True)
    assert full["acquired"].wait(timeout=2.0)
    full_th.join(timeout=2.0)
    gate.release(full["lease"].lease_id, cleanup_verified=True)
    assert small["acquired"].wait(timeout=2.0)
    small_th.join(timeout=2.0)
    gate.release(small["lease"].lease_id, cleanup_verified=True)

    assert order == ["aged-head", "late-small"]


def test_priority_backfill_can_use_slack_past_multiple_reservations(tmp_path: Path) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.db", HostBudget("h", 10, 1024, backfill_aging_seconds=0)
    )
    gate.acquire("holder", owner="old", cpu_cores=5, memory_mb=128)
    head_thread, head = _start_waiter(gate, "head", cpu_cores=8, memory_mb=128)
    _wait_until(lambda: len(gate._waiters) == 1)
    # Medium fits the live budget but cannot run alongside the reserved head.
    medium_thread, medium = _start_waiter(gate, "medium", cpu_cores=4, memory_mb=128)
    _wait_until(lambda: len(gate._waiters) == 2)
    tiny_thread, tiny = _start_waiter(gate, "tiny", cpu_cores=2, memory_mb=128, priority=10)
    assert tiny["acquired"].wait(timeout=2)
    tiny_thread.join(timeout=2)
    gate.release("holder", cleanup_verified=True)
    assert head["acquired"].wait(timeout=2)
    head_thread.join(timeout=2)
    assert not medium["acquired"].is_set()
    gate.release("tiny", cleanup_verified=True)
    gate.release("head", cleanup_verified=True)
    assert medium["acquired"].wait(timeout=2)
    medium_thread.join(timeout=2)
    gate.release("medium", cleanup_verified=True)


def test_reserved_corunnable_backfills_collectively_respect_head_reservation(tmp_path: Path) -> None:
    gate = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(
            host_id="shared",
            max_cpu_cores=10.0,
            max_memory_mb=24576,
            backfill_aging_seconds=0.0,
            max_backfill_passes=0,
        ),
    )
    holder = gate.acquire("fast-0", owner="w0", cpu_cores=4.0, memory_mb=12288)
    big_th, big = _start_waiter(gate, "integ-head", cpu_cores=6.0, memory_mb=19456)
    _wait_until(lambda: len(gate._waiters) == 1)

    # Slack alongside 19456 MiB is 5120 MiB: first 3072 MiB fits, second 3072 MiB would exceed slack.
    s1_th, s1 = _start_waiter(gate, "gov-1", cpu_cores=1.0, memory_mb=3072)
    assert s1["acquired"].wait(timeout=2.0)
    s1_th.join(timeout=2.0)

    s2_th, s2 = _start_waiter(gate, "gov-2", cpu_cores=1.0, memory_mb=3072)
    _wait_until(lambda: len(gate._waiters) == 2)
    time.sleep(0.12)
    assert not s2["acquired"].is_set()

    # Once gov-1 releases, gov-2 fits inside head's slack and backfills immediately.
    gate.release(s1["lease"].lease_id, cleanup_verified=True)
    assert s2["acquired"].wait(timeout=2.0)
    s2_th.join(timeout=2.0)

    # Releasing holder admits head immediately while gov-2 is still running (3072 + 19456 <= 24576).
    gate.release(holder.lease_id, cleanup_verified=True)
    assert big["acquired"].wait(timeout=2.0)
    big_th.join(timeout=2.0)

    gate.release(s2["lease"].lease_id, cleanup_verified=True)
    gate.release(big["lease"].lease_id, cleanup_verified=True)
    assert gate.summary()["active_leases"] == 0


def test_cancellation_bounds_checks_and_concurrent_budget_invariants(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        HostCapacityGate(
            tmp_path / "bad1.sqlite3",
            HostBudget("h", 4.0, 4096, backfill_aging_seconds=-1.0),
        )
    with pytest.raises(ValidationError):
        HostCapacityGate(
            tmp_path / "bad2.sqlite3",
            HostBudget("h", 4.0, 4096, max_backfill_passes=-1),
        )

    gate = HostCapacityGate(
        tmp_path / "stress.sqlite3",
        HostBudget(
            host_id="stress",
            max_cpu_cores=8.0,
            max_memory_mb=16384,
            backfill_aging_seconds=0.05,
            max_backfill_passes=2,
        ),
    )
    with pytest.raises(CapacityRejected):
        gate.acquire_blocking("over-cpu", owner="o", cpu_cores=9.0, memory_mb=1024)
    with pytest.raises(CapacityRejected):
        gate.acquire_blocking("over-mem", owner="o", cpu_cores=1.0, memory_mb=32768)

    # Cancelling a reserved head unblocks a blocked waiter cleanly without leaking a lease.
    holder = gate.acquire("h0", owner="h0", cpu_cores=4.0, memory_mb=8192)
    cancel_head = threading.Event()
    head_th, head = _start_waiter(
        gate, "cancel-head", cpu_cores=8.0, memory_mb=16384, cancel_event=cancel_head
    )
    _wait_until(lambda: len(gate._waiters) == 1)
    time.sleep(0.08)
    med_th, med = _start_waiter(gate, "after-cancel", cpu_cores=4.0, memory_mb=8192)
    _wait_until(lambda: len(gate._waiters) == 2)
    time.sleep(0.08)
    assert not med["acquired"].is_set()

    cancel_head.set()
    head_th.join(timeout=2.0)
    assert head["lease"] is None
    assert med["acquired"].wait(timeout=2.0)
    med_th.join(timeout=2.0)
    gate.release(holder.lease_id, cleanup_verified=True)
    gate.release(med["lease"].lease_id, cleanup_verified=True)

    # Concurrent mixed-size stress test: live SQLite usage must never exceed budget.
    specs = [
        ("big-1", 6.0, 12288),
        ("big-2", 6.0, 12288),
        ("med-1", 4.0, 8192),
        ("med-2", 4.0, 8192),
        ("small-1", 1.0, 1024),
        ("small-2", 1.0, 1024),
        ("small-3", 2.0, 2048),
        ("small-4", 2.0, 2048),
        ("small-5", 1.0, 512),
        ("small-6", 1.0, 512),
    ]
    errors: list[Exception] = []
    violations: list[tuple[float, int]] = []

    def _worker(name: str, cpu: float, mem: int) -> None:
        try:
            lease, _ = gate.acquire_blocking(
                name, owner=f"stress:{name}", cpu_cores=cpu, memory_mb=mem, poll_interval=0.02
            )
            assert lease is not None
            try:
                snap = gate.summary()
                if snap["used_cpu_cores"] > 8.0 or snap["used_memory_mb"] > 16384:
                    violations.append((snap["used_cpu_cores"], snap["used_memory_mb"]))
                time.sleep(0.03)
            finally:
                gate.release(lease.lease_id, cleanup_verified=True)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=sp, daemon=True) for sp in specs]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)
        assert not th.is_alive()

    assert not errors, errors
    assert not violations, violations
    final = gate.summary()
    assert final["active_leases"] == 0 and final["unclean_releases"] == 0


@pytest.mark.parametrize("exit_code", [0, 1, None])
def test_local_lane_records_capacity_wait_separately(tmp_path, exit_code):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from dcp.core import StateDB
    from dcp.core.contracts import CheckCommand
    from dcp.executors import LocalSandboxExecutor, WorkspaceManager

    executor = LocalSandboxExecutor(WorkspaceManager(tmp_path / "ws"), StateDB(tmp_path / "db").cas)
    gate = executor.capacity_gate = Mock()
    lease = None if exit_code is None else SimpleNamespace(lease_id="slot")
    gate.acquire_blocking.return_value = lease, 42.5
    step, _ = executor._run_admitted(
        CheckCommand(name="probe", argv=("false" if exit_code else "true",)),
        run_id="test", source_dir=tmp_path, base_env={}, cancel_event=None,
    )
    assert step.queue_wait_seconds == step.to_dict()["queue_wait_seconds"] == 42.5
    assert step.cancelled == (lease is None)
    if lease is None:
        gate.release.assert_not_called()
    else:
        assert step.exit_code == exit_code
        gate.release.assert_called_once_with("slot", cleanup_verified=True)
