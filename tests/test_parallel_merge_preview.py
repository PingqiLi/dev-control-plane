"""End-to-end checks on the combined tree, with no mutable author checkout."""
import pytest

from dcp.core import TaskSpec
from dcp.server import WorkerPool, worker
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _setup_app, _land


def candidate(tmp_path, *, strategy="squash", check="print('ok')", conflict=False, extra=None):
    bare, work, base = _init_bare_and_work(tmp_path)
    original = "left = 0\n" + "# padding\n" * 15 + "right = 0\n"
    base = _push_branch_commit(work, base, "main", {"app.py": original}, "seed")
    head = _push_branch_commit(work, base, "topic", {"app.py": original.replace("left = 0", "left = 1")}, "left")
    updated = original.replace("left = 0", "left = 2") if conflict else original.replace("right = 0", "right = 1")
    live = _push_branch_commit(work, base, "main", {"app.py": updated}, "right")
    cfg = {"verify": {"executor": "local_sandbox", "repo_path": str(bare), "commands": [
        {"name": "check", "cmd": ["python3", "-c", check]}]},
        "merge": {"strategy": strategy, "target_branch": "main", "local_only": True}, **(extra or {})}
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify app", owned_paths=("app.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    return app, bare, work, claim, head, live


def execute(app, claim, head, **kw):
    receipt = _land(app, claim, head, **kw)
    assert receipt.status == 202, receipt.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", receipt.body["operation"]["operation_id"])


@pytest.mark.parametrize("strategy", ["merge", "squash"])
@pytest.mark.parametrize("valid", [True, False])
def test_check_combined_tree_even_if_each_branch_was_green(tmp_path, strategy, valid):
    cmd = "from app import left, right; assert left+right <= " + ("2" if valid else "1")
    app, bare, work, claim, head, live = candidate(tmp_path, strategy=strategy, check=cmd)
    op = execute(app, claim, head)
    proof = op.result["merge_preview"]
    assert proof["base_sha"] == live and proof["commit_sha"] == head
    assert proof["verified_commit"] != head and proof["verification_status"] == ("passed" if valid else "failed")
    assert proof["tree_oid"] == _git(bare, "rev-parse", proof["verified_commit"] + "^{tree}")
    assert _git(work, "rev-parse", "HEAD") == live
    if valid:
        assert op.state == "succeeded"
        assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")
        summary = app.tasks.get("demo", "T").context["completion_summary"]
        assert summary["base_sha"] == live and summary["path_operation_id"] == op.operation_id
    else:
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed"
        assert _git(bare, "rev-parse", "main") == live


@pytest.mark.parametrize("executor", ["local", "remote_pull"])
@pytest.mark.parametrize("added", [True, False])
def test_conflict_precedes_review_and_ci(tmp_path, monkeypatch, executor, added):
    app, bare, work, claim, head, live = candidate(
        tmp_path, conflict=True, extra={"review": {"pre_land": {"mode": "gated", "executor": executor}}})
    if added:
        original = _git(bare, "rev-parse", live + "^")
        head = _push_branch_commit(work, original, "topic2", {"nested/new.txt": "two"}, "new")
        live = _push_branch_commit(work, live, "main", {"nested/new.txt": "one"}, "other")
        app.tasks.update_task("demo", "T", owned_paths=["nested/new.txt"])
        app.tasks.ack_task_spec("demo", "T", claim_token=claim.claim_token, expected_rev=2)
    def forbidden(*a, **kw):
        pytest.fail("expensive operation started")
    monkeypatch.setattr(worker, "_pre_land_review", forbidden)
    monkeypatch.setattr(app.verifier, "run_for_project", forbidden)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "merge_conflict"
    assert op.result["conflict_paths"] == (["nested/new.txt"] if added else ["app.py"])
    assert op.result["base_sha"] == live and op.result["commit_sha"] == head
    assert app.tasks.get("demo", "T").claim_token == claim.claim_token
    assert _git(bare, "rev-parse", "main") == live


def test_fast_forward_only_cannot_use_a_merge_tree(tmp_path):
    app, bare, _, claim, head, live = candidate(tmp_path, strategy="ff-only")
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "requires_rebase"
    assert _git(bare, "rev-parse", "main") == live


@pytest.mark.parametrize("pinned", [False, True])
def test_drift_during_integration_is_bounded(tmp_path, monkeypatch, pinned):
    app, bare, work, claim, head, live = candidate(tmp_path)
    calls = []
    verify = app.verifier.execute_spec

    def race(spec, plan, **kwargs):
        result = verify(spec, plan, **kwargs)
        if plan.commit_sha != head:
            current = _git(bare, "rev-parse", "main")
            calls.append(_push_branch_commit(work, current, "main", {"serial": str(len(calls))}, "advance"))
        return result
    monkeypatch.setattr(app.verifier, "execute_spec", race)
    op = execute(app, claim, head, **({"expected_base_sha": live} if pinned else {}))
    assert op.state == "failed" and op.result["base_branch_moved"]
    assert len(calls) == (1 if pinned else 3) and _git(bare, "rev-parse", "main") == calls[-1]


def test_new_sibling_requires_real_signoff_before_completion(tmp_path):
    app, bare, work, claim, _, live = candidate(
        tmp_path, extra={"review": {"signoff": {"human_signoff_paths": ["tests/new.py"]}}})
    head = _push_branch_commit(work, live, "new-tests", {"tests/new.py": "print(42)"}, "test")
    op = execute(app, claim, head)
    assert op.state == "succeeded"
    assert app.tasks.get("demo", "T").state == "awaiting_acceptance"


def test_policy_change_during_check_never_publishes_a_stale_pass(tmp_path, monkeypatch):
    app, bare, work, claim, head, live = candidate(tmp_path)
    verify = app.verifier.execute_spec

    def change(spec, plan, **kw):
        result = verify(spec, plan, **kw)
        if plan.commit_sha != head:
            new = app.projects.get("demo").spec
            new.config["verify"]["commands"][0]["cmd"] = ["false"]
            app.projects.update_config(new)
        return result

    monkeypatch.setattr(app.verifier, "execute_spec", change)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "project_policy_changed"
    assert _git(bare, "rev-parse", "main") == live


def test_review_packet_carries_verified_files(tmp_path, monkeypatch):
    app, _, _, claim, head, _ = candidate(tmp_path, extra={"review": {"pre_land": {"mode": "gated"}}})
    packets = []

    def review(task_packet, **kw):
        packets.append(task_packet)
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    assert packets[0]["changed_files_verified"] is True and packets[0]["changed_files"] == ["app.py"]
    assert packets[0]["commit_sha"] == head
    assert packets[0]["authoritative_base_sha"] == op.result["merge_preview"]["base_sha"]
