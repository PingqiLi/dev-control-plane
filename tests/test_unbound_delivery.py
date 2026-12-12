"""Unbound delivery cannot overwrite an active reservation, or race one between validation and CAS."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from dcp.core import ConflictError, StaleClaimError, StateDB, ValidationError
from dcp.core.errors import DetailedConflictError
from dcp.core.tasks.unbound_delivery import MAX_PATHS, active_unbound, check_unbound, reserve_unbound
from dcp.server import ControlPlaneApp, WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _setup_app
from test_pre_land_gated_review import candidate, github_pr
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app


def operation(app, oid="op", *, now=10, payload=None, run=True):
    queued, _ = app.ops.submit(project_id="demo", operation_id=oid, kind="deliver", aggregate_key=oid,
                                payload=payload or {"commit_sha": "a"*40}, authority={}, now=now)
    if run:
        return app.ops.claim_next(worker_id="delivery", operation_id=oid, now=now, lease_seconds=30)
    return queued


def held(db):
    with db.read() as conn:
        return {row["path"] for row in active_unbound(conn, "demo")}


@pytest.mark.parametrize("endpoint", ["land", "deliver"])
def test_http_preflight_protects_claimed_paths_even_without_task_identity(tmp_path, endpoint):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "overwritten"}, "unbound")
    app = _setup_app(tmp_path, bare)
    add(app.tasks, "owner", "init.txt")
    owner = claim(app.tasks, "owner")
    result = request(app, "POST", endpoint, {"commit_sha": head, "aggregate_key": "release",
                                             "changed_files": ["elsewhere"], "changed_files_verified": True})
    assert result.status == 409 and result.body["detail"]["holder_task_id"] == "owner"
    assert result.body["detail"]["path"] == "init.txt"
    assert not app.ops.list(project_id="demo")
    assert app.tasks.get("demo", "owner") == owner
    assert _git(bare, "rev-parse", "main") == base


def test_peer_acquires_after_submission_before_final_write(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "overwritten"}, "late conflict")
    app = _setup_app(tmp_path, bare)
    queued = request(app, "POST", "deliver", {"commit_sha": head, "aggregate_key": "release"})
    assert queued.status == 202, queued.body
    add(app.tasks, "owner", "init.txt")
    owner = claim(app.tasks, "owner")
    assert WorkerPool(app).run_once(run_maintenance=False)
    result = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert result.state == "failed" and "owner" in result.error
    assert app.tasks.get("demo", "owner") == owner
    assert _git(bare, "rev-parse", "main") == base and not held(app.db)


def test_claim_attempt_during_real_unbound_ref_update(tmp_path, monkeypatch):
    from dcp.pipeline import merge

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "own"}, "unbound")
    app = _setup_app(tmp_path, bare)
    add(app.tasks, "peer", "init.txt")
    queued = request(app, "POST", "land", {"commit_sha": head, "skip_ci_reason": "tested"})
    assert queued.status == 202, queued.body
    original = merge._git
    attempted = []

    def checked(repo, *args, **kwargs):
        if args[:2] == ("update-ref", "refs/heads/main"):
            attempted.append(held(app.db))
            with pytest.raises(DetailedConflictError) as error:
                claim(app.tasks, "peer")
            assert error.value.detail["holder_operation_id"] == queued.body["operation"]["operation_id"]
            assert "status" in error.value.detail["next_action"]
        return original(repo, *args, **kwargs)

    monkeypatch.setattr(merge, "_git", checked)
    assert WorkerPool(app).run_once(run_maintenance=False)
    result = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert result.state == "succeeded", result.error
    assert attempted == [{"init.txt"}] and _git(bare, "show", "main:init.txt") == "own"
    assert not held(app.db) and claim(app.tasks, "peer").state == "claimed"


def test_simultaneous_claim_and_unbound_reservation_have_exactly_one_winner(tmp_path):
    app = make_app(tmp_path)
    other = ControlPlaneApp(StateDB(app.db.path))
    op = operation(app)
    add(app.tasks, "peer", "src")
    barrier = Barrier(2)

    def compete(action):
        barrier.wait(timeout=10)
        try:
            action()
        except ConflictError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(compete, [
            lambda: reserve_unbound(app.db, op, ["a", "src/sub/file"], now=11),
            lambda: claim(other.tasks, "peer"),
        ]))
    assert sum(outcomes) == 1
    if outcomes[0]:
        assert held(app.db) == {"a", "src/sub/file"}
        assert app.tasks.get("demo", "peer").state == "ready"
    else:
        assert held(app.db) == set() and app.tasks.get("demo", "peer").state == "claimed"


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "succeeded", "queued"])
def test_uncertain_attempt_keeps_paths_until_reconciled(tmp_path, outcome):
    app = make_app(tmp_path)
    op = operation(app)
    reserve_unbound(app.db, op, ["src/file"], now=11)
    reserve_unbound(app.db, op, ["src/file", "src/file"], now=12)
    with pytest.raises(ConflictError):
        reserve_unbound(app.db, op, ["elsewhere"], now=13)
    with pytest.raises(StaleClaimError):
        reserve_unbound(app.db, op, ["src/file"], now=40)
    assert held(app.db) == {"src/file"}
    expired, = app.ops.expire_leases(now=41)
    assert expired.state == "uncertain"
    restarted = ControlPlaneApp(StateDB(app.db.path))
    add(restarted.tasks, "peer", "src/file")
    with pytest.raises(ConflictError, match="operation:op"):
        claim(restarted.tasks, "peer")
    assert not restarted.tasks.next_ready_tasks("demo")
    restarted.ops.resolve_uncertain("demo", "op", expected_version=expired.version, outcome=outcome,
                                     evidence={"verified": True}, now=42)
    assert not held(restarted.db)
    with restarted.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM unbound_delivery_paths").fetchone()[0] == 0
    assert claim(restarted.tasks, "peer").state == "claimed"
    if outcome == "queued":
        again = restarted.ops.claim_next(worker_id="second", now=43)
        with pytest.raises(StaleClaimError):
            reserve_unbound(restarted.db, op, ["elsewhere"], now=44)
        with pytest.raises(ConflictError):
            reserve_unbound(restarted.db, again, ["src/file"], now=44)


def test_cancel_request_is_not_authority_to_mutate_and_holds_until_settled(tmp_path):
    app = make_app(tmp_path)
    queued = operation(app, run=False)
    with pytest.raises(StaleClaimError):
        reserve_unbound(app.db, queued, ["src/a"], now=11)
    active = app.ops.claim_next(worker_id="first", now=12)
    with pytest.raises(StaleClaimError):
        reserve_unbound(app.db, replace(active, claim_token="invalid"), ["src/b"], now=13)
    reserve_unbound(app.db, active, ["src/a"], now=13)
    app.ops.request_cancel("demo", "op", now=14)
    with pytest.raises(StaleClaimError):
        reserve_unbound(app.db, active, ["src/b"], now=15)
    assert held(app.db) == {"src/a"}
    app.ops.finish("demo", "op", active.claim_token, outcome="cancelled", now=16)
    assert not held(app.db)


def test_unbound_fence_respects_sharing_and_parent_exclusion(tmp_path):
    app = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs/shared"]}})
    add(app.tasks, "A", "docs/shared/a")
    claim(app.tasks, "A")
    op = operation(app)
    reserve_unbound(app.db, op, ["docs/shared/a", "src/a"], now=11)
    add(app.tasks, "shared", "docs/shared/a")
    add(app.tasks, "parent", "docs")
    add(app.tasks, "near", "src/ab")
    assert claim(app.tasks, "shared").state == "claimed"
    assert claim(app.tasks, "near").state == "claimed"
    with pytest.raises(ConflictError):
        claim(app.tasks, "parent")
    with pytest.raises(ConflictError, match="operation:op"):
        check_unbound(app.db, "demo", ["src/a"], now=12)
    other = operation(app, "other", now=13)
    with pytest.raises(ConflictError):
        reserve_unbound(app.db, other, ["free", "src/a"], now=14)
    assert held(app.db) == {"docs/shared/a", "src/a"}


def test_uninspectable_pr_requires_an_exclusive_repository_window(tmp_path):
    app = make_app(tmp_path)
    op = operation(app)
    reserve_unbound(app.db, op, (), unknown=True, now=11)
    add(app.tasks, "future", "anywhere")
    with pytest.raises(ConflictError):
        claim(app.tasks, "future")
    app.ops.finish("demo", "op", op.claim_token, outcome="failed", now=12)
    claim(app.tasks, "future")
    with pytest.raises(ConflictError):
        check_unbound(app.db, "demo", (), unknown=True)


@pytest.mark.parametrize("mode", ["strict", "read_only", "adaptive"])
def test_unbound_policy_requires_a_validated_governance_exception(tmp_path, mode):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode}, "goal_catalog": {"repo_relpath": "catalog.json"}})
    if mode == "adaptive":
        check_unbound(app.db, "demo", ["other"])
    for path in (["catalog.json"] if mode == "adaptive" else ["other", "catalog.json"]):
        with pytest.raises(ConflictError, match=mode):
            check_unbound(app.db, "demo", [path])
    with pytest.raises(ConflictError):
        check_unbound(app.db, "demo", ["catalog.json", "extra.py"], governance=True)
    fake = operation(app, "fake")
    with pytest.raises(ConflictError):
        reserve_unbound(app.db, fake, ["catalog.json"], governance=True, now=11)
    real = operation(app, payload={"commit_sha": "a"*40, "catalog_governance": {
        "authorized": True, "project_id": "demo", "commit_sha": "a"*40, "reason": "rule change",
        "repo_relpath": "catalog.json",
    }})
    if mode == "read_only":
        with pytest.raises(ConflictError, match="read_only"):
            reserve_unbound(app.db, real, ["catalog.json"], governance=True, now=12)
    else:
        reserve_unbound(app.db, real, ["catalog.json"], governance=True, now=12)
        assert held(app.db) == {"catalog.json"}


def test_unbound_inputs_are_bounded_and_cannot_hide_task_binding(tmp_path):
    app = make_app(tmp_path)
    op = operation(app, payload={"task_id": "T", "commit_sha": "a"*40})
    with pytest.raises(ConflictError, match="task-linked"):
        reserve_unbound(app.db, replace(op, payload={}), ["x"], now=11)
    for paths in (None, "test", ["."], [".", "mixed"], ["../escape"], [f"a/{i}" for i in range(MAX_PATHS + 1)]):
        with pytest.raises(ValidationError):
            check_unbound(app.db, "demo", paths)


@pytest.mark.parametrize("mode", ["adaptive", "strict", "read_only"])
def test_uninspectable_remote_does_not_bypass_project_policy(tmp_path, mode):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode}})
    op = operation(app)
    with pytest.raises(ConflictError):
        reserve_unbound(app.db, op, (), unknown=True, now=12)
    assert not held(app.db)


def test_unknown_guard_is_exclusive_even_with_full_sharing(tmp_path):
    app = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["."]}})
    op = operation(app)
    add(app.tasks, "peer", "shared")
    first = claim(app.tasks, "peer")
    with pytest.raises(ConflictError):
        reserve_unbound(app.db, op, (), unknown=True, now=12)
    app.tasks.release_task_paths("demo", "peer", paths=["shared"], claim_token=first.claim_token)
    reserve_unbound(app.db, op, (), unknown=True, now=13)
    add(app.tasks, "another", "elsewhere")
    with pytest.raises(ConflictError):
        claim(app.tasks, "another")


@pytest.mark.parametrize("confirmed", [True, False])
def test_unbound_pr_reserves_projection_during_put_and_ambiguous_confirmation(github_pr, candidate, monkeypatch, confirmed):
    app, _, pr = github_pr
    add(app.tasks, "peer", "first.txt")
    observed = []

    def merge(*args, **kwargs):
        observed.append(held(app.db))
        with pytest.raises(ConflictError, match="operation:"):
            claim(app.tasks, "peer")
        return {"merged": True, "sha": pr.head_sha}

    monkeypatch.setattr(app.github, "merge_pr_exact_sha", merge)
    monkeypatch.setattr(app.github, "verify_commit_on_ref", lambda *args: confirmed)
    queued = request(app, "POST", "deliver", {"aggregate_key": "pr:7", "commit_sha": pr.head_sha, "pr_number": 7})
    assert queued.status == 202, queued.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    result = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert observed == [{"first.txt", "last.txt"}], result.error
    if confirmed:
        assert result.state == "succeeded" and not held(app.db)
        assert claim(app.tasks, "peer").state == "claimed"
    else:
        assert result.state == "uncertain" and held(app.db) == observed[0]
        with pytest.raises(ConflictError):
            claim(app.tasks, "peer")


def test_taskless_copy_does_not_bypass_peer_lease(tmp_path):
    from test_batch2_p1_reliability import request
    from test_land_fencing import _init_bare_and_work, _push_branch_commit, _git
    from test_path_scope_option_c import _setup_app
    from dcp.server import WorkerPool
    from dcp.core import TaskSpec

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "copy", {"copy.txt": "v0\n"}, "copy held source")
    app = _setup_app(tmp_path, bare)
    app.tasks.add_task("demo", TaskSpec("A", "held source", owned_paths=("init.txt",)))
    app.tasks.claim_task("demo", "A", owner_thread="a", harness="codex")
    queued = request(app, "POST", "land", {"commit_sha": head})
    assert queued.status == 202, queued.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert op.state == "failed" and "init.txt" in op.error
    assert _git(bare, "rev-parse", "main") == base


@pytest.mark.parametrize("endpoint", ["land", "deliver"])
@pytest.mark.parametrize("path", ["secret/policy.py", "src/__init__.py", "other/path.py",
                                  "src/new.py", "tests/test_example.py", ".github/workflows/build.yml"])
@pytest.mark.parametrize("trusted_preflight", [True, False])
def test_unbound_adaptive_respects_declarations_and_addition_policy(
    tmp_path, monkeypatch, endpoint, path, trusted_preflight,
):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {path: "change"}, "new file")
    app = _setup_app(tmp_path, bare, extra_cfg={"protected_paths": ["secret"], "tasks": {
        "path_mode": "adaptive", "adaptive_paths": ["src", "tests", "secret", ".github"],
        "allow_new_test_files": False, "allow_new_sibling_splits": False,
    }})
    if not trusted_preflight:
        monkeypatch.setattr(app, "_authoritative_changed_files", lambda *a, **kw: ((), False))
    response = request(app, "POST", endpoint, {"commit_sha": head, "aggregate_key": "release",
                       "added_files": [], "changed_files": ["one.txt"], "changed_files_verified": True})
    if trusted_preflight:
        assert response.status == 409 and path in response.body["message"], response.body
        assert app.ops.list(project_id="demo") == []
    else:
        assert response.status == 202, response.body
        assert WorkerPool(app).run_once(run_maintenance=False)
        op = app.ops.get("demo", response.body["operation"]["operation_id"])
        assert op.state == "failed" and path in op.error, op.error
    assert _git(bare, "rev-parse", "main") == base


@pytest.mark.parametrize("endpoint", ["land", "deliver"])
@pytest.mark.parametrize("change", ["allowed", "policy_change"])
def test_unbound_adaptive_modification_rechecked_on_current_policy(tmp_path, endpoint, change):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "edit existing"}, "change")
    app = _setup_app(tmp_path, bare, extra_cfg={"tasks": {
        "path_mode": "adaptive", "adaptive_paths": ["init.txt"], "allow_new_sibling_splits": False}})
    queued = request(app, "POST", endpoint, {"commit_sha": head, "aggregate_key": "release"})
    assert queued.status == 202, queued.body
    if change == "policy_change":
        config = app.projects.get("demo").spec
        config.config["tasks"]["adaptive_paths"] = []
        app.projects.update_config(config)
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", queued.body["operation"]["operation_id"])
    if change == "allowed":
        assert op.state == "succeeded", op.error
        assert _git(bare, "show", "main:init.txt") == "edit existing"
    else:
        assert op.state == "failed" and "init.txt" in op.error
        assert _git(bare, "rev-parse", "main") == base
