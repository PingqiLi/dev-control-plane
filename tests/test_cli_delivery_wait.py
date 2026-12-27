"""The optional pre-submission wait uses ordinary read-only service requests."""
import json
from types import SimpleNamespace

import pytest

from dcp.cli import delivery_wait
from dcp.cli.client import InvalidResponse
from dcp.cli.main import main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.executors.capacity import HostBudget, HostCapacityGate
from dcp.server import ControlPlaneApp
from test_docs_as_caller import Caller


@pytest.fixture
def service(tmp_path, monkeypatch, capsys):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"), capacity_gate=HostCapacityGate(
        tmp_path / "capacity.db", HostBudget("worker", 4, 8192)))
    app.projects.register(ProjectSpec("demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1", {}))
    app.tasks.add_task("demo", TaskSpec("T", "Deliver"))
    caller = Caller(app, monkeypatch, capsys)
    clock = SimpleNamespace(now=0, on_sleep=lambda: None)

    def sleep(seconds):
        clock.now += seconds
        clock.on_sleep()

    monkeypatch.setattr(delivery_wait, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    yield app, caller, clock
    assert all(method == "GET" for method, _, _ in caller.calls)


def _wait(caller, *options, rc=0):
    code = main([*caller.options, "operations", "wait-ready", "--task", "T", *options])
    output = caller.capture.readouterr()
    assert code == rc, output
    assert "claim_token" not in output.out + output.err
    return json.loads(output.err if rc else output.out)


def _submit(app, op_id, task):
    app.ops.submit(project_id="demo", operation_id=op_id, aggregate_key=op_id, kind="deliver",
                   payload={"task_id": task}, authority={})


@pytest.mark.parametrize("state", ["queued", "running", "cancel_requested"])
def test_wait_recovers_without_disturbing_peer_or_submitting(service, state):
    app, caller, clock = service
    _submit(app, "peer", "other")
    peer = app.ops.claim_next(worker_id="other")
    _submit(app, "target", "T")
    if state == "queued":
        clock.on_sleep = lambda: app.ops.request_cancel("demo", "target")
    else:
        op = app.ops.claim_next(worker_id="worker")
        if state == "cancel_requested":
            app.ops.request_cancel("demo", "target")
        clock.on_sleep = lambda: app.ops.finish("demo", "target", op.claim_token, outcome="cancelled")
    result = _wait(caller, "--poll-interval", "2")
    assert result["wait_status"] == "ready" and clock.now == 2
    assert result["previous_blockers"] == ["queued_operations=1" if state == "queued" else f"task_delivery_{state}"]
    assert app.ops.get("demo", "peer").claim_token == peer.claim_token
    assert len(app.ops.list(project_id="demo")) == 2


def test_older_active_delivery_survives_terminal_history_and_clamps_sleep(service):
    app, caller, clock = service
    _submit(app, "target", "T")
    app.ops.claim_next(worker_id="worker")
    for n in range(51):
        _submit(app, f"other-{n}", "other")
        app.ops.request_cancel("demo", f"other-{n}")
    receipt = _wait(caller, "--timeout", "6", "--poll-interval", "5", rc=5)
    assert receipt["code"] == "wait_timeout" and clock.now == 6
    assert receipt["blockers"] == ["task_delivery_running"]
    assert any("/operations?state=running&kind=deliver" in path for _, path, _ in caller.calls)


@pytest.mark.parametrize("resource", ["cpu_cores", "memory_mb"])
def test_wait_for_spare_capacity(service, resource):
    app, caller, clock = service
    app.dispatch("GET", "/v1/projects/demo/status")
    app._cached_capacity["used_" + resource] = app._cached_capacity["max_" + resource]
    clock.on_sleep = lambda: app._cached_capacity.update({"used_" + resource: 0})
    receipt = _wait(caller)
    assert receipt["previous_blockers"] == [f"no_free_{resource}"]
    assert clock.now == 5


def test_missing_capacity_fails_closed(service):
    app, caller, clock = service
    app.capacity_gate = None
    receipt = _wait(caller, rc=1)
    assert receipt["code"] == "invalid_response" and "capacity" in receipt["message"]
    assert clock.now == 0


def test_incomplete_active_list_cannot_signal_ready():
    status = {"project": {"project_id": "demo", "state": "active"},
              "operations": {"queued": 0, "running": 501, "cancel_requested": 0}}
    health = {"status": "ok", "capacity": {"used_cpu_cores": 1, "max_cpu_cores": 4,
                                           "used_memory_mb": 10, "max_memory_mb": 100}}
    pages = iter([status, health, {"operations": [{}] * 500}])
    with pytest.raises(InvalidResponse, match="truncated"):
        delivery_wait._blockers(lambda _: next(pages), "/root", "demo", ["T"])


@pytest.mark.parametrize("flag,value", [
    ("--timeout", "nan"), ("--timeout", "0"), ("--poll-interval", "-1"), ("--task", " "),
    ("--min-free-cpu", "inf"), ("--min-free-cpu", "-1"), ("--min-free-memory-mb", "0"),
])
def test_invalid_wait_bounds_never_poll(service, flag, value):
    _, caller, _ = service
    assert _wait(caller, flag, value, rc=2)["code"] == "usage_error"
    assert not caller.calls


def test_paused_project_must_resume_before_success(service):
    app, caller, clock = service
    app.projects.set_state("demo", "paused")
    clock.on_sleep = lambda: app.projects.set_state("demo", "active")
    receipt = _wait(caller)
    assert receipt["previous_blockers"] == ["project_paused"]


def test_response_after_deadline_cannot_report_ready(service, monkeypatch):
    _, caller, clock = service
    inspect = delivery_wait._blockers

    def late_response(*args):
        blockers = inspect(*args)
        clock.now += 1
        return blockers

    monkeypatch.setattr(delivery_wait, "_blockers", late_response)
    receipt = _wait(caller, "--timeout", "1", rc=5)
    assert receipt["wait_status"] == "timeout" and receipt["blockers"] == ["deadline_exceeded"]


@pytest.mark.parametrize("busy", ["T", "T2"])
def test_every_named_task_must_be_idle(service, busy):
    app, caller, clock = service
    app.tasks.add_task("demo", TaskSpec("T2", "Other delivery"))
    _submit(app, "target", busy)
    op = app.ops.claim_next(worker_id="worker")
    clock.on_sleep = lambda: app.ops.finish("demo", "target", op.claim_token, outcome="succeeded")
    receipt = _wait(caller, "--task", "T2", "--task", "T")
    assert receipt["task_ids"] == ["T", "T2"]
    assert receipt["previous_blockers"] == [f"task_delivery_running={busy}"]
    assert len([path for _, path, _ in caller.calls if path.endswith("/spec-rev")]) == 2


@pytest.mark.parametrize("cpu,memory,blocker", [
    (2.5, 4096, "free_cpu_cores=1.5<2"),
    (2, 4097, "free_memory_mb=4095<4096"),
])
def test_capacity_thresholds_are_inclusive_and_independent(service, cpu, memory, blocker):
    app, caller, clock = service
    app.dispatch("GET", "/v1/projects/demo/status")
    app._cached_capacity.update(used_cpu_cores=cpu, used_memory_mb=memory)
    clock.on_sleep = lambda: app._cached_capacity.update(used_cpu_cores=2, used_memory_mb=4096)
    receipt = _wait(caller, "--min-free-cpu", "2", "--min-free-memory-mb", "4096")
    assert clock.now == 5 and receipt["previous_blockers"] == [blocker]
