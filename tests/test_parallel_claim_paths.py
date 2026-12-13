"""Plans describe the work. Only an explicit request reserves an ordinary path."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from dcp.core import ConflictError, StaleClaimError, StateDB, ValidationError
from dcp.server import ControlPlaneApp
from test_path_wait_cycles import enqueue, take, wait
from test_shared_non_exclusive_paths_and_lean_context import BASE, PID, add, claim, make_app, post
from test_task_path_reservations import edit_paths


def config(parallel=True):
    return {
        "tasks": {
            "path_mode": "adaptive",
            "parallel_paths": parallel,
            **({"exclusive_path_prefixes": ["docs", "second", "unrelated", "protected", "src"]} if parallel else {}),
            "shared_non_exclusive_paths": ["docs"],
        },
        "protected_paths": ["protected"],
    }


def switch(app, enabled):
    app.projects.update_config(replace(app.projects.get(PID).spec, config=config(enabled)))


def exclusive(board, task, *paths, **options):
    return board.claim_task(PID, task, owner_thread=task, harness="human", exclusive_paths=paths, **options)


def leases(board):
    return {(row["task_id"], row["path_prefix"]) for row in board.active_leases(PID)}


@pytest.mark.parametrize("plan", ("src", "src/feature.py", "docs/shared", "protected/input"))
def test_same_plan_and_parent_can_be_selected_and_claimed_without_holds(tmp_path, plan):
    board = make_app(tmp_path, config()).tasks
    add(board, "A", plan)
    add(board, "B", plan)
    add(board, "C", plan.partition("/")[0])
    assert {t.task_id for t in board.next_ready_tasks(PID, limit=3)} == {"A", "B", "C"}
    for tid in ("A", "B", "C"):
        task = claim(board, tid)
        assert task.context["claim_exclusive_paths"] == []
        assert task.planned_paths == task.owned_paths and not task.reserved_paths
        assert task.planned_paths == ((plan,) if tid != "C" else (plan.partition("/")[0],))
    assert not leases(board)
    # A plan alone never serves as the atomic reservation for a write.
    key = "shared_paths" if plan.startswith("docs/") else "exclusive_paths"
    assert board.validate_delivery_paths(PID, "A", [plan]) == {key: [plan]}


@pytest.mark.parametrize("source", ["patch", "issue"])
def test_overlapping_plan_survives_edit_release_escalation_and_reclaim(tmp_path, source):
    app = make_app(tmp_path, config())
    board = app.tasks
    add(board, "work", "first")
    worker = exclusive(board, "work", "docs/released", "docs/private")
    add(board, "peer", "unrelated")
    exclusive(board, "peer", "second")
    receipt, released = board.release_task_paths(
        PID, "work", paths=["docs/released"], claim_token=worker.claim_token
    )
    assert released == ["docs/released"]
    assert receipt.owned_paths == receipt.planned_paths == ("first",)
    assert receipt.reserved_paths == ("docs/private",)
    assert not edit_paths(app, source, ["second", "docs/released"])
    updated = board.get(PID, "work")
    assert updated.owned_paths == updated.planned_paths == ("second", "docs/released")
    assert updated.reserved_paths == ("docs/private",)
    assert leases(board) == {("work", "docs/private"), ("peer", "second")}
    card = board.escalate_task(PID, "work", reason="Need decision", preserve_claim=True)
    assert card.reserved_paths == ("docs/private",)
    restored = board.submit_decision(PID, "work", action="keep_current_plan",
                                     expected_decision_id=card.context["decision_id"])
    assert restored.claim_token == worker.claim_token and restored.reserved_paths == ("docs/private",)
    with pytest.raises(ConflictError, match="held by task peer"):
        board.validate_delivery_paths(PID, "work", ["second"])
    board.requeue_task(PID, "work", expected_claim_token=worker.claim_token)
    ready = board.get(PID, "work")
    assert "claim_exclusive_paths" not in ready.context and "released_claim_paths" not in ready.context
    assert not claim(board, "work").reserved_paths
    assert leases(board) == {("peer", "second")}


def test_shared_explicit_lease_blocks_only_operational_requests(tmp_path):
    app = make_app(tmp_path, config())
    board = app.tasks
    add(board, "A")
    a = exclusive(board, "A", "./docs/private/", "docs/private")
    assert a.reserved_paths == ("docs/private",)
    assert a.planned_paths == () and a.delivery_scope is None
    add(board, "B", "docs/private/input")
    add(board, "C")
    assert {t.task_id for t in board.next_ready_tasks(PID)} == {"B", "C"}
    with pytest.raises(ConflictError, match="held by task A") as caught:
        exclusive(board, "C", "unrelated", "docs/private/input")
    assert caught.value.detail["paths"] == ["docs/private"]
    assert board.get(PID, "C").state == "ready"
    assert leases(board) == {("A", "docs/private")}
    peer = claim(board, "B")
    assert not peer.reserved_paths
    assert board.validate_delivery_paths(PID, "B", ["docs/another"]) == {"shared_paths": ["docs/another"]}
    op = wait(app, peer, "docs/private/input", now=10)
    assert op.result["path_conflict"]["holder_task_id"] == "A"
    assert not take(app, "op-B", now=13)
    board.release_task_paths(PID, "A", paths=["docs/private"], claim_token=a.claim_token, now=14)
    resumed = take(app, "op-B", now=15)
    assert resumed and app.ops.recheck_path_wait(resumed, paths=["docs/private/input"], now=15) is None
    assert not leases(board)


def test_exclusive_does_not_expand_protected_delivery_permission(tmp_path):
    board = make_app(tmp_path, config()).tasks
    add(board, "A")
    task = exclusive(board, "A", "protected", "src/file")
    with pytest.raises(ConflictError, match="update the task scope"):
        board.validate_delivery_paths(PID, "A", ["protected/data"])
    assert task.planned_paths == () and task.delivery_scope is None
    partial, _ = board.release_task_paths(PID, "A", paths=["src/file"], claim_token=task.claim_token)
    assert partial.reserved_paths == ("protected",) and partial.planned_paths == ()
    assert partial.owned_paths == () and partial.delivery_scope is None
    with pytest.raises(ConflictError, match="update the task scope"):
        board.validate_delivery_paths(PID, "A", ["protected/data"])
    with pytest.raises(StaleClaimError):
        board.release_task_paths(PID, "A", paths=["protected"], claim_token="stale")


@pytest.mark.parametrize("invalid", [None, False, "src", {"src": 1}, [1], [""], ["."], ["./"],
                                      ["../src"], ["/src"], ["src/*"], ["src\\unsafe"], ["./-arg"]])
def test_invalid_exclusive_request_never_acquires_a_claim(tmp_path, invalid):
    board = make_app(tmp_path, config()).tasks
    add(board, "A", "src")
    with pytest.raises(ValidationError, match="exclusive_paths"):
        board.claim_task(PID, "A", owner_thread="author", harness="human", exclusive_paths=invalid)
    assert board.get(PID, "A").state == "ready" and not leases(board)


def test_client_cannot_seed_or_silently_downgrade_exclusivity(tmp_path):
    app = make_app(tmp_path, config(False))
    assert post(app, BASE, {"title": "forged", "context": {"claim_exclusive_paths": []}}).status == 400
    add(app.tasks, "A", "src")
    with pytest.raises(ValidationError, match="parallel_paths"):
        exclusive(app.tasks, "A", "docs/readme")
    assert claim(app.tasks, "A").reserved_paths == ("src",)


def test_upgrade_then_rollback_keeps_existing_claim_semantics(tmp_path):
    app = make_app(tmp_path, config(False))
    board = app.tasks
    add(board, "old", "src", "docs/shared")
    old = claim(board, "old")
    assert old.reserved_paths == ("src", "docs/shared")
    switch(app, True)
    add(board, "work", "src/item")
    add(board, "peer", "extra")
    add(board, "candidate")
    work = claim(board, "work")
    assert work.reserved_paths == ()
    peer = exclusive(board, "peer", "docs/lease")
    with pytest.raises(ConflictError, match="held by task old"):
        exclusive(board, "candidate", "docs/shared/item")
    with pytest.raises(ConflictError, match="held by task old"):
        board.validate_delivery_paths(PID, "work", ["src/item"])
    switch(app, False)
    assert board.get(PID, "old").reserved_paths == old.reserved_paths
    assert board.get(PID, "work").reserved_paths == ()
    board.update_task(PID, "peer", owned_paths=["src"])
    assert board.get(PID, "peer").reserved_paths == peer.reserved_paths == ("docs/lease",)
    assert leases(board) == {("old", "src"), ("peer", "docs/lease")}
    board.update_task(PID, "candidate", owned_paths=["docs/lease"])
    with pytest.raises(ConflictError, match="held by task peer"):
        claim(board, "candidate")
    board.requeue_task(PID, "peer")
    assert claim(board, "candidate").reserved_paths == ("docs/lease",)


def test_uncertain_write_holds_real_files_and_preserves_parallelism(tmp_path):
    app = make_app(tmp_path, config())
    board = app.tasks
    for tid in ("A", "B", "C"):
        add(board, tid, "src/main")
    a = exclusive(board, "A", "src/own", lease_seconds=30, now=1)
    enqueue(app, a, "publish", now=2)
    op = take(app, "publish", now=3)
    board.acquire_delivery_fence(PID, "A", operation_id=op.operation_id, commit_sha=op.payload["commit_sha"],
                                 claim_token=a.claim_token, changed_paths=("src/main", "docs/input", "src/own"),
                                 expected_owner_gen=a.context["owner_gen"], now=4)
    app.ops.finish(PID, "publish", op.claim_token, outcome="uncertain", now=6)
    app.db.close()
    reopened = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    board = reopened.tasks
    assert not board.expire_task_leases(project_id=PID, now=500)
    assert set(board.get(PID, "A").reserved_paths) == {"src/main", "docs/input", "src/own"}
    assert not claim(board, "B").reserved_paths
    with pytest.raises(ConflictError, match="held by task A"):
        board.validate_delivery_paths(PID, "B", ["src/main"], now=500)
    for held in ("src/main", "docs/input", "src/own"):
        with pytest.raises(ConflictError, match="held by task A"):
            exclusive(board, "C", held, now=500)


@pytest.mark.parametrize("should_lock", [True, False])
def test_racing_claims_on_separate_connections(tmp_path, should_lock):
    app = make_app(tmp_path, config())
    other = ControlPlaneApp(StateDB(app.db.path))
    gate = Barrier(2)
    for tid in ("A", "B"):
        add(app.tasks, tid, "src/common")

    def compete(board, tid):
        gate.wait(timeout=5)
        try:
            return exclusive(board, tid, *(["src/common"] if should_lock else [])).task_id
        except ConflictError:
            return None

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(compete, app.tasks, "A"), pool.submit(compete, other.tasks, "B")
        winners = {a.result(), b.result()} - {None}
    assert len(winners) == (1 if should_lock else 2)
    assert leases(app.tasks) == ({(tid, "src/common") for tid in winners} if should_lock else set())
