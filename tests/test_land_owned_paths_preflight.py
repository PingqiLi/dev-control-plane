"""Task-linked land checks candidate ownership before queuing review or CI."""

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.tasks import find_paths_outside_owned
from dcp.server import ControlPlaneApp, WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit


def _claimed_task(tmp_path, bare, owned_paths, *, gated=False):
    spec = _make_project(bare)
    if gated:
        spec.config.setdefault("review", {})["pre_land"] = {"mode": "gated", "executor": "remote_pull"}
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Candidate", owned_paths=owned_paths))
    claim = app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    return app, claim


def _land(app, claim, head, **fields):
    return request(app, "POST", "land", {
        "task_id": claim.task_id, "claim_token": claim.claim_token, "commit_sha": head, **fields,
    })


def _assert_rejected(app, claim, head, outside):
    response = _land(app, claim, head)
    assert response.status == 409, response.body
    assert response.body == {"error": "conflict", "message": f"paths outside owned_paths for demo/T: {outside}"}
    assert app.ops.list(project_id="demo") == []
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM pre_land_records").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM verification_runs").fetchone()[0] == 0
    assert app.tasks.get("demo", "T") == claim


def test_modified_paths_rejected_before_gated_review(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {
        "init.txt": "modified\n", "src/ok": "inside", "src-other/file": "outside",
    }, "mixed changes")
    app, claim = _claimed_task(tmp_path, bare, ("src",), gated=True)
    _assert_rejected(app, claim, head, "init.txt, src-other/file")


@pytest.mark.parametrize("operation", ["rename", "copy"])
@pytest.mark.parametrize("outside_is_source", [True, False], ids=["source", "destination"])
def test_both_names_checked_before_gated_review(tmp_path, operation, outside_is_source):
    bare, work, base = _init_bare_and_work(tmp_path)
    outside = "other/旧\tname"
    source, dest = (outside, "src/to") if outside_is_source else ("src/from", outside)
    base = _push_branch_commit(work, base, "main", {source: "unique source\n"}, "seed")
    _git(work, "checkout", "-b", "candidate", base)
    (work / dest).parent.mkdir(exist_ok=True)
    if operation == "rename":
        _git(work, "mv", source, dest)
    else:
        (work / dest).write_bytes((work / source).read_bytes())
        _git(work, "add", dest)
    _git(work, "commit", "-m", operation)
    _git(work, "push", "origin", "candidate")
    app, claim = _claimed_task(tmp_path, bare, ("src",), gated=True)
    _assert_rejected(app, claim, _git(work, "rev-parse", "HEAD"), outside)


@pytest.mark.parametrize("owned", [("src/nested/file",), ("src",), ()], ids=["file", "subtree", "empty"])
def test_in_bounds_candidate_can_land_after_target_advances(tmp_path, owned):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"src/nested/file": "candidate"}, "candidate")
    _push_branch_commit(work, base, "main", {"other": "target only"}, "advance target")
    app, claim = _claimed_task(tmp_path, bare, owned)
    response = _land(app, claim, head, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert response.body["changed_files"] == ["src/nested/file"]
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    assert _git(bare, "show", "main:other") == "target only"


def test_unverified_candidate_still_checked_at_merge(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "outside"}, "candidate")
    app, claim = _claimed_task(tmp_path, bare, ("src",))
    monkeypatch.setattr(app, "_authoritative_changed_files", lambda *args, **kwargs: ((), False))
    response = _land(app, claim, head, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert response.body["operation"]["payload"]["changed_files_verified"] is False
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.state == "failed"
    assert "paths outside owned_paths for demo/T: init.txt" in op.error
    assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "T") == claim


def test_owned_subtrees_are_directional_and_accept_iterators():
    changed = ("src", "src/lib/a", "src/lib/b", "src/library", "docs")
    assert find_paths_outside_owned(iter(changed), iter(["src/lib", "docs"])) == ["src", "src/library"]
    assert find_paths_outside_owned(iter(changed), iter(())) == []


@pytest.mark.parametrize("operation", ["rename", "copy"])
def test_empty_plan_checks_peer_on_unchanged_source(tmp_path, operation):
    bare, work, base = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-B", "candidate", base)
    if operation == "rename":
        _git(work, "mv", "init.txt", "new.txt")
    else:
        (work / "new.txt").write_bytes((work / "init.txt").read_bytes())
        _git(work, "add", "new.txt")
    _git(work, "commit", "-m", operation)
    _git(work, "push", "origin", "candidate")
    app, author = _claimed_task(tmp_path, bare, (), gated=True)
    app.tasks.add_task("demo", TaskSpec("peer", "owner", owned_paths=("init.txt",)))
    app.tasks.claim_task("demo", "peer", owner_thread="owner", harness="human")
    resp = _land(app, author, _git(work, "rev-parse", "HEAD"))
    assert resp.status == 409 and resp.body["detail"]["holder_task_id"] == "peer"
    assert resp.body["detail"]["path"] == "init.txt"
    assert not app.ops.list(project_id="demo")


def test_pr_rechecks_projected_paths_before_remote_write(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "changed"}, "change")
    spec = replace(_make_project(bare), provider="github")
    spec.config["merge"]["local_only"] = False
    app = ControlPlaneApp(StateDB(tmp_path / "pr.db"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "author"))
    app.tasks.add_task("demo", TaskSpec("peer", "owner", owned_paths=("init.txt",)))
    author = app.tasks.claim_task("demo", "T", owner_thread="author", harness="human")
    pr = SimpleNamespace(base_branch="main", base_sha=base, head_sha=head)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *args: pr)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **k: pytest.fail("reached PR write"))
    queued = _land(app, author, head, pr_number=1, skip_ci_reason="tested locally")
    assert queued.status == 202, queued.body
    # Simulate the peer claiming a path after preflight but before the projected-tree guard.
    def acquire_at_live_snapshot(*args):
        app.tasks.claim_task("demo", "peer", owner_thread="other", harness="human")
        return pr
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", acquire_at_live_snapshot)
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert op.state == "failed" and "held by task peer" in op.error
    assert _git(bare, "rev-parse", "main") == base
