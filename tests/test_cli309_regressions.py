"""Regression tests for CLI-309: permissions, runs lifecycle, headless/ACP/Codex, hooks/coord/guard."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib import request

import pytest

from dcp.cli import coord_relay, guard_session, main as cli_main
from dcp.cli.coord_consumer import HeadlessMessageConsumer
from dcp.cli.coord_service import install_service, setup_antigravity_sidecar
from dcp.core.errors import ValidationError
from dcp.harnesses import builtins, caller, codex_coord, coord_state, runtime
from dcp.harnesses.acp import ACPHeadlessRunner, _reap
from dcp.harnesses.commands import WorkspaceInvocation
from dcp.harnesses.headless import AGY_REVIEW_STYLE_PROMPT, AgyReviewerHarness, HeadlessRunner
from dcp.harnesses.hook_files import _inspect_json, _update_config
from dcp.harnesses.hooks import HostHooks, SESSION_START_MATCHER
from dcp.harnesses.http_llm import HTTPReviewer
from dcp.harnesses.permissions import ACPPermissionEvaluator, PERMISSION_LEVELS
from dcp.harnesses.presets import PRESETS
from dcp.harnesses.protocol import MessageWakeRef
from dcp.harnesses.registry import HarnessRegistry, _RunDefaults
from dcp.harnesses.run_worker import execute_run_dir
from dcp.harnesses.runs import (
    cancel_run,
    collect_worktree_summary,
    create_run_record,
    finalize_run,
    gc_runs,
    prepare_isolation,
    read_meta,
    read_receipt,
    reconcile_run,
    update_meta,
)


def _clear_caller_envs(monkeypatch: pytest.MonkeyPatch) -> None:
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
        "DCP_STATE_DIR",
        "DCP_PROJECT",
    ):
        monkeypatch.delenv(key, raising=False)


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    return path


# ---------------------------------------------------------------------------
# 1. Permissions & Sandbox Security (BUG-C3, BUG-C4, ACP-H)
# ---------------------------------------------------------------------------


def test_bug_c3_authoritative_attenuated_caller_without_harness_cannot_escalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_caller_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "readonly")

    ctx = caller.detect_caller_context(os.environ)
    assert ctx.harness is None
    assert ctx.authoritative is True
    assert ctx.permission == "readonly"

    with pytest.raises(ValidationError, match="exceeds caller permission"):
        caller.resolve_agent_permission("workspace_dev", caller=ctx, harness="antigravity")
    with pytest.raises(ValidationError, match="exceeds caller permission"):
        caller.resolve_agent_permission("workspace_full", caller=ctx, harness="antigravity")

    clamped = caller.resolve_agent_permission("workspace_full", caller=ctx, clamp=True, harness="antigravity")
    assert clamped.effective_permission == "readonly"
    assert clamped.ceiling == "readonly"
    assert clamped.clamped is True

    # Equal-tier nested attenuation (workspace_dev over human_default_dev) also becomes authoritative.
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "workspace_dev")
    ctx_dev = caller.detect_caller_context(os.environ)
    assert ctx_dev.authoritative is True and ctx_dev.permission == "workspace_dev"
    with pytest.raises(ValidationError, match="exceeds caller permission"):
        caller.resolve_agent_permission("workspace_full", caller=ctx_dev, harness="antigravity")


def test_bug_c3_non_authoritative_harness_caller_never_returns_effective_above_ceiling() -> None:
    non_auth = caller.CallerContext(
        harness="codex",
        session_id="01944000-0000-7000-8000-000000000001",
        permission="workspace_dev",
        source="codex_default_dev",
        authoritative=False,
        depth=0,
    )
    for req in ("inherit", "readonly", "workspace_dev", "workspace_full"):
        for explicit_ceiling in (None, "readonly", "workspace_dev", "workspace_full"):
            for clamp in (False, True):
                try:
                    grant = caller.resolve_agent_permission(
                        req,
                        caller=non_auth,
                        explicit_ceiling=explicit_ceiling,
                        clamp=clamp,
                        harness="antigravity",
                    )
                except ValidationError:
                    continue
                assert PERMISSION_LEVELS[grant.effective_permission] <= PERMISSION_LEVELS[grant.ceiling], grant


def test_bug_c4_harness_run_explicit_permission_enforces_anti_escalation_depth_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_caller_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))
    mock_bin = tmp_path / "mock-harness"
    mock_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "print(json.dumps({k: os.environ.get(k) for k in ('DCP_CONFIG', 'DCP_CALL_DEPTH', 'DCP_CALLER_PERMISSION')}))\n",
        encoding="utf-8",
    )
    mock_bin.chmod(0o700)
    cfg.write_text(
        f'[harnesses.local]\nreadonly_cmd = ["{mock_bin}"]\ndev_cmd = ["{mock_bin}"]\n',
        encoding="utf-8",
    )

    # 1. Explicit --permission workspace_dev blocked when caller is attenuated to readonly.
    monkeypatch.setenv("DCP_CALLER_PERMISSION", "readonly")
    rc = cli_main([
        "harness", "run", "--harness", "local", "--permission", "workspace_dev",
        "--workdir", str(tmp_path), "--prompt", "hi",
    ])
    assert rc == 1
    assert "exceeds caller permission" in json.loads(capsys.readouterr().err)["message"]

    # 2. Explicit --permission readonly blocked at max depth.
    monkeypatch.setenv("DCP_CALL_DEPTH", "2")
    rc = cli_main([
        "harness", "run", "--harness", "local", "--permission", "readonly",
        "--workdir", str(tmp_path), "--prompt", "hi",
    ])
    assert rc == 1
    assert "depth 2 reached limit 2" in json.loads(capsys.readouterr().err)["message"]

    # 3. Valid explicit --permission injects DCP_CONFIG=/dev/null, DCP_CALL_DEPTH, DCP_CALLER_PERMISSION.
    monkeypatch.delenv("DCP_CALL_DEPTH")
    monkeypatch.delenv("DCP_CALLER_PERMISSION")
    rc = cli_main([
        "harness", "run", "--harness", "local", "--permission", "workspace_dev",
        "--workdir", str(tmp_path), "--prompt", "hi",
    ])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    env_seen = json.loads(receipt["payload"])
    assert env_seen == {
        "DCP_CONFIG": os.devnull,
        "DCP_CALL_DEPTH": "1",
        "DCP_CALLER_PERMISSION": "workspace_dev",
    }


@pytest.mark.parametrize("tier", ["workspace_dev", "workspace_full"])
@pytest.mark.parametrize(
    "cmd",
    [
        "LD_PRELOAD=/tmp/evil.so pytest",
        "LD_LIBRARY_PATH=/tmp/evil pytest",
        "DYLD_INSERT_LIBRARIES=/tmp/evil.dylib pytest",
        "PYTHONSTARTUP=evil.py python3 -c 1",
        "PYTHONPATH=. pytest",
        "PYTHONHOME=/tmp pytest",
        "NODE_OPTIONS=--require=evil.js node -v",
        "PERL5OPT=-Mfoo pytest",
        "RUBYOPT=-revil ruby -v",
        "BASH_ENV=evil.sh pytest",
        "ENV=evil.sh pytest",
        "IFS=/ pytest",
        "GIT_EXEC_PATH=. git status",
        "GIT_SSH_COMMAND=id git status",
        "GIT_EXTERNAL_DIFF=id git diff",
        "PATH=. pytest",
        "FOO=/etc/passwd pytest",
        "FOO=~/.ssh/id_rsa pytest",
        "FOO=bar:/etc/passwd pytest",
        "FOO=../outside pytest",
        "cat -f/etc/passwd",
        "grep -I~ foo",
        "pytest -C../outside",
        "cat -f.env",
        "python3 /etc/passwd=foo",
        "python3 ~/secret=bar",
        "python3 ../outside=1",
    ],
)
def test_acp_h_blocks_dangerous_env_injection_and_glued_or_lhs_paths(
    tmp_path: Path, tier: str, cmd: str
) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    ev = ACPPermissionEvaluator(tier, workdir)
    decision = ev.evaluate({"kind": "execute", "rawInput": {"command": cmd}})
    assert decision.decision == "deny", f"{tier} unexpectedly allowed: {cmd}"
    assert decision.reason_code == "destructive_command_denied"


def test_acp_h_still_allows_safe_env_prefix_and_in_workdir_glued_option(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    ev = ACPPermissionEvaluator("workspace_dev", workdir)
    assert ev.evaluate({"kind": "execute", "rawInput": {"command": "FOO=bar pytest -q"}}).decision == "allow"
    assert ev.evaluate({"kind": "execute", "rawInput": {"command": f"pytest -c{workdir}/pytest.ini"}}).decision == "allow"


# ---------------------------------------------------------------------------
# 2. Agent Run Lifecycle, Fallback & Worktree Isolation (BUG-C8, Runs-H, Batch-H)
# ---------------------------------------------------------------------------


def test_bug_c8_and_runs_h_sync_pid_terminal_protection_gc_and_untracked_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_caller_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    # 1. Sync run records live pid in meta.json before execute_run_dir -> never orphaned after 30s.
    observed_state: dict[str, object] = {}
    mock_bin = tmp_path / "mock-sync"
    mock_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "p = pathlib.Path('new_dir/created.txt')\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "p.write_text('hello untracked\\n', encoding='utf-8')\n"
        "pathlib.Path('empty.txt').write_text('', encoding='utf-8')\n"
        "print(json.dumps({'conversation_id': 'sess-1', 'status': 'SUCCESS', 'response': 'done', 'denied_actions': []}))\n",
        encoding="utf-8",
    )
    mock_bin.chmod(0o700)
    cfg.write_text(f'[harnesses.antigravity]\nbinary = "{mock_bin}"\n', encoding="utf-8")

    real_exec = execute_run_dir

    def spy_exec(rdir: Path, **kwargs):
        meta = read_meta(rdir)
        observed_state["pid"] = meta.get("pid")
        # Backdate created_at by 120s and verify reconcile_run STILL sees it as running!
        update_meta(rdir, {"created_at": time.time() - 120.0})
        rec_meta, rec_receipt = reconcile_run(rdir)
        observed_state["reconciled_state"] = rec_meta.get("state")
        observed_state["reconciled_receipt"] = rec_receipt
        return real_exec(rdir, **kwargs)

    monkeypatch.setattr("dcp.cli.agent_cli.execute_run_dir", spy_exec)
    repo = _init_git_repo(tmp_path / "repo")
    rc = cli_main([
        "agent", "call", "--harness", "antigravity", "--isolation", "worktree",
        "--workdir", str(repo), "--prompt", "create untracked files",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert observed_state["pid"] == os.getpid()
    assert observed_state["reconciled_state"] == "running"
    assert observed_state["reconciled_receipt"] is None

    # 2. Untracked new files appear in diff_stat and diff.patch!
    wt = out["worktree"]
    assert wt["has_changes"] is True and wt["dirty"] is True
    assert "new_dir/created.txt" in wt["changed_files"]
    assert "empty.txt" in wt["changed_files"]
    assert "created.txt" in wt["diff_stat"]
    assert wt["diff_file"] and Path(wt["diff_file"]).is_file()
    patch_text = Path(wt["diff_file"]).read_text(encoding="utf-8")
    assert "+hello untracked" in patch_text
    assert "empty.txt" in patch_text

    # 3. finalize_run terminal protection: cannot overwrite succeeded with orphaned/cancelled empty receipt.
    rdir = Path(out["artifacts"]["run_dir"])
    for bad_state in ("orphaned", "cancelled"):
        preserved = finalize_run(rdir, {"ok": False, "state": bad_state, "response": "", "error": bad_state})
        assert preserved["state"] == "succeeded"
        assert preserved["response"] == "done"
        assert read_meta(rdir)["state"] == "succeeded"
        assert read_receipt(rdir)["state"] == "succeeded"


def test_runs_h_gc_protects_retained_child_workdir_and_empty_paths(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    old_ts = time.time() - 48 * 3600
    recent_ts = time.time() - 60

    parent_id, parent_dir, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "m",
            "isolation": "scratch",
            "workdir": str(root / "r-aaaa0001" / "scratch"),
            "owns_workdir": True,
            "state": "succeeded",
            "finished_at": old_ts,
        },
        root=root,
    )
    scratch = parent_dir / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    update_meta(parent_dir, {"workdir": str(scratch), "finished_at": old_ts, "state": "succeeded"})
    # Child run references parent's scratch dir and is STILL within retention window!
    child_id, child_dir, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "m",
            "isolation": "scratch",
            "workdir": str(scratch),
            "owns_workdir": False,
            "parent_run_id": parent_id,
            "state": "succeeded",
            "finished_at": recent_ts,
        },
        root=root,
    )
    # Malformed empty workdir/repo_root must NOT resolve to Path(".")!
    empty_id, empty_dir, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "m",
            "isolation": "worktree",
            "workdir": "",
            "repo_root": "",
            "owns_workdir": True,
            "state": "failed",
            "finished_at": old_ts,
        },
        root=root,
    )
    update_meta(empty_dir, {"finished_at": old_ts})

    res = gc_runs(root=root, older_than_hours=24.0)
    assert any(s["run_id"] == parent_id and s["reason"] == "workdir_in_use_by_retained_run" for s in res["skipped"])
    assert any(s["run_id"] == child_id and s["reason"] == "within_retention_window" for s in res["skipped"])
    assert scratch.is_dir()
    # Empty workdir/repo_root run removed safely without touching cwd.
    assert any(r["run_id"] == empty_id for r in res["removed"])
    assert Path.cwd().is_dir()


def test_runs_h_cancel_single_pid_escalates_to_sigkill(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    ready = tmp_path / "ready"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(ready)!r}).write_text('ok'); time.sleep(30)",
        ],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.is_file()
        rid, _, _ = create_run_record(
            meta={
                "harness": "antigravity",
                "model": "m",
                "isolation": "none",
                "workdir": str(tmp_path),
                "pid": proc.pid,
                "pgid": None,
            },
            root=root,
        )
        res = cancel_run(rid, root=root, grace_sec=0.15)
        assert res["state"] == "cancelled"
        assert res["signaled"] is True
        assert res["force_killed"] is True
        proc.wait(timeout=3.0)
        assert proc.returncode == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_fallback_updates_meta_clears_cross_harness_session_and_aborts_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_caller_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    fail_bin = tmp_path / "fail-agy"
    fail_bin.write_text(f"#!{sys.executable}\nimport sys; sys.stderr.write('quota exceeded\\n'); sys.exit(1)\n")
    fail_bin.chmod(0o700)
    ok_codex = tmp_path / "ok-codex"
    ok_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-fb-1'}))\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(args)}}))\n",
        encoding="utf-8",
    )
    ok_codex.chmod(0o700)
    cfg.write_text(
        f'[harnesses.antigravity]\nbinary = "{fail_bin}"\n'
        f'[harnesses.codex]\nbinary = "{ok_codex}"\n',
        encoding="utf-8",
    )

    _, rdir, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "gemini-4-neon-high",
            "effort": "high",
            "isolation": "none",
            "workdir": str(tmp_path),
            "permission": {"effective": "workspace_dev", "ceiling": "workspace_dev"},
        },
        request_spec={
            "prompt": "do work",
            "allow_fallback": True,
            "fallbacks": ["codex:gpt-6.2-astra@medium"],
            "resume_session_id": "agy-only-session-99",
        },
    )
    receipt = execute_run_dir(rdir)
    assert receipt["ok"] is True
    assert receipt["harness"] == "codex"
    assert receipt["model"] == "gpt-6.2-astra"
    assert receipt["effort"] == "medium"
    # Cross-harness fallback must NOT forward agy-only-session-99 to codex!
    codex_args = json.loads(receipt["response"])
    assert "agy-only-session-99" not in codex_args
    assert "resume" not in codex_args
    # meta.json synced to fallback executor!
    meta = read_meta(rdir)
    assert meta["harness"] == "codex"
    assert meta["model"] == "gpt-6.2-astra"
    assert meta["effort"] == "medium"

    # Pre-cancelled run aborts immediately without launching subprocess!
    marker = tmp_path / "must_not_run"
    touch_bin = tmp_path / "touch-bin"
    touch_bin.write_text(f"#!{sys.executable}\nimport pathlib; pathlib.Path({str(marker)!r}).write_text('ran')\n")
    touch_bin.chmod(0o700)
    cfg.write_text(f'[harnesses.antigravity]\nbinary = "{touch_bin}"\n', encoding="utf-8")
    _, cdir, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "gemini-4-neon-high",
            "isolation": "none",
            "workdir": str(tmp_path),
            "state": "cancelled",
            "permission": {"effective": "workspace_dev", "ceiling": "workspace_dev"},
        },
        request_spec={"prompt": "never"},
    )
    c_receipt = execute_run_dir(cdir)
    assert c_receipt["state"] == "cancelled"
    assert not marker.exists()


def test_agent_cli_resume_target_conflict_worktree_rollback_and_batch_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_caller_envs(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))
    ok_bin = tmp_path / "ok-bin"
    ok_bin.write_text(
        f"#!{sys.executable}\n"
        "import json; print(json.dumps({'conversation_id': 'c-1', 'status': 'SUCCESS', 'response': 'ok', 'denied_actions': []}))\n"
    )
    ok_bin.chmod(0o700)
    cfg.write_text(
        f'[harnesses.antigravity]\nbinary = "{ok_bin}"\n[harnesses.codex]\nbinary = "{ok_bin}"\n',
        encoding="utf-8",
    )

    # 1. --resume with conflicting --target harness is rejected.
    rc = cli_main(["agent", "call", "--harness", "antigravity", "--workdir", str(tmp_path), "--prompt", "hi"])
    assert rc == 0
    rid = json.loads(capsys.readouterr().out)["run_id"]
    rc = cli_main([
        "agent", "call", "--resume", rid, "--target", "codex:gpt-6.2-astra", "--prompt", "next",
    ])
    assert rc == 1
    assert "conflicts with resumed run" in json.loads(capsys.readouterr().err)["message"]

    # 2. Rollback worktree & branch if spawn_background_worker fails.
    repo = _init_git_repo(tmp_path / "repo")
    monkeypatch.setattr(
        "dcp.cli.agent_cli.spawn_background_worker",
        lambda _rdir: (_ for _ in ()).throw(ValidationError("simulated spawn failure")),
    )
    rc = cli_main([
        "agent", "call", "--harness", "antigravity", "--isolation", "worktree", "--bg",
        "--workdir", str(repo), "--prompt", "hi",
    ])
    assert rc == 1
    capsys.readouterr()
    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list", "dcp-agent/*"], capture_output=True, text=True).stdout
    assert branches.strip() == ""
    wt_list = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True).stdout
    assert "agent-runs" not in wt_list

    # 3. Batch validation rejects null max_response_chars/max_depth and invalid timeout.
    for bad_item in (
        {"model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path), "max_response_chars": None},
        {"model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path), "max_depth": None},
        {"model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path), "timeout": 0},
        {"model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path), "timeout": True},
    ):
        spec_p = tmp_path / "bad_batch.json"
        spec_p.write_text(json.dumps([bad_item]), encoding="utf-8")
        assert cli_main(["agent", "batch", "--spec", str(spec_p)]) == 1
        assert json.loads(capsys.readouterr().err)["code"] == "validation_error"

    # 4. Batch catches slot exception into failure receipt and triggers --fail-fast cancel_event!
    monkeypatch.setattr(
        "dcp.cli.agent_cli._create_prepared_run",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("disk full")),
    )
    spec_ok = tmp_path / "ff_exc.json"
    spec_ok.write_text(
        json.dumps([
            {"id": "slot1", "model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path)},
            {"id": "slot2", "model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(tmp_path)},
        ]),
        encoding="utf-8",
    )
    rc = cli_main(["agent", "batch", "--spec", str(spec_ok), "--max-concurrent", "1", "--fail-fast"])
    assert rc == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["failed"] == 1 and summary["cancelled"] == 1
    assert summary["runs"][0]["error_code"] == "batch_slot_exception"
    assert summary["runs"][1]["error_code"] == "fail_fast_skipped"


# ---------------------------------------------------------------------------
# 3. Harnesses, Headless, Codex, ACP, HTTP & Registry (CTX-C1, Codex-H, Headless-H, M)
# ---------------------------------------------------------------------------


def test_ctx_c1_agy_review_style_prompt_scoped_to_acceptance_only(tmp_path: Path) -> None:
    harness = AgyReviewerHarness()
    schema = {"type": "object", "required": ["answer"]}
    base_profile = SimpleNamespace(model="gemini-4-neon-high", effort="high", binary="/bin/agy", timeout_sec=60)

    # Generic structured call (agent call / compound distill / coord consume) MUST NOT get review style prompt.
    inv_generic = harness.prepare_invocation(
        base_profile,
        prompt="Summarize this dataset.",
        schema=schema,
        workdir=tmp_path,
        temp_dir=tmp_path,
        schema_path=tmp_path / "s.json",
        output_file=tmp_path / "o.json",
    )
    assert "<communication_style>" not in inv_generic.argv[-1]
    assert inv_generic.argv[-1] == "Summarize this dataset."

    # Explicit include_review_style=True OR <tasks_under_review> DOES include AGY_REVIEW_STYLE_PROMPT.
    review_profile = SimpleNamespace(**vars(base_profile), include_review_style=True)
    inv_flag = harness.prepare_invocation(
        review_profile,
        prompt="audit",
        schema=schema,
        workdir=tmp_path,
        temp_dir=tmp_path,
        schema_path=tmp_path / "s.json",
        output_file=tmp_path / "o.json",
    )
    assert AGY_REVIEW_STYLE_PROMPT in inv_flag.argv[-1]

    inv_tag = harness.prepare_invocation(
        base_profile,
        prompt="<tasks_under_review>\nT-1\n</tasks_under_review>",
        schema=schema,
        workdir=tmp_path,
        temp_dir=tmp_path,
        schema_path=tmp_path / "s.json",
        output_file=tmp_path / "o.json",
    )
    assert AGY_REVIEW_STYLE_PROMPT in inv_tag.argv[-1]


def test_codex_h_skip_git_repo_check_and_claude_sandbox_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    non_git = tmp_path / "scratch"
    non_git.mkdir()
    git_repo = _init_git_repo(tmp_path / "repo")
    profile = SimpleNamespace(model="gpt-6.2-astra", effort="", binary="/bin/codex", timeout_sec=30, force_sandbox=False)

    for full in (False, True):
        inv_non_git = WorkspaceInvocation(PRESETS["codex"], full=full).prepare_invocation(
            profile, prompt="hi", schema=None, workdir=non_git, schema_path=tmp_path / "s", output_file=tmp_path / "o", temp_dir=tmp_path
        )
        assert "--skip-git-repo-check" in inv_non_git.argv
        inv_git = WorkspaceInvocation(PRESETS["codex"], full=full).prepare_invocation(
            profile, prompt="hi", schema=None, workdir=git_repo, schema_path=tmp_path / "s", output_file=tmp_path / "o", temp_dir=tmp_path
        )
        assert "--skip-git-repo-check" not in inv_git.argv

    # Claude workspace_full + --sandbox downgrades bypassPermissions -> acceptEdits.
    claude_prof = SimpleNamespace(model="sonnet", effort="", binary="/bin/claude", timeout_sec=30, force_sandbox=True)
    inv_claude = WorkspaceInvocation(PRESETS["claude-code"], full=True).prepare_invocation(
        claude_prof, prompt="hi", schema=None, workdir=non_git, schema_path=tmp_path / "s", output_file=tmp_path / "o", temp_dir=tmp_path
    )
    assert "bypassPermissions" not in inv_claude.argv
    assert "acceptEdits" in inv_claude.argv and "--allowedTools" in inv_claude.argv

    # CodexAdapter.deliver_wake(allow_headless_resume=True) passes --skip-git-repo-check.
    recorded: list[list[str]] = []
    monkeypatch.setattr(builtins, "resolve_codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(builtins, "_writer_idle", lambda _t: True)
    monkeypatch.setattr(codex_coord, "hook_route", lambda *_a, **_kw: None)
    monkeypatch.setattr(coord_state, "record_relay_delivery", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        builtins,
        "_invoke",
        lambda argv, _t, **_kw: (recorded.append(argv), (builtins.WakeAttemptResult("wake_enqueued", "ok"), '{"type":"turn.started"}\n'))[1],
    )
    thread = "01944000-0000-7000-8000-000000000011"
    ref = MessageWakeRef("demo", "m-1", "T-1", "codex", thread)
    res = builtins.CodexAdapter().deliver_wake(thread, ref, allow_headless_resume=True)
    assert res.outcome == "turn_started"
    assert "--skip-git-repo-check" in recorded[0]


def test_headless_h_nonzero_normalization_http_cancel_timeout_override_and_run_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Non-zero exit still extracts denied_actions, tool_permission_denied, and session_id.
    agy_fail = tmp_path / "agy-fail"
    agy_fail.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stderr.write('permission refused\\n')\n"
        "print(json.dumps({'conversation_id': 'conv-err', 'status': 'SUCCESS', 'response': '', "
        "'denied_actions': [{'action': 'command', 'display_name': 'Bash'}]}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    agy_fail.chmod(0o700)
    runner = HeadlessRunner(AgyReviewerHarness(), name="antigravity", binary=str(agy_fail))
    res = runner.run(permission="readonly", prompt="hi", workdir=tmp_path)
    assert res["ok"] is False and res["returncode"] == 1
    assert res["session_id"] == "conv-err"
    assert res["error_code"] == "tool_permission_denied"
    assert res["denied_actions"] == [{"action": "command", "display_name": "Bash"}]
    assert "permission refused" in res["error"]

    # 2. HTTPReviewer respects pre-set cancel_event and explicit timeout_sec override.
    http_calls: list[float] = []
    reply_bytes = json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()
    monkeypatch.setattr(
        request,
        "build_opener",
        lambda *_: SimpleNamespace(open=lambda req, *, timeout: (http_calls.append(timeout), io.BytesIO(reply_bytes))[1]),
    )
    http_runner = HeadlessRunner(
        HTTPReviewer("http_llm", {"wire_format": "openai", "api_base": "https://mock.invalid/v1", "model": "m1", "timeout_sec": 15}),
        name="http_llm",
    )
    ev = threading.Event()
    ev.set()
    cancelled = http_runner.run(permission="readonly", prompt="hi", workdir=tmp_path, cancel_event=ev)
    assert cancelled["cancelled"] is True and http_calls == []

    ok_override = http_runner.run(permission="readonly", prompt="hi", workdir=tmp_path, timeout_sec=75)
    assert ok_override["ok"] is True and http_calls == [75]

    # 3. _RunDefaults does not let None overwrite default model.
    seen_opts: list[dict] = []
    wrapped = _RunDefaults(
        SimpleNamespace(run=lambda **kw: (seen_opts.append(kw), {"ok": True})[1]),
        {"model": "default-model", "timeout_sec": 90},
        ceiling="workspace_dev",
    )
    wrapped.run(permission="readonly", model=None, timeout_sec=None, prompt="hi")
    assert seen_opts[0]["model"] == "default-model"
    assert seen_opts[0]["timeout_sec"] == 90


def test_acp_m_reap_preserves_external_sigkill_force_sandbox_denied_actions_and_dry_run_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _reap does NOT zero out external SIGKILL (-9) when leader already died before _reap signaled it.
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, signal, subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
            "os.kill(os.getpid(), signal.SIGKILL)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc.wait(timeout=5.0)
    assert proc.returncode == -signal.SIGKILL
    rc = _reap(proc)
    assert rc == -signal.SIGKILL

    # 2. ACP dry_run filters env_keys properly, and force_sandbox tightens workspace_full to workspace_dev.
    monkeypatch.setenv("DCP_TOKEN", "secret-tok")
    monkeypatch.setenv("SAFE_ACP_VAR", "ok")
    script = tmp_path / "mock_acp.py"
    script.write_text(
        "import json, sys\n"
        "def send(p): sys.stdout.write(json.dumps({'jsonrpc': '2.0', **p}) + '\\n'); sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "  m = json.loads(raw); meth = m.get('method'); mid = m.get('id')\n"
        "  if meth == 'initialize': send({'id': mid, 'result': {'protocolVersion': 1}})\n"
        "  elif meth == 'session/new': send({'id': mid, 'result': {'sessionId': 's1'}})\n"
        "  elif meth == 'session/prompt':\n"
        "    send({'id': 'p1', 'method': 'session/request_permission', 'params': {'sessionId': 's1', "
        "'toolCall': {'kind': 'execute', 'rawInput': {'command': 'uvicorn app:main'}}, "
        "'options': [{'optionId': 'a', 'kind': 'allow_once'}, {'optionId': 'd', 'kind': 'reject_once'}]}})\n"
        "    resp = json.loads(sys.stdin.readline())\n"
        "    send({'method': 'session/update', 'params': {'sessionId': 's1', 'update': "
        "{'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': json.dumps(resp['result']['outcome'])}}}})\n"
        "    send({'id': mid, 'result': {'stopReason': 'end_turn'}})\n",
        encoding="utf-8",
    )
    acp_runner = ACPHeadlessRunner(
        {"acp_cmd": [sys.executable, str(script), "{mode}"], "env_allowlist": ["DCP_TOKEN", "SAFE_ACP_VAR"]},
        name="acp_test",
        max_permission="workspace_full",
    )
    dry = acp_runner.run(
        permission="workspace_full", force_sandbox=True, prompt="hi", workdir=tmp_path,
        disable_dcp_config=True, extra_env={"DCP_CALL_DEPTH": "1"}, dry_run=True,
    )
    assert "DCP_TOKEN" not in dry["env_keys"]
    assert "SAFE_ACP_VAR" in dry["env_keys"]
    assert "DCP_CONFIG" in dry["env_keys"] and "DCP_CALL_DEPTH" in dry["env_keys"]
    assert dry["argv"][-1] == "workspace_dev"

    live = acp_runner.run(permission="workspace_full", force_sandbox=True, prompt="hi", workdir=tmp_path)
    assert live["ok"] is True
    assert json.loads(live["payload"]) == {"outcome": "selected", "optionId": "d"}
    assert live["denied_actions"] == [{"action": "execute", "reason_code": "destructive_command_denied"}]


# ---------------------------------------------------------------------------
# 4. Hooks, Coordination Relay, Rollout & Guard Session
# ---------------------------------------------------------------------------


def test_hooks_h_and_hook_files_h_update_session_start_and_allow_symlinked_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. SessionStart command updates even when entry already exists (alongside legacy matcher upgrade).
    hooks_path = tmp_path / "codex" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(
        json.dumps({
            "hooks": {
                "SessionStart": [{
                    "matcher": "startup|resume|clear",
                    "hooks": [{"type": "command", "command": "/old/dcp hook session-start --host codex", "timeout": 5}],
                }]
            }
        }),
        encoding="utf-8",
    )
    host_hooks = HostHooks("codex", "codex", builtins.CodexAdapter())
    res = host_hooks.configure(hooks_path, {"session-start": "/new/dcp hook session-start --host codex"})
    assert res["changed"] is True
    updated = json.loads(hooks_path.read_text())["hooks"]["SessionStart"][0]
    assert updated["matcher"] == SESSION_START_MATCHER
    assert updated["hooks"][0]["command"] == "/new/dcp hook session-start --host codex"

    # 2. Symlinked host config parent directory (Stow/Nix dotfiles) works for cache=False.
    real_dir = tmp_path / "dotfiles" / "claude"
    real_dir.mkdir(parents=True)
    link_dir = tmp_path / "home_claude"
    link_dir.symlink_to(real_dir)
    settings_file = link_dir / "settings.json"
    assert _update_config(settings_file, lambda d: d.setdefault("ok", True) is True) is True
    assert _inspect_json(settings_file) == {"ok": True}

    # 3. read_observed_permission works with home != Path.home() and catches ValueError.
    other_home = tmp_path / "other_home"
    perm_dir = other_home / ".local/state/dcp/coord-permission"
    perm_dir.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(tmp_path / "different_home"))
    (tmp_path / "different_home").mkdir()
    fname = codex_coord.cache_name("", "claude-code", "sess-x")
    fpath = perm_dir / fname
    fpath.write_text(json.dumps({"permission_mode": "plan"}), encoding="utf-8")
    fpath.chmod(0o600)
    assert runtime.read_observed_permission("claude-code", "sess-x", home=other_home) == {"permission_mode": "plan"}
    fpath.write_text("{corrupt", encoding="utf-8")
    assert runtime.read_observed_permission("claude-code", "sess-x", home=other_home) is None

    # 4. runtime_session supports conversationId for Antigravity SubagentStart/SubagentStop.
    agy_uuid = "11111111-2222-4333-8444-555555555555"
    agy_adapter = SimpleNamespace(identity=builtins.AntigravityAdapter())
    assert runtime.runtime_session(agy_adapter, "SubagentStart", {"conversationId": agy_uuid}) == agy_uuid


def test_coord_h_watermark_requeue_dirty_aba_skipped_project_and_sidecar_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    thread = "11111111-2222-4333-8444-555555555555"
    origin = "https://core.example.test"

    # 1. state["pre"] does not swallow tentative "relay" m1 when emitting later m2; clear_relay_delivery lets m1 deliver!
    adapter = HarnessRegistry().resolve("antigravity")
    m1 = {"seq": 10, "message_id": "m1", "project_id": "demo", "target_harness": "antigravity", "target_owner_thread": thread, "target_task_id": "T-1", "kind": "request", "state": "pending"}
    m2 = {"seq": 11, "message_id": "m2", "project_id": "demo", "target_harness": "antigravity", "target_owner_thread": thread, "target_task_id": "T-1", "kind": "request", "state": "pending"}
    coord_state.record_relay_delivery("demo", "antigravity", thread, "m1")
    out1 = coord_relay._next_notice(adapter, "PreInvocation", {}, thread, "demo", [m1, m2])
    assert "m2" in json.dumps(out1) and "m1" not in json.dumps(out1)
    assert coord_relay._next_notice(adapter, "PreInvocation", {}, thread, "demo", [m1, m2]) == {}
    assert coord_state.clear_relay_delivery("demo", "antigravity", thread, "m1") is True
    out2 = coord_relay._next_notice(adapter, "PreInvocation", {}, thread, "demo", [m1, m2])
    assert "m1" in json.dumps(out2)
    assert coord_relay._next_notice(adapter, "PreInvocation", {}, thread, "demo", [m1, m2]) == {}

    # 2. Monotonic dirty version prevents ABA race!
    v1 = coord_state.mark_session_dirty(origin, "antigravity", thread, "demo")
    assert coord_state.clear_session_dirty(origin, "antigravity", thread, v1) is True
    assert coord_state.read_session_dirty(origin, "antigravity", thread)[0] == 0
    v2 = coord_state.mark_session_dirty(origin, "antigravity", thread, "demo")
    assert v2 > v1
    # Stale clear with v1 MUST fail and leave v2 dirty!
    assert coord_state.clear_session_dirty(origin, "antigravity", thread, v1) is False
    assert coord_state.read_session_dirty(origin, "antigravity", thread)[0] == v2

    # 3. Hook with --project demo must NOT clear dirty marker for unpolled project "other"!
    coord_state.clear_session_dirty(origin, "antigravity", thread, v2)
    coord_state.touch_relay_heartbeat(origin, relay_id="r1", poll_seconds=3.0)
    v_other = coord_state.mark_session_dirty(origin, "antigravity", thread, "other")
    monkeypatch.setattr(coord_relay, "_fetch_inbox", lambda *a: ("demo", []))
    rc = coord_relay.run_coord_watch_cli(
        ["--host", "antigravity", "--core-url", origin, "--project", "demo"],
        stdin_text=json.dumps({"hookEventName": "PreInvocation", "conversationId": thread}),
    )
    assert rc == 0
    capsys.readouterr()
    assert coord_state.read_session_dirty(origin, "antigravity", thread)[0] == v_other

    # 4. coord_service handles {"sidecars": null} safely for install, uninstall, and doctor.
    cfg_path = tmp_path / ".gemini/config/config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('{"sidecars": null}\n', encoding="utf-8")
    diag_before = coord_relay.diagnose_local_coord(agy_config_path=cfg_path)
    assert diag_before["sidecar"]["enabled"] is False
    res = setup_antigravity_sidecar(dcp_bin="/usr/local/bin/dcp", config_path=cfg_path)
    assert res["enabled"] is True
    assert json.loads(cfg_path.read_text())["sidecars"]["dcp-coord-relay"]["enabled"] is True
    cfg_path.write_text('{"sidecars": null}\n', encoding="utf-8")
    uninstall_res = install_service(backend="antigravity-sidecar", uninstall=True, dcp_bin="/usr/local/bin/dcp")
    assert uninstall_res["uninstall"] is True


def test_coord_consumer_passes_env_isolation_and_backs_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("DCP_TOKEN", "secret-consumer-token")
    captured: list[dict] = []

    class FakeClient:
        token = "client-secret"
        token_env = "DCP_TOKEN"

        def request(self, method, path, payload=None):
            if path.endswith("/consume-claim"):
                return {"message": {"message_id": "m1", "kind": "request", "body": "hi"}, "consumer_token": "tok"}
            return {"message": {"message_id": "r1"}}

    class FakeRunner:
        model = "m1"

        def run(self, **kw):
            captured.append(kw)
            return {"ok": False}

    reg = SimpleNamespace(resolve=lambda _: SimpleNamespace(name="peer", family="other", headless_run=FakeRunner()))
    consumer = HeadlessMessageConsumer(FakeClient(), "demo", "peer", registry=reg, workdir=tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr("dcp.cli.coord_consumer.time.sleep", sleeps.append)
    consumer.run_loop(poll_seconds=1.0, max_iterations=3)
    assert captured[0]["disable_dcp_config"] is True
    assert {"secret-consumer-token", "client-secret"} <= set(captured[0]["strip_env_values"])
    assert sleeps == [1.0, 2.0]
    capsys.readouterr()


def test_rollout_m_large_tail_line_segment_isolation_mtime_floor_and_agy_observe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    thread = "01944000-0000-7000-8000-000000000055"

    # 1. _new_steps expands window when final line > 256 KiB.
    big_log = tmp_path / "big.jsonl"
    big_payload = "A" * (300 * 1024)
    big_log.write_text(
        json.dumps({"timestamp": 10, "payload": {"type": "old"}}) + "\n"
        + json.dumps({"timestamp": 200, "payload": {"type": "task_started", "blob": big_payload}}) + "\n",
        encoding="utf-8",
    )
    steps = list(builtins._new_steps(big_log, 100))
    assert len(steps) == 1 and steps[0][0]["payload"]["type"] == "task_started"

    # 2. active_turn checks ONLY newest active segment and does NOT fall back to older rotated segment.
    old_seg = tmp_path / "old.jsonl"
    old_seg.write_text(json.dumps({"timestamp": 100, "payload": {"type": "task_started"}}) + "\n")
    new_seg = tmp_path / "new.jsonl"
    new_seg.write_text(json.dumps({"timestamp": 200, "payload": {"type": "turn_context"}}) + "\n")
    assert codex_coord.active_turn(tmp_path / ".codex", thread, lambda _t: iter([new_seg, old_seg]), builtins._new_steps) is False

    # 3. _session_files aligns mtime comparison to math.floor(after_ts).
    now_sec = int(time.time())
    day_dir = tmp_path / ".codex" / "sessions" / datetime.fromtimestamp(now_sec).strftime("%Y/%m/%d")
    day_dir.mkdir(parents=True)
    rollout = day_dir / f"rollout-{thread}.jsonl"
    rollout.write_text(json.dumps({"timestamp": now_sec, "payload": {"type": "task_started"}}) + "\n")
    os.utime(rollout, (now_sec, now_sec))
    found = list(builtins._session_files(thread, after_ts=now_sec + 0.85))
    assert rollout in found

    # 4. Antigravity observe_turn_started avoids prefix collision (msg-1 vs msg-10) and unrelated turn PLANNER_RESPONSE.
    agy_log = tmp_path / ".gemini/antigravity/brain" / thread / ".system_generated/logs/transcript.jsonl"
    agy_log.parent.mkdir(parents=True)
    agy_log.write_text(
        json.dumps({"created_at": 102, "type": "SYSTEM_MESSAGE", "content": "dcp msg read --project demo --id msg-10 --ack"}) + "\n"
        + json.dumps({"created_at": 103, "type": "PLANNER_RESPONSE"}) + "\n",
        encoding="utf-8",
    )
    agy = builtins.AntigravityAdapter()
    assert agy.observe_turn_started(thread, after_ts=100, msg_id="msg-1") is False
    assert agy.observe_turn_started(thread, after_ts=100, msg_id="msg-10") is True


def test_guard_session_fixes_dynamic_fence_author_model_event_subagent_jsonl_epoch_and_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    # 1. Dynamic backtick fence + --author-model <MODEL> in build_session_start_message.
    agents_with_fence = "# Rules\n```bash\necho hi\n```\n"
    msg = guard_session.build_session_start_message(
        [{
            "project_id": "demo",
            "canonical_ref": "origin/main",
            "mirror_repo_path": str(tmp_path / "no-mirror"),
            "root": str(tmp_path / "wt"),
            "missing_files": [],
            "stale_files": ["AGENTS.md"],
            "broken_git": False,
            "behind_count": 5,
            "behind_warn_commits": 20,
            "ws_head": "1234567890",
        }],
        {"demo": ("abcdef1234", {"AGENTS.md": (agents_with_fence.encode("utf-8"), "sha")})},
    )
    assert msg is not None
    assert "````markdown\n" in msg and "\n````" in msg
    assert "--worktree --author-model <MODEL>" in msg

    # 2. resolve_session_guard_key supports both agent_id and subagent_id.
    assert guard_session.resolve_session_guard_key({"session_id": "s1", "agent_id": "a1"}) == "s1__sub_a1"
    assert guard_session.resolve_session_guard_key({"session_id": "s1", "subagent_id": "sub1"}) == "s1__sub_sub1"

    # 3. scan_transcript_for_compaction parses top-level JSONL type and ignores code string literals.
    tr = tmp_path / "transcript.jsonl"
    tr.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    found0, off0 = guard_session.scan_transcript_for_compaction(str(tr), None)
    assert found0 is False and off0 is not None
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "response_item", "text": 'check `"type":"compacted"` literal'}) + "\n")
    found1, off1 = guard_session.scan_transcript_for_compaction(str(tr), off0)
    assert found1 is False
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "context_compacted", "payload": {}}) + "\n")
    found2, _ = guard_session.scan_transcript_for_compaction(str(tr), off1)
    assert found2 is True

    # 4. Dirty-mirror stall uses primary mirror real state, ignores worktree behind_count,
    #    checks mirror cleanliness, and survives transient fetch_failed!
    mirror = _init_git_repo(tmp_path / "primary-mirror")
    (mirror / "dirty.tmp").write_text("wip\n", encoding="utf-8")
    for _ in range(guard_session.DEFAULT_DIRTY_STALL_WARN_SKIPS):
        guard_session.record_mirror_sync_status("proj", "skipped_dirty")
    # Transient fetch_failed overwrites status while preserving skip streak!
    guard_session.record_mirror_sync_status("proj", "fetch_failed")
    wt_finding = [{
        "project_id": "proj",
        "canonical_ref": "origin/main",
        "mirror_repo_path": str(mirror),
        "root": str(tmp_path / "separate-worktree"),
        "missing_files": [],
        "stale_files": [],
        "broken_git": False,
        "behind_count": 99,
        "behind_warn_commits": 20,
        "ws_head": "1234567890",
    }]
    msg_stalled = guard_session.build_session_start_message(wt_finding, {"proj": ("abcdef1234", {})})
    assert msg_stalled is not None and "同步卡滞" in msg_stalled
    # Worktree's behind_count (99) MUST NOT be attributed to the primary mirror!
    dirty_line = next(line for line in msg_stalled.splitlines() if "同步卡滞" in line)
    assert "落后 99 个提交" not in dirty_line

    # Cleaning the mirror immediately suppresses the stall alert even before next mirror-sync!
    (mirror / "dirty.tmp").unlink()
    msg_clean = guard_session.build_session_start_message(wt_finding, {"proj": ("abcdef1234", {})})
    assert msg_clean is None or "同步卡滞" not in msg_clean

    # 5. evaluate_guard_watch passes event_name (UserPromptSubmit) and preserves concurrent PostCompact epoch.
    guard_session.record_session_guard_injection(
        {"hook_event_name": "SessionStart", "session_id": "sess-race"},
        fingerprint="fp-old",
        now=1000.0,
    )

    def inspect_with_concurrent_compact(payload, **kwargs):
        # Simulate PostCompact arriving concurrently while inspect_workspace_freshness is running!
        guard_session.record_post_compact({"session_id": "sess-race"}, now=1001.0)
        return (
            [{
                "project_id": "demo",
                "canonical_ref": "origin/main",
                "mirror_repo_path": str(tmp_path / "no-mirror"),
                "root": str(tmp_path / "wt"),
                "missing_files": [],
                "stale_files": ["AGENTS.md"],
                "broken_git": False,
                "behind_count": 0,
                "behind_warn_commits": 20,
                "ws_head": "1234567890",
            }],
            {"demo": ("abcdef1234", {"AGENTS.md": (b"# new\n", "sha-new")})},
        )

    monkeypatch.setattr("dcp.cli.workspace_guard.inspect_workspace_freshness", inspect_with_concurrent_compact)
    # Payload omits hook_event_name -> evaluate_guard_watch resolves default UserPromptSubmit
    # and MUST NOT be throttled despite 15s cache_seconds at now=1001.0!
    out_race = guard_session.evaluate_guard_watch(
        {"session_id": "sess-race", "cwd": str(tmp_path)},
        host="codex",
        cache_seconds=15.0,
        now=1001.0,
    )
    assert out_race and out_race["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    # Concurrent PostCompact bumped compact_epoch to 1; injected_compact_epoch MUST still be 0 (not swallowed)!
    state_after = guard_session._read_json_dict(guard_session._session_path("sess-race"))
    assert state_after["compact_epoch"] == 1
    assert state_after["injected_compact_epoch"] == 0


def test_guard_watch_cli_malformed_json_fails_open_even_with_modified_agents_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dcp.cli.workspace_guard import register_local_mirror
    from test_workspace_guard import _git, _init_canonical_and_mirror

    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "proj", agents_content="# AGENTS canonical\n")
    register_local_mirror("proj", mirror, registry_path=mirrors_file)

    wt = tmp_path / "wt-modified-agents"
    _git(mirror, "worktree", "add", "--detach", str(wt), "HEAD")
    (wt / "AGENTS.md").write_text("# AGENTS locally modified\n", encoding="utf-8")
    monkeypatch.chdir(wt)

    # Confirm valid empty stdin in this modified-AGENTS.md worktree DOES produce a freshness alert.
    assert guard_session.run_guard_watch_cli(
        ["--host", "codex", "--mirrors-file", str(mirrors_file)],
        stdin_text="",
    ) == 0
    empty_out = json.loads(capsys.readouterr().out)
    assert "AGENTS.md" in json.dumps(empty_out, ensure_ascii=False)

    # Malformed or non-dict JSON MUST fail open with `{}` without falling back to os.getcwd().
    for bad in ("{bad json", "[]", '"scalar"'):
        assert guard_session.run_guard_watch_cli(
            ["--host", "codex", "--mirrors-file", str(mirrors_file)],
            stdin_text=bad,
        ) == 0
        assert json.loads(capsys.readouterr().out) == {}
        assert guard_session.run_post_compact_cli(["--host", "codex"], stdin_text=bad) == 0
        assert json.loads(capsys.readouterr().out) == {}

