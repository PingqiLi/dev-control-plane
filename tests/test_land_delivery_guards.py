"""Task-linked deliveries must advance the target, respect the claim, and own the final diff."""

import json
from pathlib import Path

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.worker import _read_commit_subject
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit


def land(app, head, task=None, **fields):
    return app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps({
        "commit_sha": head, "task_id": task, "skip_ci_reason": "tested locally", **fields,
    }).encode())


def run(app, response):
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", response.body["operation"]["operation_id"])


@pytest.fixture
def chain(tmp_path):
    bare, work, initial = _init_bare_and_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(_make_project(bare))
    app.tasks.add_task("demo", TaskSpec("CLI-97", "Upstream change"))
    app.tasks.add_task("demo", TaskSpec("CLI-103", "Scoped change", owned_paths=("src",), depends_on=("CLI-97",)))
    app.tasks.add_task("demo", TaskSpec("CLI-104", "Dependent", depends_on=("CLI-103",)))
    source = _push_branch_commit(work, initial, "upstream", {"src/上游": "landed\n"}, "upstream")
    delivered = run(app, land(app, source, "CLI-97"))
    assert delivered.state == "succeeded", delivered.error
    tip = _git(bare, "rev-parse", "main")
    assert tip != source and _git(bare, "rev-parse", f"{tip}^{{tree}}") == _git(work, "rev-parse", "HEAD^{tree}")
    _git(work, "fetch", "origin", "main")
    return app, bare, work, initial, source, tip


@pytest.mark.parametrize("case", ["tip", "ancestor", "empty", "duplicate", "outside", "partial", "rename", "copy"])
def test_rejected_land_preserves_task_dependency_ref_and_leases(chain, case):
    app, bare, work, initial, source, tip = chain
    claimed = app.tasks.claim_task("demo", "CLI-103", owner_thread="A", harness="codex", lease_seconds=60)
    leases = app.tasks.active_leases("demo")
    outside = "外部\tfile"
    if case in ("tip", "ancestor", "duplicate"):
        head = {"tip": tip, "ancestor": initial, "duplicate": source}[case]
    elif case in ("empty", "rename", "copy"):
        _git(work, "checkout", "-B", "candidate", tip)
        if case == "rename":
            _git(work, "mv", "init.txt", "src/moved")
        if case == "copy":
            (work / "src/copied").write_bytes((work / "init.txt").read_bytes())
            _git(work, "add", ".")
        _git(work, "commit", "--allow-empty", "-m", case)
        _git(work, "push", "origin", "candidate")
        head = _git(work, "rev-parse", "HEAD")
    else:
        files = {outside: "out of scope"}
        if case == "partial":
            files["src/ok"] = "in scope"
        head = _push_branch_commit(work, tip, "candidate", files, case)

    response = land(app, head, "CLI-103")
    if case in ("tip", "ancestor", "outside", "partial", "rename", "copy"):
        assert response.status == 409
        if case in ("tip", "ancestor"):
            assert "already contained" in response.body["message"]
        else:
            assert "outside owned_paths" in response.body["message"]
            assert ("init.txt" if case in ("copy", "rename") else outside) in response.body["message"]
        assert len(app.ops.list(project_id="demo")) == 1
    else:
        op = run(app, response)
        assert op.state == "failed"
        assert "no tree changes" in op.error
        with app.db.read() as conn:
            assert conn.execute("SELECT count(*) FROM merge_intents WHERE intent_id=?",
                                (f"mi:{op.operation_id}",)).fetchone()[0] == 0
    assert _git(bare, "rev-parse", "main") == tip
    assert app.tasks.get("demo", "CLI-97").state == "done"
    assert app.tasks.get("demo", "CLI-103") == claimed
    assert app.tasks.get("demo", "CLI-104").state == "pending"
    assert app.tasks.active_leases("demo") == leases


def test_task_land_without_repo_rejects_equal_base_and_fails_at_merge(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = _make_project(tmp_path)
    del spec.config["verify"]["repo_path"]
    app.projects.register(spec)
    task = app.tasks.add_task("demo", TaskSpec("T", "Remote delivery"))
    base = "a" * 40

    rejected = land(app, base, "T", expected_base_sha=base)
    assert rejected.status == 409 and "matches the expected base" in rejected.body["message"]
    assert not app.ops.list(project_id="demo")

    op = run(app, land(app, "b" * 40, "T", expected_base_sha=base))
    assert op.state == "failed" and op.error == "no_repo_path_configured"
    assert op.result["delivered"] is False
    assert app.tasks.get("demo", "T") == task


def test_receipts_bound_to_same_task_head_and_operation(chain):
    app, bare, work, _, source, tip = chain
    head = _push_branch_commit(work, tip, "candidate", {"src/ok": "ok"}, "scoped")
    request = {"operation_id": "my-land"}
    queued = land(app, head, "CLI-103", **request)
    assert queued.status == 202
    replay = land(app, head, "CLI-103", **request)
    assert replay.body == {**queued.body, "created": False}
    op = run(app, queued)
    assert op.state == "succeeded", op.error
    replay = land(app, head, "CLI-103", **request)
    assert replay.status == 202 and replay.body["created"] is False
    assert replay.body["operation"] == op.to_dict()
    assert land(app, head, "CLI-104", **request).status == 409
    assert land(app, source, "CLI-103", **request).status == 409
    assert app.tasks.get("demo", "CLI-104").state == "ready"


@pytest.mark.parametrize("case", ["expired", "reaped", "claimed_after_enqueue"])
def test_tokenless_land_rechecks_original_owner_at_fence(chain, case):
    app, bare, work, _, _, tip = chain
    head = _push_branch_commit(work, tip, "candidate", {"src/file": "new"}, case)
    if case != "claimed_after_enqueue":
        app.tasks.claim_task("demo", "CLI-103", owner_thread="A", harness="codex", lease_seconds=60)
    queued = land(app, head, "CLI-103")
    assert queued.status == 202, queued.body
    snapshot = queued.body["operation"]["payload"]
    assert snapshot["claim_token"] is None
    assert snapshot["expected_owner_gen"] == int(case != "claimed_after_enqueue")
    if case == "claimed_after_enqueue":
        app.tasks.claim_task("demo", "CLI-103", owner_thread="B", harness="codex")
    else:
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET claim_lease_until=0 WHERE task_id='CLI-103'")
        if case == "reaped":
            assert app.tasks.expire_task_leases(project_id="demo")
    original = app.tasks.get("demo", "CLI-103")
    leases = app.tasks.active_leases("demo")
    op = run(app, queued)
    assert op.state == "failed" and op.result["ownership_lost"]
    assert app.tasks.get("demo", "CLI-103") == original
    assert app.tasks.active_leases("demo") == leases
    assert app.tasks.get("demo", "CLI-104").state == "pending"
    assert _git(bare, "rev-parse", "main") == tip


@pytest.mark.parametrize("shared", [False, True])
def test_shared_or_undeclared_paths_allow_delivery(tmp_path, shared):
    bare, work, base = _init_bare_and_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = _make_project(bare)
    spec.config["tasks"] = {"shared_non_exclusive_paths": ["shared"]}
    app.projects.register(spec)
    for name in ("A", "B"):
        app.tasks.add_task("demo", TaskSpec(name, name, owned_paths=("shared",) if shared else ()))
        app.tasks.claim_task("demo", name, owner_thread=name, harness="codex")
    head = _push_branch_commit(work, base, "candidate", {"shared/名称": "ok"}, "shared")
    assert run(app, land(app, head, "A")).state == "succeeded"
    assert app.tasks.get("demo", "A").state == "done"
    assert app.tasks.get("demo", "B").state == "claimed"


@pytest.mark.parametrize("bare_repo", [False, True])
@pytest.mark.parametrize("subject", ["subject", ""])
def test_ff_land_reads_subject_and_settles(tmp_path: Path, bare_repo, subject):
    bare, work, base = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "candidate", base)
    (work / "file").write_text("new")
    _git(work, "add", ".")
    _git(work, "commit", "--allow-empty-message", "-m", subject)
    _git(work, "push", "origin", "candidate")
    head = _git(work, "rev-parse", "HEAD")
    repo = bare if bare_repo else work
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(_make_project(repo, strategy="ff-only"))
    app.tasks.add_task("demo", TaskSpec("T", "Delivery"))
    op = run(app, land(app, head, "T"))
    assert op.state == "succeeded", op.error
    assert op.result["merge"]["commit_subject"] == (subject or head)
    assert app.tasks.get("demo", "T").state == "done"
    assert _git(repo, "rev-parse", "main") == head
    assert _read_commit_subject(repo, "0" * 40) == ""


@pytest.mark.parametrize("strategy", ["ff-only", "merge", "squash"])
def test_empty_result_after_enqueue_fails_before_intent(chain, strategy):
    app, bare, work, _, _, tip = chain
    spec = app.projects.get("demo").spec
    spec.config["merge"]["strategy"] = strategy
    app.projects.update_config(spec)
    head = _push_branch_commit(work, tip, "candidate", {"src/feature": "feature"}, "feature")
    queued = land(app, head, "CLI-103")
    assert queued.status == 202, queued.body
    # A different delivery advances main while the original request waits in the queue.
    if strategy == "ff-only":
        concurrent = head
    else:
        concurrent = _push_branch_commit(work, tip, "concurrent", {"src/feature": "feature"}, "parallel change")
    _git(bare, "update-ref", "refs/heads/main", concurrent, tip)
    op = run(app, queued)
    assert op.state == "failed" and not op.result["delivered"]
    assert _git(bare, "rev-parse", "main") == concurrent
    assert app.tasks.get("demo", "CLI-103").state == "ready"
    assert app.tasks.get("demo", "CLI-104").state == "pending"
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM merge_intents WHERE intent_id=?", (f"mi:{op.operation_id}",)).fetchall()


@pytest.mark.parametrize("strategy", ["rebase", "squash", "merge"])
def test_pr_final_tree_guard_uses_live_remote_base(tmp_path, monkeypatch, strategy):
    from dataclasses import replace
    from types import SimpleNamespace

    bare, work, first = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, first, "candidate", {"change": "one"}, "candidate")
    head = _push_branch_commit(work, head, "candidate", {"change": "two"}, "follow-up")
    spec = replace(_make_project(bare, strategy=strategy), provider="github")
    spec.config["merge"]["local_only"] = False
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Scoped PR", owned_paths=("change",)))
    remote_base = first

    def snapshot(*args):
        return SimpleNamespace(base_branch="main", base_sha=remote_base, head_sha=head)

    monkeypatch.setattr(app.github, "fetch_pr_snapshot", snapshot)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: pytest.fail("unexpected PR merge"))
    queued = land(app, head, "T", pr_number=1)
    remote_base = _push_branch_commit(work, first, "elsewhere", {"change": "two"}, "equivalent")
    op = run(app, queued)
    assert op.state == "failed" and ("no tree changes" in op.error or "cannot rebase" in op.error)
    task = app.tasks.get("demo", "T")
    assert task.state == "ready" and "delivery_fence" not in task.context


def test_expired_fence_after_cas_cannot_settle_replacement_owner(chain, monkeypatch):
    from dcp.core import StaleClaimError
    from dcp.pipeline import merge

    app, bare, work, _, _, tip = chain
    head = _push_branch_commit(work, tip, "candidate", {"src/ok": "ok"}, "new work")
    app.tasks.claim_task("demo", "CLI-103", owner_thread="A", harness="codex")
    queued = land(app, head, "CLI-103")
    run_git = merge._git

    def change_owner_after_update(repo, *args, **kwargs):
        result = run_git(repo, *args, **kwargs)
        if args[:2] != ("update-ref", "refs/heads/main"):
            return result
        # Race the SQLite acknowledgement of the applied CAS. Once that
        # acknowledgement commits, the pending receipt already protects A.
        fence = app.tasks.get("demo", "CLI-103").context["delivery_fence"]
        assert app.tasks.expire_task_leases(project_id="demo", now=fence["expires_at"] + 1)
        app.tasks.claim_task("demo", "CLI-103", owner_thread="B", harness="codex")
        return result

    monkeypatch.setattr(merge, "_git", change_owner_after_update)
    op = run(app, queued)
    assert op.state == "uncertain" and op.result["settlement_status"] == "merged_pending_settlement"
    with pytest.raises(StaleClaimError):
        app.tasks.settle_pending_merged_task("demo", "CLI-103", operation_id=op.operation_id)
    current = app.tasks.get("demo", "CLI-103")
    assert current.state == "claimed" and current.owner_thread == "B"
    assert app.tasks.get("demo", "CLI-104").state == "pending"
    assert _git(bare, "rev-parse", "main") == op.result["merged_commit_sha"]
