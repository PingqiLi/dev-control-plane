"""Operation-owned path reservations have a different lifetime from normal claims."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from dcp.core import ConflictError, StaleClaimError, StateDB
from dcp.core.tasks.models import has_active_delivery_fence
from dcp.core.tasks.path_inputs import reserved_paths
from dcp.server import ControlPlaneApp, WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit, _resolve
from test_path_scope_option_c import _land
from test_path_wait_cycles import owner, enqueue, take
from test_shared_non_exclusive_paths_and_lean_context import add, make_app


def setup_delivery(tmp_path, **fields):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive"}})
    a = owner(app, "A", "src/a", "src/released", lease=30)
    app.tasks.release_task_paths("demo", "A", claim_token=a.claim_token, paths=["src/released"], now=2)
    enqueue(app, a, "publish", now=3)
    op = take(app, "publish", now=4)
    kwargs = dict(claim_token=a.claim_token, operation_id=op.operation_id, commit_sha=op.payload["commit_sha"],
                  changed_paths=("src/a", "src/released", "src/new"), added_paths=("src/new",),
                  expected_owner_gen=a.context["owner_gen"], expected_task_state="claimed", expected_spec_rev=1,
                  now=5)
    kwargs.update(fields)
    return app, a, op, kwargs


def assert_held(app, author, now=500):
    board = app.tasks
    assert board.expire_task_leases(project_id="demo", now=now) == []
    live = board.get("demo", "A")
    assert live.claim_token == author.claim_token
    assert has_active_delivery_fence(live.context, now=now)
    assert live.planned_paths == ("src/a", "src/released")
    retained = {"src/a", "src/released", "src/new"}
    assert set(live.reserved_paths) == set(reserved_paths(live, now=now).paths) == retained
    assert {row["path_prefix"] for row in board.active_leases("demo")} == retained
    assert author.claim_token not in str(board.active_leases("demo"))
    for name in ("src/a", "src/released", "src/new", "src"):
        with pytest.raises(ConflictError, match="held by task A"):
            board.validate_delivery_paths("demo", "B", [name], now=now)
    with pytest.raises(ConflictError):
        board.claim_task("demo", "B", owner_thread="peer", harness="human", now=now)
    assert "B" not in {t.task_id for t in board.next_ready_tasks("demo")}


@pytest.mark.parametrize("transition", ["lease_lost", "uncertain", "cancel_requested"])
@pytest.mark.parametrize("outcome", ["failed", "cancelled", "queued"])
def test_live_fence_survives_expiry_and_restart_and_retires_on_authorized_resolution(tmp_path, transition, outcome):
    app, a, op, kwargs = setup_delivery(tmp_path)
    add(app.tasks, "B", "src/new")
    app.tasks.acquire_delivery_fence("demo", "A", **kwargs)
    if transition == "cancel_requested":
        app.ops.request_cancel("demo", op.operation_id, now=20)
        assert_held(app, a)
    if transition == "uncertain":
        unknown = app.ops.finish("demo", "publish", op.claim_token, outcome="uncertain", now=6)
    else:
        unknown, = app.ops.expire_leases(now=200)
    assert unknown.state == "uncertain"
    app.db.close()
    reopened = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    board = reopened.tasks
    assert_held(reopened, a)
    before = board.get("demo", "A")
    for action in (
        lambda: board.requeue_task("demo", "A", expected_claim_token=a.claim_token, now=500),
        lambda: board.cancel_task("demo", "A", expected_claim_token=a.claim_token, now=500),
        lambda: board.update_task("demo", "A", owned_paths=["other"], now=500),
        lambda: board.release_task_paths("demo", "A", paths=["src/a"], claim_token=a.claim_token, now=500),
        lambda: board.escalate_task("demo", "A", reason="pause", now=500),
        lambda: board.complete_task("demo", "A", expected_claim_token=a.claim_token, now=500),
        lambda: board.rekey_local_task("demo", "A", "renamed", now=500),
    ):
        with pytest.raises((ConflictError, StaleClaimError)):
            action()
    board.release_delivery_fence("demo", "A", operation_id="publish", now=500)
    assert board.get("demo", "A") == before
    assert _resolve(reopened, unknown, outcome=outcome, expected_version=unknown.version-1).status == 409
    assert_held(reopened, a)
    assert _resolve(reopened, unknown, outcome=outcome, evidence={"confirmed": "not applied"}).status == 200
    assert _resolve(reopened, unknown, outcome=outcome).status == 409
    assert "delivery_fence" not in board.get("demo", "A").context
    assert board.expire_task_leases(project_id="demo", now=501)[0]["task_id"] == "A"
    assert board.claim_task("demo", "B", owner_thread="peer", harness="human", now=502).state == "claimed"


def test_in_flight_cannot_be_reaped_or_replaced_on_the_other_connection(tmp_path):
    app, a, op, kwargs = setup_delivery(tmp_path)
    add(app.tasks, "B", "src/new")
    app.tasks.acquire_delivery_fence("demo", "A", **kwargs)
    other = ControlPlaneApp(StateDB(app.db.path))
    gate = Barrier(2)

    def reap():
        gate.wait(timeout=5)
        return app.tasks.expire_task_leases(now=500)

    def compete():
        gate.wait(timeout=5)
        with pytest.raises(ConflictError):
            other.tasks.claim_task("demo", "B", owner_thread="peer", harness="human", now=500)

    with ThreadPoolExecutor(2) as pool:
        reaper, competitor = pool.submit(reap), pool.submit(compete)
        assert reaper.result() == [] and competitor.result() is None
    app.ops.finish("demo", "publish", op.claim_token, outcome="failed", now=501)
    assert "delivery_fence" not in other.tasks.get("demo", "A").context
    assert other.tasks.claim_task("demo", "B", owner_thread="peer", harness="human", now=502).state == "claimed"


def test_pre_upgrade_uncertain_fence_is_hydrated_only_when_owner_and_head_match(tmp_path):
    app, a, op, kwargs = setup_delivery(tmp_path)
    add(app.tasks, "B", "src/new")
    app.tasks.acquire_delivery_fence("demo", "A", **kwargs)
    app.ops.finish("demo", "publish", op.claim_token, outcome="uncertain", now=6)
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET context_json=json_remove(context_json, '$.delivery_fence.delivery_attempt') "
                     "WHERE task_id='A'")
    app.db.close()
    reopened = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    assert_held(reopened, a)
    assert reopened.tasks.get("demo", "A").context["delivery_fence"]["delivery_attempt"] == op.attempts


@pytest.mark.parametrize("mode", ["strict", "adaptive"])
def test_non_legacy_requires_real_author_and_checks_pinned_revision_inside_transaction(tmp_path, mode):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode}})
    board = app.tasks
    add(board, "A", "src")
    kwargs = dict(operation_id="test", changed_paths=("src/a",), commit_sha="1" * 40,
                  project_config={"tasks": {"path_mode": "legacy"}})
    with pytest.raises(StaleClaimError, match="claim_token"):
        board.acquire_delivery_fence("demo", "A", **kwargs)
    a = board.claim_task("demo", "A", owner_thread="author", harness="codex")
    with pytest.raises(StaleClaimError, match="claim_token"):
        board.acquire_delivery_fence("demo", "A", **kwargs)
    current, *_ = board.update_task("demo", "A", acceptance=["new criterion"])
    board.ack_task_spec("demo", "A", claim_token=a.claim_token, expected_rev=2)
    kwargs.pop("project_config")
    with pytest.raises(StaleClaimError, match="revision"):
        board.acquire_delivery_fence("demo", "A", claim_token=a.claim_token, expected_spec_rev=1, **kwargs)
    assert "delivery_fence" not in board.get("demo", "A").context
    scoped = board.acquire_delivery_fence("demo", "A", claim_token=a.claim_token,
                                          expected_spec_rev=current.context["spec_rev"], **kwargs)
    assert scoped.context["delivery_fence"]["operation_id"] == "test"


@pytest.mark.parametrize("mutation", ["head", "generation", "task", "state", "expired", "unknown"])
def test_cannot_attach_to_a_different_attempt_or_unknown_outcome(tmp_path, mutation):
    app, a, op, kwargs = setup_delivery(tmp_path)
    if mutation == "head":
        kwargs["commit_sha"] = "d"*40
    elif mutation == "generation":
        kwargs["expected_owner_gen"] = 0
    elif mutation == "task":
        other = owner(app, "B", "b")
        kwargs.update(claim_token=other.claim_token, changed_paths=("b",))
    elif mutation == "state":
        app.ops.request_cancel("demo", "publish", now=5)
    elif mutation == "expired":
        kwargs["now"] = 140
    else:
        app.ops.finish("demo", "publish", op.claim_token, outcome="uncertain", now=5)
    with pytest.raises(StaleClaimError):
        app.tasks.acquire_delivery_fence("demo", "B" if mutation == "task" else "A", **kwargs)
    assert app.tasks.get("demo", "A").state == "claimed"
    assert "delivery_fence" not in app.tasks.get("demo", "A").context


def test_real_remote_ambiguous_put_must_hold_all_files_past_deadline(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dcp.providers import MergeOutcomeUnknown

    bare, work, original = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, original, "main", {"src/a": "a", "src/released": "old"}, "seed")
    head = _push_branch_commit(work, base, "candidate",
                               {"src/a": "new a", "src/released": "new", "src/new": "added"}, "deliver")
    spec = replace(_make_project(bare), provider="github")
    spec.config["merge"]["local_only"] = False
    spec.config["tasks"] = {"path_mode": "adaptive"}
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(spec)
    add(app.tasks, "A", "src/a", "src/released")
    a = app.tasks.claim_task("demo", "A", owner_thread="author", harness="human")
    app.tasks.release_task_paths("demo", "A", claim_token=a.claim_token, paths=["src/released"])
    add(app.tasks, "B", "src/new")
    pr = SimpleNamespace(base_branch="main", base_sha=base, head_sha=head, merged=False)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *args: pr)

    def lost(*args, **kwargs):
        raise MergeOutcomeUnknown("remote response unavailable")

    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lost)
    queued = _land(app, a, head, pr_number=7)
    assert queued.status == 202, queued.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert op.state == "uncertain", op.error
    fence = app.tasks.get("demo", "A").context["delivery_fence"]
    app.db.close()
    reopened = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    assert_held(reopened, a, now=fence["expires_at"] + 3600)
    assert _git(bare, "rev-parse", "main") == base
    assert _resolve(reopened, op, outcome="failed", evidence={"confirmed": "not applied"}).status == 200
    assert not has_active_delivery_fence(reopened.tasks.get("demo", "A").context)


def test_queued_payload_cannot_be_reattributed_with_current_token_or_current_revision(tmp_path):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive"}})
    a = owner(app, "A", "a")
    enqueue(app, a, "no-token", token=False)
    op = take(app, "no-token")
    with pytest.raises(StaleClaimError, match="original claim token"):
        app.tasks.acquire_delivery_fence("demo", "A", claim_token=a.claim_token, operation_id=op.operation_id,
                                         commit_sha=op.payload["commit_sha"], changed_paths=("a",), now=12)
    app.ops.finish("demo", op.operation_id, op.claim_token, outcome="failed", now=13)
    payload = {**op.payload, "claim_token": a.claim_token, "expected_path_spec_rev": 1}
    app.ops.submit(project_id="demo", operation_id="old", kind="deliver", aggregate_key="task:A", payload=payload,
                   authority={"mode": "declarative_land"}, now=14)
    active = take(app, "old", now=15)
    app.tasks.update_task("demo", "A", acceptance=["different"], now=16)
    app.tasks.ack_task_spec("demo", "A", claim_token=a.claim_token, expected_rev=2, now=17)
    with pytest.raises(StaleClaimError, match="revision"):
        app.tasks.acquire_delivery_fence("demo", "A", claim_token=a.claim_token, operation_id=active.operation_id,
                                         commit_sha=active.payload["commit_sha"], changed_paths=("a",),
                                         expected_spec_rev=2, now=18)
    assert "delivery_fence" not in app.tasks.get("demo", "A").context


def test_old_worker_cannot_fence_a_retried_candidate(tmp_path):
    app, a, first, kwargs = setup_delivery(tmp_path)
    app.tasks.acquire_delivery_fence("demo", "A", operation_claim_token=first.claim_token, **kwargs)
    pending = app.ops.finish("demo", "publish", first.claim_token, outcome="uncertain", now=6)
    assert _resolve(app, pending, outcome="queued", evidence={"confirmed": "not applied"}).status == 200
    retry = take(app, "publish", now=8)
    kwargs["now"] = 9
    with pytest.raises(StaleClaimError, match="operation attempt"):
        app.tasks.acquire_delivery_fence("demo", "A", operation_claim_token=first.claim_token, **kwargs)
    assert "delivery_fence" not in app.tasks.get("demo", "A").context
    active = app.tasks.acquire_delivery_fence("demo", "A", operation_claim_token=retry.claim_token, **kwargs)
    assert active.context["delivery_fence"]["delivery_attempt"] == retry.attempts == 2


def test_mismatched_pre_upgrade_fence_expires_without_holding_unrelated_work(tmp_path):
    app, a, op, kwargs = setup_delivery(tmp_path)
    app.tasks.acquire_delivery_fence("demo", "A", **kwargs)
    app.ops.finish("demo", "publish", op.claim_token, outcome="uncertain", now=6)
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET context_json=json_set(json_remove(context_json, "
                     "'$.delivery_fence.delivery_attempt'), '$.delivery_fence.commit_sha', ?) "
                     "WHERE task_id='A'", ("c"*40,))
    app.db.close()
    reopened = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    assert reopened.tasks.expire_task_leases(now=500)[0]["task_id"] == "A"
    assert reopened.tasks.get("demo", "A").state == "ready"
