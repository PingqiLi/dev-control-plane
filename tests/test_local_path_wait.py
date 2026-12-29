"""A one-off local Land helper must stay alive through an operation-level deferral."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import sys
import shlex
import time

import pytest

from dcp.cli.main import build_parser, main
from dcp.cli.workspace_guard import read_local_claim_state
from dcp.core import StateDB, TaskSpec
from dcp.core.service_presence import has_standalone_worker, live_service
from dcp.server import ControlPlaneApp, CoreHttpClient
from test_cli_agent_contract import failure
from test_day0_quickstart import ROOT, checkout, clean, cli, git


@pytest.mark.parametrize("cancel", [False, True])
def test_awaited_local_land_survives_cli_timeout_without_a_standalone_worker(clean, cancel):
    root = checkout(clean)
    db = clean / "task state/db"
    init = cli(root, "--db", db, "init", "--no-verify", "--verify-cmd", "git diff --check")
    pid, bare = init["project_id"], init["repo_path"]
    initial = git(bare, "rev-parse", "master")
    with closing(StateDB(db)) as store:
        app = ControlPlaneApp(store)
        spec = app.projects.get(pid).spec
        app.projects.update_config(replace(spec, config={**spec.config, "tasks": {"path_mode": "adaptive"}}))
        app.tasks.add_task(pid, TaskSpec("A", "Holder", owned_paths=("shared.py",)))
        holder = app.tasks.claim_task(pid, "A", owner_thread="a", harness="human")
        app.tasks.add_task(pid, TaskSpec("B", "Waiter"))
        claim = cli(root, "--db", db, "task", "claim", "--id", "B", "--harness", "human",
                    "--worktree", "--worktree-dir", clean / "worktrees")
        work = Path(claim["worktree_path"])
        (work / "shared.py").write_text("ok = 1\n")
        git(work, "add", "shared.py")
        git(work, "commit", "-m", "Add shared module")
        assert not has_standalone_worker(db) and not live_service(db)
        args = ["--db", db, "land", "--wait", "0.10"]
        def wait_once():
            result = subprocess.run([sys.executable, "-m", "dcp", *map(str, args)], cwd=work, timeout=30,
                                    capture_output=True, text=True,
                                    env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
            assert result.returncode == 5 and not result.stdout
            *hints, deadline = [json.loads(line) for line in result.stderr.splitlines()]
            for hint in hints:
                conflict = hint["path_advisory"]["conflicts"][0]
                assert conflict["holder_task_id"] == "A" and "retry land" not in conflict["next_action"]
            return deadline
        outcome = wait_once()
        oid = outcome["operation_id"]
        assert outcome["server_still_running"] and outcome["code"] == "wait_timeout"
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                op = app.ops.get(pid, oid)
                if (op.result or {}).get("path_wait"):
                    break
                time.sleep(.05)
            assert op.state == "queued" and op.result["path_wait"]["status"] == "waiting", op.error
            assert op.attempts == 1
            status = cli(work, "--db", db, "status", "--operation", oid)
            assert status["recovery"]["kind"] == "path_wait"
            assert status["operation_id"] == oid and "status" in status["next_action"]
            assert status["path_conflict"]["holder_task_id"] == "A"
            # The first scenario must progress without any repeat land. A
            # repeated local waiter in the second scenario must not duplicate.
            if cancel:
                replay = wait_once()
                assert replay["operation_id"] == oid and replay["path_wait"]["status"] == "waiting"
                app.ops.request_cancel(pid, oid)
            app.tasks.release_task_paths(pid, "A", claim_token=holder.claim_token, paths=["shared.py"])
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                op = app.ops.get(pid, oid)
                if op.state not in ("queued", "running"):
                    break
                time.sleep(.05)
            assert op.state == ("cancelled" if cancel else "succeeded"), op.error
            assert op.attempts == (1 if cancel else 2)
            if cancel:
                assert git(bare, "rev-parse", "master") == initial
                assert app.tasks.get(pid, "B").claim_token == read_local_claim_state(work)["claim_token"]
            else:
                assert git(bare, "show", "master:shared.py") == "ok = 1"
                assert app.tasks.get(pid, "B").state == "done"
            with store.read() as conn:
                assert conn.execute("SELECT count(*) FROM merge_intents").fetchone()[0] == int(not cancel)
                assert conn.execute("SELECT count(*) FROM operations WHERE kind='deliver'").fetchone()[0] == 1
        finally:
            if app.ops.get(pid, oid).state == "queued":
                app.ops.request_cancel(pid, oid)


@pytest.mark.parametrize("state,status,code,kind,action", [
    ("queued", "waiting", None, "path_wait", "status"),
    ("queued", "ready", None, "path_wait", "status"),
    ("failed", "timed_out", "path_wait_timeout", "path_wait_timeout", "task show"),
    ("failed", None, "path_wait_stale", "path_wait_stale", "task show"),
    ("cancelled", "superseded", "path_wait_superseded", "path_wait_superseded", "task show"),
    ("cancelled", "cancelled", "path_wait_cancelled", "path_wait_cancelled", "task show"),
])
def test_status_and_land_name_path_wait_recovery_and_retain_connection(
    tmp_path, monkeypatch, capsys, state, status, code, kind, action,
):
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    config = tmp_path / "workspace profile.toml"
    config.write_text('core_url = "http://example.test"')
    calls = []

    def receipt(client, method, path, payload=None, **kwargs):
        calls.append(method)
        result = {"delivered": False, "task_id": "B", "error_code": code}
        if status:
            result["path_wait"] = {"status": status, "deadline": 123, "version": 1}
        if status in ("waiting", "timed_out"):
            result["path_conflict"] = {"path": "src/foo,bar.py", "holder_task_id": "A"}
        return {"operation": {"kind": "deliver", "operation_id": "op:1", "state": state, "result": result}}
    monkeypatch.setattr(CoreHttpClient, "request", receipt)
    args = ["--config", str(config)]
    assert main([*args, "status", "--project", "demo", "--operation", "op:1"]) == 0
    observed = json.loads(capsys.readouterr().out)
    land = [*args, "land", "--project", "demo", "--commit", "a"*40, "--no-preflight", "--no-wait"]
    if state == "queued":
        assert main(land) == 0
        submit = json.loads(capsys.readouterr().out)
    else:
        submit = failure(capsys, land, 1)
        assert submit["code"] == state and not submit["retryable"]
    for result in (observed, submit):
        assert result["operation_id"] == result["recovery"]["operation_id"] == "op:1"
        assert result["recovery"]["kind"] == kind
        assert shlex.split(result["next_action"])[1:3] == args
        assert action in result["next_action"] and "escalate" not in result["next_action"]
        if kind == "path_wait_timeout":
            parsed = build_parser().parse_args(shlex.split(result["recovery"]["coordination_command"])[1:])
            assert parsed.to_task == "A" and parsed.from_task == "B" and parsed.config == config
        else:
            assert "coordination_command" not in result["recovery"]
    assert calls == ["GET", "POST"]


def test_poll_removes_temporary_wait_advice_on_success(tmp_path):
    from types import SimpleNamespace
    from dcp.cli.land_receipt import finish_land
    args = SimpleNamespace(wait=4, db=tmp_path / "state.db")
    def packet(state, result):
        return {"operation": {"operation_id": "x", "kind": "deliver", "state": state, "result": result}}
    waiting = packet("queued", {"task_id": "A", "path_wait": {"status": "waiting"},
                                "path_conflict": {"path": "test.py", "holder_task_id": "B"}})
    finished = packet("succeeded", {"task_completion": {"state": "done"}})
    received = {}
    clock = SimpleNamespace(monotonic=lambda: 1, sleep=lambda _: None)
    client = SimpleNamespace(request=lambda *_: finished)
    assert finish_land(client, args, "demo", waiting, received.update, clock=clock) == 0
    assert received["task_completion"]["state"] == "done"
    assert not {"recovery", "path_wait", "path_conflict", "next_action"}.intersection(received)
