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


def _write_state_db(home, thread, rollout_path, *, name="state_5.sqlite"):
    db = sqlite3.connect(home / name)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
        db.execute("INSERT OR REPLACE INTO threads VALUES(?, ?)", (thread, str(rollout_path)))
        db.commit()
    finally:
        db.close()


def _write_turn_rows(home, rows, *, name="thread_history_1.sqlite"):
    db = sqlite3.connect(home / name)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS thread_turns(thread_id, rollout_ordinal, status)")
        db.executemany("INSERT INTO thread_turns VALUES(?,?,?)", rows)
        db.commit()
    finally:
        db.close()


def test_rotated_segment_active_turn_uses_hooks_not_queue(desktop, capsys):
    app, runner, home = desktop
    seg_id = "01a2753e-ecac-75a0-b375-dc12e67ac4ee"
    today_dir = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    seg_rollout = today_dir / f"rollout-2026-12-14T07-49-47-{THREAD}_{seg_id}.jsonl"
    seg_rollout.write_text(
        json.dumps({"timestamp": time.time(), "type": "event_msg", "payload": {"type": "task_started"}}) + "\n"
    )
    _write_state_db(home, THREAD, seg_rollout)
    # Exact production failure shape: base thread stopped at interrupted while rotated segment is inProgress.
    _write_turn_rows(
        home,
        [
            (THREAD, 32800, "interrupted"),
            (seg_id, 32803, "inProgress"),
        ],
    )

    app.coordination.send_message("demo", target_task_id="T-1", body="rotated active", message_id="rot-active")
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert not (home.parent / "calls").exists()
    out = hook(app, capsys)
    assert "rot-active" in out["hookSpecificOutput"]["additionalContext"]

    # Once the rotated segment finishes, idle delivery falls back to codex queue normally.
    _write_turn_rows(home, [(seg_id, 32810, "completed")])
    app.coordination.send_message("demo", target_task_id="T-1", body="rotated idle", message_id="rot-idle")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert (home.parent / "calls").read_text() == "queue\n"


def test_rotated_segment_missing_from_history_falls_back_to_segment_rollout(desktop):
    app, runner, home = desktop
    seg_id = "01a2753e-ecac-75a0-b375-dc12e67ac4ef"
    today_dir = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    seg_rollout = today_dir / f"rollout-2026-12-14T07-49-47-{THREAD}_{seg_id}.jsonl"
    seg_rollout.write_text(
        json.dumps({"timestamp": time.time(), "payload": {"type": "task_started"}}) + "\n"
    )
    _write_state_db(home, THREAD, seg_rollout)
    # History DB only knows the pre-rotation interrupted base thread, NOT the newly rotated segment yet.
    _write_turn_rows(home, [(THREAD, 32800, "interrupted")])

    assert codex_coord._in_progress(home, THREAD, session_files=builtins._session_files) is None
    app.coordination.send_message("demo", target_task_id="T-1", body="before projection", message_id="rot-unprojected")
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert not (home.parent / "calls").exists()

    with seg_rollout.open("a") as stream:
        stream.write(json.dumps({"timestamp": time.time() + 1, "payload": {"type": "task_complete"}}) + "\n")
    app.coordination.send_message("demo", target_task_id="T-1", body="after complete", message_id="rot-done")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert (home.parent / "calls").read_text() == "queue\n"


def test_rotated_segment_directory_fallback_observe_and_symlink_rejection(desktop):
    app, runner, home = desktop
    seg_id = "01a2753e-ecac-75a0-b375-dc12e67ac4f0"
    today_dir = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    old_rollout = today_dir / f"rollout-{THREAD}.jsonl"
    # Backdate the base rollout so directory scan orders the rotated segment first even without state_5.sqlite.
    old_ts = time.time() - 600
    import os
    os.utime(old_rollout, (old_ts, old_ts))

    seg_rollout = today_dir / f"rollout-2026-12-14T08-00-00-{THREAD}_{seg_id}.jsonl"
    now = time.time() - 2.0
    notice = (
        "DCP coordination notice for T-1. Read the message with:\n"
        "dcp msg read --project demo --id rot-obs --ack"
    )
    seg_rollout.write_text(
        "\n".join(
            json.dumps(r)
            for r in (
                {"timestamp": now + 1, "payload": {"type": "task_started"}},
                {"timestamp": now + 2, "payload": {"type": "user_message", "message": notice}},
            )
        )
        + "\n"
    )
    _write_turn_rows(home, [(THREAD, 100, "interrupted"), (seg_id, 105, "inProgress")])

    # Without state_*.sqlite, directory scan still discovers the rotated segment first.
    files = list(builtins._session_files(THREAD))
    assert files[0] == seg_rollout
    assert codex_coord.active_turn(home, THREAD, builtins._session_files, builtins._new_steps) is True
    assert builtins.CodexAdapter().observe_turn_started(THREAD, after_ts=now, msg_id="rot-obs") is True

    # state_5.sqlite rejecting symlinks, outside-home paths, and mismatched filenames.
    outside = home.parent / f"rollout-{THREAD}_{seg_id}.jsonl"
    outside.write_text("{}\n")
    _write_state_db(home, THREAD, outside)
    assert codex_coord.state_rollout_path(home, THREAD) is None

    sym = today_dir / f"rollout-sym-{THREAD}_{seg_id}.jsonl"
    sym.symlink_to(seg_rollout)
    _write_state_db(home, THREAD, sym)
    assert codex_coord.state_rollout_path(home, THREAD) is None

    wrong = today_dir / f"rollout-{OTHER}.jsonl"
    wrong.write_text("{}\n")
    _write_state_db(home, THREAD, wrong)
    assert codex_coord.state_rollout_path(home, THREAD) is None


def test_caller_codex_rollout_prefers_rotated_segment(tmp_path):
    from dcp.harnesses import caller

    home = tmp_path / ".codex"
    day_dir = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    day_dir.mkdir(parents=True)
    seg_id = "01a2753e-ecac-75a0-b375-dc12e67ac4f1"
    old_file = day_dir / f"rollout-2026-12-11T07-00-00-{THREAD}.jsonl"
    old_file.write_text(
        json.dumps({"type": "turn_context", "payload": {"sandbox_policy": {"type": "read-only"}}}) + "\n"
    )
    new_file = day_dir / f"rollout-2026-12-14T08-00-00-{THREAD}_{seg_id}.jsonl"
    new_file.write_text(
        json.dumps({"type": "turn_context", "payload": {"sandbox_policy": {"type": "workspace-write"}}}) + "\n"
    )
    _write_state_db(home, THREAD, new_file)

    env = {"HOME": str(tmp_path), "CODEX_HOME": str(home), "CODEX_THREAD_ID": THREAD}
    files = caller._codex_rollout_files(THREAD, env)
    assert files[0] == new_file
    ctx = caller.detect_caller_context(env)
    assert ctx.permission == "workspace_dev"


def _write_queue_item(home, item_id, thread, text, *, name="queue_1.sqlite"):
    db = sqlite3.connect(home / name)
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS queued_items("
            "id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, queue_order INTEGER, "
            "created_at_ms INTEGER, updated_at_ms INTEGER)"
        )
        payload = json.dumps({"UserInput": {"content": [{"type": "text", "text": text, "text_elements": []}]}})
        now_ms = int(time.time() * 1000)
        db.execute(
            "INSERT OR REPLACE INTO queued_items VALUES(?, ?, ?, 0, ?, ?)",
            (item_id, thread, payload, now_ms, now_ms),
        )
        db.commit()
    finally:
        db.close()


def _delete_queue_item(home, item_id, *, name="queue_1.sqlite"):
    db = sqlite3.connect(home / name)
    try:
        db.execute("DELETE FROM queued_items WHERE id=?", (item_id,))
        db.commit()
    finally:
        db.close()


def _write_rich_turn(
    home,
    thread,
    ordinal,
    status,
    *,
    completed_at=None,
    user_text=None,
    item_id="item-1",
    name="thread_history_1.sqlite",
):
    db = sqlite3.connect(home / name)
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS thread_turns("
            "thread_id TEXT, rollout_ordinal INTEGER, status TEXT, "
            "completed_at INTEGER, first_user_item_id TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS thread_items("
            "thread_id TEXT, item_id TEXT, item_json TEXT)"
        )
        first_id = item_id if user_text is not None else None
        db.execute(
            "INSERT INTO thread_turns VALUES(?, ?, ?, ?, ?)",
            (thread, ordinal, status, completed_at, first_id),
        )
        if user_text is not None:
            item_json = json.dumps(
                {"type": "userMessage", "id": item_id, "content": [{"type": "text", "text": user_text}]}
            )
            db.execute("INSERT INTO thread_items VALUES(?, ?, ?)", (thread, item_id, item_json))
        db.commit()
    finally:
        db.close()


def test_queue_owned_receipt_suppresses_pre_stop_and_recovers_after_removal(desktop, capsys):
    from dcp.harnesses import coord_state

    app, _, home = desktop
    history(home, "completed")
    origin = "https://core.queue-owner.test"

    class OriginLocalClient(_LocalAppClient):
        base_url = origin

    # Fake codex binary persists the queued item into queue_1.sqlite like real Codex Desktop.
    binary = home.parent / "codex"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sqlite3, sys, time\n"
        "from pathlib import Path\n"
        "thread = sys.argv[3]\n"
        "msg = sys.argv[5]\n"
        "qid = f'q-{int(time.time() * 1000000)}'\n"
        "home = Path(os.environ['HOME']) / '.codex'\n"
        "db = sqlite3.connect(home / 'queue_1.sqlite')\n"
        "db.execute('CREATE TABLE IF NOT EXISTS queued_items(id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, queue_order INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)')\n"
        "payload = json.dumps({'UserInput': {'content': [{'type': 'text', 'text': msg, 'text_elements': []}]}})\n"
        "db.execute('INSERT INTO queued_items VALUES(?, ?, ?, 0, 0, 0)', (qid, thread, payload))\n"
        "db.commit()\n"
        "db.close()\n"
        "with (Path(os.environ['HOME']) / 'calls').open('a') as f:\n"
        "    f.write(qid + '\\n')\n"
        "print(f'Queued message {qid} for thread {thread}.')\n"
    )
    binary.chmod(0o700)

    runner = CoordRelayRunner(OriginLocalClient(app), observe_wait_seconds=0)
    app.coordination.send_message(
        "demo", target_task_id="T-1", kind="reply", body="reply body", message_id="m-reply-owned"
    )
    res = runner.run_once()["results"][0]
    assert res["outcome"] == "start_unconfirmed"
    qid = (home.parent / "calls").read_text().strip()
    assert codex_coord.has_queued_item(home, THREAD, item_id=qid) is True

    # Because qid is still live in queue_1.sqlite, Relay keeps its marker and does NOT dirty hooks.
    assert coord_state.read_session_dirty(origin, "codex", THREAD)[0] == 0
    assert hook(app, capsys, "PreToolUse", project="demo") == {}
    assert hook(app, capsys, "Stop", project="demo") == {}

    # If the queued item is later removed (e.g. user deleted it) without acking the reply,
    # Stop hook immediately surfaces the un-acked reply instead of losing it.
    _delete_queue_item(home, qid)
    assert codex_coord.has_queued_item(home, THREAD, item_id=qid) is False
    stop_out = hook(app, capsys, "Stop", project="demo")
    assert "m-reply-owned" in stop_out["reason"]

    # Contrast: if a queued receipt is already absent when start_unconfirmed settles,
    # Relay rolls back its tentative relay marker and marks dirty so PreToolUse rescues even a note.
    binary.write_text('#!/bin/sh\necho "Queued message q-missing for thread $3."\n')
    binary.chmod(0o700)
    app.coordination.send_message(
        "demo", target_task_id="T-1", kind="note", body="note body", message_id="m-note-lost"
    )
    res2 = runner.run_once()["results"][0]
    assert res2["outcome"] == "start_unconfirmed"
    assert coord_state.read_session_dirty(origin, "codex", THREAD)[0] >= 1
    pre_out = hook(app, capsys, "PreToolUse", project="demo")
    assert "m-note-lost" in pre_out["hookSpecificOutput"]["additionalContext"]


def test_human_turn_grace_defers_for_followup_while_idle_and_dcp_turns_wake_immediately(
    desktop, monkeypatch
):
    from types import SimpleNamespace

    app, runner, home = desktop
    monkeypatch.setattr(codex_coord, "_HUMAN_TURN_GRACE_SECONDS", 0.30)
    monkeypatch.setattr(codex_coord, "_HUMAN_GRACE_POLL_SECONDS", 0.02)
    sleep_calls: list[float] = []
    now = time.time()
    elapsed = 0.0
    follow_up = False

    def advance(seconds: float) -> None:
        nonlocal elapsed, follow_up
        sleep_calls.append(seconds)
        elapsed += seconds
        if follow_up and elapsed >= 0.05:
            follow_up = False
            _write_rich_turn(home, THREAD, 4, "inProgress", completed_at=None, user_text=None)

    # Advance only the coordinator's clock. Filesystem and scheduler latency must not consume the grace.
    clock = SimpleNamespace(time=lambda: now + elapsed, monotonic=lambda: elapsed, sleep=advance)
    monkeypatch.setattr(codex_coord, "time", clock)

    # 1. Idle >= grace window: wakes immediately with zero grace sleep.
    _write_rich_turn(home, THREAD, 1, "completed", completed_at=int(clock.time()) - 60, user_text="old human turn")
    app.coordination.send_message("demo", target_task_id="T-1", body="idle wake", message_id="m-idle")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert sleep_calls == []
    assert (home.parent / "calls").read_text().splitlines() == ["queue"]

    # 2. Recent turn started by a DCP wake notice: wakes immediately with zero grace sleep.
    dcp_prompt = (
        "DCP coordination notice for T-1. Read the message with:\n"
        "dcp msg read --project demo --id m-prev --ack"
    )
    _write_rich_turn(home, THREAD, 2, "completed", completed_at=clock.time(), user_text=dcp_prompt, item_id="item-dcp")
    app.coordination.send_message("demo", target_task_id="T-1", body="agent ping", message_id="m-agent")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert sleep_calls == []
    assert len((home.parent / "calls").read_text().splitlines()) == 2

    # 3. Recently completed human turn + user sends follow-up during grace -> seamlessly routes to hook_only.
    _write_rich_turn(home, THREAD, 3, "completed", completed_at=clock.time(), user_text="continue?", item_id="item-h1")

    follow_up = True
    app.coordination.send_message("demo", target_task_id="T-1", body="during grace", message_id="m-grace-hit")
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert 0.05 <= elapsed < 0.30
    assert len((home.parent / "calls").read_text().splitlines()) == 2  # queue NOT called!

    # 4. Recently completed human turn + user does NOT reply -> wakes automatically once grace expires.
    sleep_calls.clear()
    _write_rich_turn(home, THREAD, 5, "completed", completed_at=clock.time(), user_text="walked away", item_id="item-h2")
    t0 = clock.monotonic()
    app.coordination.send_message("demo", target_task_id="T-1", body="after grace", message_id="m-grace-miss")
    assert runner.run_once()["results"][0]["outcome"] == "start_unconfirmed"
    assert sum(sleep_calls) == pytest.approx(0.30)
    assert clock.monotonic() - t0 == pytest.approx(0.30)
    assert len((home.parent / "calls").read_text().splitlines()) == 3

    # 5. Rollout fallback (without thread_history DB) ignores bootstrap AGENTS.md and classifies real user prompt.
    (home / "thread_history_1.sqlite").unlink()
    rollout = next(builtins._session_files(THREAD))
    now = time.time()
    rollout.write_text(
        "\n".join(
            json.dumps(r)
            for r in (
                {"timestamp": now - 2, "payload": {"type": "task_started"}},
                {"timestamp": now - 1.5, "payload": {"type": "message", "role": "user", "content": [{"type": "text", "text": "# AGENTS.md instructions for /repo"}]}},
                {"timestamp": now - 1.2, "payload": {"type": "message", "role": "user", "content": [{"type": "text", "text": dcp_prompt}]}},
                {"timestamp": now - 0.5, "payload": {"type": "task_complete"}},
            )
        )
        + "\n"
    )
    is_active, completed_at, is_human = codex_coord._rollout_turn_state(THREAD, builtins._session_files, builtins._new_steps)
    assert is_active is False and completed_at is not None and is_human is False


def test_queue_coalescing_and_per_session_single_flight(desktop, monkeypatch):
    import threading

    app, _, home = desktop
    history(home, "completed")

    # A human-queued item must NOT suppress DCP wake coalescing.
    _write_queue_item(home, "q-human", THREAD, "please also check lint")
    assert codex_coord.has_queued_item(home, THREAD, dcp_notice_only=True) is False

    # Fake codex binary writes real DCP rows to queue_1.sqlite and sleeps briefly to expose concurrency races.
    binary = home.parent / "codex"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sqlite3, sys, time\n"
        "from pathlib import Path\n"
        "thread = sys.argv[3]\n"
        "msg = sys.argv[5]\n"
        "time.sleep(0.05)\n"
        "qid = f'q-{time.time_ns()}'\n"
        "home = Path(os.environ['HOME']) / '.codex'\n"
        "db = sqlite3.connect(home / 'queue_1.sqlite')\n"
        "db.execute('CREATE TABLE IF NOT EXISTS queued_items(id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, queue_order INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)')\n"
        "payload = json.dumps({'UserInput': {'content': [{'type': 'text', 'text': msg, 'text_elements': []}]}})\n"
        "db.execute('INSERT INTO queued_items VALUES(?, ?, ?, 0, 0, 0)', (qid, thread, payload))\n"
        "db.commit()\n"
        "db.close()\n"
        "with (Path(os.environ['HOME']) / 'calls').open('a') as f:\n"
        "    f.write(qid + '\\n')\n"
        "print(f'Queued message {qid} for thread {thread}.')\n"
    )
    binary.chmod(0o700)

    # Burst of 3 messages to the SAME idle session -> single-flight + coalescing queues ONLY 1 wake!
    for idx in range(3):
        app.coordination.send_message("demo", target_task_id="T-1", body=f"burst {idx}", message_id=f"m-burst-{idx}")
    runner = CoordRelayRunner(_LocalAppClient(app), max_workers=4, observe_wait_seconds=0)
    outcomes = [r["outcome"] for r in runner.run_once()["results"]]
    assert outcomes.count("start_unconfirmed") == 1
    assert outcomes.count("hook_only") == 2
    assert len((home.parent / "calls").read_text().splitlines()) == 1

    # Distinct Codex threads still execute deliver_wake concurrently without blocking one another.
    entered = threading.Barrier(2)
    parallel_ok = []
    real_route = codex_coord.route_delivery

    def barrier_route(home_arg, thread_arg, *args, **kwargs):
        entered.wait(timeout=2.0)
        parallel_ok.append(thread_arg)
        return "parallel hook route"

    monkeypatch.setattr(codex_coord, "route_delivery", barrier_route)
    folder = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    (folder / f"rollout-{OTHER}.jsonl").write_text(
        json.dumps({"timestamp": time.time(), "payload": {"type": "task_started"}}) + "\n"
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-2", title="other session"))
    app.tasks.claim_task("demo", "T-2", owner_thread=OTHER, harness="codex")
    app.coordination.send_message("demo", target_task_id="T-1", body="p1", message_id="m-par-1")
    app.coordination.send_message("demo", target_task_id="T-2", body="p2", message_id="m-par-2")
    par_runner = CoordRelayRunner(_LocalAppClient(app), max_workers=2, observe_wait_seconds=0)
    par_results = par_runner.run_once()["results"]
    assert len(par_results) == 2 and all(r["outcome"] == "hook_only" for r in par_results)
    assert set(parallel_ok) == {THREAD, OTHER}
    assert real_route is not None
