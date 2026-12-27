"""A confirmed merge failure can notify the current writer, never start a replacement."""
from dataclasses import replace
import json
import os
import shlex
import subprocess
import time
import threading

import pytest

from dcp.cli.main import main
from dcp.core import StateDB, TaskSpec
from dcp.core.merge_recovery import MAX_NOTICES, SENDER, notice_callback, recovery_for
from dcp.server import ControlPlaneApp, WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_parallel_merge_preview import candidate, execute
from test_path_scope_option_c import _setup_app, _land


REGISTRY = "registry.py"
OWNER = "12345678-1234-4567-89ab-0123456789ab"


def _claim(app, tid, owner):
    app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(REGISTRY,)))
    return app.tasks.claim_task("demo", tid, owner_thread=owner, harness="codex")


def _process(app, submitted):
    assert submitted.status == 202, submitted.body
    oid = submitted.body["operation"]["operation_id"]
    assert WorkerPool(app).run_once(run_maintenance=False, project_id="demo", operation_id=oid)
    return app.ops.get("demo", oid)


@pytest.mark.parametrize("addition", [False, True])
def test_author_resolves_in_original_worktree_and_relands_once(tmp_path, capsys, addition):
    bare, work, base = _init_bare_and_work(tmp_path)
    if not addition:
        base = _push_branch_commit(work, base, "main", {REGISTRY: 'plugins = ["core"]\n'}, "core registry")
    csv = _push_branch_commit(work, base, "csv", {REGISTRY: 'plugins = ["core", "csv"]\n'}, "csv")
    pdf = _push_branch_commit(work, base, "pdf", {REGISTRY: 'plugins = ["core", "pdf"]\n'}, "pdf")
    app = _setup_app(tmp_path, bare, extra_cfg={
        "tasks": {"shared_non_exclusive_paths": [REGISTRY]},
        "verify": {"repo_path": str(bare), "executor": "local_sandbox", "commands": [{
            "name": "registry", "cmd": ["python3", "-c",
                "from registry import plugins; assert 'csv' in plugins and len(plugins) == len(set(plugins))"],
        }]},
    })
    prior = _claim(app, "A", "first")
    author = _claim(app, "B", OWNER)
    first = _process(app, _land(app, prior, csv))
    assert first.state == "succeeded", first.error
    tip = _git(bare, "rev-parse", "main")
    assert not app.coordination.list_inbox("demo")
    (work / "local-only.txt").write_text("uncommitted file\n")
    (work / "init.txt").write_text("uncommitted edit\n")
    before = _git(work, "status", "--porcelain")
    failed = _process(app, _land(app, author, pdf))
    assert failed.state == "failed" and failed.result["error_code"] == "merge_conflict"
    recovery = failed.result["recovery"]
    assert recovery["kind"] == "resolve_merge_conflict" and recovery["task_id"] == "B"
    assert recovery["base_sha"] == tip and recovery["commit_sha"] == pdf
    assert recovery["conflict_paths"] == [REGISTRY] and recovery["conflict_paths_complete"]
    assert recovery["target_branch"] == "main" and "rerun" in recovery["next_action"]
    assert app.tasks.get("demo", "B").claim_token == author.claim_token
    assert app.tasks.get("demo", "B").state == "claimed" and app.tasks.get("demo", "B").failure_count == 0
    assert not app.verifier.latest_for_commit("demo", pdf)
    assert _git(bare, "rev-parse", "main") == tip
    assert _git(work, "status", "--porcelain") == before and _git(work, "rev-parse", "HEAD") == pdf
    assert (work / "local-only.txt").read_text() == "uncommitted file\n"
    assert (work / "init.txt").read_text() == "uncommitted edit\n"
    notice, = app.coordination.list_inbox("demo")
    assert notice["target_task_id"] == "B" and notice["target_owner_thread"] == OWNER
    assert notice["target_owner_gen"] == author.context["owner_gen"]
    assert notice["from_principal"] == SENDER and notice["kind"] == "note"
    msg = app.coordination.read_message("demo", notice["message_id"])
    assert msg["metadata"] == {"kind": "merge_conflict", "status": "recheck"}
    assert json.loads(msg["body"])["conflict_paths"] == [REGISTRY]
    assert author.claim_token not in json.dumps([msg, recovery])
    # A restart and a repeated delivery attempt cannot duplicate the mail.
    app.db.close()
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    duplicate = _process(app, _land(app, author, pdf))
    assert duplicate.state == "failed" and duplicate.result["recovery"] == recovery
    assert [m["message_id"] for m in app.coordination.list_inbox("demo")] == [notice["message_id"]]
    cli = ["--db", str(app.db.path)]
    assert main([*cli, "status", "--project", "demo", "--operation", failed.operation_id]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recovery"] == recovery and shlex.split(status["next_action"])[-2:] == ["--id", "B"]
    read = [*cli, "msg", "read", "--project", "demo", "--id", notice["message_id"]]
    assert main(read) == 0
    received = json.loads(capsys.readouterr().out)
    assert received["next_action"] == status["next_action"]
    assert shlex.split(received["ack_command"])[-2:] == ["--id", notice["message_id"]]
    assert received["message"]["metadata"]["status"] == "recheck"
    # Only the author resolves the conflict, after saving unrelated local changes.
    _git(work, "stash", "push", "--include-untracked", "-m", "preserve personal work")
    _git(work, "fetch", "origin", "main")
    result = subprocess.run(["git", "-C", str(work), "rebase", "origin/main"], capture_output=True, timeout=10)
    assert result.returncode != 0 and _git(work, "diff", "--name-only", "--diff-filter=U") == REGISTRY
    combined = 'plugins = ["core", "csv", "pdf"]'
    (work / REGISTRY).write_text(combined + "\n")
    _git(work, "add", REGISTRY)
    rebase_env = {**os.environ, "GIT_EDITOR": "true", "VISUAL": "true", "EDITOR": "true"}
    subprocess.run(
        ["git", "-C", str(work), "-c", "core.editor=true", "rebase", "--continue"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env=rebase_env,
    )
    _git(work, "push", "origin", "HEAD:refs/heads/resolved")
    resolved = _git(work, "rev-parse", "HEAD")
    assert resolved != pdf
    submit = _land(app, author, resolved)
    assert app.coordination.read_message("demo", notice["message_id"])["metadata"]["status"] == "stale"
    assert main(read) == 0
    assert "task show" in json.loads(capsys.readouterr().out)["next_action"]
    done = _process(app, submit)
    assert done.state == "succeeded" and done.result["task_completion"]["state"] == "done", done.error
    latest = app.verifier.latest_for_commit("demo", resolved)
    assert latest and latest.status == "passed"
    record = app.tasks.get("demo", "B")
    assert record.context["last_settled_operation_id"] == done.operation_id
    assert record.context["completion_summary"]["verification_run_id"] == latest.run_id
    assert _git(bare, "show", "main:" + REGISTRY) == combined
    assert _land(app, author, resolved).body["created"] is False
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM merge_intents WHERE source_commit=?", (resolved,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM wake_outbox").fetchone()[0] == 0
    assert app.coordination.claim_deliveries() == []
    _git(work, "stash", "pop")
    assert (work / "init.txt").read_text() == "uncommitted edit\n"
    assert (work / "local-only.txt").read_text() == "uncommitted file\n"


def test_lost_notification_keeps_recoverable_receipt_and_rolls_back_partial_mail(tmp_path, monkeypatch, caplog):
    app, bare, _, claim, head, live = candidate(tmp_path, conflict=True)
    original = app.coordination._send_in_tx

    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("sensitive token not for log")

    monkeypatch.setattr(app.coordination, "_send_in_tx", interrupted)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["recovery"]["commit_sha"] == head
    assert not app.coordination.list_inbox("demo") and _git(bare, "rev-parse", "main") == live
    assert "sensitive token" not in caplog.text
    assert app.tasks.get("demo", claim.task_id).claim_token == claim.claim_token


@pytest.mark.parametrize("event", ["reclaim", "lease_expired", "superseded", "cancel", "tokenless"])
def test_owner_change_or_replacement_before_settlement_never_targets_a_new_session(tmp_path, event):
    from dcp.server.worker import default_operation_handler

    app, bare, work, claim, head, live = candidate(tmp_path, conflict=True)
    submitted = _land(app, claim, head, **({"claim_token": None} if event == "tokenless" else {}))
    assert submitted.status == 202, submitted.body
    op = app.ops.claim_next(worker_id="first")
    result = default_operation_handler(app, op, threading.Event())
    assert result[1]["error_code"] == "merge_conflict"
    if event == "reclaim":
        app.tasks.requeue_task("demo", "T", expected_claim_token=claim.claim_token)
        app.tasks.claim_task("demo", "T", owner_thread=OWNER, harness="codex")
    elif event == "lease_expired":
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET claim_lease_until=0 WHERE task_id='T'")
    elif event == "superseded":
        newer = _push_branch_commit(work, live, "new", {"app.py": "combined = 9\n"}, "new")
        assert _land(app, claim, newer).status == 409
        assert _land(app, claim, newer, supersede_operation_id=op.operation_id).status == 202
    elif event == "cancel":
        app.ops.request_cancel("demo", op.operation_id)
    WorkerPool(app)._finish_operation(op, *result)
    failed = app.ops.get("demo", op.operation_id)
    assert failed.result["recovery"]["task_id"] == "T"
    assert not app.coordination.recent_task_messages("demo", "T")
    assert not app.coordination.claim_deliveries()


def test_duplicate_callback_preserves_previous_callback_and_fails_closed_on_expiry(tmp_path):
    app, _, _, claim, head, _ = candidate(tmp_path, conflict=True)
    failed = execute(app, claim, head)
    flags = []
    callback = notice_callback(app.db, app.coordination._send_in_tx, failed, failed.result["recovery"],
                               lambda conn: flags.append(conn.in_transaction))
    with app.db.write() as conn:
        callback(conn)
        callback(conn)
    assert flags == [True, True]
    note, = app.coordination.list_inbox("demo")
    assert app.coordination.read_message("demo", note["message_id"], now=note["expires_at"])["metadata"]["status"] == "expired"
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=? WHERE task_id='T'", (time.time() - 1,))
    assert not app.coordination.list_inbox("demo")
    assert app.coordination.read_message("demo", note["message_id"])["metadata"]["status"] == "stale"
    assert not app.coordination.claim_deliveries()


def test_wait_policy_and_unknown_results_do_not_trigger_code_resolution(tmp_path):
    app, _, _, claim, head, _ = candidate(tmp_path, conflict=True)
    op = execute(app, claim, head)
    for outcome in ("succeeded", "uncertain", "cancelled", "queued"):
        assert recovery_for(op, outcome, op.result) is None
    for error in ("path_lease_conflict", "path_wait_timeout", "requires_rebase", "project_policy_changed"):
        assert recovery_for(op, "failed", {**op.result, "error_code": error}) is None
    assert recovery_for(op, "failed", {**op.result, "delivered": True}) is None
    assert recovery_for(replace(op, authority={}), "failed", op.result) is None


def test_distinct_conflicts_have_a_bounded_wake_budget(tmp_path):
    app, _, work, author, head, live = candidate(tmp_path, conflict=True)
    seed = _git(work, "rev-parse", head+"^")
    for i in range(MAX_NOTICES + 1):
        source = _git(work, "show", seed + ":app.py").replace("left = 0", f"left = {i+100}")
        commit = _push_branch_commit(work, seed, f"candidate-{i}", {"app.py": source}, "change")
        op = execute(app, author, commit)
        assert op.result["recovery"]["base_sha"] == live and op.state == "failed"
    notes = app.coordination.recent_task_messages("demo", "T")
    assert len(notes) == MAX_NOTICES
    assert all(item["state"] == "suppressed" for item in notes)
    assert app.tasks.get("demo", "T").claim_token == author.claim_token
