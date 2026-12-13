"""Only a project's literal exceptions authorize new exclusive reservations."""

from dataclasses import replace

import pytest

from dcp.core import ConflictError, ProjectSpec, StateDB, ValidationError
from dcp.core.tasks.path_scope import path_capabilities, resolve_path_scope_policy
from dcp.server import ControlPlaneApp
from test_shared_non_exclusive_paths_and_lean_context import BASE, PID, add, claim, make_app, post


def parallel(**options):
    return {"tasks": {"path_mode": "adaptive", "parallel_paths": True, **options}}


def request(app, *paths):
    return post(app, BASE + "/worker/claim", {
        "harness": "human", "owner_thread": "author", "exclusive_paths": list(paths),
    })


@pytest.mark.parametrize("options", [{}, {"exclusive_path_prefixes": []}])
def test_denied_by_default_including_direct_api_and_claimed_plan(tmp_path, options):
    app = make_app(tmp_path, parallel(**options))
    add(app.tasks, "worker", "src")
    add(app.tasks, "peer", "src")
    denied = request(app, "src")
    assert denied.status == 400 and "claim without a reservation" in denied.body["message"]
    untouched = app.tasks.get(PID, "worker")
    assert untouched.state == "ready" and not untouched.claim_token
    assert not app.tasks.active_leases(PID)
    assert not claim(app.tasks, "worker").reserved_paths
    assert not claim(app.tasks, "peer").reserved_paths


@pytest.mark.parametrize("value", [
    None, False, "src", {"prefix": "src"}, [None], [42], [[]], [""], ["."], ["././"],
    [".."], ["./-all"], ["/src"], ["C:/src"], ["!src"], ["src/*"], ["src/?"],
    ["src/[ab]"], ["src\\temp"], ["src/../other"], ["ok", " bad"],
])
def test_project_rejects_nonliteral_or_ambiguous_grants(value):
    config = parallel(exclusive_path_prefixes=value)
    for check in (path_capabilities, resolve_path_scope_policy):
        with pytest.raises(ValidationError, match="exclusive_path_prefixes"):
            check(config)
    with pytest.raises(ValidationError, match="exclusive_path_prefixes"):
        ProjectSpec.from_dict({"id": "demo", **config})


@pytest.mark.parametrize("mode", ["legacy", "strict", "read_only", "adaptive"])
def test_grants_require_parallel_mode(mode):
    with pytest.raises(ValidationError, match="parallel_paths"):
        ProjectSpec.from_dict({"id": "demo", "tasks": {
            "path_mode": mode, "exclusive_path_prefixes": ["src/generated"],
        }})


@pytest.mark.parametrize("other", [
    "src", "src/generated-old", "src/generated2/file", "other/src/generated", "src/Generated",
    "src/generated/../other", "./src/generated/*", "src/generated\\more", "src/generated/./../other",
])
def test_reject_parent_sibling_and_mixed_requests_atomically(tmp_path, other):
    app = make_app(tmp_path, parallel(exclusive_path_prefixes=["src/generated"]))
    add(app.tasks, "worker", "src")
    assert request(app, "src/generated/a", other).status == 400
    assert app.tasks.get(PID, "worker").state == "ready" and not app.tasks.active_leases(PID)
    receipt = request(app, "./src/generated//a", "src/generated/a", "src/generated/b")
    assert receipt.status == 200
    assert receipt.body["task"]["reserved_paths"] == ["src/generated/a", "src/generated/b"]


def test_revoking_exception_preserves_current_lease_and_blocks_stale_requests(tmp_path):
    before = parallel(exclusive_path_prefixes=["./docs/generated/", "docs/generated"])
    assert resolve_path_scope_policy(before).exclusive_path_prefixes == ("docs/generated",)
    app = make_app(tmp_path, before)
    add(app.tasks, "owner", "src")
    add(app.tasks, "worker", "docs/generated")
    owner = app.tasks.claim_task(PID, "owner", owner_thread="a", harness="human",
                                 exclusive_paths=["docs/generated"])
    app.projects.update_config(replace(app.projects.get(PID).spec, config=parallel()))
    app.db.close()
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    board = app.tasks
    # A stale caller cannot acquire or discover a holder through a revoked grant.
    denied = request(app, "docs/generated")
    assert denied.status == 400 and "holder_owner" not in denied.body
    board.update_task(PID, "owner", owned_paths=["src/revised"])
    assert board.get(PID, "owner").reserved_paths == owner.reserved_paths
    assert not claim(board, "worker").reserved_paths
    with pytest.raises(ConflictError, match="held by task owner"):
        board.validate_delivery_paths(PID, "worker", ["docs/generated/file"])
    assert board.validate_delivery_paths(PID, "owner", ["docs/generated/file"], project_config=before) == {}
    board.release_task_paths(PID, "owner", paths=["docs/generated"], claim_token=owner.claim_token)
    assert not board.active_leases(PID)
    assert board.validate_delivery_paths(PID, "worker", ["docs/generated/file"]) == {
        "exclusive_paths": ["docs/generated/file"]
    }
