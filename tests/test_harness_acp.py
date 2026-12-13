"""Offline wire tests for declarative ACP harnesses."""

import json
import os
import shlex
import sys
import threading
import time

import pytest

from dcp.core.errors import ValidationError
from dcp.core.harness_policy import validate_harnesses
from dcp.executors.reviewer_profiles import resolve_reviewer_profiles
from dcp.harnesses import HarnessRegistry
from dcp.harnesses.acp import ACPHeadlessRunner, ACPWakeAdapter
from dcp.harnesses.headless import run_readonly_harness_json
from dcp.harnesses.protocol import (
    HeadlessRunCapability, MessageWakeRef, WakeCapability, format_fixed_wake_prompt,
)

REF = MessageWakeRef("demo", "m-1", "T-1", "local", "old-1", subject="do not forward")
SCHEMA = {"type": "object", "required": ["answer"]}

SERVER = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path

root = Path(__file__).parent
behavior, mode, model = sys.argv[1:]
(root / "pid").write_text(str(os.getpid()))
(root / "env").write_text(json.dumps({k: os.environ[k] for k in os.environ if k.startswith(
    ("DCP_", "GITHUB_", "GH_", "AGENT_", "PRIVATE_", "OPENAI_"))}))
(root / "argv").write_text(json.dumps(sys.argv[1:]))

def receive():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    with (root / "log").open("a") as log:
        log.write(line)
    msg = json.loads(line)
    assert msg["jsonrpc"] == "2.0"
    return msg

def send(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)

def update(text, kind="agent_message_chunk", sid=None):
    send(method="session/update", params=dict(sessionId=sid or session, update={
        "sessionUpdate": kind, "content": {"type": "text", "text": text}}))

def permission(kind, options, sid=None, **extra):
    send(id="permission", method="session/request_permission", params={
        "sessionId": sid or session, "toolCall": {"toolCallId": "tool", "kind": kind, "title": "Read file", **extra},
        "options": [{"optionId": "id-" + k, "kind": k, "name": k} for k in options]})
    return receive()["result"]["outcome"]

init = receive()
assert init["method"] == "initialize" and init["params"]["protocolVersion"] == 1
assert init["params"]["clientCapabilities"] == {}
if behavior == "malformed":
    print("bad json", flush=True)
    sys.exit(0)
if behavior == "exit":
    sys.exit(17)
if behavior == "stall_init":
    time.sleep(15)
send(id=init["id"], result={"protocolVersion": 1, "agentCapabilities": {"loadSession": behavior != "no_load"}})
start = receive()
assert start["params"]["cwd"] == os.getcwd() and start["params"]["mcpServers"] == []
if start["method"] == "session/new":
    session = "new-1"
    send(id=start["id"], result={"sessionId": session})
else:
    assert start["method"] == "session/load"
    session = start["params"]["sessionId"]
    update("replayed history")
    if behavior == "reject_load":
        send(id=start["id"], error={"code": -32000, "message": "unknown session"})
        sys.exit(0)
    send(id=start["id"], result={})
if behavior == "stall_input":
    time.sleep(15)
request = receive()
assert request["method"] == "session/prompt" and request["params"]["sessionId"] == session
prompt = request["params"]["prompt"][0]
assert prompt["type"] == "text"
if behavior == "drop":
    sys.exit(0)
if behavior == "error":
    send(id=request["id"], error={"code": -32602, "message": "invalid params"})
elif behavior == "internal_error":
    send(id=request["id"], error={"code": -32603, "message": "internal error"})
elif behavior == "wrong_id":
    send(id=999, result={"stopReason": "end_turn"})
elif behavior == "queue":
    send(id=request["id"], result={"queued": True})
elif behavior == "stall":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
    (root / "child").write_text(str(child.pid))
    cancel = receive()
    assert cancel == {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}}
    (root / "cancelled").touch()
    time.sleep(15)
else:
    if behavior == "permissions":
        opts = ["allow_always", "allow_once", "reject_once"]
        inputs = {"edit": {"path": "edit"}, "delete": {"path": "old"},
                  "move": {"from": "old", "to": "new"}, "execute": {"command": "pytest -q"}}
        outcomes = {kind: permission(kind, opts, rawInput=inputs.get(kind, {})) for kind in
                    ["read", "search", "edit", "execute", "delete", "move", "other", None]}
        outcomes["no_reject"] = permission("execute", ["allow_always"])
        outcomes["duplicate"] = permission("read", ["allow_once", "allow_once"])
        outcomes["wrong_session"] = permission("read", opts, sid="other")
        outcomes["shell"] = permission("read", opts, rawInput={"command": "touch edit"})
        outcomes["diff"] = permission("search", opts, content=[{"type": "diff"}])
        (root / "decisions").write_text(json.dumps(outcomes))
        send(id=43, method="terminal/create", params={})
        assert receive()["error"]["code"] == -32601
        if outcomes["edit"].get("optionId") == "id-allow_once":
            Path("edit").write_text("done")
    update("unrelated", sid="other")
    update("private reasoning", kind="agent_thought_chunk")
    if behavior == "invalid_output":
        update("bad output")
    else:
        update('{"result":"```json\\n{\\"an')
        update('swer\\":\\"ok\\"}\\n```"}')
    send(id=request["id"], result={"stopReason": "end_turn"})
    if behavior == "late_exit":
        sys.exit(7)
assert not sys.stdin.read()
'''


@pytest.fixture
def agent(tmp_path, monkeypatch):
    script = tmp_path / "mock server.py"
    script.write_text(SERVER)
    local = tmp_path / "harnesses.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    monkeypatch.chdir(tmp_path)

    def configure(behavior="ok", *, name="local", extra="", as_string=False):
        argv = [sys.executable, str(script), behavior, "{mode}", "{model}"]
        command = shlex.join(argv) if as_string else argv
        local.write_text(f"""[harnesses.{name}]
acp_cmd = {json.dumps(command)}
model = "local model"
session_env = "LOCAL_SESSION"
{extra}
[reviewers.test_acp]
cli = "{name}"
model = "review $(touch unexpected)"
""")
        return HarnessRegistry()

    return configure


def messages(tmp_path):
    return [json.loads(line) for line in (tmp_path / "log").read_text().splitlines()]


def test_review_through_registry(agent, tmp_path, monkeypatch):
    env = {"DCP_TOKEN": "secret", "GITHUB_TOKEN": "git", "GH_TOKEN": "gh", "DCP_TOKEN_ENV": "PRIVATE_TOKEN",
           "PRIVATE_TOKEN": "private", "AGENT_COPY": "secret", "AGENT_KEY": "allowed", "AGENT_FILTER": "filter"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PRIVATE_EXTRA", "hidden")
    registry = agent(extra=f"env_allowlist = {json.dumps(list(env))}", as_string=True)
    host = registry.resolve("local")
    assert isinstance(host.headless_run, HeadlessRunCapability)
    assert host.wake.capability == "hook_only"
    assert host.diagnose()["binary"] == sys.executable
    assert registry.detect_identity({"LOCAL_SESSION": "old-1"}) == ("local", "old-1", None)
    profile = resolve_reviewer_profiles({}, registry=registry)["test_acp"]
    response = run_readonly_harness_json(profile, prompt="review", schema=SCHEMA, workdir=tmp_path,
                                          strip_env_keys={"AGENT_FILTER", "DCP_TOKEN_ENV"})
    assert response["ok"] and response["payload"] == {"answer": "ok"}, response
    assert json.loads((tmp_path / "env").read_text()) == {"AGENT_KEY": "allowed"}
    assert json.loads((tmp_path / "argv").read_text()) == ["ok", "readonly", profile.model]
    assert not (tmp_path / "unexpected").exists()
    log = messages(tmp_path)
    assert [m["method"] for m in log] == ["initialize", "session/new", "session/prompt"]
    text = log[-1]["params"]["prompt"][0]["text"]
    assert text.startswith("review") and json.dumps(SCHEMA) in text


@pytest.mark.parametrize("mode", ["readonly", "workspace_write"])
def test_permission_gate_and_writes(agent, tmp_path, mode):
    host = agent("permissions").resolve("local")
    result = host.headless_run.run(mode=mode, prompt="task", workdir=tmp_path)
    assert result["ok"] and result["session_id"] == "new-1", result
    assert result["payload"] == result["raw_output"] and "reasoning" not in result["payload"]
    decisions = json.loads((tmp_path / "decisions").read_text())
    for kind in ("read", "search", "edit", "execute", "delete", "move", "other", "null"):
        allowed = kind in ("read", "search") or (mode == "workspace_write" and kind not in ("other", "null"))
        assert decisions[kind] == {"outcome": "selected", "optionId": "id-allow_once" if allowed else "id-reject_once"}
    assert decisions["duplicate"] == decisions["no_reject"] == decisions["wrong_session"] == {"outcome": "cancelled"}
    assert decisions["shell"] == decisions["diff"] == {"outcome": "selected", "optionId": "id-reject_once"}
    assert (tmp_path / "edit").exists() == (mode == "workspace_write")


@pytest.mark.parametrize(("behavior", "error"), [
    ("malformed", "Malformed ACP JSON"), ("exit", "exit 17"), ("late_exit", "exit 7"),
    ("drop", "connection closed"), ("error", "rejected"), ("wrong_id", "response ID"),
    ("invalid_output", "invalid JSON output"),
])
def test_failures_are_structured(agent, tmp_path, behavior, error):
    runner = agent(behavior).resolve("local").headless_run
    result = runner.run(mode="readonly", prompt="review", workdir=tmp_path, json_schema=SCHEMA)
    assert not result["ok"] and error in result["error"] and result["payload"] is None, result
    if behavior == "invalid_output":
        assert result["parse_error"] and result["raw_output"] == "bad output"
    assert_gone(tmp_path / "pid")


def assert_gone(path):
    pid = int(path.read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"process {pid} survived ACP shutdown")


@pytest.mark.parametrize("external", [False, True])
def test_cancel_and_reap_process_group(agent, tmp_path, external):
    runner = agent("stall").resolve("local").headless_run
    event = threading.Event()
    timer = threading.Timer(0.8, event.set)
    if external:
        timer.start()
    try:
        result = runner.run(mode="workspace_write", prompt="task", workdir=tmp_path,
                            timeout_sec=5 if external else 0.8, cancel_event=event)
    finally:
        timer.cancel()
    assert not result["ok"] and result["uncertain"] and result["cancelled"] == external, result
    assert result["elapsed_s"] < 4 and (tmp_path / "cancelled").exists()
    for key in ("pid", "child"):
        assert_gone(tmp_path / key)


@pytest.mark.parametrize("behavior", ["stall_init", "stall_input"])
def test_timeout_when_agent_never_reads_prompt(agent, tmp_path, behavior):
    runner = agent(behavior).resolve("local").headless_run
    result = runner.run(mode="readonly", prompt="x" * 2_000_000, workdir=tmp_path, timeout_sec=0.5)
    assert result["uncertain"] and "timeout" in result["error"] and result["elapsed_s"] < 3
    if behavior == "stall_input":
        assert messages(tmp_path)[-1]["method"] == "session/new"
    assert_gone(tmp_path / "pid")


@pytest.mark.parametrize(("behavior", "expected"), [
    ("ok", "turn_started"), ("queue", "wake_enqueued"), ("drop", "uncertain"), ("stall", "uncertain"),
    ("reject_load", "failed"), ("no_load", "failed"), ("malformed", "failed"), ("error", "failed"),
    ("internal_error", "uncertain"), ("wrong_id", "uncertain"),
])
def test_wake(agent, tmp_path, monkeypatch, behavior, expected):
    monkeypatch.setenv("GH_TOKEN", "secret")
    host = agent(behavior, extra='wake_driver = "acp"\nenv_allowlist = ["GH_TOKEN"]').resolve("local")
    wake = host.wake
    assert isinstance(wake, WakeCapability) and wake.owns_local_session("old-1")
    assert wake.diagnose()["binary"] == sys.executable and not (tmp_path / "log").exists()
    assert wake.deliver_wake("other", REF).outcome == "failed" and not (tmp_path / "log").exists()
    result = wake.deliver_wake("old-1", REF, timeout_seconds=0.8)
    assert result.outcome == expected, result
    assert "GH_TOKEN" not in json.loads((tmp_path / "env").read_text())
    log = messages(tmp_path)
    assert not any(m["method"] == "session/new" for m in log)
    if behavior not in ("no_load", "malformed", "reject_load"):
        assert log[1]["method"] == "session/load" and log[1]["params"]["sessionId"] == "old-1"
        assert log[2]["params"] == {"sessionId": "old-1", "prompt": [
            {"type": "text", "text": format_fixed_wake_prompt(REF)}]}
    if behavior == "stall":
        assert (tmp_path / "cancelled").exists()
        assert_gone(tmp_path / "child")


def test_missing_binary():
    wake = ACPWakeAdapter("local", {"acp_cmd": ["dcp-missing-acp-binary"]})
    assert wake.diagnose()["binary"] is None
    assert wake.deliver_wake("old-1", REF).outcome == "failed"


def test_acp_replaces_preset_without_inheriting_secrets(agent, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "private")
    host = agent(name="opencode", extra="acp_wake_enabled = true").resolve("opencode")
    assert isinstance(host.headless_run, ACPHeadlessRunner) and isinstance(host.wake, ACPWakeAdapter)
    assert host.headless_run.run(mode="readonly", prompt="test", workdir=tmp_path)["ok"]
    assert "OPENAI_API_KEY" not in json.loads((tmp_path / "env").read_text())


@pytest.mark.parametrize("bad", [
    {"acp_cmd": []}, {"acp_cmd": " "}, {"acp_cmd": ["{model}"]}, {"acp_cmd": ["agent", "{prompt}"]},
    {"acp_cmd": ["agent", "{model.__class__}"]}, {"acp_cmd": ["agent", 42]}, {"acp_cmd": "bad'"},
    {"http_llm": {}}, {"wire_format": "openai"}, {"api_base": "https://example.invalid"},
    {"readonly_cmd": "review"}, {"write_cmd": ["writer"]}, {"binary": "another"},
    {"acp_wake_enabled": "true"}, {"wake_driver": "acp", "wake_cmd": "wake"},
    {"acp_wake_enabled": True, "wake_driver": "tmux"}, {"acp_wake_enabled": True, "wake_mode": "hook_only"},
    {"acp_wake_enabled": False, "wake_driver": "acp"},
])
def test_invalid_settings(bad):
    with pytest.raises(ValidationError):
        validate_harnesses({"local": {"acp_cmd": ["agent"], **bad}}, machine_local=True)


def test_only_machine_local():
    for cmd in (["agent", "--stdio"], "agent --stdio"):
        config = {"local": {"acp_cmd": cmd, "wake_driver": "acp"}}
        validate_harnesses(config, machine_local=True)
        with pytest.raises(ValidationError):
            validate_harnesses(config)
    with pytest.raises(ValidationError):
        validate_harnesses({"local": {"wake_driver": "acp"}}, machine_local=True)
    with pytest.raises(ValidationError):
        validate_harnesses({"http_llm": {"acp_cmd": "agent"}}, machine_local=True)
