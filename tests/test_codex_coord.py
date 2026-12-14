"""Exercise the native Codex relay and real hook CLI against isolated mailboxes."""

from __future__ import annotations

from datetime import datetime
import fcntl
import json
import sqlite3
import time

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.coord_relay import CoordRelayRunner, run_coord_watch_cli
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.harnesses import builtins, codex_coord
from dcp.server import ControlPlaneApp

THREAD = "12345678-1234-4567-89ab-0123456789ab"
OTHER = "12345678-1234-4567-89ab-0123456789ac"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("CODEX_HOME", "DCP_PROJECT", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / ".codex"
    locks = home / "thread-writer-locks"
    locks.mkdir(parents=True)
    hooks = home / "hooks.json"
    handler = {"type": "command", "command": "dcp hook coord-watch --host codex"}
    hooks.write_text(json.dumps({"hooks": {k: [{"hooks": [handler]}] for k in ("PreToolUse", "Stop")}}))
    (home / "config.toml").write_text("".join(
        f'[hooks.state."{hooks}:{event}:0:0"]\ntrusted_hash = "approved"\n'
        for event in ("pre_tool_use", "stop")
    ))
    # The executable records every attempt, including an opt-in headless resume.
    binary = tmp_path / "codex"
    binary.write_text('#!/bin/sh\necho "$1" >> "$HOME/calls"\necho "Queued message q1 for thread $3."\n')
    binary.chmod(0o700)
    monkeypatch.setenv("DCP_CODEX_BIN", str(binary))
    folder = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    (folder / f"rollout-{THREAD}.jsonl").write_text(json.dumps({
        "timestamp": time.time(), "type": "event_msg", "payload": {"type": "task_started"},
    }) + "\n")
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    for project in ("demo", "other"):
        app.projects.register(ProjectSpec.from_dict({"project_id": project}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="test"))
    app.tasks.claim_task("demo", "T-1", owner_thread=THREAD, harness="codex")
    runner = CoordRelayRunner(_LocalAppClient(app), observe_wait_seconds=0)
    with (locks / f"{THREAD}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield app, runner, home


def hook(app, capsys, event="PreToolUse", *, thread=THREAD, project=None, **payload):
    argv = ["--host", "codex", "--db", str(app.db.path)]
    if project:
        argv.extend(["--project", project])
    raw = dict(hook_event_name=event, session_id=thread, cwd=str(app.db.path.parent), **payload)
    assert run_coord_watch_cli(argv, stdin_text=json.dumps(raw)) == 0
    return json.loads(capsys.readouterr().out)


def history(home, status):
    db = sqlite3.connect(home / "thread_history_1.sqlite")
    try:
        db.execute("CREATE TABLE thread_turns(thread_id, rollout_ordinal, status)")
        db.executemany("INSERT INTO thread_turns VALUES(?,?,?)", [
            (THREAD, 1, "completed"), (THREAD, 2, status), (OTHER, 3, "completed"),
        ])
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize("goal,event", [(False, "PreToolUse"), (True, "Stop")])
def test_active_task_and_unbound_workspace_reach_context_without_queue(desktop, capsys, goal, event):
    app, runner, home = desktop
    history(home, "inProgress")
    if goal:
        (home / "goals_1.sqlite").write_bytes(b"Goal metadata must never be needed")
    app.coordination.send_message("demo", target_task_id="T-1", body="private content", message_id="m")
    runner.allow_headless_resume = True
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert runner.run_once()["claimed"] == 0
    assert hook(app, capsys, event, thread=OTHER) == {}
    assert hook(app, capsys, event, project="other") == {}
    assert hook(app, capsys, event, subagent_id="child") == {}
    out = hook(app, capsys, event)
    if event == "Stop":
        assert out["decision"] == "block"
        notice = out["reason"]
    else:
        notice = out["hookSpecificOutput"]["additionalContext"]
    assert notice == "DCP coordination notice for T-1. Read the message with:\ndcp msg read --project demo --id m --ack"
    assert not (home.parent / "calls").exists()
    assert hook(app, capsys, event) == {}
    row = app.coordination.read_message("demo", "m")
    assert row["state"] == "pending" and row["external_ref"] is None
    assert app.coordination.ack_message("demo", "m")["state"] == "acked"
    assert hook(app, capsys, "Stop") == {}


def test_hook_before_relay_even_if_turn_has_since_ended(desktop, capsys):
    app, runner, home = desktop
    app.coordination.send_message("demo", target_thread=THREAD, target_harness="codex",
                                  body="hello", message_id="one")
    assert "--id one" in str(hook(app, capsys, project="demo"))
    history(home, "completed")
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert not (home.parent / "calls").exists()
    assert codex_coord.cache_name("other", "codex", THREAD) != codex_coord.cache_name("demo", "codex", THREAD)
    app.coordination.send_message("other", target_thread=THREAD, target_harness="codex",
                                  body="hello", message_id="two")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert (home.parent / "calls").read_text() == "queue\n"


@pytest.mark.parametrize("why", ["inactive", "untrusted", "disabled", "missing", "unlocked"])
def test_idle_or_unavailable_uses_original_queue(desktop, why):
    app, runner, home = desktop
    if why == "inactive":
        history(home, "completed")
    elif why == "untrusted":
        (home / "config.toml").write_text("")
    elif why == "disabled":
        config = home / "config.toml"
        config.write_text(config.read_text() + "[features]\nhooks = false\n")
    elif why == "missing":
        (home / "hooks.json").unlink()
    else:
        (home / "thread-writer-locks" / f"{THREAD}.lock").unlink()
    app.coordination.send_message("demo", target_task_id="T-1", body="hello", message_id="m")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert runner.run_once()["claimed"] == 0
    assert (home.parent / "calls").read_text() == "queue\n"
    assert app.coordination.read_message("demo", "m")["external_ref"] == "q1"


def test_rollout_fallback_and_concurrent_burst(desktop, capsys):
    app, runner, home = desktop
    assert not (home / "thread_history_1.sqlite").exists()
    for i in range(4):
        app.coordination.send_message("demo", target_task_id="T-1", body="hi", message_id=f"m{i}")
    outcomes = runner.run_once()["results"]
    assert [r["outcome"] for r in outcomes] == ["hook_only"] * 4
    for i in range(4):
        assert f"--id m{i}" in str(hook(app, capsys))
    assert not (home.parent / "calls").exists()
    assert not (home / "thread_history_1.sqlite").exists()
    assert codex_coord.hinted_projects(OTHER) == ()
    path = next(builtins._session_files(THREAD))
    with path.open("a") as stream:
        stream.write(json.dumps({"timestamp": time.time(), "payload": {"type": "task_complete"}}) + "\n")
    app.coordination.send_message("demo", target_task_id="T-1", body="hi", message_id="next")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"


def test_stop_only_opportunity_reports_burst_and_never_acknowledges(desktop, capsys):
    app, runner, home = desktop
    for i in range(3):
        app.coordination.send_message("demo", target_task_id="T-1", body="hello", message_id=f"s{i}")
    assert runner.run_once()["claimed"] == 3
    assert hook(app, capsys, "Stop", stop_hook_active=True) == {}
    reason = hook(app, capsys, "Stop")["reason"]
    assert all(f"--id s{i}" in reason for i in range(3))
    assert hook(app, capsys, "Stop") == {}
    assert len(app.coordination.list_inbox("demo")) == 3
    assert not (home.parent / "calls").exists()


def test_independent_project_hints_and_failed_lookup(desktop, capsys, monkeypatch):
    from dcp.cli import coord_relay

    app, runner, home = desktop
    for project in ("demo", "other"):
        app.coordination.send_message(project, target_harness="codex", target_thread=THREAD,
                                      body="message", message_id=f"to-{project}")
    assert runner.run_once()["claimed"] == 2
    assert set(codex_coord.hinted_projects(THREAD)) == {"demo", "other"}
    monkeypatch.setattr(coord_relay, "hinted_projects", lambda _: ("absent", "demo", "other"))
    original = coord_relay._project_inbox

    def fetch(args, project, host, thread):
        if project == "absent":
            raise PermissionError()
        return original(args, project, host, thread)

    monkeypatch.setattr(coord_relay, "_project_inbox", fetch)
    assert "--id to-demo" in str(hook(app, capsys))
    assert "--id to-other" in str(hook(app, capsys))
    assert hook(app, capsys) == {}
    assert not (home.parent / "calls").exists()


@pytest.mark.parametrize("active", [True, False])
def test_merge_recovery_uses_busy_hooks_or_queue_but_never_starts_a_second_writer(desktop, capsys, active):
    from dcp.core.merge_recovery import SENDER

    app, runner, home = desktop
    history(home, "inProgress" if active else "completed")
    runner.allow_headless_resume = True
    note = app.coordination.send_message(
        "demo", target_task_id="T-1", body='{"conflict_paths":["$(do-not-run)"]}', from_principal=SENDER,
        message_id="merge-conflict-a",
    )
    result, = runner.run_once()["results"]
    assert result["outcome"] == ("hook_only" if active else "start_unconfirmed")
    assert runner.run_once()["claimed"] == 0
    if active:
        notice = hook(app, capsys, project="demo")["hookSpecificOutput"]["additionalContext"]
        assert note["read_cmd"] in notice and "do-not-run" not in notice
        assert hook(app, capsys, project="demo") == {}
        assert not (home.parent / "calls").exists()
    else:
        assert (home.parent / "calls").read_text() == "queue\n"
    assert app.coordination.ack_message("demo", note["message_id"])["state"] == "acked"
