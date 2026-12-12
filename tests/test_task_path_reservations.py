"""A task's delivery contract survives surrender of its claim's path reservations."""

from dataclasses import replace

import pytest

from dcp.core import ConflictError, TaskSpec
from dcp.core.tasks.models import changed_spec_fields
from dcp.core.tasks.path_reservations import load_project_config
from dcp.server import WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_land_owned_paths_preflight import _assert_rejected, _claimed_task, _land
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app


@pytest.mark.parametrize("remaining", [("second",), ()], ids=["partial-release", "last-release"])
def test_release_keeps_http_and_worker_delivery_scope(tmp_path, monkeypatch, remaining):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "outside"}, "candidate")
    scope = ("first", *remaining)
    app, original = _claimed_task(tmp_path, bare, scope)
    task, released = app.tasks.release_task_paths("demo", "T", paths=["first"], claim_token=original.claim_token)
    assert released == ["first"]
    assert task.delivery_scope == scope
    assert task.owned_paths == remaining  # release receipt compatibility
    assert task.reserved_paths == remaining
    assert [row["path_prefix"] for row in app.tasks.active_leases("demo")] == list(remaining)
    add(app.tasks, "waiter", "first")
    claim(app.tasks, "waiter")
    assert app.tasks.find_paths_outside_task_scope("demo", "T", ["first"], owned_paths=task.owned_paths) == []
    assert app.tasks.find_paths_outside_task_scope("demo", "T", ["outside"], owned_paths=task.owned_paths) == ["outside"]
    for author_view in (True, False):
        packet = app.tasks.build_task_context("demo", "T", author_view=author_view)
        assert packet["delivery_scope"] == list(scope)
        assert packet["reserved_paths"] == list(remaining)
    _assert_rejected(app, app.tasks.get("demo", "T"), head, "init.txt")

    # With an unverified HTTP diff, the worker must independently reject the same commit.
    monkeypatch.setattr(app, "_authoritative_changed_files", lambda *args, **kwargs: ((), False))
    response = _land(app, task, head, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    operation = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert operation.state == "failed" and "paths outside owned_paths for demo/T: init.txt" in operation.error
    assert _git(bare, "rev-parse", "main") == base


@pytest.mark.parametrize("owned", [(), ("init.txt",), ("init.txt", "second")],
                         ids=["originally-unrestricted", "full-release", "partial-release"])
def test_can_deliver_within_original_scope(tmp_path, owned):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "allowed"}, "candidate")
    app, task = _claimed_task(tmp_path, bare, owned)
    if owned:
        task, _ = app.tasks.release_task_paths("demo", "T", paths=["init.txt"], claim_token=task.claim_token)
    assert task.delivery_scope == (owned or None)
    assert [row["path_prefix"] for row in app.tasks.active_leases("demo")] == list(owned[1:])
    response = _land(app, task, head, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert response.body["changed_files"] == ["init.txt"]
    assert WorkerPool(app).run_once(run_maintenance=False)
    assert app.ops.get("demo", response.body["operation"]["operation_id"]).state == "succeeded"
    assert _git(bare, "show", "main:init.txt") == "allowed"
    done = app.tasks.get("demo", "T")
    assert done.state == "done"
    assert "released_claim_paths" not in done.context


def edit_paths(app, source, paths):
    if source == "patch":
        response = request(app, "PATCH", "tasks/work", {"owned_paths": paths})
        assert response.status in (200, 409), response.body
        return response.body.get("message", "")
    meta = {}
    app.tasks.upsert_external_task("demo", TaskSpec("work", "work", owned_paths=tuple(paths)), out_meta=meta)
    return " ".join(meta["warnings"])


@pytest.mark.parametrize("source", ["patch", "issue"])
def test_preserved_claim_path_replacement_and_decision_resume(tmp_path, source):
    app = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs/shared"]}})
    board = app.tasks
    add(board, "work", "old", "finished")
    worker = claim(board, "work")
    board.release_task_paths("demo", "work", paths=["finished"], claim_token=worker.claim_token)
    card = board.escalate_task("demo", "work", reason="Review", preserve_claim=True)
    add(board, "peer", "docs/shared", "finished")
    claim(board, "peer")
    board.escalate_task("demo", "peer", reason="Review", preserve_claim=True)
    assert not edit_paths(app, source, ["new", "docs/shared", "finished"])
    updated = board.get("demo", "work")
    assert updated.owned_paths == ("new", "docs/shared", "finished")
    assert updated.reserved_paths == ("new", "docs/shared")
    leases = board.active_leases("demo")
    assert [(r["path_prefix"], r["task_id"]) for r in leases] == [("finished", "peer"), ("new", "work")]
    assert "overlaps" in edit_paths(app, source, ["docs"])
    assert board.get("demo", "work").owned_paths == updated.owned_paths
    assert board.active_leases("demo") == leases

    # Restore a missing exclusive row without reacquiring the surrendered or shared path.
    with board.db.write() as conn:
        conn.execute("DELETE FROM path_leases WHERE task_id = 'work'")
    restored = board.submit_decision("demo", "work", action="keep_current_plan",
                                     expected_decision_id=card.context["decision_id"])
    assert restored.claim_token == worker.claim_token and restored.reserved_paths == updated.reserved_paths
    assert [(r["path_prefix"], r["task_id"]) for r in board.active_leases("demo")] == [
        ("finished", "peer"), ("new", "work"),
    ]


def test_conflicting_decision_keeps_card_and_existing_leases(tmp_path):
    app = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs/shared"]}})
    for name in ("work", "peer"):
        add(app.tasks, name, "docs/shared", name)
        claim(app.tasks, name)
    card = app.tasks.escalate_task("demo", "work", reason="Review", preserve_claim=True)
    spec = app.projects.get("demo").spec
    spec.config["tasks"]["shared_non_exclusive_paths"] = []
    app.projects.update_config(spec)
    leases = app.tasks.active_leases("demo")
    with pytest.raises(ConflictError, match="path lease conflict"):
        app.tasks.submit_decision("demo", "work", action="keep_current_plan")
    assert app.tasks.get("demo", "work") == card
    assert app.tasks.active_leases("demo") == leases


@pytest.mark.parametrize("source", ["patch", "issue"])
@pytest.mark.parametrize("config", [
    {"review": {"signoff": {"human_signoff_labels": ["operator-review"]}}},
    {"review": {"pre_land": {"profile_routing_rules": [{"profile": "code_strict", "match_labels": ["operator-review"]}]}}},
])
def test_custom_policy_label_revision_and_delivery_fence(tmp_path, source, config):
    app = make_app(tmp_path, config)
    board = app.tasks
    add(board, "work", "src")
    original = claim(board, "work")

    def edit(labels, *, fenced=False):
        if source == "patch":
            response = request(app, "PATCH", "tasks/work", {"labels": labels})
            assert response.status == (409 if fenced else 200), response.body
        else:
            record, action = board.upsert_external_task("demo", TaskSpec("work", "work", context={"labels": labels}))
            assert action == ("stale_skipped" if fenced else "updated")
            assert record == board.get("demo", "work")
        return board.get("demo", "work")

    updated = edit(["operator-review"])
    assert updated.context["last_spec_change"]["fields"] == ["labels"]
    assert updated.context["spec_rev"] == original.context["spec_rev"] + 1
    assert updated.context["claim_spec_rev"] == original.context["spec_rev"]
    benign = edit(["OPERATOR-REVIEW", "cosmetic"])
    assert benign.context["spec_rev"] == updated.context["spec_rev"]
    board.ack_task_spec("demo", "work", claim_token=original.claim_token, expected_rev=benign.context["spec_rev"])
    fenced = board.acquire_delivery_fence("demo", "work", claim_token=original.claim_token,
                                         operation_id="land", commit_sha="a" * 40)
    assert edit(["cosmetic"], fenced=True) == fenced
    board.release_delivery_fence("demo", "work", operation_id="land")
    assert edit(["cosmetic"]).context["spec_rev"] == benign.context["spec_rev"] + 1


def test_successive_releases_and_new_claim(tmp_path):
    board = make_app(tmp_path).tasks
    add(board, "work", "a", "b")
    original = claim(board, "work")
    for path in ("a", "b"):
        receipt, released = board.release_task_paths("demo", "work", paths=[path], claim_token=original.claim_token)
        assert released == [path]
        assert receipt.delivery_scope == ("a", "b")
    assert receipt.reserved_paths == ()
    assert board.get("demo", "work").owned_paths == ("a", "b")
    board.requeue_task("demo", "work", note="new claim")
    assert "released_claim_paths" not in board.get("demo", "work").context
    assert claim(board, "work").reserved_paths == ("a", "b")
    assert [row["path_prefix"] for row in board.active_leases("demo")] == ["a", "b"]


def test_cancel_discards_released_claim_paths(tmp_path):
    board = make_app(tmp_path).tasks
    add(board, "work", "a", "b")
    original = claim(board, "work")
    board.release_task_paths("demo", "work", paths=["a"], claim_token=original.claim_token)
    board.cancel_task("demo", "work", expected_claim_token=original.claim_token)
    cancelled = board.get("demo", "work")
    assert cancelled.state == "cancelled"
    assert "released_claim_paths" not in cancelled.context


def test_snapshot_ignores_stale_release_and_token_without_claim(tmp_path):
    board = make_app(tmp_path).tasks
    add(board, "work", "a", "b")
    task = claim(board, "work")
    stale = replace(task, state="escalated", context={**task.context, "released_claim_paths": ["a"]})
    assert stale.reservation_snapshot().owned_paths == ("a", "b")
    assert stale.reserved_paths == ()


def test_scope_without_task_uses_caller_paths(tmp_path):
    board = make_app(tmp_path).tasks
    assert board.find_paths_outside_task_scope("demo", "missing", ["a", "b"], owned_paths=["a"]) == ["b"]


@pytest.mark.parametrize(("requested", "conflicts"), [
    ("docs", True), ("docs/shared", False), ("exclusive", True), ("released", False),
])
def test_issue_dependency_cycle_checks_unclaimed_paths_against_preserved_claim(tmp_path, requested, conflicts):
    board = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs/shared"]}}).tasks
    add(board, "holder", "docs/shared", "exclusive", "released")
    holder = claim(board, "holder")
    board.release_task_paths("demo", "holder", paths=["released"], claim_token=holder.claim_token)
    card = board.escalate_task("demo", "holder", reason="Review", preserve_claim=True)
    add(board, "work", "original")
    add(board, "dependent", depends_on=("work",))
    meta = {}
    updated, _ = board.upsert_external_task(
        "demo", TaskSpec("work", "work", depends_on=("dependent",), owned_paths=(requested,)), out_meta=meta,
    )
    assert updated.depends_on == ()
    assert any("dependency cycle" in warning for warning in meta["warnings"])
    assert any("path lease conflict" in warning for warning in meta["warnings"]) == conflicts
    assert updated.owned_paths == (("original",) if conflicts else (requested,))
    assert board.get("demo", "holder") == card
    assert [(r["task_id"], r["path_prefix"]) for r in board.active_leases("demo")] == [("holder", "exclusive")]


@pytest.mark.parametrize(("stored", "expected"), [
    ('{"config":{"tasks":{}}}', {"tasks": {}}), ('{"tasks":{}}', {"tasks": {}}),
    ("", {}), ("[]", {}), ("null", {}), ('{"config":null}', {}), ('{"config":[]}', {}),
])
def test_load_project_config(tmp_path, stored, expected):
    with make_app(tmp_path).db.write() as conn:
        conn.execute("UPDATE projects SET config_json = ? WHERE project_id = 'demo'", (stored,))
        assert load_project_config(conn, "demo") == expected


def test_policy_label_changes_ignore_surrounding_whitespace():
    config = {"review": {"signoff": {"human_signoff_labels": [" operator-review "]}}}
    for before, after, expected in [
        ([], [" Operator-Review "], ["labels"]), ([" Operator-Review "], [], ["labels"]),
        ([" Operator-Review "], ["operator-review"], []),
    ]:
        assert changed_spec_fields({"labels": {"before": before, "after": after}}, project_config=config) == expected


@pytest.mark.parametrize("owned", [(), ("init.txt",), ("init.txt", "still-mine")],
                         ids=["empty", "released-last", "released-one"])
@pytest.mark.parametrize("timing", ["at-submit", "after-queue", "unknown-diff"])
def test_peer_ownership_is_independent_of_delivery_scope(tmp_path, monkeypatch, owned, timing):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "other"}, "update")
    app, author = _claimed_task(tmp_path, bare, owned)
    if owned:
        app.tasks.release_task_paths("demo", "T", paths=["init.txt"], claim_token=author.claim_token)
    add(app.tasks, "peer", "init.txt")
    if timing != "after-queue":
        peer = claim(app.tasks, "peer")
        app.tasks.escalate_task("demo", "peer", reason="review", preserve_claim=True)
    if timing == "unknown-diff":
        monkeypatch.setattr(app, "_authoritative_changed_files", lambda *a, **k: ((), False))
    response = _land(app, author, head, skip_ci_reason="tested locally")
    if timing == "at-submit":
        assert response.status == 409, response.body
        assert not app.ops.list(project_id="demo")
        error = str(response.body)
    else:
        if timing == "after-queue":
            peer = claim(app.tasks, "peer")
        assert response.status == 202, response.body
        assert WorkerPool(app).run_once(run_maintenance=False)
        operation = app.ops.get("demo", response.body["operation"]["operation_id"])
        assert operation.state == "failed", operation
        error = operation.error
    assert "init.txt" in error and "peer" in error
    assert peer.claim_token not in error and author.claim_token not in error
    assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "peer").claim_token == peer.claim_token
    assert [(v["path_prefix"], v["task_id"]) for v in app.tasks.active_leases("demo")] == [
        ("init.txt", "peer"), *((p, "T") for p in owned[1:])
    ]
    assert "delivery_fence" not in app.tasks.get("demo", "T").context


@pytest.mark.parametrize("mode", ["released", "empty", "ready", "new-sibling"])
def test_commit_time_reservation_closes_gap_before_git_cas(tmp_path, monkeypatch, mode):
    from dcp.pipeline import merge

    bare, work, base = _init_bare_and_work(tmp_path)
    path = "src/a.py" if mode == "new-sibling" else "init.txt"
    head = _push_branch_commit(work, base, "candidate", {path: "updated"}, "change")
    owned = {"released": ("init.txt",), "new-sibling": ("src/core.py",)}.get(mode, ())
    app, author = _claimed_task(tmp_path, bare, owned)
    if mode == "released":
        app.tasks.release_task_paths("demo", "T", paths=["init.txt"], claim_token=author.claim_token)
    if mode == "ready":
        author = app.tasks.requeue_task("demo", "T", note="legacy land")
    add(app.tasks, "peer", path)
    queued = _land(app, author, head, skip_ci_reason="tested locally")
    assert queued.status == 202, queued.body
    run = merge._git
    attempts = []

    def attempt_between_fence_and_update(repo, *args, **kwargs):
        if args[:2] == ("update-ref", "refs/heads/main"):
            attempts.append(path)
            assert "peer" not in {task.task_id for task in app.tasks.next_ready_tasks("demo")}
            with pytest.raises(ConflictError, match="held by task T "):
                claim(app.tasks, "peer")
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(merge, "_git", attempt_between_fence_and_update)
    assert WorkerPool(app).run_once(run_maintenance=False)
    result = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert attempts == [path] and result.state == "succeeded", result.error
    assert _git(bare, "show", f"main:{path}") == "updated"
    assert claim(app.tasks, "peer").state == "claimed"


def test_mixed_batch_guard_conflicts_without_partial_holds_or_scope_drift(tmp_path):
    board = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs"]}}).tasks
    add(board, "T", "src")
    author = claim(board, "T")
    receipt, _ = board.release_task_paths("demo", "T", paths=["src"], claim_token=author.claim_token)
    assert receipt.context["spec_rev"] == receipt.context["claim_spec_rev"] == author.context["spec_rev"]
    add(board, "holder", "src/pkg")
    claim(board, "holder")
    add(board, "neighbor", "src/pkg2")
    change = ("src/pkg2/a", "src/pkg/a")
    with pytest.raises(ConflictError, match="held by task holder"):
        board.acquire_delivery_fence("demo", "T", claim_token=author.claim_token,
                                     operation_id="op", commit_sha="1" * 40, changed_paths=change)
    assert "delivery_fence" not in board.get("demo", "T").context
    assert claim(board, "neighbor").state == "claimed"


@pytest.mark.parametrize("protected", [
    {"protected_paths": ["src"]},
    {"merge": {"migration_prefixes": ["src"]}},
    {"goal_catalog": {"repo_relpath": "src/a"}},
])
def test_empty_declaration_does_not_grant_protected_paths(tmp_path, protected):
    board = make_app(tmp_path, protected).tasks
    add(board, "T")
    author = claim(board, "T")
    with pytest.raises(ConflictError, match="protected paths.*src/a"):
        board.acquire_delivery_fence("demo", "T", claim_token=author.claim_token,
                                     operation_id="op", commit_sha="1" * 40, changed_paths=("src/a",),
                                     added_paths=("src/a",), project_config={})
    assert board.get("demo", "T") == author


def test_failed_or_expired_fence_releases_only_its_extra_reservations(tmp_path):
    board = make_app(tmp_path).tasks
    add(board, "T", "src/base.py")
    task = claim(board, "T")
    add(board, "other", "src/new.py")
    kwargs = dict(claim_token=task.claim_token, operation_id="op", commit_sha="1" * 40,
                  changed_paths=("src/base.py", "src/new.py"), added_paths=("src/new.py",))
    board.acquire_delivery_fence("demo", "T", **kwargs)
    with pytest.raises(ConflictError, match="active delivery candidate"):
        board.acquire_delivery_fence("demo", "T", **{**kwargs, "changed_paths": ()})
    board.release_delivery_fence("demo", "T", operation_id="op", fence_token="old")
    with pytest.raises(ConflictError, match="held by task T"):
        claim(board, "other")
    board.release_delivery_fence("demo", "T", operation_id="op")
    assert {t.task_id for t in board.next_ready_tasks("demo")} == {"other"}
    assert board.get("demo", "T").reserved_paths == ("src/base.py",)
    board.acquire_delivery_fence("demo", "T", now=10, lease_seconds=10, **kwargs)
    assert board.claim_task("demo", "other", owner_thread="peer", harness="human", now=21).state == "claimed"


def test_delivery_policy_change_cannot_enable_stale_exception(tmp_path):
    app = make_app(tmp_path)
    board = app.tasks
    add(board, "A", "src/core.py")
    author = claim(board, "A")
    spec = app.projects.get("demo").spec
    spec.config["tasks"] = {"allow_new_sibling_splits": False}
    app.projects.update_config(spec)
    with pytest.raises(ConflictError, match="outside owned_paths"):
        board.acquire_delivery_fence("demo", "A", claim_token=author.claim_token, operation_id="op",
                                     commit_sha="1" * 40, changed_paths=("src/extra.py",),
                                     added_paths=("src/extra.py",), project_config={})
    assert board.get("demo", "A") == author


def test_expired_author_cannot_surrender_or_reacquire_paths(tmp_path):
    from dcp.core import StaleClaimError

    board = make_app(tmp_path).tasks
    add(board, "A", "src")
    task = board.claim_task("demo", "A", owner_thread="author", harness="human", now=1, lease_seconds=10)
    with pytest.raises(StaleClaimError, match="expired"):
        board.release_task_paths("demo", "A", paths=["src"], claim_token=task.claim_token, now=11)
    with pytest.raises(StaleClaimError, match="expired"):
        board.acquire_delivery_fence("demo", "A", claim_token=task.claim_token, operation_id="op",
                                     commit_sha="a" * 40, changed_paths=("src/extra.py",), now=11)
    assert board.get("demo", "A") == task
