"""Crash boundaries around the local CAS and retention of its reconciliation evidence."""
import json
import threading
import time

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.pipeline import merge
from dcp.server import ControlPlaneApp, worker
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit, _resolve


@pytest.mark.parametrize(("recovery", "after_mark"), [
    ("public", True), ("public", False), ("worker", True), ("worker", False), ("handler", False),
])
def test_crash_after_git_cas_settles_original_operation(tmp_path, monkeypatch, recovery, after_mark):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "feature", {"code.py": "value = 1\n"}, "implement task")
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(_make_project(bare))
    app.tasks.add_task("demo", TaskSpec("T", "Land task", owned_paths=("code.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="original", harness="codex")
    reply = app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps({
        "task_id": "T", "claim_token": claim.claim_token, "commit_sha": head, "skip_ci_reason": "verified",
    }).encode())
    assert reply.status == 202
    op = app.ops.claim_next(worker_id="interrupted")
    app.ops.submit(project_id="demo", operation_id="next", kind="verify", aggregate_key=op.aggregate_key,
                   lock_key=op.lock_key, payload={}, authority={})

    ref_updates = []
    run_git = merge._git

    def update_and_crash(repo, *args, **kwargs):
        if args[:2] != ("update-ref", "refs/heads/main"):
            return run_git(repo, *args, **kwargs)
        with app.db.read() as conn:
            row = conn.execute("SELECT state, settlement_cas_sha256 FROM merge_intents WHERE intent_id=?",
                               (f"mi:{op.operation_id}",)).fetchone()
        assert row["state"] == "pending"
        plan = app.db.cas.get_json(row["settlement_cas_sha256"])
        assert plan["operation_id"] == op.operation_id and plan["task_id"] == "T"
        assert plan["expected_owner_gen"] == claim.context["owner_gen"] and plan["claim_token"] == claim.claim_token
        assert plan["target_branch"] == "main" and plan["commit_sha"] == head
        assert plan["merged_commit_sha"] == args[2] and plan["summary"]["changed_files"] == ["code.py"]
        result = run_git(repo, *args, **kwargs)
        assert result.returncode == 0
        ref_updates.append(args[2])
        if recovery == "handler":
            raise RuntimeError("worker interrupted after update-ref")
        if not after_mark:
            raise SystemExit("immediately after update-ref")
        return result

    def crash_after_mark(*args, **kwargs):
        raise SystemExit("immediately after marking merge intent")

    monkeypatch.setattr(merge, "_git", update_and_crash)
    monkeypatch.setattr(merge, "delete_merged_staging_refs", crash_after_mark)
    if recovery == "handler":
        receipt = worker.default_operation_handler(app, op, threading.Event())
        settled = app.ops.get("demo", op.operation_id)
        assert receipt == (settled.state, settled.result, settled.error)
    else:
        with pytest.raises(SystemExit):
            worker.default_operation_handler(app, op, threading.Event())
        app.db.close()
        app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
        if after_mark:
            assert app.tasks.expire_task_leases(now=time.time() + 20 * 86400) == []
        with app.db.write() as conn:
            conn.execute("UPDATE operations SET lease_until=0 WHERE operation_id=?", (op.operation_id,))
        if recovery == "worker":
            worker.expire_operation_leases(app)
        else:
            uncertain, = app.ops.expire_leases()
            assert app.ops.claim_next(worker_id="blocked") is None
            assert _resolve(app, uncertain, outcome="failed").status == 409
            assert _resolve(app, uncertain).status == 200
            assert _resolve(app, uncertain).status == 409
    assert app.ops.get("demo", op.operation_id).state == "succeeded"
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance" and task.context["last_settled_operation_id"] == op.operation_id
    summary = task.context["completion_summary"]
    assert summary["post_land_review_required"] and ref_updates == [summary["commit_sha"]]
    assert _git(bare, "rev-parse", "main") == ref_updates[0]
    assert app.ops.claim_next(worker_id="unblocked").operation_id == "next"


def test_gc_retains_intents_for_operations_and_either_settlement_store(tmp_path):
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    app.projects.register(_make_project(tmp_path))
    app.tasks.add_task("demo", TaskSpec("T", "Pending receipt"))
    app.tasks.update_task_context("demo", "T", {"merged_pending_settlement": {"operation_id": "context"}})
    db.kv_cas_put("demo", "merged_pending_settlement", "T:kv", {"operation_id": "kv", "task_id": "T"})
    states = ("uncertain", "queued", "running", "cancel_requested", "context", "kv", "finished")
    for key in states:
        app.ops.submit(project_id="demo", operation_id=key, aggregate_key="g", kind="deliver", payload={}, authority={})
        state = "succeeded" if key in {"context", "kv", "finished"} else key
        digest = db.cas.put_json({"operation_id": key}).sha256
        with db.write() as conn:
            conn.execute("UPDATE operations SET state=? WHERE operation_id=?", (state, key))
            conn.execute(
                "INSERT INTO merge_intents(project_id,intent_id,aggregate_key,target_branch,expected_base_sha,"
                "source_commit,strategy,state,settlement_cas_sha256,created_at,updated_at) "
                "VALUES('demo',?,'g','main','base','head','squash','merged',?,0,0)", (f"mi:{key}", digest),
            )
    future = time.time() + 15 * 86400
    assert db.prune_terminal(now=future, cas_max_bytes=0)["pruned_merge_intents"] == 1
    with db.read() as conn:
        intents = dict(conn.execute("SELECT intent_id,settlement_cas_sha256 FROM merge_intents"))
    assert intents.keys() == {f"mi:{key}" for key in states if key != "finished"}
    for key, digest in intents.items():
        assert db.cas.get_json(digest)["operation_id"] == key.removeprefix("mi:")
    app.tasks.update_task_context("demo", "T", {"merged_pending_settlement": None})
    with db.write() as conn:
        conn.execute("DELETE FROM kv_state WHERE namespace='merged_pending_settlement'")
        conn.execute("UPDATE operations SET state='succeeded'")
    assert db.prune_terminal(now=future, cas_max_bytes=0)["pruned_merge_intents"] == 6
