"""Tests for Route B native protocol drivers: Codex App-Server v2, agy ACP, Claude stream-json, budgets & live steer."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from dcp.cli import main


def _clear_env(monkeypatch):
    for key in (
        "CODEX_THREAD_ID",
        "CODEX_FAIL_INIT",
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
def protocol_box(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    # Fake Codex supporting both `app-server --listen stdio://` AND `exec --json` fallback.
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, select, sys, time
from pathlib import Path

args = sys.argv[1:]
log_path = Path(os.environ.get("CODEX_RPC_LOG", "")) if os.environ.get("CODEX_RPC_LOG") else None
state_path = Path(os.environ["CODEX_FAKE_STATE"]) if os.environ.get("CODEX_FAKE_STATE") else None

def log_event(obj):
    if log_path is not None:
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(obj) + "\\n")

def load_state():
    if state_path is None or not state_path.is_file():
        return {}
    return json.loads(state_path.read_text(encoding="utf-8"))

def save_state(data):
    if state_path is not None:
        state_path.write_text(json.dumps(data), encoding="utf-8")

if args[:2] == ["app-server", "--help"]:
    print("Usage: codex app-server --listen stdio://")
    sys.exit(0)

if args[:1] == ["app-server"]:
    if os.environ.get("CODEX_FAIL_INIT") == "1":
        sys.stderr.write("simulated app-server startup crash\\n")
        sys.exit(2)

    def send(obj):
        # Intentionally omit "jsonrpc" header like real Codex app-server v2.
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    thread_id = "thr-app-1"
    turn_id = "turn-1"
    for raw in sys.stdin:
        msg = json.loads(raw)
        log_event(msg)
        m = msg.get("method")
        if m == "initialize":
            send({"id": msg["id"], "result": {"userAgent": "fake-codex/0.177.4"}})
        elif m == "initialized":
            continue
        elif m == "thread/start":
            thread_id = "thr-new-100"
            params = msg.get("params") or {}
            if not params.get("ephemeral"):
                st = load_state()
                st[thread_id] = {
                    "id": thread_id,
                    "originator": "dcp",
                    "archived": False,
                    "name": None,
                    "threadSource": params.get("threadSource"),
                }
                save_state(st)
            send({"id": msg["id"], "result": {"thread": {"id": thread_id, "originator": "dcp", "name": None}}})
        elif m == "thread/name/set":
            tid = msg["params"]["threadId"]
            st = load_state()
            if tid in st:
                st[tid]["name"] = msg["params"]["name"]
                save_state(st)
            send({"id": msg["id"], "result": {}})
        elif m == "thread/archive":
            tid = msg["params"]["threadId"]
            st = load_state()
            if tid in st:
                st[tid]["archived"] = True
                save_state(st)
            send({"id": msg["id"], "result": {}})
        elif m == "thread/unarchive":
            tid = msg["params"]["threadId"]
            st = load_state()
            rec = st.get(tid, {"id": tid, "originator": "dcp", "name": None})
            rec["archived"] = False
            st[tid] = rec
            save_state(st)
            send({"id": msg["id"], "result": {"thread": rec}})
        elif m == "thread/delete":
            tid = msg["params"]["threadId"]
            st = load_state()
            st.pop(tid, None)
            save_state(st)
            send({"id": msg["id"], "result": {}})
        elif m == "thread/resume":
            thread_id = msg["params"]["threadId"]
            st = load_state()
            rec = st.get(thread_id)
            if rec and rec.get("archived"):
                send({"id": msg["id"], "error": {"code": -32600, "message": f"session {thread_id} is archived. Run `codex unarchive {thread_id}` to unarchive it first."}})
            else:
                out_rec = rec or {"id": thread_id, "originator": "dcp", "name": None}
                send({"id": msg["id"], "result": {"thread": out_rec}})
        elif m == "turn/start":
            prompt = msg["params"]["input"][0]["text"]
            turn_id = "turn-active-1"
            if prompt == "LOST_START_ACK":
                active = {"id": turn_id, "status": "inProgress"}
                send({"method": "turn/started", "params": {"threadId": thread_id, "turn": active}})
                sys.exit(2)
            send({"id": msg["id"], "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
            send({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})

            if prompt == "DELTA_KEEPALIVE":
                send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution", "command": "pytest slow"}}})
                for i in range(5):
                    time.sleep(0.15)
                    send({"method": "item/commandExecution/outputDelta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "c1", "delta": f"line-{i}\\n"}})
                send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "c1", "type": "commandExecution", "command": "pytest slow", "exit_code": 0}}})
                send({"method": "thread/tokenUsage/updated", "params": {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {"total": {"inputTokens": 500, "cachedInputTokens": 300, "cacheWriteInputTokens": 0, "outputTokens": 50, "reasoningOutputTokens": 10, "totalTokens": 550}, "last": {"inputTokens": 500, "cachedInputTokens": 300, "outputTokens": 50, "reasoningOutputTokens": 10, "totalTokens": 550}}}})
                send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "m1", "delta": "protocol "}})
                send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "m1", "delta": "ok"}})
                send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "m1", "type": "agentMessage", "text": "protocol ok"}}})
                send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})
            elif prompt == "WAIT_FOR_STEER":
                send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "s1", "type": "commandExecution", "command": "rg scan"}}})
                # Wait for incoming turn/steer or turn/interrupt on stdin.
                deadline = time.monotonic() + 15.0
                steered_text = None
                interrupted = False
                while time.monotonic() < deadline:
                    r, _, _ = select.select([sys.stdin], [], [], 0.1)
                    if r:
                        line = sys.stdin.readline()
                        if not line:
                            break
                        inc = json.loads(line)
                        log_event(inc)
                        if inc.get("method") == "turn/steer":
                            steered_text = inc["params"]["input"][0]["text"]
                            send({"id": inc["id"], "result": {"turnId": turn_id}})
                            break
                        if inc.get("method") == "turn/interrupt":
                            interrupted = True
                            send({"id": inc["id"], "result": {}})
                            break
                if interrupted:
                    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})
                else:
                    msg_text = f"steered_reply:{steered_text}"
                    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "m2", "type": "agentMessage", "text": msg_text}}})
                    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})
            elif prompt == "EXCEED_TOOL_BUDGET":
                for i in range(6):
                    send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": f"b{i}", "type": "commandExecution", "command": f"echo {i}"}}})
                    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": f"b{i}", "type": "commandExecution", "command": f"echo {i}", "exit_code": 0}}})
                    r, _, _ = select.select([sys.stdin], [], [], 0.12)
                    if r:
                        inc = json.loads(sys.stdin.readline())
                        log_event(inc)
                        if inc.get("method") == "turn/interrupt":
                            send({"id": inc["id"], "result": {}})
                            send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "interrupted"}}})
                            break
                else:
                    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})
            else:
                ans = f"app-server:{thread_id}:{prompt}"
                send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "m0", "type": "agentMessage", "text": ans}}})
                send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})
    sys.exit(0)

# Fallback CLI `codex exec --json` path.
log_event({"method": "cli/exec"})
print(json.dumps({"type": "thread.started", "thread_id": "codex-cli-fallback-1"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"cli-fallback:{args[-1]}"}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}), flush=True)
if args[-1] == "WAIT_AFTER_USAGE":
    time.sleep(2)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)

    # Fake `agy` supporting native `agy acp` with full models/modes/configOptions/turnUsage/close.
    fake_agy = tmp_path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path(os.environ.get("AGY_ACP_LOG", "")) if os.environ.get("AGY_ACP_LOG") else None

def log_event(obj):
    if log_path is not None:
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(obj) + "\\n")

if args[:2] == ["acp", "--help"]:
    print("Start the Agent Client Protocol (ACP) stdio server\\n  --stdio")
    sys.exit(0)

if args[:1] == ["acp"]:
    def send(obj):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        msg = json.loads(raw)
        log_event(msg)
        m = msg.get("method")
        if m == "initialize":
            send({"id": msg["id"], "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"close": {}, "load": {}, "resume": {}},
                    "_meta": {"antigravity": {"turnUsage": True}},
                },
            }})
        elif m == "session/new":
            send({"id": msg["id"], "result": {
                "sessionId": "agy-acp-sess-1",
                "models": {"availableModels": [{"modelId": "gemini-4-neon-high"}, {"modelId": "gemini-4-neon-medium"}], "currentModelId": "gemini-4-neon-high"},
                "modes": {"availableModes": [{"id": "default"}, {"id": "auto"}, {"id": "plan"}], "currentModeId": "default"},
                "configOptions": [
                    {"id": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]},
                    {"id": "thought_level", "currentValue": "high", "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}]},
                ],
            }})
        elif m in ("session/set_mode", "session/set_model", "session/set_config_option", "session/close"):
            send({"id": msg["id"], "result": {}})
        elif m == "session/prompt":
            send({"method": "session/update", "params": {"sessionId": "agy-acp-sess-1", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}}}})
            send({"method": "session/update", "params": {"sessionId": "agy-acp-sess-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "agy-acp-ok"}}}})
            send({"id": msg["id"], "result": {"stopReason": "end_turn", "_meta": {"antigravity": {"turnUsage": {"input_tokens": 88, "output_tokens": 22, "total_tokens": 110}}}}})
    sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    # Fake `claude` supporting `--output-format stream-json --verbose`, `--max-turns`, `--max-budget-usd`.
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read() if "Read,Grep,Glob" in args else args[-1]
print(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-stream-77"}), flush=True)
print(json.dumps({"type": "assistant", "session_id": "claude-stream-77", "message": {"content": [{"type": "tool_use", "name": "Grep"}]}}), flush=True)
if "HIT_MAX_TURNS" in prompt:
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "claude-stream-77", "result": "reached max_turns=2", "usage": {"input_tokens": 400, "output_tokens": 30}}), flush=True)
else:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "claude-stream-77", "result": f"claude-stream-ok:{'--verbose' in args}:{'--max-turns' in args}", "usage": {"input_tokens": 200, "output_tokens": 25}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_claude.chmod(0o700)

    cfg.write_text(
        f"""
[harnesses.codex]
binary = "{fake_codex}"
env_allowlist = ["CODEX_RPC_LOG", "CODEX_FAIL_INIT", "CODEX_FAKE_STATE"]

[harnesses.antigravity]
binary = "{fake_agy}"
env_allowlist = ["AGY_ACP_LOG"]

[harnesses.claude-code]
binary = "{fake_claude}"
""",
        encoding="utf-8",
    )
    return SimpleNamespace(home=tmp_path, state_dir=state_dir, config=cfg)


def test_codex_app_server_delta_keepalive_usage_and_resume(protocol_box, monkeypatch, capsys):
    rpc_log = protocol_box.home / "codex_rpc.jsonl"
    state_file = protocol_box.home / "codex_state.json"
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))
    monkeypatch.setenv("CODEX_FAKE_STATE", str(state_file))

    # 1. Dry-run confirms native codex_app_server selected automatically with steer capability.
    rc = main([
        "agent", "call", "--harness", "codex", "--model", "gpt-6.3-astra", "--effort", "xhigh",
        "--permission", "readonly", "--workdir", str(protocol_box.home), "--prompt", "hi", "--dry-run",
    ])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["transport"] == "codex_app_server"
    assert dry["capabilities"] == {"streaming": True, "steer": True, "graceful_interrupt": True}
    assert dry["argv"][1:] == ["app-server", "--listen", "stdio://"]

    # 2. Delta heartbeats keep a slow command alive past idle_timeout without flooding events.jsonl.
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--no-wall-timeout", "--idle-timeout", "0.45",
        "--workdir", str(protocol_box.home), "--prompt", "DELTA_KEEPALIVE",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["transport"] == "codex_app_server"
    assert out["session_id"] == "thr-new-100"
    assert out["resumable"] is True
    assert out["response"] == "protocol ok"
    assert out["usage"]["total_tokens"] == 550 and out["usage"]["cached_input_tokens"] == 300
    assert out["progress"]["tool_calls"] == 1
    events_text = Path(out["artifacts"]["events_file"]).read_text(encoding="utf-8")
    assert "outputDelta" not in events_text  # Raw token/command deltas do not bloat events.jsonl!

    # Thread is concisely named, tagged as subagent, and archived after completion.
    st_after_first = json.loads(state_file.read_text(encoding="utf-8"))
    rec = st_after_first["thr-new-100"]
    assert rec["archived"] is True
    assert rec["threadSource"] == "subagent"
    assert rec["name"] == f"[dcp {out['run_id']}] DELTA_KEEPALIVE"

    # 3. --resume auto-unarchives the archived thread, calls thread/resume, and re-archives on exit.
    rc2 = main([
        "agent", "call", "--resume", out["run_id"], "--permission", "readonly", "--prompt", "FOLLOWUP",
    ])
    assert rc2 == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["ok"] is True and resumed["transport"] == "codex_app_server"
    assert resumed["response"] == "app-server:thr-new-100:FOLLOWUP"
    methods = [json.loads(ln).get("method") for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
    assert "thread/name/set" in methods
    assert "thread/unarchive" in methods
    assert "thread/resume" in methods
    assert methods.count("thread/archive") == 2
    st_after_resume = json.loads(state_file.read_text(encoding="utf-8"))
    assert st_after_resume["thr-new-100"]["archived"] is True
    assert st_after_resume["thr-new-100"]["name"] == f"[dcp {out['run_id']}] DELTA_KEEPALIVE"


def test_codex_app_server_desktop_hygiene_titles_and_external_sessions(protocol_box, monkeypatch, capsys):
    from dcp.harnesses.codex_app_server import _format_thread_title

    # Unit checks for concise title formatting across markdown/multiline/empty/long prompts.
    long_prompt = (
        "You are an independent, pragmatic senior code reviewer reviewing commit `0a685679` "
        "(`RESEARCH-1365`) in `/private/var/folders/tmp` (read-only).\n\n"
        "## Scope of `RESEARCH-1365`\n1. Cache verified observation_hash...\n"
    )
    t1 = _format_thread_title(long_prompt, run_id="r-1234abcd")
    assert t1.startswith("[dcp r-1234abcd] You are an independent")
    assert "\n" not in t1 and "`" not in t1 and len(t1) <= 72 and t1.endswith("…")
    assert _format_thread_title("\n---\n# RESEARCH-1365 Review\nDetails", run_id="r-aabbccdd") == "[dcp r-aabbccdd] RESEARCH-1365 Review"
    assert _format_thread_title("   \n  ", run_id=None) == "[dcp] subagent"

    rpc_log = protocol_box.home / "hygiene_rpc.jsonl"
    state_file = protocol_box.home / "hygiene_state.json"
    # Pre-seed: 1 external active Codex Desktop thread + 1 legacy unarchived unnamed dcp thread.
    state_file.write_text(
        json.dumps({
            "thr-desktop-user": {"id": "thr-desktop-user", "originator": "Codex Desktop", "archived": False, "name": "My Desktop Chat"},
            "thr-dcp-legacy": {"id": "thr-dcp-legacy", "originator": "dcp", "archived": False, "name": None},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))
    monkeypatch.setenv("CODEX_FAKE_STATE", str(state_file))

    # 1. New multi-paragraph call gets a single-line <=72 char title and is archived on exit.
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--workdir", str(protocol_box.home), "--prompt", long_prompt,
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    st = json.loads(state_file.read_text(encoding="utf-8"))
    new_rec = st["thr-new-100"]
    assert new_rec["archived"] is True
    assert new_rec["name"].startswith(f"[dcp {out['run_id']}] ")
    assert "\n" not in new_rec["name"] and len(new_rec["name"]) <= 72

    # 2. Resuming an active user Codex Desktop thread does NOT rename or archive it.
    rc_ext = main([
        "agent", "call", "--harness", "codex", "--session", "thr-desktop-user", "--permission", "readonly",
        "--workdir", str(protocol_box.home), "--prompt", "quick follow-up",
    ])
    assert rc_ext == 0
    capsys.readouterr()
    st = json.loads(state_file.read_text(encoding="utf-8"))
    assert st["thr-desktop-user"]["archived"] is False
    assert st["thr-desktop-user"]["name"] == "My Desktop Chat"

    # 3. Resuming an unarchived/unnamed legacy dcp thread self-heals: assigns concise name and archives it.
    rc_leg = main([
        "agent", "call", "--harness", "codex", "--session", "thr-dcp-legacy", "--permission", "readonly",
        "--workdir", str(protocol_box.home), "--prompt", "# Resume legacy check\nMore details",
    ])
    assert rc_leg == 0
    leg_out = json.loads(capsys.readouterr().out)
    st = json.loads(state_file.read_text(encoding="utf-8"))
    assert st["thr-dcp-legacy"]["archived"] is True
    assert st["thr-dcp-legacy"]["name"] == f"[dcp {leg_out['run_id']}] Resume legacy check"


def test_codex_app_server_live_steer_and_budget_graceful_interrupt(protocol_box, monkeypatch, capsys):
    rpc_log = protocol_box.home / "steer_rpc.jsonl"
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))

    # 1. Start background codex app-server run and steer it mid-turn!
    assert main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--bg", "--timeout", "30", "--idle-timeout", "20",
        "--workdir", str(protocol_box.home), "--prompt", "WAIT_FOR_STEER",
    ]) == 0
    rid = json.loads(capsys.readouterr().out)["run_id"]

    # Wait briefly until live transport & session_id are published to meta.json.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rc = main(["agent", "wait", rid, "--timeout", "0.1"])
        if rc != 5:
            pytest.fail(f"run exited prematurely with rc={rc}")
        pending = json.loads(capsys.readouterr().err)["pending"][0]
        if pending.get("session_id") == "thr-new-100" and (pending.get("capabilities") or {}).get("steer") is True:
            break
        time.sleep(0.05)

    assert main(["agent", "steer", rid, "--prompt", "STOP_AND_SUMMARIZE"]) == 0
    steer_res = json.loads(capsys.readouterr().out)
    assert steer_res["ok"] is True and steer_res["queued"] is True

    assert main(["agent", "wait", rid, "--timeout", "10"]) == 0
    waited = json.loads(capsys.readouterr().out)
    comp = waited["completed"][0]
    assert comp["ok"] is True and comp["response"] == "steered_reply:STOP_AND_SUMMARIZE"
    assert comp["progress"]["steer_count"] == 1

    # Steering a completed run is cleanly rejected.
    assert main(["agent", "steer", rid, "--prompt", "too late"]) == 1
    assert "not running" in json.loads(capsys.readouterr().err)["message"]

    # 2. --max-tool-calls budget triggers protocol turn/interrupt and keeps session resumable.
    rc_b = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--max-tool-calls", "2", "--timeout", "15",
        "--workdir", str(protocol_box.home), "--prompt", "EXCEED_TOOL_BUDGET",
    ])
    assert rc_b == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "budget_exceeded"
    assert err["budget_detected_at"] == "runtime"
    assert err["session_id"] == "thr-new-100" and err["resumable"] is True
    assert err["response"] == ""
    methods = [json.loads(ln).get("method") for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
    assert "turn/interrupt" in methods
    assert "thread/archive" in methods


def test_codex_app_server_auto_fallback_to_cli_vs_strict_protocol(protocol_box, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_FAIL_INIT", "1")

    # transport=auto falls back cleanly to CLI exec --json with zero user failure.
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--workdir", str(protocol_box.home), "--prompt", "AUTO_FALLBACK",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["transport"] == "cli"
    assert out["session_id"] == "codex-cli-fallback-1"
    assert out["response"] == "cli-fallback:AUTO_FALLBACK"
    assert "codex_app_server" in out["transport_fallback_reason"]

    # transport=protocol fails loudly instead of silently downgrading.
    rc_strict = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly", "--transport", "protocol",
        "--workdir", str(protocol_box.home), "--prompt", "STRICT",
    ])
    assert rc_strict == 1
    assert "codex_app_server startup failed" in json.loads(capsys.readouterr().err)["message"]


def test_native_agy_acp_configures_mode_model_effort_usage_and_close(protocol_box, monkeypatch, capsys):
    acp_log = protocol_box.home / "agy_acp.jsonl"
    monkeypatch.setenv("AGY_ACP_LOG", str(acp_log))

    rc = main([
        "agent", "call", "--harness", "antigravity", "--model", "gemini-4-neon-medium", "--effort", "low",
        "--permission", "readonly", "--no-wall-timeout", "--idle-timeout", "10",
        "--workdir", str(protocol_box.home), "--prompt", "analyze",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["transport"] == "acp"
    assert out["session_id"] == "agy-acp-sess-1"
    assert out["response"] == "agy-acp-ok"
    assert out["usage"]["total_tokens"] == 110

    logged = [json.loads(ln) for ln in acp_log.read_text(encoding="utf-8").splitlines()]
    methods = [m.get("method") for m in logged]
    assert "session/set_mode" in methods
    assert "session/set_model" in methods
    assert "session/set_config_option" in methods
    assert "session/close" in methods
    set_mode = next(m for m in logged if m.get("method") == "session/set_mode")
    assert set_mode["params"]["modeId"] == "plan"
    set_model = next(m for m in logged if m.get("method") == "session/set_model")
    assert set_model["params"]["modelId"] == "gemini-4-neon-medium"


def test_claude_stream_json_verbose_and_native_turn_budget(protocol_box, capsys):
    # 1. Dry-run verifies stream-json --verbose + --max-turns + --max-budget-usd and allows --no-wall-timeout.
    rc = main([
        "agent", "call", "--harness", "claude", "--permission", "readonly",
        "--no-wall-timeout", "--idle-timeout", "30", "--max-turns", "8", "--max-budget-usd", "1.5",
        "--workdir", str(protocol_box.home), "--prompt", "check", "--dry-run",
    ])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert "--output-format" in dry["argv"] and "stream-json" in dry["argv"] and "--verbose" in dry["argv"]
    assert "--max-turns" in dry["argv"] and "8" in dry["argv"]
    assert "--max-budget-usd" in dry["argv"] and "1.5" in dry["argv"]
    assert dry["capabilities"]["streaming"] is True

    # 2. Normal stream-json execution extracts session_id, usage and final result.
    rc_ok = main([
        "agent", "call", "--harness", "claude", "--permission", "readonly",
        "--max-turns", "5", "--workdir", str(protocol_box.home), "--prompt", "hello",
    ])
    assert rc_ok == 0
    ok = json.loads(capsys.readouterr().out)
    assert ok["ok"] is True and ok["session_id"] == "claude-stream-77"
    assert ok["response"] == "claude-stream-ok:True:True"
    assert ok["usage"]["input_tokens"] == 200

    # 3. error_max_turns maps cleanly to budget_exceeded + resumable=True.
    rc_mt = main([
        "agent", "call", "--harness", "claude", "--permission", "readonly",
        "--max-turns", "2", "--workdir", str(protocol_box.home), "--prompt", "HIT_MAX_TURNS",
    ])
    assert rc_mt == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "budget_exceeded"
    assert err["session_id"] == "claude-stream-77" and err["resumable"] is True


def test_codex_lost_turn_start_ack_never_replays(protocol_box, monkeypatch, capsys):
    rpc_log = protocol_box.home / "rpc.jsonl"
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly",
        "--workdir", str(protocol_box.home), "--prompt", "LOST_START_ACK",
    ])
    result = json.loads(capsys.readouterr().err)
    assert rc == 6 and result["state"] == "uncertain"
    assert result["transport"] == "codex_app_server" and result["session_id"] == "thr-new-100"
    assert result["resumable"] and not result["response"]
    methods = [json.loads(line)["method"] for line in rpc_log.read_text().splitlines()]
    assert methods.count("turn/start") == 1
    assert "cli/exec" not in methods and "thread/delete" not in methods


def test_codex_timeout_during_initialize_prevents_dispatch(protocol_box, monkeypatch, capsys):
    from dcp.harnesses import codex_app_server

    rpc_log = protocol_box.home / "rpc.jsonl"
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))

    # Advance the driver clock once the fake server receives initialize, independent of launch speed.
    def clock():
        return time.monotonic() + (6 if rpc_log.exists() else 0)

    monkeypatch.setattr(codex_app_server, "time", SimpleNamespace(monotonic=clock))
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly", "--timeout", "5",
        "--workdir", str(protocol_box.home), "--prompt", "TOO_LATE",
    ])
    result = json.loads(capsys.readouterr().err)
    assert rc == 1 and result["error_code"] == "wall_timeout" and not result["uncertain"]
    assert result["transport"] == "codex_app_server" and not result["response"]
    assert [json.loads(line)["method"] for line in rpc_log.read_text().splitlines()] == ["initialize"]


def test_codex_cancellation_between_thread_and_turn_preserves_session(protocol_box, monkeypatch):
    from dcp.harnesses.registry import HarnessRegistry

    rpc_log = protocol_box.home / "rpc.jsonl"
    monkeypatch.setenv("CODEX_RPC_LOG", str(rpc_log))
    cancel = threading.Event()

    def cancel_after_thread(update):
        if update.get("session_id"):
            cancel.set()

    runner = HarnessRegistry().resolve("codex").headless_run
    result = runner.run(
        prompt="STOP", workdir=protocol_box.home, transport="auto", persist_session=True,
        on_progress=cancel_after_thread, cancel_event=cancel,
    )
    assert result["cancelled"] and result["resumable"]
    methods = [json.loads(line)["method"] for line in rpc_log.read_text().splitlines()]
    assert "thread/start" in methods and "thread/archive" in methods
    assert "turn/start" not in methods and "cli/exec" not in methods and "thread/delete" not in methods


@pytest.mark.parametrize(("harness", "transport", "total"), [
    ("codex", "cli", 15), ("claude-code", "cli", 225), ("antigravity", "protocol", 110),
])
def test_final_usage_is_checked_even_on_immediate_exit(protocol_box, capsys, monkeypatch, harness, transport, total):
    if harness == "codex":
        import subprocess

        # Make the race deterministic. These fixtures emit a few hundred bytes, well below pipe capacity.
        launch = subprocess.Popen

        def exited_process(*args, **kwargs):
            proc = launch(*args, **kwargs)
            proc.wait(timeout=5)
            return proc

        monkeypatch.setattr(subprocess, "Popen", exited_process)

    rc = main([
        "agent", "call", "--harness", harness, "--permission", "readonly", "--transport", transport,
        "--workdir", str(protocol_box.home), "--prompt", "FAST", "--max-tokens", "2",
    ])
    result = json.loads(capsys.readouterr().err)
    assert rc == 1 and result["error_code"] == "budget_exceeded"
    assert result["usage"]["input_tokens"] + result["usage"]["output_tokens"] == total
    assert result["response"] == "" and result["resumable"]
    assert result["budget_detected_at"] in ("completion", "runtime")
    if harness != "claude-code":  # Claude reads its prompt from stdin and can finish in either phase.
        assert result["budget_detected_at"] == "completion" and result["exit_code"] == 0


def test_cli_budget_interrupt_before_exit(protocol_box, capsys):
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "readonly", "--transport", "cli",
        "--workdir", str(protocol_box.home), "--prompt", "WAIT_AFTER_USAGE", "--max-tokens", "2",
    ])
    result = json.loads(capsys.readouterr().err)
    assert rc == 1 and result["error_code"] == "budget_exceeded"
    assert result["budget_detected_at"] == "runtime" and result["exit_code"] is None
    assert result["response"] == "" and result["resumable"]
