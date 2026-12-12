"""Operation-level waits release worker slots and revalidate ownership before a retry."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.core import ConflictError, StaleClaimError, StateDB
from dcp.core.path_wait import MAX_RETRIES, WAIT_SECONDS
from dcp.core.tasks import path_scope
from dcp.server import ControlPlaneApp
from test_shared_non_exclusive_paths_and_lean_context import add, make_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    return make_app(tmp_path, {"tasks": {"path_mode": "adaptive"}})


def owner(app, tid, *paths, priority=10, lease=3600, now=1):
    add(app.tasks, tid, *paths, priority=priority)
    return app.tasks.claim_task("demo", tid, owner_thread=tid, harness="human", now=now, lease_seconds=lease)


def enqueue(app, task, oid, *, head="1", now=10, token=True, lock=None):
    payload = {"task_id": task.task_id, "expected_owner_gen": task.context["owner_gen"],
               "commit_sha": head * 40, "expected_task_state": task.state,
               "claim_token": task.claim_token if token else None}
    return app.ops.submit(project_id="demo", operation_id=oid, kind="deliver", aggregate_key="task:" + task.task_id,
                          payload=payload, lock_key=lock, authority={"mode": "declarative_land"}, now=now)[0]


def take(app, oid=None, now=11):
    return app.ops.claim_next(worker_id="test", project_id="demo", operation_id=oid, now=now)


def wait(app, task, *paths, now=10, token=True):
    oid = "op-" + task.task_id
    enqueue(app, task, oid, now=now, token=token)
    return app.ops.defer_for_paths(take(app, oid, now=now + 1), paths=paths, now=now + 2)


def release(app, task, *paths, now=20):
    return app.tasks.release_task_paths("demo", task.task_id, claim_token=task.claim_token, paths=paths, now=now)


def test_wake_only_after_last_holder_then_resume_once_even_after_restart(app):
    a = owner(app, "A", "a")
    b = owner(app, "B", "b")
    c = owner(app, "C", "c")
    enqueue(app, a, "waiting", lock="project-lock")
    running = take(app, "waiting")
    op = app.ops.defer_for_paths(running, paths=["a", "b/item", "c/item"], now=12)
    assert op.state == "queued" and op.available_at > 12 and not op.claim_token and not op.worker_id
    assert not op.lease_until and not op.cancel_requested and op.error is None
    assert len(op.result["path_wait"]["blockers"]) == 2
    assert op.result["path_conflict"]["holder_task_id"] == "B"
    assert not any(t.claim_token in json.dumps(op.result) for t in (a, b, c))
    assert app.tasks.get("demo", "A") == a and app.tasks.get("demo", "B") == b
    assert not app.tasks.get("demo", "A").depends_on
    with app.db.read() as conn:
        attempt = conn.execute("SELECT * FROM execution_attempts WHERE operation_id='waiting'").fetchone()
        assert attempt["state"] == "cancelled" and attempt["error"] == "deferred_for_paths"
    with pytest.raises(StaleClaimError):
        app.ops.finish("demo", "waiting", running.claim_token, outcome="succeeded")
    app.ops.submit(project_id="demo", operation_id="other", aggregate_key="other", lock_key="project-lock",
                   kind="verify", payload={}, authority={}, now=12)
    other = take(app, now=12)
    assert other.operation_id == "other"
    app.ops.finish("demo", "other", other.claim_token, outcome="succeeded", now=13)
    release(app, b, "b", now=13)
    assert not take(app, "waiting", now=14)
    reopened = ControlPlaneApp(StateDB(app.db.path))
    release(reopened, c, "c", now=15)
    ready = reopened.ops.get("demo", "waiting")
    assert ready.available_at == 15 and ready.result["path_wait"]["status"] == "ready"
    with reopened.db.write() as conn:
        reopened.coordination.notify_released(conn, "demo", "C", 16)
    assert reopened.ops.get("demo", "waiting").version == ready.version
    with ThreadPoolExecutor(max_workers=2) as pool:
        records = list(pool.map(lambda _: take(reopened, "waiting", now=16), range(2)))
    resumed, = [record for record in records if record]
    assert resumed.attempts == 2 and resumed.claim_token != running.claim_token
    assert reopened.ops.recheck_path_wait(resumed, paths=["a", "b/item", "c/item"], now=16) is None
    with pytest.raises(StaleClaimError):
        reopened.ops.defer_for_paths(running, paths=["a"], now=16)
    assert reopened.ops.get("demo", "waiting") == resumed


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("reverse", [True, False])
def test_breaks_cycle_once_without_discarding_work_or_releasing_other_prefixes(app, count, reverse):
    tasks = [owner(app, f"T{i}", f"src/{i}", f"extra/{i}", priority=10 + i) for i in range(count)]
    for i in (reversed(range(count)) if reverse else range(count)):
        wait(app, tasks[i], f"src/{(i+1)%count}/part")
    # The stable lowest-priority author yields only the prefix blocking its predecessor.
    loser = tasks[-1]
    kept = app.tasks.get("demo", loser.task_id)
    assert kept.reserved_paths == (f"extra/{count-1}",) and kept.claim_token == loser.claim_token
    assert kept.owned_paths == loser.owned_paths and kept.context["spec_rev"] == loser.context["spec_rev"]
    waiting = app.ops.get("demo", "op-" + loser.task_id)
    assert waiting.result["path_wait"]["yielded_paths"] == [f"src/{count-1}"]
    assert waiting.payload["commit_sha"] == "1" * 40
    # Each winner frees the next author's path. The loser must check its own surrendered path again.
    for step, i in enumerate([*reversed(range(count-1)), count-1]):
        op = take(app, now=13 + step)
        assert op.operation_id == "op-" + tasks[i].task_id
        paths = [f"src/{(i+1)%count}/part", f"src/{i}/part"]
        assert app.ops.recheck_path_wait(op, paths=paths, now=13 + step) is None
        app.ops.finish("demo", op.operation_id, op.claim_token, outcome="succeeded", now=13 + step)
        app.tasks.complete_task("demo", tasks[i].task_id, now=13 + step)
    assert not take(app, now=20)


@pytest.mark.parametrize("reason", ["fenced", "unknown", "pending", "tokenless", "changed"])
def test_cycle_must_not_preempt_unsafe_candidate(app, reason):
    a = owner(app, "A", "a", priority=40)
    b = owner(app, "B", "b", priority=10)
    wait(app, a, "b", token=reason != "tokenless")
    if reason == "fenced":
        app.tasks.acquire_delivery_fence("demo", "A", claim_token=a.claim_token, commit_sha="a"*40,
                                         operation_id="applying", changed_paths=("a",), now=13)
    elif reason == "unknown":
        other, _ = app.ops.submit(project_id="demo", operation_id="other", aggregate_key="task:A", kind="deliver",
                                  payload={"task_id": "A"}, authority={"mode": "external"}, now=13)
        active = take(app, other.operation_id, now=13)
        app.ops.finish("demo", "other", active.claim_token, outcome="uncertain", now=13)
    elif reason == "pending":
        app.tasks.update_task_context("demo", "A", {"merged_pending_settlement": {"operation_id": "unknown"}})
    elif reason == "changed":
        app.tasks.update_task("demo", "A", title="different", now=13)
    wait(app, b, "a", now=13)
    assert app.tasks.get("demo", "A").reserved_paths == ("a",)
    assert app.tasks.get("demo", "B").reserved_paths == ("b",)


def test_release_before_registration_and_third_party_takeover(app):
    a = owner(app, "A", "a")
    b = owner(app, "B", "b")
    enqueue(app, a, "op")
    running = take(app)
    release(app, b, "b", now=12)
    ready = app.ops.defer_for_paths(running, paths=["b"], now=13)
    assert ready.available_at == 13 and ready.result["path_wait"]["status"] == "ready"
    owner(app, "C", "b", now=14)
    retry = take(app, "op", now=14)
    blocked = app.ops.recheck_path_wait(retry, paths=["b"], now=14)
    assert blocked.state == "queued" and blocked.result["path_conflict"]["holder_task_id"] == "C"
    assert blocked.result["path_wait"]["started_at"] == 13
    with app.db.write() as conn:
        app.coordination.notify_released(conn, "demo", "B", 15)
    assert not take(app, now=15)


def test_superseding_wait_preserves_replay_and_never_cancels_active_attempt(app):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    original = wait(app, a, "b")
    assert enqueue(app, a, original.operation_id, now=14) == original
    with pytest.raises(ConflictError, match="already waiting"):
        enqueue(app, a, "duplicate", now=14)
    with pytest.raises(StaleClaimError):
        enqueue(app, a, "unbound", head="f", token=False, now=14)
    assert app.ops.get("demo", original.operation_id) == original
    replacement = enqueue(app, a, "replacement", head="2", now=15)
    old = app.ops.get("demo", original.operation_id)
    assert old.state == "cancelled" and old.result["path_wait"]["status"] == "superseded"
    resumed = take(app, "replacement", now=16)
    enqueue(app, a, "newer", head="3", now=17)
    assert app.ops.get("demo", replacement.operation_id) == resumed
    assert not take(app, now=17)


@pytest.mark.parametrize("reason", ["cancel", "expire", "requeue", "edit"])
def test_revocation_and_stale_claim_are_terminal(app, reason):
    a = owner(app, "A", "a", lease=15 if reason == "expire" else 3600)
    b = owner(app, "B", "b")
    waiting = wait(app, a, "b")
    if reason == "cancel":
        app.ops.request_cancel("demo", waiting.operation_id, now=14)
    elif reason == "expire":
        app.tasks.expire_task_leases(project_id="demo", now=17)
    elif reason == "requeue":
        app.tasks.requeue_task("demo", "A", expected_claim_token=a.claim_token, now=14)
        app.tasks.claim_task("demo", "A", owner_thread="new", harness="human", now=15)
    else:
        app.tasks.update_task("demo", "A", title="revised", now=14)
    release(app, b, "b", now=18)
    if reason == "edit":
        retry = take(app, now=19)
        stale = app.ops.recheck_path_wait(retry, paths=["a"], now=19)
        assert stale.state == "failed" and stale.result["error_code"] == "path_wait_stale"
    else:
        assert not take(app, now=19)
        assert app.ops.get("demo", waiting.operation_id).state == "cancelled"


@pytest.mark.parametrize("exhaust", ["time", "retries"])
def test_wait_has_deadline_and_retry_budget(app, exhaust):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    waiting = wait(app, a, "b")
    assert waiting.result["path_wait"]["deadline"] == 12 + WAIT_SECONDS
    while waiting.state == "queued":
        at = 12 + WAIT_SECONDS if exhaust == "time" else waiting.available_at
        assert not take(app, now=waiting.available_at - 0.01)
        resumed = take(app, now=at)
        waiting = app.ops.recheck_path_wait(resumed, paths=["b"], now=at)
        assert waiting.attempts <= MAX_RETRIES + 1
    assert waiting.state == "failed" and waiting.error == "path_wait_timeout"
    assert waiting.result["path_wait"]["status"] == "timed_out" and waiting.result["next_action"]
    assert app.tasks.get("demo", "A") == a and not take(app, now=at+1)


def test_cancel_request_wins_race_with_deferral(app):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    enqueue(app, a, "op")
    attempt = take(app)
    app.ops.request_cancel("demo", "op", now=12)
    result = app.ops.defer_for_paths(attempt, paths=["b"], now=12)
    assert result.state == "cancelled"
    assert not take(app, now=100)


def test_long_paths_have_bounded_receipts_and_no_truncated_yield(app):
    path = "文" * 490
    a = owner(app, "A", "a")
    b = owner(app, "B", path)
    waiting = wait(app, a, path)
    assert len(json.dumps(waiting.result, separators=(",", ":"))) <= 2048
    assert waiting.result["path_wait"]["truncated"]
    wait(app, b, "a")
    assert app.tasks.get("demo", "B").reserved_paths == (path,)
    assert app.tasks.get("demo", "A").reserved_paths == ("a",)
    release(app, b, path, now=13)
    assert take(app, "op-A", now=14).attempts == 2


def test_hot_waiter_keeps_fifo_position_after_release_and_yields_only_when_safe(app):
    a = owner(app, "A", "a")
    b = owner(app, "B", "b")
    waiting = wait(app, a, "b")
    app.ops.submit(project_id="demo", operation_id="fresh", kind="verify", payload={}, authority={},
                   aggregate_key="other", now=13)
    release(app, b, "b", now=14)
    assert take(app, now=14).operation_id == waiting.operation_id


def test_stale_claim_or_task_edit_cannot_replace_saved_wait(app):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    waiting = wait(app, a, "b")
    app.ops.request_cancel("demo", waiting.operation_id, now=13)
    with pytest.raises(StaleClaimError):
        app.ops.defer_for_paths(waiting, paths=["a"], now=13)
    assert app.ops.get("demo", waiting.operation_id).result["path_wait"]["status"] == "cancelled"


def test_adaptive_only_and_pending_fence_cannot_register_wait(app):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    enqueue(app, a, "op")
    op = take(app)
    app.tasks.acquire_delivery_fence("demo", "A", claim_token=a.claim_token, commit_sha="a" * 40,
                                     operation_id="applying", changed_paths=("a",), now=11)
    with pytest.raises(ConflictError, match="cannot suspend"):
        app.ops.defer_for_paths(op, paths=["b"], now=12)
    app.tasks.release_delivery_fence("demo", "A", operation_id="applying", now=13)
    with pytest.raises(ConflictError, match="outside owned_paths"):
        app.ops.defer_for_paths(op, paths=["b", ".github/workflows/code.yml"], now=13)
    spec = app.projects.get("demo").spec
    spec.config["tasks"]["path_mode"] = "strict"
    app.projects.update_config(spec)
    with pytest.raises(ConflictError, match="adaptive"):
        app.ops.defer_for_paths(op, paths=["b"], now=14)
    assert app.ops.get("demo", "op") == op


def test_newer_candidate_arriving_before_wait_registration_retires_old_attempt(app):
    a = owner(app, "A", "a")
    owner(app, "B", "b")
    enqueue(app, a, "old")
    active = take(app)
    enqueue(app, a, "new", head="2", now=12)
    retired = app.ops.defer_for_paths(active, paths=["b"], now=13)
    assert retired.state == "cancelled" and retired.result["error_code"] == "path_wait_superseded"
    assert take(app, now=14).operation_id == "new"


def test_live_holder_generation_is_rechecked_and_expiry_notifies_waiter(app):
    a = owner(app, "A", "a")
    b = owner(app, "B", "b", lease=14)
    prior = wait(app, a, "b")
    assert prior.result["path_conflict"]["holder_owner_gen"] == b.context["owner_gen"]
    assert app.tasks.expire_task_leases(project_id="demo", now=15)
    assert app.ops.get("demo", "op-A").available_at == 15
    next_b = app.tasks.claim_task("demo", "B", owner_thread="new", harness="human", now=16)
    retry = take(app, now=16)
    waiting = app.ops.recheck_path_wait(retry, paths=["b"], now=17)
    assert waiting.result["path_conflict"]["holder_owner_gen"] == next_b.context["owner_gen"]
    assert waiting.state == "queued" and waiting.available_at > 17
