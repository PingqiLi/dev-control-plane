"""Tests for internal streaming monitor, idle/wall timeouts, live progress, inspect, and lossless resume."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from dcp.cli import main
from dcp.harnesses import HarnessRegistry
from dcp.harnesses.stream_monitor import StreamTracker, resolve_agent_timeouts


def _clear_env(monkeypatch):
    for key in (
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_AGENT",
        "CLAUDE_CODE_SESSION_ID",
        "DCP_HARNESS",
        "DCP_CALL_DEPTH",
        "DCP_CALLER_PERMISSION",
        "DCP_PARENT_HARNESS",
        "DCP_PARENT_SESSION",
        "DCP_CONFIG",
        "DCP_STATE_DIR",
        "DCP_HARNESSES_FILE",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def codex_box(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    mock_codex = tmp_path / "mock-codex"
    mock_codex.write_text(
        f"#!{sys.executable}\n"
        + """
import json, signal, sys, time
from pathlib import Path

args = sys.argv[1:]
prompt = args[-1] if args else ""
is_resume = len(args) >= 2 and args[0] == "exec" and args[1] == "resume"
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None

def emit(obj):
    print(json.dumps(obj), flush=True)

if is_resume:
    resumed_sid = args[-2]
    emit({"type": "thread.started", "thread_id": resumed_sid})
    answer = f"resumed:{resumed_sid}:{prompt}:ephemeral={'--ephemeral' in args}"
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 12}})
    if out_file is not None:
        out_file.write_text(answer, encoding="utf-8")
    sys.exit(0)

if prompt == "ACTIVE_SLOW":
    emit({"type": "thread.started", "thread_id": "codex-active-1"})
    emit({"type": "turn.started"})
    for idx in range(5):
        emit({"type": "item.started", "item": {"id": f"c{idx}", "type": "command_execution", "command": f"rg step-{idx}"}})
        time.sleep(0.18)
        emit({"type": "item.completed", "item": {"id": f"c{idx}", "type": "command_execution", "command": f"rg step-{idx}", "exit_code": 0}})
    final_msg = "slow active task finished cleanly"
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": final_msg}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 80}})
    if out_file is not None:
        out_file.write_text(final_msg, encoding="utf-8")
    sys.exit(0)

if prompt == "STALL_AFTER_PARTIAL":
    emit({"type": "thread.started", "thread_id": "codex-stall-2"})
    emit({"type": "turn.started"})
    emit({"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "rg trust_anchor"}})
    emit({"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "rg trust_anchor", "exit_code": 0}})
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": "INTERMEDIATE_FINDING_" + ("A" * 900)}})
    time.sleep(30)
    sys.exit(0)

if prompt == "BUSY_LOOP":
    emit({"type": "thread.started", "thread_id": "codex-loop-3"})
    emit({"type": "turn.started"})
    i = 0
    while True:
        i += 1
        emit({"type": "item.started", "item": {"id": f"l{i}", "type": "command_execution", "command": f"echo loop-{i}"}})
        emit({"type": "item.completed", "item": {"id": f"l{i}", "type": "command_execution", "command": f"echo loop-{i}", "exit_code": 0}})
        time.sleep(0.08)

if prompt == "BG_LIVE_WAIT":
    emit({"type": "thread.started", "thread_id": "codex-bg-4"})
    emit({"type": "turn.started"})
    emit({"type": "item.started", "item": {"id": "b1", "type": "command_execution", "command": "rg inspect_me src/"}})
    emit({"type": "item.completed", "item": {"id": "b1", "type": "command_execution", "command": "rg inspect_me src/", "exit_code": 0}})
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": "SECRET_INTERMEDIATE_BODY_SHOULD_NOT_LEAK"}})
    time.sleep(20)
    sys.exit(0)

emit({"type": "thread.started", "thread_id": "codex-default-0"})
emit({"type": "item.completed", "item": {"type": "agent_message", "text": f"ok:{prompt}"}})
if out_file is not None:
    out_file.write_text(f"ok:{prompt}", encoding="utf-8")
""",
        encoding="utf-8",
    )
    mock_codex.chmod(0o700)
    cfg.write_text(
        f"""
[harnesses.codex]
binary = "{mock_codex}"
""",
        encoding="utf-8",
    )
    return SimpleNamespace(home=tmp_path, state_dir=state_dir, config=cfg, binary=str(mock_codex))


def test_effort_tiered_timeout_resolution_and_validation():
    assert resolve_agent_timeouts(effort="low") == (900.0, 180.0)
    assert resolve_agent_timeouts(effort="medium") == (900.0, 180.0)
    assert resolve_agent_timeouts(effort="high") == (1800.0, 300.0)
    assert resolve_agent_timeouts(effort="xhigh") == (3600.0, 480.0)
    assert resolve_agent_timeouts(effort="max") == (3600.0, 480.0)
    # Explicit --no-wall-timeout disables wall cap when idle timeout remains active.
    assert resolve_agent_timeouts(effort="high", no_wall_timeout=True) == (None, 300.0)
    assert resolve_agent_timeouts(effort="high", explicit_idle_timeout=0) == (1800.0, None)
    # Explicit overrides configured, configured overrides defaults.
    assert resolve_agent_timeouts(effort="high", configured_timeout=1200, configured_idle_timeout=240) == (1200.0, 240.0)
    assert resolve_agent_timeouts(effort="high", configured_timeout=1200, explicit_timeout=500) == (500.0, 300.0)
    # --timeout 0 is rejected, as is disabling both guards simultaneously.
    with pytest.raises(ValueError, match="positive"):
        resolve_agent_timeouts(effort="high", explicit_timeout=0)
    with pytest.raises(ValueError, match="cannot disable both"):
        resolve_agent_timeouts(effort="high", no_wall_timeout=True, explicit_idle_timeout=0)
    with pytest.raises(ValueError, match="cannot combine"):
        resolve_agent_timeouts(effort="high", explicit_timeout=600, no_wall_timeout=True)


def test_codex_readonly_persists_session_in_agent_call_but_stays_ephemeral_for_reviewers(codex_box, capsys):
    # 1. `dcp agent call --permission readonly` enables --json and drops --ephemeral by default.
    rc = main([
        "agent", "call", "--harness", "codex", "--model", "gpt-6.3-astra", "--effort", "xhigh",
        "--permission", "readonly", "--workdir", str(codex_box.home), "--prompt", "scan", "--dry-run",
    ])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert "--json" in dry["argv"]
    assert "--ephemeral" not in dry["argv"]
    assert dry["ephemeral"] is False
    assert dry["timeout_sec"] == 3600.0 and dry["idle_timeout_sec"] == 480.0

    # 2. Explicit `--ephemeral` opts back into ephemeral while keeping --json liveness stream.
    rc = main([
        "agent", "call", "--harness", "codex", "--model", "gpt-6.3-astra", "--permission", "readonly",
        "--ephemeral", "--workdir", str(codex_box.home), "--prompt", "scan", "--dry-run",
    ])
    assert rc == 0
    eph = json.loads(capsys.readouterr().out)
    assert "--json" in eph["argv"] and "--ephemeral" in eph["argv"] and eph["ephemeral"] is True

    # 3. Direct HeadlessRunner.run(mode="readonly") (used by acceptance_reviewer) remains ephemeral by default.
    runner = HarnessRegistry().resolve("codex").headless_run
    rev_dry = runner.run(mode="readonly", prompt="review", workdir=codex_box.home, dry_run=True)
    assert "--ephemeral" in rev_dry["argv"] and "--json" not in rev_dry["argv"]

    # 4. Readonly resume NEVER adds --ephemeral and always includes --json.
    res_dry = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--session", "01944000-0000-7000-8000-000000000001",
        "--workdir", str(codex_box.home), "--prompt", "continue", "--dry-run",
    ])
    assert res_dry == 0
    res_doc = json.loads(capsys.readouterr().out)
    assert res_doc["argv"][1:4] == ["exec", "resume", "--json"]
    assert "--ephemeral" not in res_doc["argv"]

    # 5. --no-wall-timeout fails closed on non-streaming CLI transport (e.g. antigravity --transport cli).
    rc_nw = main([
        "agent", "call", "--harness", "antigravity", "--permission", "readonly",
        "--transport", "cli", "--no-wall-timeout", "--workdir", str(codex_box.home), "--prompt", "scan", "--dry-run",
    ])
    assert rc_nw == 1
    assert "does not support live streaming" in json.loads(capsys.readouterr().err)["message"]


def test_active_slow_task_survives_beyond_idle_timeout_with_wall_disabled(codex_box, capsys):
    # Total runtime ~0.95s > idle_timeout 0.55s, with --no-wall-timeout (wall disabled).
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--no-wall-timeout", "--idle-timeout", "0.55",
        "--workdir", str(codex_box.home), "--prompt", "ACTIVE_SLOW",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["session_id"] == "codex-active-1"
    assert out["resumable"] is True
    assert out["response"] == "slow active task finished cleanly"
    assert out["usage"]["input_tokens"] == 1200
    assert out["progress"]["tool_calls"] == 5
    # Temporary partial_response.txt is removed once final response.txt succeeds.
    assert out["artifacts"]["response_file"] and Path(out["artifacts"]["response_file"]).is_file()
    assert out["artifacts"]["partial_response_file"] is None
    assert out["artifacts"]["events_file"] and Path(out["artifacts"]["events_file"]).is_file()


def test_idle_timeout_preserves_session_hygiene_and_resumes_cleanly(codex_box, capsys):
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--timeout", "30", "--idle-timeout", "0.45",
        "--workdir", str(codex_box.home), "--prompt", "STALL_AFTER_PARTIAL",
    ])
    assert rc == 6  # uncertain
    err = json.loads(capsys.readouterr().err)
    assert err["error_code"] == "idle_timeout"
    assert err["timeout_kind"] == "idle"
    assert err["session_id"] == "codex-stall-2"
    assert err["resumable"] is True
    # Strict context hygiene: never flood parent `response` with partial text on timeout!
    assert err["response"] == ""
    assert err["partial_response_preview"] and len(err["partial_response_preview"]) <= 500
    assert "INTERMEDIATE_FINDING_" not in err["response"]
    partial_file = Path(err["artifacts"]["partial_response_file"])
    assert partial_file.is_file() and "INTERMEDIATE_FINDING_" in partial_file.read_text(encoding="utf-8")
    assert Path(err["artifacts"]["events_file"]).is_file()
    assert err["progress"]["tool_calls"] == 1

    # Seamlessly resume from the timed-out run_id!
    rc2 = main([
        "agent", "call", "--resume", err["run_id"], "--permission", "readonly",
        "--prompt", "SUMMARIZE_NOW",
    ])
    assert rc2 == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["ok"] is True
    assert resumed["parent_run_id"] == err["run_id"]
    assert resumed["session_id"] == "codex-stall-2"
    assert resumed["response"] == "resumed:codex-stall-2:SUMMARIZE_NOW:ephemeral=False"


def test_wall_timeout_stops_busy_loop_without_losing_session(codex_box, capsys):
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--timeout", "0.65", "--idle-timeout", "10",
        "--workdir", str(codex_box.home), "--prompt", "BUSY_LOOP",
    ])
    assert rc == 6
    err = json.loads(capsys.readouterr().err)
    assert err["error_code"] == "wall_timeout"
    assert err["timeout_kind"] == "wall"
    assert err["session_id"] == "codex-loop-3"
    assert err["resumable"] is True
    assert err["response"] == ""
    assert err["progress"]["tool_calls"] >= 2


def test_bg_wait_progress_isolation_inspect_and_cancel_then_resume(codex_box, capsys):
    assert main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--bg", "--timeout", "60", "--idle-timeout", "30",
        "--workdir", str(codex_box.home), "--prompt", "BG_LIVE_WAIT",
    ]) == 0
    started = json.loads(capsys.readouterr().out)
    rid = started["run_id"]

    # Wait briefly until live session_id and tool progress are persisted in meta.json.
    pending = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rc = main(["agent", "wait", rid, "--timeout", "0.15"])
        assert rc == 5
        doc = json.loads(capsys.readouterr().err)
        pending = doc["pending"][0]
        if pending.get("session_id") == "codex-bg-4" and (pending.get("progress") or {}).get("tool_calls", 0) >= 1:
            break
        time.sleep(0.05)
    assert pending is not None
    assert pending["session_id"] == "codex-bg-4"
    assert pending["idle_s"] is not None and pending["elapsed_s"] is not None
    assert pending["progress"]["tool_calls"] >= 1
    # Ensure intermediate agent_message body NEVER leaks into `wait` pending output!
    assert "SECRET_INTERMEDIATE_BODY_SHOULD_NOT_LEAK" not in json.dumps(pending)

    # On-demand bounded inspect works while running.
    assert main(["agent", "inspect", rid, "--tail", "3"]) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp["run_id"] == rid and insp["session_id"] == "codex-bg-4" and insp["resumable"] is True
    assert len(insp["recent_events"]) <= 3
    assert "partial_response" not in insp

    # Opt-in --include-partial exposes partial output explicitly.
    assert main(["agent", "inspect", rid, "--tail", "2", "--include-partial"]) == 0
    insp_p = json.loads(capsys.readouterr().out)
    assert "SECRET_INTERMEDIATE_BODY_SHOULD_NOT_LEAK" in insp_p["partial_response"]

    # Cancel preserves session_id & partial output without race overwrite, enabling immediate --resume!
    assert main(["agent", "cancel", rid, "--grace", "0.5"]) == 0
    cancelled = json.loads(capsys.readouterr().out)["cancelled"][0]
    assert cancelled["state"] == "cancelled"
    assert cancelled["session_id"] == "codex-bg-4"
    assert cancelled["resumable"] is True

    assert main(["agent", "call", "--resume", rid, "--permission", "readonly", "--prompt", "FINISH"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["ok"] is True and resumed["response"].startswith("resumed:codex-bg-4:FINISH")


def test_stream_tracker_caps_events_file_bytes(tmp_path):
    tracker = StreamTracker("codex", artifacts_dir=tmp_path, events_max_bytes=4096)
    tracker.ingest_stdout_line(json.dumps({"type": "thread.started", "thread_id": "sid-cap"}))
    for i in range(200):
        tracker.ingest_stdout_line(json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "command": f"echo {'x' * 120} {i}", "exit_code": 0},
        }))
    tracker.close()
    assert tracker.events_truncated is True
    assert tracker.session_id == "sid-cap"
    assert tracker.event_count == 201
    assert (tmp_path / "events.jsonl").stat().st_size <= 4096


def test_acp_idle_liveness_and_lossless_timeout_session_retention(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    fake_acp = tmp_path / "fake-acp.py"
    fake_acp.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys, time
mode = sys.argv[1]
def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    msg = json.loads(raw)
    m = msg.get("method")
    if m == "initialize":
        send({"id": msg["id"], "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif m == "session/new":
        send({"id": msg["id"], "result": {"sessionId": "acp-sess-99"}})
    elif m == "session/prompt":
        if mode == "active_slow":
            for i in range(4):
                send({"method": "session/update", "params": {"sessionId": "acp-sess-99", "update": {"sessionUpdate": "tool_call_update", "toolCallId": f"t{i}", "title": f"step-{i}", "status": "completed"}}})
                time.sleep(0.18)
            send({"method": "session/update", "params": {"sessionId": "acp-sess-99", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "acp done"}}}})
            send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
        elif mode == "stall_after_chunk":
            send({"method": "session/update", "params": {"sessionId": "acp-sess-99", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "acp partial progress"}}}})
            time.sleep(10)
""",
        encoding="utf-8",
    )
    fake_acp.chmod(0o700)

    # 1. Active slow ACP task survives beyond idle_timeout when wall timeout is 0.
    cfg.write_text(f'[harnesses.local]\nacp_cmd = ["{sys.executable}", "{fake_acp}", "active_slow"]\n', encoding="utf-8")
    runner = HarnessRegistry().resolve("local").headless_run
    ok = runner.run(mode="readonly", prompt="go", workdir=tmp_path, timeout_sec=0, idle_timeout_sec=0.5, artifacts_dir=tmp_path / "r1")
    assert ok["ok"] is True and ok["session_id"] == "acp-sess-99" and ok["response"] == "acp done"
    assert ok["progress"]["tool_calls"] == 4

    # 2. Idle timeout preserves session_id, resumable=True, partial preview & events_file without leaking into response.
    cfg.write_text(f'[harnesses.local]\nacp_cmd = ["{sys.executable}", "{fake_acp}", "stall_after_chunk"]\n', encoding="utf-8")
    runner2 = HarnessRegistry().resolve("local").headless_run
    stalled = runner2.run(mode="readonly", prompt="go", workdir=tmp_path, timeout_sec=30, idle_timeout_sec=0.4, artifacts_dir=tmp_path / "r2")
    assert stalled["ok"] is False
    assert stalled["error_code"] == "idle_timeout"
    assert stalled["timeout_kind"] == "idle"
    assert stalled["session_id"] == "acp-sess-99"
    assert stalled["resumable"] is True
    assert stalled["response"] == ""
    assert stalled["partial_response_preview"] == "acp partial progress"
    assert Path(stalled["partial_response_file"]).is_file()
    assert Path(stalled["events_file"]).is_file()
