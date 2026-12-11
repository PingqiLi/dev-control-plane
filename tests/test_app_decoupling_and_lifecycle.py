"""Integration contracts at the shared application, execution-host and shutdown boundaries."""
import json
import logging
import re
import signal
import socket
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from dcp.core import ConflictError, ProjectSpec, StateDB, TaskSpec
from dcp.core.contracts import StepResult, VerificationResult
from dcp.executors.capacity import CapacityRejected, HostBudget, HostCapacityGate
from dcp.server import ControlPlaneApp, PullRunner, WorkerPool
from dcp.server.http import DCPHTTPServer
from dcp.server.responses import HttpResponse, Route
from dcp.server.services import task_decisions
from test_land_fencing import _land_with_pending_settlement, _notification_states
from test_verify_cache_and_runner import _init_repo


SHA = "a" * 40


@pytest.fixture
def app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec(
        project_id="demo", provider="local", host="localhost", repository_id="demo",
        repository_slug="org/demo", default_branch="main", adapter="generic.v1",
        config={"verify": {"executor": "local_sandbox", "commands": [{"name": "unit", "cmd": ["true"]}]}},
    ))
    yield app
    app.db.close()


def submit(app, op_id, *, pid="demo", aggregate=None, lock=None, kind="verify", sha=SHA):
    op, _ = app.ops.submit(project_id=pid, operation_id=op_id, aggregate_key=aggregate or op_id,
                           kind=kind, lock_key=lock, payload={"commit_sha": sha}, authority={})
    return op


class InProcessClient:
    def __init__(self, app):
        self.app = app
        self.work = None
        self.report = None

    def request(self, method, path, payload):
        response = self.app.dispatch(method, path, raw_body=json.dumps(payload).encode())
        assert response.status == 200, response.body
        if path.endswith("/claim"):
            self.work = response.body["work"]
        if path.endswith("/report"):
            self.report = payload
        return response.body


@pytest.mark.parametrize(("behavior", "expected"), [
    ("passed", "succeeded"), ("failed", "failed"), ("cancel", "cancelled"),
    ("capacity", "failed"), ("uncertain", "uncertain"), ("exception", "uncertain"),
])
def test_same_plan_and_outcome_on_worker_and_pull_runner(app, tmp_path, behavior, expected):
    plans = []

    class Executor:
        def execute(self, run_id, spec, *, cancel_event, **kwargs):
            plans.append(spec.plan_digest)
            if behavior == "exception":
                raise OSError("executor disconnected")
            if behavior == "capacity":
                raise CapacityRejected("requested memory exceeds host budget")
            if behavior == "cancel":
                cancel_event.set()
            status = "failed" if behavior == "cancel" else behavior
            return VerificationResult(run_id, spec.project_id, spec.aggregate_key, spec.commit_sha,
                                      spec.executor, status,
                                      (StepResult("unit", ("true",), int(status != "passed"), 0),), 0)

    app.verifier.local_executor = Executor()
    submit(app, "local")
    pool = WorkerPool(app)
    assert pool.run_once(run_maintenance=False)
    local = app.ops.get("demo", "local")
    client = InProcessClient(app)
    runner = PullRunner(client, runner_id="remote", workspace_root=tmp_path / "runner")
    runner.local_exec = Executor()
    if local.state == "uncertain":
        app.ops.resolve_uncertain("demo", "local", expected_version=local.version, outcome="failed", evidence={})
    submit(app, "remote", aggregate="local")
    assert runner.poll_once()
    remote = app.ops.get("demo", "remote")
    assert local.state == remote.state == expected
    assert local.error == remote.error
    assert plans == [client.work["plan_digest"]] * 2
    assert client.report["plan_digest"] == plans[0]


@pytest.mark.parametrize("memory_mb, expected", [(64, "succeeded"), (16, "failed")])
def test_pull_runner_admits_real_local_lane_on_host(app, tmp_path, memory_mb, expected):
    repo, sha = _init_repo(tmp_path / "repo")
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={"verify": {
        "repo_path": str(repo), "executor": "local_sandbox",
        "commands": [{"name": "unit", "cmd": ["true"], "memory": "32m"}],
    }}))
    root = tmp_path / "remote"
    gate = HostCapacityGate(root / "capacity.db", HostBudget("remote", 1, memory_mb))
    runner = PullRunner(InProcessClient(app), runner_id="pull", workspace_root=root, capacity_gate=gate)
    submit(app, "test", sha=sha)
    assert runner.poll_once()
    op = app.ops.get("demo", "test")
    assert op.state == expected
    with sqlite3.connect(gate.db_path) as conn:
        leases = conn.execute("SELECT cpu_cores,memory_mb,cleanup_verified FROM host_leases").fetchall()
    if expected == "failed":
        assert "capacity_rejected" in op.error and not leases
    else:
        assert leases == [(1, 32, 1)]


def test_runner_advances_past_locked_and_unplannable_candidates(app, monkeypatch):
    app.projects.register(replace(app.projects.get("demo").spec, project_id="other", repository_id="other"))
    submit(app, "held", lock="busy")
    app.ops.claim_next(worker_id="holder")
    for index in range(40):
        submit(app, f"blocked-{index}", lock="busy")
        submit(app, f"unresolved-{index}", sha="HEAD")
    submit(app, "runnable")
    submit(app, "other-work", pid="other")
    monkeypatch.setattr(app.ops, "list_by_states", lambda **_: pytest.fail("unbounded operation scan"))
    client = InProcessClient(app)
    # The other project needn't wait for all forty HEAD previews to fail.
    previews = []
    build = app._build_runner_run_spec
    def preview(spec, op):
        previews.append(op.operation_id)
        return build(spec, op)
    monkeypatch.setattr(app, "_build_runner_run_spec", preview)
    request = {"runner_id": "runner"}
    first = client.request("POST", "/v1/runners/claim", request)["work"]["operation"]
    assert first["project_id"] == "other" and previews == ["other-work"]
    second = client.request("POST", "/v1/runners/claim", request)["work"]["operation"]
    assert second["operation_id"] == "runnable"
    assert all(not name.startswith("blocked-") for name in previews)
    with app.db.read() as conn:
        sql = (f"SELECT o.* FROM operations o WHERE {app.ops._RUNNABLE} AND o.project_id=? "
               "AND o.kind='verify' AND (o.created_at,o.operation_id)>(?,?) "
               "ORDER BY o.created_at,o.operation_id LIMIT 32")
        plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, (1, "demo", 0, "")))
    assert "idx_ops_runner_queue" in plan and "TEMP B-TREE" not in plan and "SCAN o" not in plan


def test_delivery_service_atomic_rollback_and_retry(tmp_path):
    app, _, op = _land_with_pending_settlement(tmp_path)
    resolve = app.delivery.resolve_uncertain_operation
    args = (op.project_id, op.operation_id)
    task = app.tasks.get("demo", "T-4")
    sql = "SELECT * FROM merge_intents WHERE intent_id=?"
    with app.db.write() as conn:
        key = (f"mi:{op.operation_id}",)
        intent = conn.execute(sql, key).fetchone()
        conn.execute("CREATE TRIGGER refuse BEFORE UPDATE ON operator_notifications "
                     "BEGIN SELECT raise(ABORT,'injected'); END")
    with pytest.raises(ConflictError):
        resolve(*args, op.version - 1, "succeeded", {})
    with pytest.raises(ConflictError):
        resolve(*args, op.version, "queued", {})
    with pytest.raises(sqlite3.IntegrityError):
        resolve(*args, op.version, "succeeded", {})
    assert app.tasks.get("demo", "T-4") == task and app.ops.get(*args) == op
    with app.db.write() as conn:
        assert conn.execute(sql, key).fetchone() == intent
        conn.execute("DROP TRIGGER refuse")
    receipt = resolve(*args, op.version, "succeeded", {"verified": True})
    assert receipt["operation"]["result"]["task_settlement"] == receipt["task_settlement"]
    assert app.tasks.get("demo", "T-4").context["last_settled_operation_id"] == op.operation_id
    assert _notification_states(app)[f"uncertain_operation:{op.operation_id}"] == "suppressed"
    with pytest.raises(ConflictError):
        resolve(*args, op.version, "succeeded", {})


def test_decision_router_and_service_settle_same_frozen_decision(app):
    for tid in ("http", "service"):
        app.tasks.add_task("demo", TaskSpec(tid, tid))
        task = app.tasks.escalate_task("demo", tid, reason="needs a decision")
        body = {"action": "requeue", "decision_id": task.context["decision_id"]}
        if tid == "http":
            response = app.dispatch("POST", f"/v1/projects/demo/tasks/{tid}/decision", raw_body=json.dumps(body).encode())
            assert response.status == 200
            receipt = response.body
        else:
            receipt = task_decisions.submit_decision(app, "demo", tid, body, authorized_action="requeue",
                                                      require_operator=lambda: None)
        assert receipt["task"]["state"] == "ready"
        with pytest.raises(ConflictError):
            task_decisions.submit_decision(app, "demo", tid, body, authorized_action="requeue", require_operator=lambda: None)


def test_verdict_batch_replays_receipt_via_http_and_service(app):
    from dcp.server.services.acceptance_verdicts import apply_acceptance_verdicts
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    app.tasks.mark_awaiting_acceptance("demo", "T", summary={"commit_sha": SHA})
    body = {"run_id": "batch", "reviewed_snapshots": app._capture_review_snapshots("demo", ["T"]),
            "merged": {"results": {"T": {"verdict": "pass", "summaries": ["passed"]}}}}
    response = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts", raw_body=json.dumps(body).encode())
    assert response.status == 200 and app.tasks.get("demo", "T").state == "done"
    replay = apply_acceptance_verdicts(app, "demo", body)
    assert replay["deduplicated"]


def test_maintenance_and_heartbeats_continue_during_execution_and_drain(app, monkeypatch):
    started, cancelled, ticked = threading.Event(), threading.Event(), threading.Event()
    renewed = threading.Event()
    renew = app.ops.renew_lease
    def heartbeat(*args, **kwargs):
        result = renew(*args, **kwargs)
        if cancelled.is_set():
            renewed.set()
        return result
    monkeypatch.setattr(app.ops, "renew_lease", heartbeat)
    def operation(app, op, cancel):
        started.set()
        assert cancel.wait(3)
        cancelled.set()
        assert renewed.wait(2)
        return "cancelled", {}, "drained"
    def tick(*_, **kw):
        if started.is_set():
            ticked.set()
    monkeypatch.setattr(app.schedules, "claim_due", tick)
    submit(app, "long")
    pool = WorkerPool(app, concurrency=1, poll_interval=.01, lease_seconds=1, maintenance_tick_seconds=.02,
                      operation_handler=operation)
    pool.start()
    try:
        assert started.wait(2) and ticked.wait(2)
        submit(app, "next")
    finally:
        pool.stop(timeout=2)
    assert renewed.is_set() and not pool._threads
    assert app.ops.get("demo", "long").state == "cancelled" and app.ops.get("demo", "next").state == "queued"
    metrics = app.metrics.snapshot()
    assert metrics["last_maintenance_tick_at"] and metrics["last_maintenance_tick_status"] == "ok"


def test_http_busy_boundary_and_operation_correlation(app, caplog):
    def broken(*_):
        raise sqlite3.OperationalError("database is locked")
    app._routes += (Route("POST", re.compile(r"^/test/(?P<pid>[^/]+)$"), broken),)
    with caplog.at_level(logging.INFO):
        reply = app.dispatch("POST", "/test/demo", headers={"X-Request-ID": "rid-42"})
        assert reply.status == 503 and reply.body["error"] == "database_busy"
        assert reply.headers == {"Retry-After": "2", "X-Request-ID": "rid-42"}
        record, = [r for r in caplog.records if getattr(r, "request_id", None) == "rid-42"]
        assert record.status == 503 and record.method == "POST" and record.duration_ms >= 0
        assert "pid" in record.route
        app._routes += (Route("POST", re.compile("^/submit$"), lambda *_: HttpResponse(202, submit(app, "op").to_dict())),)
        app.dispatch("POST", "/submit", headers={"x-request-id": "rid-worker"})
        WorkerPool(app, operation_handler=lambda *_: ("succeeded", {}, None)).run_once(run_maintenance=False)
        assert any(getattr(r, "operation_id", None) == "op" and r.request_id == "rid-worker" for r in caplog.records)
    submit(app, "queued")
    status = app.dispatch("GET", "/v1/projects/demo/status").body["metrics"]
    assert status["db_busy_count"] == 1 and status["oldest_queued_age_seconds"] >= 0
    assert "metrics" not in app.dispatch("GET", "/health").body


def test_shutdown_drains_http_and_tracked_backup(app, monkeypatch):
    from dcp.server import http
    entered, backup, release = threading.Event(), threading.Event(), threading.Event()
    def write(*_):
        entered.set()
        assert release.wait(3)
        app.db.kv_cas_put("demo", "test", "write", True)
        return HttpResponse(200, {"written": True})
    def push(*_, **kwargs):
        backup.set()
        assert release.wait(3)
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "git_backup": {"enabled": True}}))
    monkeypatch.setattr("dcp.server.app.sync_project_git_backup", push)
    assert app.trigger_git_backup_async("demo") and backup.wait(1)
    app._routes += (Route("POST", re.compile("^/test-write$"), write),)
    monkeypatch.setattr(http, "DCPHTTPServer", lambda addr, handler: DCPHTTPServer(addr, handler, bind_and_activate=False))
    server = http.create_http_server(app, port=0)
    client, peer = socket.socketpair()
    with client:
        client.sendall(b"POST /test-write HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n")
        server.process_request(peer, ("127.0.0.1", 1))
        assert entered.wait(1)
        drain = threading.Thread(target=app.lifecycle.shutdown, args=(app,), kwargs={"server": server, "timeout": 2})
        drain.start()
        assert app.lifecycle.stopping.wait(1) and drain.is_alive()
        later, rejected = socket.socketpair()
        with later:
            server.process_request(rejected, ("127.0.0.1", 2))
            assert later.recv(256).startswith(b"HTTP/1.1 503")
        assert not app.trigger_git_backup_async("demo")
        release.set()
        with client.makefile("rb") as stream:
            assert stream.readline().startswith(b"HTTP/1.1 200")
        drain.join(2)
    assert not drain.is_alive() and app.wait_for_git_backup("demo", timeout=0)
    assert app.metrics.snapshot()["http_connection_rejections"] == 1


def test_pull_runner_shutdown_cancels_reports_and_interrupts_idle_wait(app, tmp_path):
    client = InProcessClient(app)
    runner = PullRunner(client, runner_id="host", workspace_root=tmp_path)
    submit(app, "op")
    started = threading.Event()
    class Blocking:
        def execute(self, run_id, spec, *, cancel_event):
            started.set()
            assert cancel_event.wait(2)
            return VerificationResult(run_id, spec.project_id, spec.aggregate_key, spec.commit_sha,
                                      spec.executor, "failed", (), 0)
    runner.local_exec = Blocking()
    thread = threading.Thread(target=runner.run, kwargs={"poll_seconds": 60})
    thread.start()
    assert started.wait(2)
    runner.lifecycle.begin(1)
    thread.join(1)
    assert not thread.is_alive() and app.ops.get("demo", "op").state == "cancelled"
    assert not runner.poll_once()


def test_standalone_maintenance_tick_is_visible_to_http_process(app):
    worker_app = ControlPlaneApp(StateDB(app.db.path))
    try:
        WorkerPool(worker_app)._coordinator_tick()
        metrics = app.dispatch("GET", "/v1/projects/demo/status").body["metrics"]
        assert metrics["last_maintenance_tick_status"] == "ok" and metrics["last_maintenance_tick_at"]
    finally:
        worker_app.db.close()


def test_expired_shutdown_deadline_fences_unfinished_delivery(app):
    entered, release = threading.Event(), threading.Event()
    def blocked(_app, _op, _cancel):
        entered.set()
        release.wait(4)
        return "succeeded", {"late": True}, None
    submit(app, "pending-merge", kind="deliver")
    pool = WorkerPool(app, concurrency=2, maintenance_tick_seconds=60, operation_handler=blocked)
    db_path = app.db.path
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "operator_notify": {
        "enabled": True, "transport": "pull_relay",
    }}))
    pool.start()
    try:
        assert entered.wait(2)
        started = time.monotonic()
        app.lifecycle.shutdown(app, pool=pool, timeout=0.1)
        reopened = StateDB(db_path)
        try:
            with reopened.read() as conn:
                row = conn.execute("SELECT state, error FROM operations WHERE operation_id='pending-merge'").fetchone()
                assert tuple(row) == ("uncertain", "shutdown_deadline_expired")
                assert conn.execute("SELECT state FROM operator_notifications WHERE dedupe_key=?",
                                    ("uncertain_operation:pending-merge",)).fetchone()[0] == "pending"
        finally:
            reopened.close()
        assert time.monotonic() - started < .5
    finally:
        release.set()
        for thread in pool._threads:
            thread.join(2)
    assert app.ops.get("demo", "pending-merge").state == "uncertain"


def test_backup_deadline_is_shared_and_preserves_inflight_work(app):
    first, second, release = threading.Event(), threading.Event(), threading.Event()
    def block(started):
        started.set()
        release.wait(3)
    lifecycle = app.lifecycle
    assert lifecycle.start_background("git-backup-one", lambda: block(first))
    assert lifecycle.start_background("git-backup-two", lambda: block(second))
    try:
        assert first.wait(1) and second.wait(1)
        deadline = lifecycle.begin(.1)
        assert lifecycle.begin(10) == deadline
        start = time.monotonic()
        assert not lifecycle.wait()
        assert time.monotonic() - start < .5
        assert not lifecycle.start_background("late-backup", lambda: None)
    finally:
        release.set()


def test_server_errors_log_tracebacks_with_request_id(app, caplog):
    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error")
    app._routes += (Route("GET", re.compile("^/broken$"), broken),)
    reply = app.dispatch("GET", "/broken")
    assert reply.status == 500 and "Retry-After" not in reply.headers
    error, = [r for r in caplog.records if r.exc_info]
    assert error.request_id == reply.headers["X-Request-ID"] and error.route == "/broken"
    assert error.method == "GET" and error.status == 500 and error.duration_ms >= 0


@pytest.mark.parametrize("blocked_on_core", [False, True])
def test_signal_bounds_pull_runner_idle_and_claim_waits(tmp_path, blocked_on_core):
    started, released = threading.Event(), threading.Event()
    class Core:
        def request(self, method, path, body):
            started.set()
            if blocked_on_core:
                released.wait(3)
            return {"work": None}
    runner = PullRunner(Core(), runner_id="host", workspace_root=tmp_path)
    thread = threading.Thread(target=runner.run, kwargs={"poll_seconds": 30})
    thread.start()
    try:
        assert started.wait(1)
        runner.lifecycle.begin(.05)
        thread.join(.5)
        assert not thread.is_alive()
    finally:
        released.set()


def test_docker_runner_receives_its_host_gate(app, tmp_path, monkeypatch):
    from dcp.executors import DockerHostExecutor
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={"verify": {**spec.config["verify"], "executor": "docker_host"}}))
    gate = HostCapacityGate(tmp_path / "capacity.db", HostBudget("remote", 1, 16))
    # Stop at the real admission check, before any Docker invocation.
    def execute(executor, run_id, spec, *, cancel_event):
        assert executor.capacity_gate is gate
        gate.acquire_blocking(run_id, owner="lane", cpu_cores=1, memory_mb=32, cancel_event=cancel_event)
        pytest.fail("oversized Docker lane admitted")
    monkeypatch.setattr(DockerHostExecutor, "execute", execute)
    submit(app, "docker")
    assert PullRunner(InProcessClient(app), runner_id="node", workspace_root=tmp_path, capacity_gate=gate).poll_once()
    settled = app.ops.get("demo", "docker")
    assert settled.state == "failed" and settled.error.startswith("capacity_rejected")


def test_workspace_close_retires_late_checkout(tmp_path):
    from dcp.executors import WorkspaceManager
    repo, sha = _init_repo(tmp_path / "repo")
    workspaces = WorkspaceManager(tmp_path / "workspaces")
    with workspaces.ephemeral_checkout(project_id="p", source_repo=repo, commit_sha=sha) as checkout:
        workspaces.close()
        assert checkout.source_dir.is_dir()
    assert not checkout.work_dir.exists()


def test_listener_stops_before_controller_returns(app, monkeypatch):
    from dcp.server import http
    from contextlib import ExitStack

    with ExitStack() as stack:
        # A readable local socket stands in for the listening descriptor; accept hands
        # off a separate connected HTTP stream. This drives the actual selector loop.
        listener, wake = socket.socketpair()
        client, peer = socket.socketpair()
        for sock in (listener, wake, client, peer):
            stack.enter_context(sock)
        server = DCPHTTPServer(("127.0.0.1", 0), http.BaseHTTPRequestHandler, bind_and_activate=False)
        server.socket.close()
        server.socket = listener
        server.lifecycle = app.lifecycle
        accepted = threading.Event()
        def get_request():
            listener.recv(1)
            accepted.set()
            return peer, ("127.0.0.1", 1)
        monkeypatch.setattr(server, "get_request", get_request)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            client.sendall(b"GET / HTTP/1.0\r\n\r\n")
            wake.sendall(b"x")
            assert accepted.wait(1)
            app.lifecycle.shutdown(app, server=server, timeout=1)
            thread.join(.2)
            assert not thread.is_alive() and server.fileno() == -1
        finally:
            server.shutdown()
            server.server_close()


def test_runner_previews_next_candidate_in_least_recently_claimed_project(app):
    for pid in ("proj-a", "proj-b"):
        app.projects.register(replace(app.projects.get("demo").spec, project_id=pid, repository_id=pid))
    submit(app, "recent", pid="proj-a")
    app.ops.claim_next(worker_id="local", project_id="proj-a")
    submit(app, "a-1", pid="proj-a")
    submit(app, "b-1-unrunnable", pid="proj-b", sha="HEAD")
    submit(app, "b-2-ok", pid="proj-b")
    work = InProcessClient(app).request("POST", "/v1/runners/claim", {"runner_id": "runner"})["work"]
    assert (work["operation"]["project_id"], work["operation"]["operation_id"]) == ("proj-b", "b-2-ok")


def test_runner_retries_when_previewed_operation_is_stolen(app, monkeypatch):
    submit(app, "op-1")
    submit(app, "op-2")
    claim = app.ops.claim_next
    def race(**kwargs):
        if next(iter(kwargs["attempt_snapshots"]))[1] == "op-1":
            assert claim(worker_id="other").operation_id == "op-1"
        return claim(**kwargs)
    monkeypatch.setattr(app.ops, "claim_next", race)
    work = InProcessClient(app).request("POST", "/v1/runners/claim", {"runner_id": "runner"})["work"]
    assert work["operation"]["operation_id"] == "op-2"


def test_local_claim_uses_ordered_queue_index_after_analyze(app):
    for n in range(320):
        submit(app, f"item-{n}")
    statements = []
    with app.db.write() as conn:
        conn.execute("UPDATE operations SET available_at=available_at+86400 WHERE operation_id != 'item-319'")
        conn.execute("ANALYZE")
    with app.db.read() as conn:
        conn.set_trace_callback(statements.append)
    try:
        assert app.ops.claim_next(worker_id="worker").operation_id == "item-319"
    finally:
        with app.db.read() as conn:
            conn.set_trace_callback(None)
    query, = [sql for sql in statements if "ORDER BY o.created_at" in sql]
    with app.db.read() as conn:
        plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
    assert "idx_ops_local_queue" in plan and "TEMP B-TREE" not in plan, plan


@pytest.mark.parametrize("old_version", [11, 12])
def test_attempt_snapshot_trigger_installed_on_open(app, old_version):
    with app.db.write() as conn:
        conn.execute("DROP TRIGGER prune_attempt_snapshot")
        conn.execute(f"PRAGMA user_version={old_version}")
    reopened = StateDB(app.db.path)
    try:
        with reopened.read() as conn:
            assert conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name='prune_attempt_snapshot'").fetchone()
        worker_app = ControlPlaneApp(reopened)
        submit(worker_app, "first-runner-claim")
        statements = []
        with reopened.read() as conn:
            conn.set_trace_callback(statements.append)
        try:
            client = InProcessClient(worker_app)
            assert client.request("POST", "/v1/runners/claim", {"runner_id": "r"})["work"]
        finally:
            with reopened.read() as conn:
                conn.set_trace_callback(None)
        assert not any("CREATE TRIGGER" in sql.upper() for sql in statements)
    finally:
        reopened.close()


def test_maintenance_stops_between_jobs_even_without_shutdown_deadline(app, monkeypatch):
    from dcp.server.maintenance import run_storage_maintenance
    pool = WorkerPool(app)
    def stop(**kwargs):
        pool._stop.set()
        return 0
    monkeypatch.setattr(app.db, "prune_terminal", stop)
    monkeypatch.setattr(app.db.cas, "sweep", lambda **kwargs: pytest.fail("started another maintenance job"))
    run_storage_maintenance(pool)
    assert app.lifecycle.remaining() is None
    with app.db.read() as conn:
        assert [r[0] for r in conn.execute("SELECT key FROM meta WHERE key LIKE 'maintenance.%'")] == ["maintenance.terminal"]


def test_http_shutdown_events_exist_before_serving():
    from http.server import BaseHTTPRequestHandler
    with DCPHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler, bind_and_activate=False) as server:
        assert not vars(server)["_accept_stop"].is_set()
        assert vars(server)["_listener_done"].is_set()


def test_shutdown_allows_cancellation_registration_while_signalling(app):
    lifecycle = app.lifecycle
    signalling, release = threading.Event(), threading.Event()
    late = threading.Event()
    class PausedEvent(threading.Event):
        def set(self):
            signalling.set()
            assert release.wait(2)
            super().set()
    def register():
        with lifecycle.cancellation() as event:
            if event.is_set():
                late.set()
    with lifecycle.cancellation(PausedEvent()) as first:
        begin = threading.Thread(target=lifecycle.begin)
        begin.start()
        try:
            assert signalling.wait(1)
            registration = threading.Thread(target=register)
            registration.start()
            assert late.wait(1)
            registration.join(1)
        finally:
            release.set()
            begin.join(1)
        assert first.is_set()


def test_shutdown_signal_runs_lifecycle_and_listener_on_watcher(app):
    from dcp.cli.shutdown_signals import shutdown_signals
    called = []
    done = threading.Event()
    class Listener:
        def stop_accepting(self):
            called.append(threading.get_ident())
            done.set()
    previous = signal.getsignal(signal.SIGTERM)
    with shutdown_signals(app.lifecycle, server=Listener()):
        with app.lifecycle._changed:
            signal.raise_signal(signal.SIGTERM)
            assert not app.lifecycle.stopping.is_set()
        assert done.wait(1)
    assert called != [threading.get_ident()] and app.lifecycle.stopping.is_set()
    assert signal.getsignal(signal.SIGTERM) is previous


@pytest.mark.parametrize("worker", [False, True])
def test_large_delivery_receipt_is_staged_outside_write_transaction(tmp_path, monkeypatch, worker):
    from dcp.core.cas import ContentStore
    app, _, op = _land_with_pending_settlement(tmp_path)
    if worker:
        app.ops.resolve_uncertain("demo", op.operation_id, expected_version=op.version, outcome="queued", evidence={})
        op = app.ops.claim_next(worker_id="recovering")
    writes = []
    put = ContentStore.put_bytes
    def check_writer(store, data, **kwargs):
        with sqlite3.connect(app.db.path, timeout=0) as other:
            other.execute("BEGIN IMMEDIATE")
        writes.append(len(data))
        return put(store, data, **kwargs)
    monkeypatch.setattr(ContentStore, "put_bytes", check_writer)
    evidence = {"log": "e" * 12000}
    try:
        response = app.delivery.resolve_uncertain_operation("demo", op.operation_id, op.version, "succeeded",
                                                            evidence, worker_claim=op.claim_token if worker else None)
        result = response["operation"]["result"]
        assert (result["log"] if worker else result["evidence"]["log"]) == evidence["log"]
        assert writes and app.ops.get("demo", op.operation_id).result == result
        with app.db.read() as conn:
            assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
    finally:
        app.db.close()


def test_removed_api_version_and_trusted_proxy_portal(tmp_path):
    from dcp.core.errors import ValidationError
    from dcp.server import TrustedProxyConfig

    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    assert app.dispatch("GET", "/v2/projects").status == 404
    assert b'class="portal-back-link' not in app.dispatch("GET", "/").raw_bytes
    settings = {
        "enabled": True, "origin": "https://board.example", "allowed_users": ["operator"],
        "identity_header": "X-Test-Identity", "portal_url": "https://home.example/",
        "portal_label": '<Home & "Help">',
    }
    for key in ("homeURL", "allowedUsers", "appId"):
        with pytest.raises(ValidationError, match="unknown"):
            TrustedProxyConfig.from_dict({**settings, key: "ignored"})
    with pytest.raises(ValidationError):
        TrustedProxyConfig.from_dict({**settings, "portal_url": "javascript:alert(1)"})
    app.proxy_access = TrustedProxyConfig.from_dict(settings)
    headers = {"Host": "board.example", "X-Test-Identity": "operator"}
    assert app.dispatch("GET", "/", headers=headers).status == 403
    page = app.dispatch("GET", "/", headers=headers, client_host="127.0.0.1")
    assert page.status == 200
    assert b'&lt;Home &amp; &quot;Help&quot;&gt;' in page.raw_bytes
    local = {"Host": "localhost:8780", "Authorization": "Bearer test"}
    assert app.dispatch("GET", "/v2/projects", headers=local, client_host="127.0.0.1").status == 403


def test_startup_names_the_project_that_requires_a_missing_adapter(app):
    from dcp.core.errors import ValidationError

    app.projects.register(ProjectSpec.from_dict({"id": "orphan", "adapter": "custom.v1"}))
    with pytest.raises(ValidationError, match=r"project orphan: .*custom\.v1"):
        app.reconcile_on_startup()
