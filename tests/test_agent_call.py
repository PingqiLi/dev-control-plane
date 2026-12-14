"""Unit tests for `dcp agent` CLI, caller permission passthrough, routing and agy hardening."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from dcp.cli import main
from dcp.core import ValidationError
from dcp.core.harness_policy import validate_agents, validate_harnesses
from dcp.harnesses import (
    HarnessRegistry,
    detect_caller_context,
    resolve_agent_permission,
    resolve_agent_target,
    runtime,
)

CODEX_UUID = "01944000-0000-7000-8000-000000000001"
AGY_UUID = "11111111-2222-4333-8444-555555555555"
CLAUDE_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _clear_session_envs(monkeypatch):
    for key in (
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_AGENT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "DCP_HARNESS",
        "DCP_CALL_DEPTH",
        "DCP_CALLER_PERMISSION",
        "DCP_PARENT_HARNESS",
        "DCP_PARENT_SESSION",
        "DCP_CONFIG",
        "DCP_HARNESSES_FILE",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def env_box(tmp_path, monkeypatch):
    _clear_session_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))
    monkeypatch.setenv("DCP_TOKEN", "secret-dcp-token")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github-token")
    monkeypatch.setenv("GH_TOKEN", "secret-gh-token")

    mock_bin = tmp_path / "mock-cli"
    mock_bin.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
Path("launched").write_text("yes")
mode = os.environ.get("MOCK_OUTPUT_MODE", "echo")
if mode == "agy_denied":
    sys.stderr.write('jetski: no output produced — a tool required the "command" permission\\n')
    print(json.dumps({
        "conversation_id": "agy-conv-1",
        "status": "SUCCESS",
        "response": "",
        "usage": {"input_tokens": 100, "output_tokens": 50, "thinking_tokens": 10, "total_tokens": 150},
        "denied_actions": [{"action": "command", "display_name": "Bash"}],
    }))
    sys.exit(0)
if mode == "agy_ok":
    print(json.dumps({
        "conversation_id": "agy-conv-2",
        "status": "SUCCESS",
        "response": "all checks passed",
        "usage": {"input_tokens": 200, "output_tokens": 40, "thinking_tokens": 5, "total_tokens": 240},
        "denied_actions": [],
    }))
    sys.exit(0)
if mode == "agy_error_status":
    print(json.dumps({
        "conversation_id": "agy-conv-3",
        "status": "ERROR",
        "response": "",
        "error": "quota exceeded",
    }))
    sys.exit(0)
if mode == "codex_jsonl":
    print(json.dumps({"type": "thread.started", "thread_id": "codex-thread-9"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "codex final answer"}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 300, "output_tokens": 25}}))
    sys.exit(0)
if mode == "claude_ok":
    print(json.dumps({
        "session_id": "claude-sess-7",
        "result": "claude final answer",
        "usage": {"input_tokens": 120, "output_tokens": 30},
    }))
    sys.exit(0)
if mode == "fail_quota":
    sys.stderr.write("quota limit reached for model\\n")
    sys.exit(1)
env_capture = {
    k: os.environ[k]
    for k in (
        "DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "DCP_CONFIG",
        "DCP_CALL_DEPTH", "DCP_CALLER_PERMISSION", "DCP_PARENT_HARNESS", "DCP_PARENT_SESSION",
    )
    if k in os.environ
}
payload = {"args": args, "cwd": os.getcwd(), "env": env_capture, "stdin": sys.stdin.read()}
if "--settings" in args:
    payload["settings"] = json.loads(Path(args[args.index("--settings") + 1]).read_text())
print(json.dumps({"conversation_id": "mock-conv", "status": "SUCCESS", "response": json.dumps(payload), "denied_actions": []}))
""",
        encoding="utf-8",
    )
    mock_bin.chmod(0o700)
    return SimpleNamespace(home=tmp_path, config=cfg, binary=str(mock_bin))


def _write_codex_rollout(home: Path, thread_id: str, turns: list[dict]) -> Path:
    today = datetime.now(timezone.utc).date().strftime("%Y/%m/%d")
    path = home / ".codex" / "sessions" / today / f"rollout-2026-12-14T00-00-00-{thread_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "turn_context", "payload": payload}) for payload in turns]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_codex_caller_introspection_reads_latest_turn_context_and_config(env_box, monkeypatch):
    env_box.config.write_text("")
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_UUID)
    _write_codex_rollout(
        env_box.home,
        CODEX_UUID,
        [
            {"sandbox_policy": {"type": "read-only"}},
            {"sandbox_policy": {"type": "danger-full-access"}},
        ],
    )
    ctx = detect_caller_context()
    assert ctx.harness == "codex"
    assert ctx.session_id == CODEX_UUID
    assert ctx.permission == "workspace_full"
    assert ctx.source == "codex_turn_context"
    assert ctx.authoritative is True

    # Switching back to read-only in a newer turn is observed immediately.
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "read-only"}}])
    ctx = detect_caller_context()
    assert ctx.permission == "readonly" and ctx.authoritative is True

    # Without rollout, falls back to ~/.codex/config.toml sandbox_mode.
    other_uuid = "01944000-0000-7000-8000-000000000099"
    monkeypatch.setenv("CODEX_THREAD_ID", other_uuid)
    (env_box.home / ".codex" / "config.toml").write_text('sandbox_mode = "workspace-write"\n', encoding="utf-8")
    ctx = detect_caller_context()
    assert ctx.permission == "workspace_dev" and ctx.source == "codex_config"


def test_antigravity_caller_introspection_project_global_cli_and_default(env_box, monkeypatch):
    env_box.config.write_text("")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_UUID)
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-1")

    # Default with no files -> workspace_dev (auto-like)
    ctx = detect_caller_context()
    assert ctx.harness == "antigravity"
    assert ctx.permission == "workspace_dev"
    assert ctx.source == "antigravity_default_auto"

    # Global Desktop config TURBO -> workspace_full
    global_cfg = env_box.home / ".gemini/config/config.json"
    global_cfg.parent.mkdir(parents=True, exist_ok=True)
    global_cfg.write_text(
        json.dumps({"userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"}}),
        encoding="utf-8",
    )
    ctx = detect_caller_context()
    assert ctx.permission == "workspace_full" and ctx.source == "antigravity_global_config" and ctx.authoritative

    # Project override beats global config
    proj_cfg = env_box.home / ".gemini/config/projects/proj-1.json"
    proj_cfg.parent.mkdir(parents=True, exist_ok=True)
    proj_cfg.write_text(
        json.dumps({"settings": {"permissionPreset": "AGENT_PERMISSION_PRESET_AUTO"}}),
        encoding="utf-8",
    )
    ctx = detect_caller_context()
    assert ctx.permission == "workspace_dev" and ctx.source == "antigravity_project_config"

    # CLI settings when running under antigravity-cli
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID")
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(env_box.home / ".gemini/antigravity-cli"))
    cli_cfg = env_box.home / ".gemini/antigravity-cli/settings.json"
    cli_cfg.parent.mkdir(parents=True, exist_ok=True)
    cli_cfg.write_text(json.dumps({"agentMode": "plan"}), encoding="utf-8")
    ctx = detect_caller_context()
    assert ctx.permission == "readonly" and ctx.source == "antigravity_cli_settings"


def test_claude_caller_introspection_hook_cache_and_settings(env_box, monkeypatch):
    env_box.config.write_text("")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", CLAUDE_UUID)
    settings = env_box.home / ".claude/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}), encoding="utf-8")
    ctx = detect_caller_context()
    assert ctx.harness == "claude-code" and ctx.permission == "workspace_full" and ctx.source == "claude_settings"

    # Live hook cache overrides static settings.
    runtime.observe_permission("claude-code", CLAUDE_UUID, {"permission_mode": "plan"})
    ctx = detect_caller_context()
    assert ctx.permission == "readonly" and ctx.source == "claude_hook_cache"


def test_nested_env_attenuates_only_and_never_escalates(env_box, monkeypatch):
    env_box.config.write_text("")
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_UUID)
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "danger-full-access"}}])
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "readonly")
    ctx = detect_caller_context()
    assert ctx.permission == "readonly"
    assert "nested_attenuated" in ctx.source

    # Attempted spoofing upward from a readonly Codex session is ignored.
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "read-only"}}])
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "workspace_full")
    ctx = detect_caller_context()
    assert ctx.permission == "readonly" and ctx.source == "codex_turn_context"

    # Corrupted attenuation env fails closed to readonly.
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "danger-full-access"}}])
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "superadmin")
    ctx = detect_caller_context()
    assert ctx.permission == "readonly"


def test_passthrough_anti_escalation_explicit_ceiling_and_depth_guard(env_box, monkeypatch):
    env_box.config.write_text("")
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_UUID)
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "danger-full-access"}}])
    caller = detect_caller_context()

    # Direct passthrough with no explicit harnesses.toml ceiling -> workspace_full
    grant = resolve_agent_permission("inherit", caller=caller, explicit_ceiling=None, harness="antigravity")
    assert grant.effective_permission == "workspace_full" and not grant.clamped

    # Explicit operator ceiling in harnesses.toml still clamps inherit
    grant = resolve_agent_permission("inherit", caller=caller, explicit_ceiling="workspace_dev", harness="antigravity")
    assert grant.effective_permission == "workspace_dev" and grant.clamped is True

    # Explicit request above explicit ceiling fails closed unless clamp=True
    with pytest.raises(ValidationError, match="max_permission ceiling"):
        resolve_agent_permission("workspace_full", caller=caller, explicit_ceiling="workspace_dev", harness="antigravity")

    # Readonly caller cannot escalate to workspace_dev
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "read-only"}}])
    ro_caller = detect_caller_context()
    with pytest.raises(ValidationError, match="exceeds caller permission"):
        resolve_agent_permission("workspace_dev", caller=ro_caller, harness="antigravity")
    clamped = resolve_agent_permission("workspace_dev", caller=ro_caller, clamp=True, harness="antigravity")
    assert clamped.effective_permission == "readonly" and clamped.clamped is True

    # Nesting depth guard blocks recursive calls
    monkeypatch.setenv("DCP_CALL_DEPTH", "2")
    deep_caller = detect_caller_context()
    with pytest.raises(ValidationError, match="depth 2 reached limit 2"):
        resolve_agent_permission("inherit", caller=deep_caller, harness="antigravity")


def test_multi_harness_model_routing_and_validation(env_box):
    env_box.config.write_text(
        f"""
[harnesses.antigravity]
binary = "{env_box.binary}"
priority = 10
models = ["gemini-4-neon-*", "claude-opus-5-*"]

[harnesses.codex]
binary = "{env_box.binary}"
priority = 20
models = ["gpt-6.*"]

[harnesses.claude-code]
binary = "{env_box.binary}"
priority = 30

[agents.neon-high]
harness = "antigravity"
model = "gemini-4-neon-high"
effort = "high"
aliases = ["neon"]
fallback = ["antigravity:gemini-4-neon-medium"]
"""
    )
    reg = HarnessRegistry()

    t1 = resolve_agent_target(reg, model="gemini-4-neon-xhigh")
    assert t1.harness == "antigravity" and t1.model == "gemini-4-neon-xhigh"

    t2 = resolve_agent_target(reg, model="gpt-6.2-astra", effort="xhigh")
    assert t2.harness == "codex" and t2.model == "gpt-6.2-astra" and t2.effort == "xhigh"

    t3 = resolve_agent_target(reg, model="claude-opus-5-5-high")
    assert t3.harness == "antigravity"

    t4 = resolve_agent_target(reg, model="claude-opus-4-8[1m]")
    assert t4.harness == "claude-code"

    t5 = resolve_agent_target(reg, target="neon")
    assert t5.harness == "antigravity" and t5.model == "gemini-4-neon-high" and t5.effort == "high"
    assert t5.fallbacks == ("antigravity:gemini-4-neon-medium",)

    t6 = resolve_agent_target(reg, target="codex:gpt-6.2-astra@medium")
    assert t6.harness == "codex" and t6.model == "gpt-6.2-astra" and t6.effort == "medium"

    with pytest.raises(ValidationError, match="cannot infer harness"):
        resolve_agent_target(reg, model="unknown-mystery-model")


def test_invalid_agent_and_model_policy_rejected():
    with pytest.raises(ValidationError):
        validate_agents({"bad": {}})
    with pytest.raises(ValidationError):
        validate_agents({"a": {"model": "m", "effort": "turbo"}})
    with pytest.raises(ValidationError):
        validate_agents({"a": {"model": "m", "aliases": ["dup"]}, "b": {"model": "m2", "aliases": ["dup"]}})
    with pytest.raises(ValidationError):
        validate_harnesses({"codex": {"priority": True}}, machine_local=True)
    with pytest.raises(ValidationError):
        validate_harnesses({"codex": {"models": [""]}}, machine_local=True)


def test_agent_call_cli_passthrough_dry_run_sandbox_resume_and_env_isolation(env_box, monkeypatch, capsys):
    env_box.config.write_text(
        f"""
[harnesses.antigravity]
binary = "{env_box.binary}"
[harnesses.codex]
binary = "{env_box.binary}"
"""
    )
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_UUID)
    _write_codex_rollout(env_box.home, CODEX_UUID, [{"sandbox_policy": {"type": "danger-full-access"}}])

    # 1. --dry-run does not launch subprocess and reports full passthrough grant + argv
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--effort", "high",
        "--workdir", str(env_box.home), "--prompt", "check perf", "--dry-run",
    ])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and not (env_box.home / "launched").exists()
    assert dry["harness"] == "antigravity"
    assert dry["permission"]["effective"] == "workspace_full"
    assert dry["permission"]["caller_source"] == "codex_turn_context"
    assert "--dangerously-skip-permissions" in dry["argv"]
    assert "--effort" not in dry["argv"]  # deduplicated because model ends with -high
    assert "DCP_CALL_DEPTH" in dry["env_keys"] and "DCP_TOKEN" not in dry["env_keys"]

    # 2. Live execution injects child depth/attenuation and strips tokens
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--sandbox", "--session", "conv-prev",
        "--workdir", str(env_box.home), "--prompt", "run microbench",
    ])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True and receipt["session_id"] == "mock-conv"
    inner = json.loads(receipt["response"])
    assert "--sandbox" in inner["args"]
    assert "--conversation" in inner["args"] and "conv-prev" in inner["args"]
    assert inner["env"]["DCP_CALL_DEPTH"] == "1"
    assert inner["env"]["DCP_CALLER_PERMISSION"] == "workspace_full"
    assert inner["env"]["DCP_PARENT_HARNESS"] == "codex"
    assert inner["env"]["DCP_CONFIG"] == "/dev/null"
    assert not ({"DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"} & set(inner["env"]))

    # 3. Codex resume uses `codex exec resume` (without unsupported --sandbox/-C flags)
    rc = main([
        "agent", "call", "--model", "gpt-6.2-astra", "--effort", "xhigh", "--session", CODEX_UUID,
        "--workdir", str(env_box.home), "--prompt", "continue", "--dry-run",
    ])
    assert rc == 0
    codex_dry = json.loads(capsys.readouterr().out)
    assert codex_dry["argv"][1:4] == ["exec", "resume", "--json"]
    assert "--sandbox" not in codex_dry["argv"] and "-C" not in codex_dry["argv"]
    assert "--dangerously-bypass-approvals-and-sandbox" in codex_dry["argv"]
    assert 'model_reasoning_effort="xhigh"' in codex_dry["argv"]
    assert codex_dry["argv"][-2:] == [CODEX_UUID, "<prompt>"]


def test_agy_denied_actions_fails_loudly_and_envelopes_normalize(env_box, monkeypatch, capsys):
    env_box.config.write_text(
        f"""
[harnesses.antigravity]
binary = "{env_box.binary}"
env_allowlist = ["MOCK_OUTPUT_MODE"]
[harnesses.codex]
binary = "{env_box.binary}"
env_allowlist = ["MOCK_OUTPUT_MODE"]
[harnesses.claude-code]
binary = "{env_box.binary}"
env_allowlist = ["MOCK_OUTPUT_MODE"]
"""
    )

    # Headless agy auto-denied Bash with exit=0 & status=SUCCESS & response="" MUST fail loudly!
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "agy_denied")
    rc = main([
        "agent", "call", "--harness", "agy", "--model", "gemini-4-neon-high",
        "--permission", "workspace_dev", "--workdir", str(env_box.home), "--prompt", "run bench",
    ])
    assert rc == 1
    captured = capsys.readouterr()
    assert not captured.out
    err = json.loads(captured.err)
    assert err["code"] == "tool_permission_denied"
    assert err["denied_actions"] == [{"action": "command", "display_name": "Bash"}]

    # Non-SUCCESS agy envelope fails with harness_status_error
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "agy_error_status")
    rc = main([
        "agent", "call", "--harness", "agy", "--permission", "workspace_dev",
        "--workdir", str(env_box.home), "--prompt", "hi",
    ])
    assert rc == 1
    assert json.loads(capsys.readouterr().err)["code"] == "harness_status_error"

    # Normal agy envelope
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "agy_ok")
    rc = main([
        "agent", "call", "--harness", "agy", "--permission", "workspace_dev",
        "--workdir", str(env_box.home), "--prompt", "hi",
    ])
    assert rc == 0
    ok = json.loads(capsys.readouterr().out)
    assert ok["response"] == "all checks passed" and ok["session_id"] == "agy-conv-2"
    assert ok["usage"]["total_tokens"] == 240 and ok["denied_actions"] == []

    # Codex JSONL normalization
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "codex_jsonl")
    rc = main([
        "agent", "call", "--harness", "codex", "--permission", "workspace_dev",
        "--workdir", str(env_box.home), "--prompt", "hi",
    ])
    assert rc == 0
    cdx = json.loads(capsys.readouterr().out)
    assert cdx["response"] == "codex final answer" and cdx["session_id"] == "codex-thread-9"
    assert cdx["usage"]["input_tokens"] == 300

    # Claude JSON normalization
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "claude_ok")
    rc = main([
        "agent", "call", "--harness", "claude", "--permission", "workspace_dev",
        "--workdir", str(env_box.home), "--prompt", "hi",
    ])
    assert rc == 0
    cld = json.loads(capsys.readouterr().out)
    assert cld["response"] == "claude final answer" and cld["session_id"] == "claude-sess-7"


def test_allow_fallback_is_strictly_opt_in(env_box, monkeypatch, capsys):
    env_box.config.write_text(
        f"""
[harnesses.antigravity]
binary = "{env_box.binary}"
env_allowlist = ["MOCK_OUTPUT_MODE"]

[harnesses.codex]
binary = "{env_box.binary}"
env_allowlist = ["MOCK_OUTPUT_MODE"]

[agents.primary]
harness = "antigravity"
model = "gemini-4-neon-high"
fallback = ["codex:gpt-6.2-astra"]
"""
    )
    monkeypatch.setenv("MOCK_OUTPUT_MODE", "fail_quota")
    # Without --allow-fallback: fails immediately without swapping models.
    rc = main(["agent", "call", "--target", "primary", "--workdir", str(env_box.home), "--prompt", "hi"])
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert err["harness"] == "antigravity" and "fallback_from" not in err

    # With --allow-fallback: tries fallback target on quota error.
    rc = main([
        "agent", "call", "--target", "primary", "--allow-fallback",
        "--workdir", str(env_box.home), "--prompt", "hi",
    ])
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert err["harness"] == "codex" and err["fallback_from"] == "antigravity:gemini-4-neon-high"


def test_agent_whoami_list_and_local_tool_guard(env_box, capsys):
    env_box.config.write_text(
        f"""
[harnesses.antigravity]
binary = "{env_box.binary}"
[agents.neon]
harness = "antigravity"
model = "gemini-4-neon-high"
effort = "high"
"""
    )
    assert main(["agent", "whoami"]) == 0
    who = json.loads(capsys.readouterr().out)
    assert who["harness"] is None and who["permission"] == "workspace_dev" and who["source"] == "human_default_dev"

    assert main(["agent", "list", "--no-probe"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert any(h["name"] == "antigravity" for h in listing["harnesses"])
    assert any(a["name"] == "neon" for a in listing["agents"])

    # Rejects remote connection targets
    assert main(["--core-url", "http://127.0.0.1:8780", "agent", "whoami"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"
