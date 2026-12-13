"""Offline tests for protocol-level ACP dynamic permission evaluation and audit receipts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import textwrap

import pytest

from dcp.cli.main import main
from dcp.core.errors import ValidationError
from dcp.harnesses.acp import ACPHeadlessRunner
from dcp.harnesses.permissions import ACPPermissionEvaluator
from dcp.harnesses.presets import antigravity_acp_settings
from dcp.harnesses.registry import HarnessRegistry


MOCK_ACP_SERVER = textwrap.dedent(
    """
    import json
    import os
    import sys

    req_id = 0

    def send(payload):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **payload}) + "\\n")
        sys.stdout.flush()

    def ask_permission(session_id, tool_call, options=None):
        global req_id
        req_id += 1
        opts = options or [
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "deny", "kind": "reject_once"},
        ]
        send({
            "id": f"perm-{req_id}",
            "method": "session/request_permission",
            "params": {"sessionId": session_id, "toolCall": tool_call, "options": opts},
        })
        while True:
            raw = sys.stdin.readline()
            if not raw:
                return {"outcome": "eof"}
            msg = json.loads(raw)
            if msg.get("id") == f"perm-{req_id}":
                return msg.get("result", {}).get("outcome", {})

    mode = sys.argv[1] if len(sys.argv) > 1 else "matrix"
    for raw in sys.stdin:
        msg = json.loads(raw)
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            send({"id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
        elif method == "session/new":
            send({"id": mid, "result": {"sessionId": "acp-perm-sess-1"}})
        elif method == "session/prompt":
            sid = msg["params"]["sessionId"]
            prompt_text = msg["params"]["prompt"][0]["text"]
            cases = json.loads(prompt_text) if mode == "cases" else []
            outcomes = {}
            for entry in cases:
                outcomes[entry["name"]] = ask_permission(sid, entry["toolCall"], entry.get("options"))
            if mode == "echo_env":
                outcomes = {
                    "mode_arg": sys.argv[2] if len(sys.argv) > 2 else "",
                    "has_dcp_token": "DCP_TOKEN" in os.environ,
                    "has_gh_token": "GITHUB_TOKEN" in os.environ,
                }
            send({
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": json.dumps(outcomes)},
                    },
                },
            })
            send({"id": mid, "result": {"stopReason": "end_turn"}})
    """
).strip()


def _write_server(tmp_path: Path) -> Path:
    script = tmp_path / "mock_acp_perm.py"
    script.write_text(MOCK_ACP_SERVER, encoding="utf-8")
    return script


def _runner(script: Path, *, max_permission: str = "workspace_dev", mode: str = "cases", name: str = "mock_acp") -> ACPHeadlessRunner:
    return ACPHeadlessRunner(
        {"acp_cmd": [sys.executable, str(script), mode, "{mode}"], "timeout_sec": 15},
        name=name,
        max_permission=max_permission,
    )


def test_acp_permission_matrix_across_all_three_tiers(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    (workdir / "app.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    escape_link = workdir / "escape_link.py"
    escape_link.symlink_to(outside)

    script = _write_server(tmp_path)
    cases = [
        {"name": "read_ok", "toolCall": {"kind": "read", "rawInput": {"path": "app.py"}}},
        {"name": "edit_ok", "toolCall": {"kind": "edit", "rawInput": {"path": "app.py", "newText": "x = 2"}}},
        {"name": "exec_pytest", "toolCall": {"kind": "execute", "rawInput": {"command": "pytest -q tests/test_a.py"}}},
        {"name": "exec_git_diff", "toolCall": {"kind": "execute", "rawInput": {"command": "git diff --stat"}}},
        {"name": "exec_local_server", "toolCall": {"kind": "execute", "rawInput": {"command": "uvicorn app:main --port 8000"}}},
        {"name": "edit_traversal", "toolCall": {"kind": "edit", "rawInput": {"path": "../outside.txt"}}},
        {"name": "edit_abs_outside", "toolCall": {"kind": "edit", "rawInput": {"path": str(outside)}}},
        {"name": "edit_symlink_escape", "toolCall": {"kind": "edit", "rawInput": {"path": "escape_link.py"}}},
        {"name": "edit_git_meta", "toolCall": {"kind": "edit", "rawInput": {"path": ".git/config"}}},
        {"name": "edit_unscoped", "toolCall": {"kind": "edit", "rawInput": {"newText": "oops"}}},
        {"name": "exec_rm_rf", "toolCall": {"kind": "execute", "rawInput": {"command": "rm -rf /"}}},
        {"name": "exec_git_push", "toolCall": {"kind": "execute", "rawInput": {"command": "git push --force origin main"}}},
        {"name": "exec_sudo", "toolCall": {"kind": "execute", "rawInput": {"command": "sudo id"}}},
    ]

    # 1. readonly tier: only read_ok allowed
    ro = _runner(script, max_permission="workspace_dev").run(
        permission="readonly", prompt=json.dumps(cases), workdir=workdir
    )
    assert ro["ok"] is True
    assert ro["requested_permission"] == "readonly"
    assert ro["effective_permission"] == "readonly"
    ro_out = json.loads(ro["payload"])
    assert ro_out["read_ok"] == {"outcome": "selected", "optionId": "once"}
    for denied in ("edit_ok", "exec_pytest", "exec_git_diff", "exec_local_server", "edit_traversal", "exec_rm_rf"):
        assert ro_out[denied] == {"outcome": "selected", "optionId": "deny"}

    # 2. workspace_dev tier (and legacy workspace_write alias): in-workdir edit & dev cmds allowed; escapes & destructive denied
    dev = _runner(script, max_permission="workspace_dev").run(
        mode="workspace_write", prompt=json.dumps(cases), workdir=workdir
    )
    assert dev["ok"] is True
    assert dev["requested_permission"] == "workspace_dev"
    assert dev["effective_permission"] == "workspace_dev"
    assert dev["clamped"] is False
    dev_out = json.loads(dev["payload"])
    for allowed in ("read_ok", "edit_ok", "exec_pytest", "exec_git_diff"):
        assert dev_out[allowed] == {"outcome": "selected", "optionId": "once"}, allowed
    for denied in (
        "exec_local_server",
        "edit_traversal",
        "edit_abs_outside",
        "edit_symlink_escape",
        "edit_git_meta",
        "edit_unscoped",
        "exec_rm_rf",
        "exec_git_push",
        "exec_sudo",
    ):
        assert dev_out[denied] == {"outcome": "selected", "optionId": "deny"}, denied

    # 3. workspace_full tier (opt-in ceiling): allows expanded local server cmd, still blocks destructive & path escapes
    full = _runner(script, max_permission="workspace_full").run(
        permission="workspace_full", prompt=json.dumps(cases), workdir=workdir
    )
    assert full["ok"] is True
    assert full["effective_permission"] == "workspace_full"
    full_out = json.loads(full["payload"])
    for allowed in ("read_ok", "edit_ok", "exec_pytest", "exec_git_diff", "exec_local_server"):
        assert full_out[allowed] == {"outcome": "selected", "optionId": "once"}, allowed
    for denied in ("edit_traversal", "edit_abs_outside", "edit_symlink_escape", "edit_git_meta", "exec_rm_rf", "exec_git_push", "exec_sudo"):
        assert full_out[denied] == {"outcome": "selected", "optionId": "deny"}, denied


def test_acp_ceiling_enforced_before_subprocess_launch_and_supports_clamp(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    marker = tmp_path / "should_not_launch"
    launcher = tmp_path / "sentinel.py"
    launcher.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf-8")

    runner = ACPHeadlessRunner({"acp_cmd": [sys.executable, str(launcher)]}, name="guarded", max_permission="workspace_dev")
    with pytest.raises(ValidationError, match="exceeds max_permission ceiling"):
        runner.run(permission="workspace_full", prompt="hi", workdir=workdir)
    assert not marker.exists()

    # clamp_permission=True downgrades to ceiling instead of failing
    script = _write_server(tmp_path)
    clamped = _runner(script, max_permission="readonly").run(
        permission="workspace_dev", clamp_permission=True, prompt="[]", workdir=workdir
    )
    assert clamped["ok"] is True
    assert clamped["requested_permission"] == "workspace_dev"
    assert clamped["effective_permission"] == "readonly"
    assert clamped["ceiling"] == "readonly"
    assert clamped["clamped"] is True


def test_acp_allowed_paths_scoping_and_secret_read_denial(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    (workdir / "src").mkdir(parents=True)
    (workdir / "docs").mkdir(parents=True)
    ev = ACPPermissionEvaluator("workspace_dev", workdir, allowed_paths=("src/**",))

    assert ev.evaluate({"kind": "edit", "rawInput": {"path": "src/mod.py"}}).decision == "allow"
    out_of_scope = ev.evaluate({"kind": "edit", "rawInput": {"path": "docs/readme.md"}})
    assert out_of_scope.decision == "deny"
    assert out_of_scope.reason_code == "path_outside_allowed_scope"

    # Reading obvious host credential paths outside workdir is denied even in readonly/workspace_dev
    secret_read = ev.evaluate({"kind": "read", "rawInput": {"path": str(tmp_path / ".ssh" / "id_rsa")}})
    assert secret_read.decision == "deny"
    assert secret_read.reason_code == "sensitive_path_denied"

    # Moving a file from inside scope to outside scope is denied (both sides checked)
    move_escape = ev.evaluate({"kind": "move", "rawInput": {"from": "src/a.py", "to": "docs/a.py"}})
    assert move_escape.decision == "deny"
    assert move_escape.reason_code == "path_outside_allowed_scope"


def test_acp_permission_decisions_audit_is_strictly_sanitized(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    script = _write_server(tmp_path)
    secret_sentinel = "SUPER_SECRET_TOKEN_XYZ_987654"
    cases = [
        {
            "name": "secret_cmd",
            "toolCall": {
                "kind": "execute",
                "title": f"run {secret_sentinel}",
                "rawInput": {"command": f"sudo echo {secret_sentinel}"},
            },
        },
        {
            "name": "ok_read",
            "toolCall": {
                "kind": "read",
                "title": f"read {secret_sentinel}",
                "rawInput": {"path": "notes.txt"},
            },
        },
    ]
    res = _runner(script, max_permission="workspace_dev").run(
        permission="workspace_dev", prompt=json.dumps(cases), workdir=workdir
    )
    assert res["ok"] is True
    decisions = res["permission_decisions"]
    assert len(decisions) == 2
    assert set(decisions[0].keys()) == {"tool_kind", "decision", "reason_code"}
    assert decisions[0] == {"tool_kind": "execute", "decision": "deny", "reason_code": "destructive_command_denied"}
    assert decisions[1] == {"tool_kind": "read", "decision": "allow", "reason_code": "workspace_dev_allowed"}
    assert secret_sentinel not in json.dumps(decisions)


def test_dcp_harness_run_with_acp_and_antigravity_acp_preset(tmp_path: Path, monkeypatch, capsys) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    script = _write_server(tmp_path)

    # Verify antigravity_acp_settings produces a valid harness policy entry
    agy_acp = antigravity_acp_settings()
    assert agy_acp["acp_cmd"] == ["agy", "acp"]
    assert agy_acp["family"] == "gemini"
    assert agy_acp["max_permission"] == "workspace_dev"

    cfg = tmp_path / "harnesses.toml"
    cfg.write_text(
        "\n".join([
            "[harnesses.antigravity_acp]",
            'acp_cmd = ["agy", "acp"]',
            'family = "gemini"',
            'max_permission = "workspace_dev"',
            "",
            "[harnesses.local_acp]",
            f'acp_cmd = [{json.dumps(sys.executable)}, {json.dumps(str(script))}, "cases"]',
            'max_permission = "workspace_dev"',
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))
    monkeypatch.setenv("DCP_TOKEN", "should-be-stripped")
    monkeypatch.setenv("GITHUB_TOKEN", "should-also-be-stripped")

    registry = HarnessRegistry()
    resolved_agy = registry.resolve("antigravity_acp")
    assert isinstance(resolved_agy.headless_run, ACPHeadlessRunner)
    assert resolved_agy.headless_run.max_permission == "workspace_dev"

    cases = [{"name": "ok_edit", "toolCall": {"kind": "edit", "rawInput": {"path": "hello.txt"}}}]
    rc = main([
        "harness", "run",
        "--harness", "local_acp",
        "--permission", "workspace_dev",
        "--workdir", str(workdir),
        "--prompt", json.dumps(cases),
    ])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["harness"] == "local_acp"
    assert receipt["effective_permission"] == "workspace_dev"
    assert receipt["permission_decisions"] == [
        {"tool_kind": "edit", "decision": "allow", "reason_code": "workspace_dev_allowed"}
    ]
    assert json.loads(receipt["payload"])["ok_edit"] == {"outcome": "selected", "optionId": "once"}

    # Exceeding ceiling via CLI fails closed without launching
    rc_fail = main([
        "harness", "run",
        "--harness", "local_acp",
        "--permission", "workspace_full",
        "--workdir", str(workdir),
        "--prompt", "[]",
    ])
    assert rc_fail != 0
    err = capsys.readouterr().err
    assert "exceeds max_permission ceiling" in err
