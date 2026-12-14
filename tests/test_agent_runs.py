"""Tests for `dcp agent` Run lifecycle: isolation, --bg, wait, runs, --resume, cancel, gc, batch."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from dcp.cli import main
from dcp.harnesses.runs import create_run_record, run_dir_for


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
def run_env(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))
    cfg = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(cfg))

    mock_bin = tmp_path / "mock-agent"
    mock_bin.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
prompt = args[-1] if args else ""
cwd = Path.cwd()

if prompt.startswith("SLEEP:"):
    sec = float(prompt.split(":", 1)[1].split()[0])
    # Spawn a grandchild sleeper and record its pid when requested.
    if "GRANDCHILD=" in prompt:
        pid_file = Path(prompt.split("GRANDCHILD=", 1)[1].split()[0])
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pid_file.write_text(str(child.pid), encoding="utf-8")
    time.sleep(sec)
    print(json.dumps({"conversation_id": "sess-sleep", "status": "SUCCESS", "response": f"slept {sec}", "denied_actions": []}))
    sys.exit(0)

if prompt.startswith("FAIL:"):
    time.sleep(0.05)
    sys.stderr.write("intentional failure\\n")
    sys.exit(1)

if prompt.startswith("LONG:"):
    size = int(prompt.split(":", 1)[1])
    print(json.dumps({"conversation_id": "sess-long", "status": "SUCCESS", "response": "X" * size, "denied_actions": []}))
    sys.exit(0)

if prompt.startswith("WRITE_FILE:"):
    name, _, body = prompt.split(":", 2)
    (cwd / body.split("=", 1)[0]).write_text(body.split("=", 1)[1], encoding="utf-8")
    print(json.dumps({"conversation_id": "sess-wt-1", "status": "SUCCESS", "response": "wrote file", "denied_actions": []}))
    sys.exit(0)

if prompt.startswith("CHECK_FILE:"):
    fname = prompt.split(":", 1)[1]
    exists = (cwd / fname).is_file()
    conv = args[args.index("--conversation") + 1] if "--conversation" in args else None
    print(json.dumps({
        "conversation_id": conv or "sess-new",
        "status": "SUCCESS",
        "response": json.dumps({"exists": exists, "cwd": str(cwd), "conversation": conv}),
        "denied_actions": [],
    }))
    sys.exit(0)

print(json.dumps({"conversation_id": "sess-echo", "status": "SUCCESS", "response": f"echo:{prompt}", "denied_actions": []}))
""",
        encoding="utf-8",
    )
    mock_bin.chmod(0o700)
    cfg.write_text(
        f"""
[harnesses.antigravity]
binary = "{mock_bin}"
[harnesses.codex]
binary = "{mock_bin}"
""",
        encoding="utf-8",
    )
    return SimpleNamespace(home=tmp_path, state_dir=state_dir, config=cfg, binary=str(mock_bin))


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    return path


def test_scratch_isolation_and_context_hygiene_truncation(run_env, capsys):
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "scratch",
        "--workdir", str(run_env.home), "--max-response-chars", "120",
        "--prompt", "LONG:500",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["state"] == "succeeded" and out["isolation"] == "scratch"
    assert out["run_id"].startswith("r-")
    scratch_dir = Path(out["workdir"])
    assert scratch_dir.is_dir() and scratch_dir != run_env.home
    assert stat.S_IMODE(scratch_dir.stat().st_mode) == 0o700
    assert out["response_truncated"] is True and out["response_chars"] == 500
    assert out["response"].startswith("X" * 120) and "truncated 380 chars" in out["response"]
    resp_file = Path(out["artifacts"]["response_file"])
    assert resp_file.is_file() and resp_file.read_text(encoding="utf-8") == "X" * 500


def test_worktree_isolation_diff_summary_and_gc_protection(run_env, capsys):
    # Non-git dir fails cleanly
    non_git = run_env.home / "not-a-repo"
    non_git.mkdir()
    assert main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "worktree",
        "--workdir", str(non_git), "--prompt", "hi",
    ]) == 1
    assert "Git repository" in json.loads(capsys.readouterr().err)["message"]

    repo = _init_git_repo(run_env.home / "repo")
    # 1. Dirty worktree run
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "worktree",
        "--workdir", str(repo), "--prompt", "WRITE_FILE:x:README.md=updated\n",
    ])
    assert rc == 0
    dirty_out = json.loads(capsys.readouterr().out)
    wt = dirty_out["worktree"]
    assert wt["has_changes"] is True and wt["dirty"] is True
    assert "README.md" in wt["changed_files"]
    assert Path(wt["diff_file"]).is_file() and "+updated" in Path(wt["diff_file"]).read_text(encoding="utf-8")
    # Primary repo remains untouched!
    assert (repo / "README.md").read_text(encoding="utf-8") == "hello\n"

    # 2. Clean worktree run
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "worktree",
        "--workdir", str(repo), "--prompt", "noop",
    ])
    assert rc == 0
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out["worktree"]["has_changes"] is False

    # 3. gc --all cleans the unchanged worktree but protects the dirty worktree!
    assert main(["agent", "gc", "--all"]) == 0
    gc1 = json.loads(capsys.readouterr().out)
    assert [r["run_id"] for r in gc1["removed"]] == [clean_out["run_id"]]
    assert any(s["run_id"] == dirty_out["run_id"] and s["reason"] == "worktree_has_changes" for s in gc1["skipped"])
    assert Path(dirty_out["workdir"]).is_dir()

    # 4. gc --all --force removes the dirty worktree and branch cleanly
    assert main(["agent", "gc", "--all", "--force"]) == 0
    gc2 = json.loads(capsys.readouterr().out)
    assert [r["run_id"] for r in gc2["removed"]] == [dirty_out["run_id"]]
    assert not Path(dirty_out["workdir"]).exists()


def test_resume_by_run_id_inherits_model_workdir_and_session(run_env, capsys):
    rc = main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "scratch",
        "--workdir", str(run_env.home), "--prompt", "WRITE_FILE:x:note.txt=saved",
    ])
    assert rc == 0
    first = json.loads(capsys.readouterr().out)
    assert first["session_id"] == "sess-wt-1"

    # Resume using ONLY --resume <run_id> and a follow-up prompt!
    rc = main(["agent", "call", "--resume", first["run_id"], "--prompt", "CHECK_FILE:note.txt"])
    assert rc == 0
    second = json.loads(capsys.readouterr().out)
    assert second["harness"] == "antigravity" and second["model"] == "gemini-4-neon-high"
    assert second["parent_run_id"] == first["run_id"]
    assert second["workdir"] == first["workdir"]
    parsed = json.loads(second["response"])
    assert parsed["exists"] is True and parsed["conversation"] == "sess-wt-1"

    # Conflicting --harness or --isolation with --resume is rejected
    assert main([
        "agent", "call", "--resume", first["run_id"], "--harness", "codex", "--prompt", "nope",
    ]) == 1
    assert "conflicts" in json.loads(capsys.readouterr().err)["message"]
    assert main([
        "agent", "call", "--resume", first["run_id"], "--isolation", "scratch", "--prompt", "nope",
    ]) == 1
    assert "--isolation" in json.loads(capsys.readouterr().err)["message"]


def test_bg_wait_any_timeout_runs_and_orphan_reconciliation(run_env, capsys):
    # Launch fast and slower background runs
    assert main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "scratch",
        "--bg", "--prompt", "SLEEP:0.15",
    ]) == 0
    fast = json.loads(capsys.readouterr().out)
    assert fast["state"] == "running" and fast["pid"] == fast["pgid"]

    assert main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "scratch",
        "--bg", "--prompt", "SLEEP:1.2",
    ]) == 0
    slow = json.loads(capsys.readouterr().out)

    # Immediate timeout returns exit 5 without cancelling runs
    rc = main(["agent", "wait", slow["run_id"], "--timeout", "0.02"])
    assert rc == 5
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "wait_timeout" and len(err["pending"]) == 1

    # --any returns once fast finishes while slow is still pending
    rc = main(["agent", "wait", fast["run_id"], slow["run_id"], "--any", "--timeout", "10"])
    assert rc == 0
    any_res = json.loads(capsys.readouterr().out)
    assert any_res["mode"] == "any"
    assert any(c["run_id"] == fast["run_id"] and c["ok"] for c in any_res["completed"])

    # Wait for both to finish
    rc = main(["agent", "wait", fast["run_id"], slow["run_id"], "--timeout", "15"])
    assert rc == 0
    all_res = json.loads(capsys.readouterr().out)
    assert all_res["ok"] is True and all_res["counts"]["succeeded"] == 2 and not all_res["pending"]

    # Simulate an orphaned background run (dead PID, no receipt.json)
    orphan_id, _, _ = create_run_record(
        meta={
            "harness": "antigravity",
            "model": "gemini-4-neon-high",
            "effort": "",
            "isolation": "none",
            "workdir": str(run_env.home),
            "pid": 999999,
            "pgid": 999999,
            "permission": {"effective": "workspace_dev"},
        }
    )
    assert main(["agent", "runs", "--limit", "10"]) == 0
    listing = json.loads(capsys.readouterr().out)["runs"]
    orphan_entry = next(r for r in listing if r["run_id"] == orphan_id)
    assert orphan_entry["state"] == "orphaned"

    # Waiting on an orphaned run exits 6 (uncertain)
    assert main(["agent", "wait", orphan_id]) == 6
    orphan_wait = json.loads(capsys.readouterr().out)
    assert orphan_wait["uncertain"] is True and orphan_wait["completed"][0]["error_code"] == "run_orphaned"


def test_cancel_kills_entire_process_group_including_grandchild(run_env, capsys):
    pid_file = run_env.home / "grandchild.pid"
    assert main([
        "agent", "call", "--model", "gemini-4-neon-high", "--isolation", "scratch",
        "--bg", "--prompt", f"SLEEP:30 GRANDCHILD={pid_file}",
    ]) == 0
    started = json.loads(capsys.readouterr().out)
    rid = started["run_id"]

    # Wait until mock CLI spawns the grandchild process
    deadline = time.monotonic() + 10.0
    while not pid_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.is_file(), "grandchild did not start in time"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Cancel by run_id -> kills supervisor AND grandchild process group
    assert main(["agent", "cancel", rid, "--grace", "0.3"]) == 0
    cancelled = json.loads(capsys.readouterr().out)["cancelled"][0]
    assert cancelled["run_id"] == rid and cancelled["state"] == "cancelled"

    # Verify grandchild process is truly dead (give OS a tiny reap window)
    dead = False
    for _ in range(40):
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            dead = True
            break
    assert dead, f"orphan grandchild {grandchild_pid} survived cancel"


def test_batch_bounded_concurrency_fail_fast_and_prevalidation(run_env, capsys):
    # 1. Pre-validation rejects bad spec before launching any item
    bad_spec = run_env.home / "bad.json"
    bad_spec.write_text(
        json.dumps([
            {"id": "ok", "model": "gemini-4-neon-high", "prompt": "hi", "workdir": str(run_env.home)},
            {"id": "bad", "model": "unknown-mystery-model", "prompt": "hi", "workdir": str(run_env.home)},
        ]),
        encoding="utf-8",
    )
    assert main(["agent", "batch", "--spec", str(bad_spec)]) == 1
    assert "cannot infer harness" in json.loads(capsys.readouterr().err)["message"]
    assert not (run_env.state_dir / "agent-runs").exists()

    # 2. NDJSON happy path with scratch isolation
    spec = run_env.home / "tasks.ndjson"
    spec.write_text(
        "\n".join(
            json.dumps({
                "id": f"t{i}",
                "model": "gemini-4-neon-high",
                "isolation": "scratch",
                "workdir": str(run_env.home),
                "prompt": f"hello-{i}",
            })
            for i in range(3)
        ) + "\n",
        encoding="utf-8",
    )
    assert main(["agent", "batch", "--spec", str(spec), "--max-concurrent", "2"]) == 0
    batch_out = json.loads(capsys.readouterr().out)
    assert batch_out["ok"] is True and batch_out["total"] == 3 and batch_out["succeeded"] == 3
    assert [r["id"] for r in batch_out["runs"]] == ["t0", "t1", "t2"]
    assert all(r["run_id"].startswith("r-") and r["isolation"] == "scratch" for r in batch_out["runs"])

    # 3. --fail-fast skips queued items after early failure
    ff_spec = run_env.home / "ff.json"
    ff_spec.write_text(
        json.dumps([
            {"id": "boom", "model": "gemini-4-neon-high", "prompt": "FAIL:now", "workdir": str(run_env.home)},
            {"id": "later1", "model": "gemini-4-neon-high", "prompt": "SLEEP:5", "workdir": str(run_env.home)},
            {"id": "later2", "model": "gemini-4-neon-high", "prompt": "SLEEP:5", "workdir": str(run_env.home)},
        ]),
        encoding="utf-8",
    )
    rc = main(["agent", "batch", "--spec", str(ff_spec), "--max-concurrent", "1", "--fail-fast"])
    assert rc == 1
    ff_out = json.loads(capsys.readouterr().out)
    assert ff_out["ok"] is False and ff_out["failed"] == 1 and ff_out["cancelled"] == 2
    assert ff_out["runs"][1]["error_code"] == "fail_fast_skipped"
