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
