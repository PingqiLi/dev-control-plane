"""Durable queue/claim clocks and fencing at the worker, API and CLI entry points."""
import importlib
import json
import shlex
from types import SimpleNamespace

import pytest

from dcp.cli.main import _dispatch_command, build_parser
from dcp.core import TaskSpec, ValidationError
from dcp.server import maintenance, worker
from dcp.server.routers import acceptance

from test_pre_land_gated_review import gated, land
from test_pre_land_remote_pull import FP, claim, pass_review, post, queue, reject_review
from test_pre_land_shadow_review import candidate
from test_rework_arbitration_ui import _apply_merged_reject, _make_app


class Clock:
    def __init__(self):
        self.now = 10000.
        self.on_wait = lambda: None

    def time(self):
        return self.now

    monotonic = time

    def wait(self, seconds):
        assert seconds > 0
        self.now += seconds
        self.on_wait()
        return False

    def is_set(self):
        return False


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(worker, "time", clock)
    monkeypatch.setattr(maintenance, "time", clock)
    monkeypatch.setattr(acceptance, "time", clock)
    return clock


def enqueue(app, clock, *, operation_id="delivery", **settings):
    spec = app.projects.get("demo").spec
    spec.config.setdefault("review", {})["post_land"] = {"auto_route_by_author": False, "default_reviewers": ["claude_opus_high"]}
    spec.config["review"]["pre_land"].update(
        mode="gated", executor="remote_pull", timeout_seconds=900, remote_poll_interval_seconds=30, **settings,
    )
    app.projects.update_config(spec)
    cfg = acceptance.pre_land_config(spec)
    packet = app.db.cas.put_json({"task_id": "T"}).sha256
    op = SimpleNamespace(project_id="demo", operation_id=operation_id, payload={
        "task_id": "T", "target_branch": "main", "commit_sha": "1"*40,
        "authoritative_base_sha": "2"*40, "candidate_tree_oid": "3"*40,
    })
    with app.db.write() as conn:
        job = worker._enqueue_pre_land_job(app.db, conn, op, FP, "gated", False, packet, clock.now,
                                          queue_wait_timeout_seconds=cfg["queue_wait_timeout_seconds"])
    return job, cfg


def wait(app, job, cfg, clock):
    return worker._wait_remote_review(app.db, ("demo", "pre_land_review", FP), job["attempt_id"], cfg, clock)


def stored(app):
    return app.db.kv_get("demo", acceptance.PRE_LAND_QUEUE, FP)[1]


def owner(job):
    return {"claim_token": job["claim_token"], "claim_generation": job["claim_generation"], "worker_id": "remote"}


def test_nine_minutes_queued_then_nine_minutes_executing(queue, clock):
    start = clock.now
    job, cfg = enqueue(queue, clock, queue_wait_timeout_seconds=1800)
    assert job["enqueued_at"] == start and job["queue_deadline"] == start + 1800
    claimed = {}

    def advance_worker():
        elapsed = clock.now - start
        assert elapsed <= 1080
        if elapsed == 300:
            joined, _ = enqueue(queue, clock, operation_id="retry")
            assert joined["operation_id"] == "retry"
            for field in ("enqueued_at", "queue_deadline", "attempt_id"):
                assert joined[field] == job[field]
        if elapsed == 540:
            claimed.update(claim(queue)["job"])
            assert claimed["claimed_at"] == start + 540 and claimed["exec_deadline"] == start + 1440
        if elapsed == 1080:
            post(queue, f"/{FP}/report", {**owner(claimed), "review": pass_review()})

    clock.on_wait = advance_worker
    assert wait(queue, job, cfg, clock)["verdict"] == "pass"
    assert stored(queue)["status"] == "completed" and clock.now == start + 1080


@pytest.mark.parametrize("expires_in_claim", [True, False])
def test_pending_deadline_and_immediate_failed_result(queue, clock, expires_in_claim):
    job, cfg = enqueue(queue, clock, queue_wait_timeout_seconds=15)
    if expires_in_claim:
        clock.now = job["queue_deadline"]
        assert not claim(queue)["claimed"]
        clock.on_wait = lambda: pytest.fail("waited for an already failed job")
    review = wait(queue, job, cfg, clock)
    assert clock.now == job["queue_deadline"]
    assert review["verdict"] == "error" and review["infra_reason"] == "timeout"
    assert stored(queue)["error"] == "queue_timeout" and not claim(queue)["claimed"]


def test_heartbeat_cannot_extend_execution_deadline(queue, clock):
    job, cfg = enqueue(queue, clock)
    claimed = claim(queue, lease_seconds=60)["job"]
    clock.now += 50
    renewed = post(queue, f"/{FP}/heartbeat", {**owner(claimed), "lease_seconds": 3600})
    assert renewed["lease_until"] == stored(queue)["exec_deadline"] == claimed["exec_deadline"]
    clock.now = claimed["exec_deadline"]
    post(queue, f"/{FP}/heartbeat", owner(claimed), 409)
    post(queue, f"/{FP}/report", {**owner(claimed), "review": {"verdict": "uncertain"}}, 409)
    assert wait(queue, job, cfg, clock)["error"] == "execution_timeout"
    assert stored(queue)["status"] == "failed" and not claim(queue)["claimed"]


@pytest.mark.parametrize("complete_retry", [True, False])
def test_waiter_recovers_dead_lease_and_fences_old_worker(queue, clock, complete_retry):
    job, cfg = enqueue(queue, clock)
    first = claim(queue, lease_seconds=5)["job"]
    second = {}
    clock.now = first["lease_until"]

    def replacement():
        if second:
            return
        pending = stored(queue)
        assert pending["status"] == "pending" and pending["claim_token"] is None
        second.update(claim(queue, lease_seconds=5)["job"])
        assert second["claim_generation"] == first["claim_generation"] + 1
        assert second["lease_until"] > clock.now and second["claim_token"] != first["claim_token"]
        assert second["exec_deadline"] == first["exec_deadline"]
        review = {"verdict": "uncertain"}
        for stale in (owner(first), {**owner(second), "claim_generation": first["claim_generation"]}):
            post(queue, f"/{FP}/heartbeat", stale, 409)
            post(queue, f"/{FP}/report", {**stale, "review": review}, 409)
        if complete_retry:
            post(queue, f"/{FP}/report", {**owner(second), "review": review})
            post(queue, f"/{FP}/report", {**owner(second), "claim_generation": 1, "review": review}, 409)

    clock.on_wait = replacement
    result = wait(queue, job, cfg, clock)
    assert result["verdict"] == ("uncertain" if complete_retry else "error")
    if not complete_retry:
        assert stored(queue)["error"] == "lease_expired"
    terminal = stored(queue)
    post(queue, f"/{FP}/report", {**owner(first), "review": {"verdict": "reject"}}, 409)
    assert stored(queue) == terminal


def test_local_slot_starts_execution_clock_on_acquisition(tmp_path, clock, monkeypatch):
    cfg = {"queue_wait_timeout_seconds": 1800, "timeout_seconds": 900}
    flock = worker.fcntl.flock

    def busy(slot, flags):
        clock.now += 540
        monkeypatch.setattr(worker.fcntl, "flock", flock)
        raise BlockingIOError

    monkeypatch.setattr(worker.fcntl, "flock", busy)
    with worker._review_slot(tmp_path, "demo", cfg, clock) as running:
        assert running.deadline == clock.now + 900
        clock.now += 540
        assert not running.is_set()


@pytest.mark.parametrize(("execution_mode", "failovers", "required"), [
    ("parallel", 0, 900), ("escalating", 0, 1800), ("escalating", 1, 2700),
])
def test_serial_execution_budget(queue, execution_mode, failovers, required):
    spec = queue.projects.get("demo").spec
    spec.config.setdefault("review", {})["post_land"] = {"execution_mode": execution_mode, "max_failover_attempts": failovers}
    cfg = spec.config["review"]["pre_land"]
    cfg.update(timeout_seconds=required - 1, reviewer_timeout_seconds=900)
    with pytest.raises(ValidationError, match="timeout_seconds"):
        acceptance.pre_land_config(spec)
    cfg["timeout_seconds"] = required
    assert acceptance.pre_land_config(spec)["timeout_seconds"] == required


@pytest.mark.parametrize("field,value", [("queue_wait_timeout_seconds", 0), ("queue_wait_timeout_seconds", True),
                                         ("queue_wait_timeout_seconds", float("nan")), ("max_claim_attempts", 0)])
def test_invalid_queue_config(queue, field, value):
    spec = queue.projects.get("demo").spec
    spec.config["review"]["pre_land"][field] = value
    with pytest.raises(ValidationError, match=field):
        acceptance.pre_land_config(spec)


def test_third_blocker_requires_locked_rework_before_land(gated, monkeypatch):
    app, spec, _, _, _, head = gated
    spec.config["review"]["post_land"]["max_auto_rejects"] = 3
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "T", {"review_reject_count": 2})
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: reject_review("blocker"))
    assert land(app, head).state == "failed"
    meta = app.tasks.get("demo", "T").context["rework_arbitration_meta"]
    assert (meta["reject_count"], meta["blocker_count"], meta["recommended_action"]) == (3, 1, "lock_rework_checklist")


def test_third_blocker_requires_locked_rework_after_land(tmp_path):
    app = _make_app(tmp_path, config={"review": {"post_land": {"max_auto_rejects": 3}}})
    app.tasks.add_task("demo", TaskSpec("T", "Review candidate"))
    finding = {**reject_review("blocker")["findings"][0], "scope": "core_ac", "evidence_quote": "missing check"}
    summary = _apply_merged_reject(app, "T", [finding], prior_rejects=2)
    assert summary["summary"]["settlements"]["T"]["recommended_action"] == "lock_rework_checklist"


@pytest.mark.parametrize("state", ["queued", "running", "cancel_requested"])
def test_land_wait_timeout_returns_read_only_follow_up(clock, monkeypatch, capsys, state):
    cli = importlib.import_module("dcp.cli.main")
    clock.sleep = clock.wait
    monkeypatch.setattr(cli, "time", clock)
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        return {"operation": {"operation_id": "delivery", "state": state}}

    client = SimpleNamespace(is_local=True, request=request)
    parser = build_parser()
    args = parser.parse_args(["--db", "/tmp/db name", "land", "--project", "demo", "--commit", "a"*40,
                              "--no-preflight", "--wait", "9"])
    assert _dispatch_command(args, client) == 5
    receipt = json.loads(capsys.readouterr().err)
    assert receipt["wait_timed_out"] and receipt["server_still_running"]
    assert receipt["operation_id"] == "delivery" and receipt["operation_state"] == receipt["pre_land_phase"] == state
    follow_up = parser.parse_args(shlex.split(receipt["follow_up_command"])[1:])
    assert follow_up.db == args.db and _dispatch_command(follow_up, client) == 0
    assert calls[0] == ("POST", "/v1/projects/demo/land")
    assert set(calls[1:]) == {("GET", "/v1/projects/demo/operations/delivery")}


def test_worker_passes_budget_remaining_after_checkout(candidate, clock, monkeypatch):
    cli = importlib.import_module("dcp.cli.main")
    monkeypatch.setattr(cli, "time", clock)
    app, _, _, work, base, head = candidate
    job = {
        "fingerprint": FP, "claim_generation": 2, "claim_token": "current", "git_ref": f"refs/dcp/pre-land/{FP[:16]}",
        "authoritative_base_sha": base, "commit_sha": head, "candidate_tree_oid": "3"*40,
        "exec_deadline": clock.now + 900,
    }
    job["exec_deadline"] += 1000  # The remote Core wall clock may differ from this worker.
    claim_response = {"job": job, "remaining_exec_seconds": 900, "task_packet": {}, "project_config": {
        "review": {"pre_land": {"timeout_seconds": 900, "reviewer_timeout_seconds": 300}},
    }}
    readonly = cli.readonly_review_tree

    def slow_checkout(tree):
        clock.now += 540
        return readonly(tree)

    def review(*, project_config, cancel_event, **kwargs):
        assert not cancel_event.is_set()
        assert project_config["review"]["pre_land"] == {"timeout_seconds": 360, "reviewer_timeout_seconds": 300}
        return {"verdict": "pass"}

    monkeypatch.setattr(cli, "readonly_review_tree", slow_checkout)
    monkeypatch.setattr(cli, "run_pre_land_candidate_review", review)
    client = SimpleNamespace(request=lambda method, path, payload: payload)
    args = SimpleNamespace(workdir=work, heartbeat_seconds=45, lease_seconds=600)
    receipt = cli._run_pre_land_job(client, "/reviews", args, claim_response, "remote")
    assert receipt["review"] == {"verdict": "pass"} and receipt["claim_generation"] == 2


def test_worker_stops_on_stale_heartbeat(monkeypatch):
    from dcp.cli.client import _LocalAppError

    cli = importlib.import_module("dcp.cli.main")
    requests = []

    def request(method, path, payload):
        requests.append((method, path, payload))
        raise _LocalAppError(409, {"message": "pre-land review lease expired"})

    def review(workdir, claim, git_lock, *, cancel):
        assert cancel.wait(2), "stale heartbeat did not stop the reviewer"
        return {"verdict": "uncertain"}

    monkeypatch.setattr(cli, "_review_pulled_candidate", review)
    job = {"fingerprint": FP, "claim_token": "old", "claim_generation": 1, "exec_deadline": cli.time.time() + 900}
    args = SimpleNamespace(workdir=None, heartbeat_seconds=.01, lease_seconds=60)
    result = cli._run_pre_land_job(SimpleNamespace(request=request), "/reviews", args, {"job": job}, "remote")
    assert "expired" in result["error"]
    assert requests == [("POST", f"/reviews/{FP}/heartbeat", {**owner(job), "lease_seconds": 60})]


def test_maintenance_recovers_lease_without_waiter(queue, clock):
    enqueue(queue, clock)
    first = claim(queue, lease_seconds=10)["job"]
    clock.now = first["lease_until"]
    pool = worker.WorkerPool(queue)
    pool.run_once()
    pending = stored(queue)
    assert pending["status"] == "pending" and pending["attempt_id"] == first["attempt_id"]
    post(queue, f"/{FP}/heartbeat", owner(first), 409)
    second = claim(queue, lease_seconds=10)["job"]
    clock.now = second["lease_until"]
    pool.run_once()
    assert stored(queue)["error"] == "lease_expired"
