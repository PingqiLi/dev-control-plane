"""Read-only coordination checks distinguish inventory from actionable gaps."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from dcp.cli import coord_relay
from dcp.harnesses import builtins


def executable(path: Path, source: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + source + "\n")
    path.chmod(0o700)
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name in (
        "DCP_CODEX_BIN", "DCP_AGENTAPI_BIN", "DCP_HARNESSES_FILE", "DCP_HARNESS",
        "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
        "CLAUDECODE", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(builtins, "_CODEX_DESKTOP", tmp_path / "desktop/codex")
    monkeypatch.setenv("PATH", os.pathsep.join(str(tmp_path / d) for d in ("first", "other")))
    for program in ("agentapi", "dcp"):
        executable(tmp_path / "first" / program)
    executable(tmp_path / "first/codex", """
echo "$*" >> "$HOME/calls"
case "$*" in
  --version) echo "codex-cli 0.177.4" ;;
  "queue --help") echo "Usage: codex queue --thread <THREAD> --message <TEXT>" ;;
  *) exit 99 ;;
esac""")
    executable(tmp_path / "other/codex", """
echo "$*" >> "$HOME/other_calls"
case "$*" in
  --version) echo "codex-cli 0.177.3" ;;
  "queue --help") echo "Usage: codex queue --thread <THREAD> --message-file FILE" ;;
  *) exit 99 ;;
esac""")
    relay_bin = str(tmp_path / "first/dcp")
    coord_relay.setup_antigravity_sidecar(dcp_bin=relay_bin)
    coord_relay.install_coord_hooks(hosts=("antigravity", "codex"), dcp_bin=relay_bin)
    hooks = tmp_path / ".codex/hooks.json"
    hooks.with_name("config.toml").write_text(
        f'[hooks.state."{hooks}:pre_tool_use:0:0"]\ntrusted_hash = "trusted"\n'
        f'[hooks.state."{hooks}:stop:0:0"]\ntrusted_hash = "trusted"\n'
    )
    return tmp_path


@pytest.mark.parametrize("installed", [True, False])
def test_compatible_selected_cli_and_unused_claude_are_healthy(host, installed):
    if installed:
        executable(host / "first/claude")
    report = coord_relay.diagnose_local_coord()
    codex = report["adapters"]["codex"]
    assert codex["version_split"] and codex["binary"] == str(host / "first/codex")
    assert codex["selected_version"] == "codex-cli 0.177.4"
    assert codex["queue_check"]["status"] == "supported"
    assert (host / "calls").read_text().splitlines() == ["--version", "queue --help"]
    assert (host / "other_calls").read_text().splitlines() == ["--version"]
    assert report["hooks"]["claude-code"]["status"] == "inactive"
    assert report["ok"] and report["warnings"] == []
    assert not (host / ".claude").exists()


def test_explicit_codex_checks_only_selected_executable_and_exact_flags(host, monkeypatch):
    monkeypatch.setenv("DCP_CODEX_BIN", str(host / "other/codex"))
    report = coord_relay.diagnose_local_coord()
    codex = report["adapters"]["codex"]
    assert codex["selected_version"] == "codex-cli 0.177.3"
    assert codex["queue_check"] == {"status": "unsupported", "missing_flags": ["--message"]}
    assert not report["ok"] and len(report["warnings"]) == 1
    assert "--message" in report["warnings"][0] and "DCP_CODEX_BIN" in report["warnings"][0]
    assert (host / "calls").read_text().splitlines() == ["--version"]


def test_unverified_help_is_distinct_from_missing_executable(host, monkeypatch):
    run = subprocess.run

    def timeout_help(args, **kwargs):
        if args[1:] == ["queue", "--help"]:
            assert kwargs["timeout"] <= 2 and kwargs["stdin"] == subprocess.DEVNULL
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout_help)
    report = coord_relay.diagnose_local_coord()
    assert report["adapters"]["codex"]["queue_check"]["status"] == "unverified"
    assert any("timed out" in warning for warning in report["warnings"])
    for path in (host / "first/codex", host / "other/codex"):
        path.unlink()
    report = coord_relay.diagnose_local_coord()
    assert report["adapters"]["codex"]["queue_check"] is None
    assert "codex executable missing" in report["warnings"]


@pytest.mark.parametrize(("key", "value"), [
    ("CLAUDE_CODE_SESSION_ID", "session-1"), ("CLAUDECODE", "1"),
    ("DCP_HARNESS", "claude"), ("DCP_HARNESS", "claude-code"),
])
def test_claude_session_or_explicit_selection_needs_both_hooks(host, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    warnings = coord_relay.diagnose_local_coord()["warnings"]
    assert "claude-code executable missing" in warnings
    for event in ("PreToolUse", "Stop"):
        assert f"claude-code {event} coordination hook missing or disabled" in warnings


def test_partial_disabled_and_invalid_claude_hooks_remain_visible(host):
    executable(host / "first/claude")
    coord_relay.install_coord_hooks(hosts=("claude",), dcp_bin="dcp")
    settings = host / ".claude/settings.json"
    assert coord_relay.diagnose_local_coord()["ok"]
    data = json.loads(settings.read_text())
    del data["hooks"]["PreToolUse"]
    settings.write_text(json.dumps(data))
    assert coord_relay.diagnose_local_coord()["warnings"] == [
        "claude-code PreToolUse coordination hook missing or disabled"
    ]
    data["hooks"]["enabled"] = False
    settings.write_text(json.dumps(data))
    assert len(coord_relay.diagnose_local_coord()["warnings"]) == 2
    settings.write_text("not json")
    assert "Invalid claude-code hook configuration" in coord_relay.diagnose_local_coord()["warnings"]
    assert settings.read_text() == "not json"
