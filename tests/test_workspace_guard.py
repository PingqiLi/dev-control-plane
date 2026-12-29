"""Comprehensive tests for DCP workspace freshness guard (mirror sync, SessionStart hooks, doctor, worktree)."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import io
import hashlib
import json
import re
import shlex
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from dcp.cli import main as fast_cli_main
from dcp.cli.main import main as cli_main
from dcp.cli.workspace_guard import (
    evaluate_session_start,
    gc_worktrees,
    get_daemon_status,
    install_hooks,
    install_mirror_daemon,
    load_mirrors_registry,
    register_local_mirror,
    run_doctor,
    sync_mirror_entry,
    trigger_background_mirror_sync,
    uninstall_mirror_daemon,
)
from dcp.core import ProjectSpec, StateDB
from dcp.server import ControlPlaneApp, create_http_server


@contextmanager
def _test_core_endpoint(app, monkeypatch):
    """Exercise the HTTP client and real routes, including in socket-restricted test environments."""
    try:
        server = create_http_server(app, host="127.0.0.1", port=0)
    except PermissionError:
        origin = "http://test-core.invalid"

        def dispatch(request, timeout):
            if request.host != "test-core.invalid":
                raise urllib.error.URLError("unreachable")
            response = app.dispatch(request.get_method(), request.selector, headers=dict(request.header_items()),
                                    raw_body=request.data or b"")
            body = io.BytesIO(json.dumps(response.body).encode())
            if response.status >= 400:
                raise urllib.error.HTTPError(request.full_url, response.status, "request failed", {}, body)
            return body

        with monkeypatch.context() as mp:
            mp.setattr(urllib.request, "urlopen", dispatch)
            yield origin
    else:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_canonical_and_mirror(
    tmp_path: Path,
    name: str = "demo",
    *,
    remote_name: str = "canonical-local",
    branch: str = "main",
    agents_content: str = "# Demo Rules v1\n",
) -> tuple[Path, Path, Path]:
    """Create (bare_canonical, mirror_checkout, pusher_checkout) git repos."""
    bare = tmp_path / f"{name}-bare.git"
    mirror = tmp_path / f"{name}-mirror"
    pusher = tmp_path / f"{name}-pusher"

    subprocess.run(["git", "init", "--bare", "-b", branch, str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(pusher)], check=True, capture_output=True)
    _git(pusher, "config", "user.email", "test@example.com")
    _git(pusher, "config", "user.name", "DCP Tester")
    _git(pusher, "checkout", "-B", branch)
    (pusher / "AGENTS.md").write_text(agents_content, encoding="utf-8")
    (pusher / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    _git(pusher, "add", ".")
    _git(pusher, "commit", "-m", "initial commit")
    _git(pusher, "push", "origin", branch)

    subprocess.run(
        ["git", "clone", "-o", remote_name, str(bare), str(mirror)],
        check=True,
        capture_output=True,
    )
    _git(mirror, "config", "user.email", "test@example.com")
    _git(mirror, "config", "user.name", "DCP Tester")
    return bare, mirror, pusher


def _push_commit(
    pusher: Path,
    relpath: str,
    content: str,
    message: str,
    *,
    branch: str = "main",
) -> str:
    target = pusher / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(pusher, "add", relpath)
    _git(pusher, "commit", "-m", message)
    _git(pusher, "push", "origin", branch)
    return _git(pusher, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Project init + [workspace_guard] + local_mirrors.json multi-project
# ---------------------------------------------------------------------------


def test_project_init_registers_mirror_and_supports_workspace_guard_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("DCP_PROJECT", raising=False)

    bare, mirror, _ = _init_canonical_and_mirror(tmp_path, "svc-a", remote_name="dcp-upstream")
    _git(mirror, "config", "dcp.landRemote", "dcp-upstream")

    db_path = tmp_path / "state.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec.from_dict(
            {
                "project_id": "svc-a",
                "provider": "local",
                "host": "localhost",
                "repository_id": "org/svc-a",
                "repository_slug": "org/svc-a",
                "default_branch": "main",
                "adapter": "generic.v1",
                "config": {"verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}},
            }
        )
    )

    monkeypatch.chdir(mirror)
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "project",
            "init",
            "--project",
            "svc-a",
            "--with-workspace-guard",
            "--guard-file",
            "AGENTS.md",
            "--guard-file",
            "CLAUDE.md",
            "--behind-warn-commits",
            "15",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["written"] is True
    assert out["mirror"]["canonical_remote"] == "dcp-upstream"
    assert out["mirror"]["guard_files"] == ["AGENTS.md", "CLAUDE.md"]
    assert out["mirror"]["behind_warn_commits"] == 15

    dcp_toml = (mirror / ".dcp.toml").read_text(encoding="utf-8")
    assert "[workspace_guard]" in dcp_toml
    assert "canonical_remote" not in dcp_toml
    assert 'guard_files = ["AGENTS.md", "CLAUDE.md"]' in dcp_toml
    assert "behind_warn_commits = 15" in dcp_toml

    reg = load_mirrors_registry(mirrors_file)
    assert Path(reg["svc-a"]["mirror_repo_path"]).resolve() == mirror.resolve()

    # Running `project init` inside a linked worktree must NOT clobber primary mirror_repo_path
    wt = tmp_path / "svc-a-wt"
    _git(mirror, "worktree", "add", "--no-track", "-b", "dcp/wt1", str(wt), "dcp-upstream/main")
    monkeypatch.chdir(wt)
    assert cli_main(["--db", str(db_path), "project", "init", "--project", "svc-a", "--force"]) == 0
    capsys.readouterr()
    reg_after = load_mirrors_registry(mirrors_file)
    assert Path(reg_after["svc-a"]["mirror_repo_path"]).resolve() == mirror.resolve()


# ---------------------------------------------------------------------------
# 2. Layer 1 Mirror Sync: 4 safety boundaries + ff-only + prune + flock + offline
# ---------------------------------------------------------------------------


def test_mirror_sync_safety_boundaries_and_fast_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mirrors_file = tmp_path / "local_mirrors.json"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))

    _, mirror, pusher = _init_canonical_and_mirror(tmp_path, "safeproj")
    register_local_mirror("safeproj", mirror, registry_path=mirrors_file)

    initial_sha = _git(mirror, "rev-parse", "HEAD")

    # Create a dead worktree directory to verify lossless `worktree prune`
    dead_wt = tmp_path / "dead-wt"
    _git(mirror, "worktree", "add", "--no-track", "-b", "dcp/dead", str(dead_wt), "HEAD")
    shutil.rmtree(dead_wt)
    assert "prunable" in _git(mirror, "worktree", "list", "--porcelain")

    # Push a new commit upstream
    sha_v2 = _push_commit(pusher, "README.md", "# v2\n", "upstream v2")

    # Scenario A: Modified tracked file -> MUST skip and preserve exact bytes
    readme_before = b"# local uncommitted edit\n"
    (mirror / "README.md").write_bytes(readme_before)
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_a = json.loads(capsys.readouterr().out)["results"][0]
    assert res_a["status"] == "skipped_dirty"
    assert _git(mirror, "rev-parse", "HEAD") == initial_sha
    assert (mirror / "README.md").read_bytes() == readme_before
    # Even when ff is skipped, lossless prune cleaned dead metadata!
    assert "prunable" not in _git(mirror, "worktree", "list", "--porcelain")
    _git(mirror, "checkout", "--", "README.md")

    # Scenario B: Untracked file -> MUST skip and keep untracked file untouched
    untracked = mirror / "scratch.tmp"
    untracked.write_bytes(b"keep-me-byte-for-byte")
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_b = json.loads(capsys.readouterr().out)["results"][0]
    assert res_b["status"] == "skipped_dirty"
    assert _git(mirror, "rev-parse", "HEAD") == initial_sha
    assert untracked.read_bytes() == b"keep-me-byte-for-byte"
    untracked.unlink()

    # Scenario C: Feature branch -> MUST skip and stay on feature branch
    _git(mirror, "checkout", "-b", "feat/work")
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_c = json.loads(capsys.readouterr().out)["results"][0]
    assert res_c["status"] == "skipped_branch"
    assert res_c["branch"] == "feat/work"
    assert _git(mirror, "symbolic-ref", "--short", "HEAD") == "feat/work"
    _git(mirror, "checkout", "main")
    _git(mirror, "branch", "-D", "feat/work")

    # Scenario D: Local ahead / diverged commit on main -> MUST skip and keep local commit
    (mirror / "local_only.txt").write_text("ahead\n", encoding="utf-8")
    _git(mirror, "add", "local_only.txt")
    _git(mirror, "commit", "-m", "local diverged commit")
    diverged_sha = _git(mirror, "rev-parse", "HEAD")
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_d = json.loads(capsys.readouterr().out)["results"][0]
    assert res_d["status"] == "skipped_diverged"
    assert _git(mirror, "rev-parse", "HEAD") == diverged_sha
    assert (mirror / "local_only.txt").read_text(encoding="utf-8") == "ahead\n"

    # Reset test repo back to initial_sha (in test setup only) -> clean main MUST fast-forward!
    _git(mirror, "reset", "--hard", initial_sha)
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_ok = json.loads(capsys.readouterr().out)["results"][0]
    assert res_ok["status"] == "updated"
    assert res_ok["before_sha"] == initial_sha
    assert res_ok["after_sha"] == sha_v2
    assert _git(mirror, "rev-parse", "HEAD") == sha_v2

    # Re-sync when already up to date -> up_to_date
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["status"] == "up_to_date"

    # Non-blocking flock mutual exclusion -> skipped_locked
    lock_path = state_dir / "workspace-guard" / "locks" / "safeproj.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            entry = load_mirrors_registry(mirrors_file)["safeproj"]
            locked_res = sync_mirror_entry(entry)
            assert locked_res["status"] == "skipped_locked"
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # Offline/unreachable remote -> fail-open (exit 0, status=fetch_failed)
    _git(mirror, "remote", "set-url", "canonical-local", str(tmp_path / "nonexistent-bare.git"))
    assert cli_main(["mirror", "sync", "--project", "safeproj"]) == 0
    res_off = json.loads(capsys.readouterr().out)["results"][0]
    assert res_off["status"] == "fetch_failed"


# ---------------------------------------------------------------------------
# 3. Layer 2 SessionStart Guard: fixtures, multi-project, fail-open & <100ms
# ---------------------------------------------------------------------------


def test_session_start_guard_all_fixtures_both_hosts_and_multi_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    _, mirror_a, pusher_a = _init_canonical_and_mirror(
        tmp_path, "proj-a", agents_content="# Proj-A Rules v1\nOld rule.\n"
    )
    _, mirror_b, _ = _init_canonical_and_mirror(
        tmp_path, "proj-b", remote_name="dcp-upstream", agents_content="# Proj-B Rules v1\n"
    )
    register_local_mirror(
        "proj-a",
        mirror_a,
        guard_files=["AGENTS.md", "CLAUDE.md"],
        behind_warn_commits=20,
        registry_path=mirrors_file,
    )
    register_local_mirror("proj-b", mirror_b, registry_path=mirrors_file)

    # Create 3 worktrees from v1 before advancing canonical main
    wt_stale_agents = tmp_path / "wt-stale-agents"
    wt_broken_git = tmp_path / "wt-broken-git"
    wt_lagging = tmp_path / "wt-lagging"
    _git(mirror_a, "worktree", "add", "--no-track", "-b", "dcp/stale-agents", str(wt_stale_agents), "HEAD")
    _git(mirror_a, "worktree", "add", "--no-track", "-b", "dcp/broken-git", str(wt_broken_git), "HEAD")
    _git(mirror_a, "worktree", "add", "--no-track", "-b", "dcp/lagging", str(wt_lagging), "HEAD")

    # Break wt_broken_git by deleting its admin metadata under mirror_a/.git/worktrees
    shutil.rmtree(mirror_a / ".git" / "worktrees" / "wt-broken-git")

    # Advance canonical main by 22 commits, updating AGENTS.md and adding CLAUDE.md
    latest_agents = "# Proj-A Rules v2\nAuthoritative latest rule!\n"
    latest_claude = "# Claude Guide v2\nUse latest conventions.\n"
    _push_commit(pusher_a, "AGENTS.md", latest_agents, "update AGENTS.md to v2")
    _push_commit(pusher_a, "CLAUDE.md", latest_claude, "add CLAUDE.md")
    for idx in range(20):
        _push_commit(pusher_a, f"notes/n{idx}.txt", f"note {idx}\n", f"commit {idx}")

    # Sync mirror_a to latest canonical main
    sync_mirror_entry(load_mirrors_registry(mirrors_file)["proj-a"])

    # Copy latest AGENTS.md & CLAUDE.md into wt_lagging so ONLY commit lag (>=20) triggers
    (wt_lagging / "AGENTS.md").write_text(latest_agents, encoding="utf-8")
    (wt_lagging / "CLAUDE.md").write_text(latest_claude, encoding="utf-8")

    # 1. Fresh mirrors (both proj-a & proj-b) and unrelated dir -> exact `{}`
    unrelated = tmp_path / "outside-dir"
    unrelated.mkdir()
    for p in (mirror_a, mirror_b, unrelated):
        assert evaluate_session_start({"workspacePaths": [str(p)]}, host="antigravity", mirrors_path=mirrors_file) == {}
        assert evaluate_session_start({"cwd": str(p)}, host="codex", mirrors_path=mirrors_file) == {}

    # 2. Fixture 1: stale AGENTS.md + missing CLAUDE.md + behind 22 commits -> both hosts inject latest files
    out_agy = evaluate_session_start(
        {"hookEventName": "SessionStart", "workspacePaths": [str(wt_stale_agents)]},
        host="antigravity",
        mirrors_path=mirrors_file,
    )
    msg_agy = out_agy["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "proj-a" in msg_agy
    assert "AGENTS.md" in msg_agy and "已过期" in msg_agy
    assert "缺少 CLAUDE.md" in msg_agy
    assert "22 个提交" in msg_agy
    assert "Authoritative latest rule!" in msg_agy
    assert "Use latest conventions." in msg_agy

    out_cdx = evaluate_session_start(
        {"hook_event_name": "SessionStart", "cwd": str(wt_stale_agents)},
        host="codex",
        mirrors_path=mirrors_file,
    )
    assert out_cdx["suppressOutput"] is True
    assert out_cdx["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    msg_cdx = out_cdx["hookSpecificOutput"]["additionalContext"]
    assert "Authoritative latest rule!" in msg_cdx
    assert "22 个提交" in msg_cdx

    # 3. Fixture 2: orphan worktree with broken `.git` pointer -> still matched via `.git` gitdir!
    out_broken = evaluate_session_start(
        {"workspacePaths": [str(wt_broken_git)]},
        host="antigravity",
        mirrors_path=mirrors_file,
    )
    msg_broken = out_broken["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ".git 工作区指针已损坏" in msg_broken
    assert "Authoritative latest rule!" in msg_broken

    # 4. Fixture 3: behind >= 20 commits with fresh guard files -> warns lag WITHOUT embedding AGENTS.md
    out_lag = evaluate_session_start(
        {"cwd": str(wt_lagging)},
        host="claude",
        mirrors_path=mirrors_file,
    )
    msg_lag = out_lag["hookSpecificOutput"]["additionalContext"]
    assert "22 个提交" in msg_lag
    assert "最新权威 AGENTS.md" not in msg_lag

    # 5. Fail-open on malformed registry / malformed stdin
    bad_reg = tmp_path / "bad_mirrors.json"
    bad_reg.write_text("{not valid json", encoding="utf-8")
    assert evaluate_session_start({"cwd": str(mirror_a)}, host="codex", mirrors_path=bad_reg) == {}


def test_session_start_cli_fast_path_latency_and_fail_open(tmp_path: Path) -> None:
    """Verify fast-path `dcp hook session-start` loads zero heavy modules, stays <100ms, silent & fail-open."""
    mirrors_file = tmp_path / "local_mirrors.json"
    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "perfproj")
    register_local_mirror("perfproj", mirror, registry_path=mirrors_file)
    outside = tmp_path / "outside"
    outside.mkdir()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["DCP_MIRRORS_FILE"] = str(mirrors_file)

    # 1. Verify zero heavy modules are imported on the `hook session-start` fast path
    probe_code = (
        "import json, sys; "
        "from dcp.cli import main; "
        "rc = main(['hook', 'session-start', '--host', 'codex']); "
        "heavy = [m for m in ('dcp.cli.main', 'dcp.server', 'dcp.core', 'dcp.pipeline', 'urllib.request', 'ssl', 'argparse', 'plistlib') if m in sys.modules]; "
        "assert rc == 0 and heavy == [], f'unexpected heavy imports: {heavy}'"
    )
    probe = subprocess.run(
        [sys.executable, "-c", probe_code],
        input=json.dumps({"cwd": str(outside)}),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr

    # 2. Console-script equivalent invocation (`from dcp.cli import main; main(...)`) timing & silence
    entrypoint_code = "from dcp.cli import main; raise SystemExit(main())"
    budget_ms = 250.0 if os.environ.get("PYTEST_XDIST_WORKER") else 100.0
    for label, payload in (
        ("outside", json.dumps({"cwd": str(outside)})),
        ("fresh_mirror", json.dumps({"workspacePaths": [str(mirror)]})),
    ):
        # 1 warm-up + 3 timed runs
        subprocess.run(
            [sys.executable, "-c", entrypoint_code, "hook", "session-start", "--host", "codex"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        timings_ms: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "-c", entrypoint_code, "hook", "session-start", "--host", "codex"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            assert proc.returncode == 0
            assert proc.stdout.strip() == "{}"
        assert min(timings_ms) < budget_ms, f"{label} exceeded {budget_ms}ms budget: {timings_ms}"

    # 3. Malformed stdin -> fail-open `{}` + exit 0
    proc_bad = subprocess.run(
        [sys.executable, "-m", "dcp", "hook", "session-start", "--host", "antigravity"],
        input="<<<corrupt-json>>>",
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc_bad.returncode == 0
    assert proc_bad.stdout.strip() == "{}"


# ---------------------------------------------------------------------------
# 4. Hook Installer Idempotency, Codex Index Preservation & Doctor Read-Only Trust
# ---------------------------------------------------------------------------


def test_hook_install_preserves_codex_indices_never_touches_config_toml_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    claude_hooks = tmp_path / "claude" / "settings.json"

    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "docproj")
    register_local_mirror("docproj", mirror, registry_path=mirrors_file)

    agy_hooks = tmp_path / "gemini" / "hooks.json"
    agy_hooks.parent.mkdir(parents=True)
    agy_hooks.write_text(
        json.dumps({"other-plugin": {"enabled": True, "SessionStart": []}}, indent=2),
        encoding="utf-8",
    )

    codex_hooks = tmp_path / "codex" / "hooks.json"
    codex_hooks.parent.mkdir(parents=True)
    existing_codex_0 = {"hooks": [{"type": "command", "command": "bash '/tmp/tab-title.bash'"}]}
    existing_codex_1 = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo existing"}]}
    codex_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [existing_codex_0, existing_codex_1],
                    "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    codex_toml = tmp_path / "codex" / "config.toml"
    codex_toml_content = (
        "[hooks.state]\n\n"
        f'[hooks.state."{codex_hooks}:session_start:0:0"]\n'
        'trusted_hash = "sha256:aaaa"\n'
    )
    codex_toml.write_text(codex_toml_content, encoding="utf-8")
    toml_hash_before = hashlib.sha256(codex_toml.read_bytes()).hexdigest()

    # First install
    res1 = install_hooks(
        hosts=["antigravity", "codex"],
        dcp_bin="/usr/local/bin/dcp",
        antigravity_config=agy_hooks,
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
    )
    by_host1 = {r["host"]: r for r in res1["results"]}
    assert by_host1["antigravity"]["status"] == "installed"
    assert by_host1["codex"]["status"] == "installed"
    assert by_host1["codex"]["index"] == 2
    assert by_host1["codex"]["requires_interactive_trust"] is True
    assert by_host1["codex"]["codex_trust"]["trusted"] is False

    # Existing Codex entries at index 0 & 1 MUST NOT move, and config.toml MUST NOT be modified!
    cdx_data = json.loads(codex_hooks.read_text(encoding="utf-8"))
    assert cdx_data["hooks"]["SessionStart"][0] == existing_codex_0
    assert cdx_data["hooks"]["SessionStart"][1] == existing_codex_1
    assert cdx_data["hooks"]["SessionStart"][2]["matcher"] == "startup|resume|clear|compact|fork"
    assert "/usr/local/bin/dcp hook session-start --host codex" in cdx_data["hooks"]["SessionStart"][2]["hooks"][0]["command"]
    assert "/usr/local/bin/dcp hook session-start --host codex" in cdx_data["hooks"]["SubagentStart"][0]["hooks"][0]["command"]
    assert "/usr/local/bin/dcp hook post-compact --host codex" in cdx_data["hooks"]["PostCompact"][0]["hooks"][0]["command"]
    assert "/usr/local/bin/dcp hook guard-watch --host codex" in cdx_data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert hashlib.sha256(codex_toml.read_bytes()).hexdigest() == toml_hash_before

    # Existing Antigravity group preserved
    agy_data = json.loads(agy_hooks.read_text(encoding="utf-8"))
    assert "other-plugin" in agy_data
    assert "dcp-workspace-guard" in agy_data

    # Idempotent second install -> unchanged, index stays 2
    res2 = install_hooks(
        hosts=["antigravity", "codex"],
        dcp_bin="/usr/local/bin/dcp",
        antigravity_config=agy_hooks,
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
    )
    by_host2 = {r["host"]: r for r in res2["results"]}
    assert by_host2["antigravity"]["status"] == "unchanged"
    assert by_host2["codex"]["status"] == "unchanged"
    assert by_host2["codex"]["index"] == 2

    # A binary change updates managed commands in place while preserving Codex indices and matchers.
    res3 = install_hooks(
        hosts=["codex"],
        dcp_bin="/opt/dcp/bin/dcp",
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
    )
    assert res3["results"][0]["status"] == "updated"
    assert res3["results"][0]["index"] == 2
    hooks_after = json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]
    assert hooks_after["SessionStart"][:2] == [existing_codex_0, existing_codex_1]
    assert hooks_after["SessionStart"][2]["matcher"] == cdx_data["hooks"]["SessionStart"][2]["matcher"]
    assert hooks_after["SessionStart"][2]["hooks"][0]["command"].startswith("/opt/dcp/bin/dcp ")
    assert hooks_after["PreToolUse"][0]["hooks"][0]["command"].startswith("/opt/dcp/bin/dcp ")

    # Doctor reports untrusted Codex hook before user approves
    doc_before = run_doctor(
        registry_path=mirrors_file,
        antigravity_config=agy_hooks,
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
        claude_config=claude_hooks,
        platform_override="darwin",
        launch_agents_dir=tmp_path / "LaunchAgents",
        check_runtime=False,
    )
    assert doc_before["hooks"]["codex"]["codex_trust"]["trusted"] is False
    assert any("not trusted yet" in w for w in doc_before["warnings"])

    # Simulate user authorizing installed hooks in interactive Codex
    codex_toml.write_text(
        codex_toml_content
        + f'\n[hooks.state."{codex_hooks}:session_start:2:0"]\n'
        + 'trusted_hash = "sha256:bbbb"\n'
        + f'\n[hooks.state."{codex_hooks}:subagent_start:0:0"]\n'
        + 'trusted_hash = "sha256:bbbc"\n'
        + f'\n[hooks.state."{codex_hooks}:post_compact:0:0"]\n'
        + 'trusted_hash = "sha256:bbbd"\n'
        + f'\n[hooks.state."{codex_hooks}:user_prompt_submit:0:0"]\n'
        + 'trusted_hash = "sha256:bbbe"\n'
        + f'\n[hooks.state."{codex_hooks}:pre_tool_use:0:0"]\n'
        + 'trusted_hash = "sha256:cccc"\n',
        encoding="utf-8",
    )
    install_mirror_daemon(
        dcp_bin="/opt/dcp/bin/dcp",
        platform_override="darwin",
        launch_agents_dir=tmp_path / "LaunchAgents",
        load_service=False,
    )
    doc_after = run_doctor(
        registry_path=mirrors_file,
        antigravity_config=agy_hooks,
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
        claude_config=claude_hooks,
        platform_override="darwin",
        launch_agents_dir=tmp_path / "LaunchAgents",
        check_runtime=False,
    )
    assert doc_after["hooks"]["codex"]["codex_trust"]["trusted"] is True
    assert doc_after["daemon"]["installed"] is True
    assert doc_after["ok"] is True, doc_after["warnings"]

    # CLI uninstall cleanly removes hooks
    assert (
        cli_main(
            [
                "hook",
                "uninstall",
                "--hosts",
                "antigravity,codex",
                "--antigravity-config",
                str(agy_hooks),
                "--codex-hooks-config",
                str(codex_hooks),
            ]
        )
        == 0
    )
    uninst_out = json.loads(capsys.readouterr().out)
    assert all(r["removed"] is True for r in uninst_out["results"])


# ---------------------------------------------------------------------------
# 5. Daemon Installer (macOS launchd & Linux systemd --user)
# ---------------------------------------------------------------------------


def test_daemon_install_and_uninstall_macos_and_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    # macOS plist
    la_dir = tmp_path / "LaunchAgents"
    mac_res = install_mirror_daemon(
        interval_seconds=120,
        dcp_bin="/usr/local/bin/dcp",
        platform_override="darwin",
        launch_agents_dir=la_dir,
        load_service=False,
    )
    plist_file = Path(mac_res["plist_path"])
    assert plist_file.is_file()
    parsed = plistlib.loads(plist_file.read_bytes())
    assert parsed["Label"] == "local.dcp.mirror-sync"
    assert parsed["StartInterval"] == 120
    assert parsed["ProgramArguments"] == ["/usr/local/bin/dcp", "mirror", "sync", "--all", "--quiet"]
    assert get_daemon_status(platform_override="darwin", launch_agents_dir=la_dir, check_runtime=False)["installed"] is True
    assert uninstall_mirror_daemon(platform_override="darwin", launch_agents_dir=la_dir, unload_service=False)["removed"] is True
    assert not plist_file.exists()

    # Linux systemd --user
    sd_dir = tmp_path / "systemd-user"
    lin_res = install_mirror_daemon(
        interval_seconds=240,
        dcp_bin="/usr/local/bin/dcp",
        platform_override="linux",
        systemd_user_dir=sd_dir,
        load_service=False,
    )
    assert Path(lin_res["service_path"]).is_file()
    assert Path(lin_res["timer_path"]).is_file()
    assert "OnUnitActiveSec=240s" in Path(lin_res["timer_path"]).read_text(encoding="utf-8")
    assert get_daemon_status(platform_override="linux", systemd_user_dir=sd_dir, check_runtime=False)["installed"] is True
    assert uninstall_mirror_daemon(platform_override="linux", systemd_user_dir=sd_dir, unload_service=False)["removed"] is True
    assert not Path(lin_res["timer_path"]).exists()


# ---------------------------------------------------------------------------
# 6. Worktree Lifecycle (`dcp worktree create` & `dcp worktree gc`)
# ---------------------------------------------------------------------------


def test_worktree_create_and_gc_preserves_dirty_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    _, mirror, pusher = _init_canonical_and_mirror(tmp_path, "wtproj")
    register_local_mirror("wtproj", mirror, registry_path=mirrors_file)

    # Push commit upstream; `dcp worktree create` fetches it automatically
    latest_sha = _push_commit(pusher, "README.md", "# latest\n", "latest main")

    wt_root = tmp_path / "worktrees"
    assert (
        cli_main(
            [
                "worktree",
                "create",
                "CLI-48",
                "--project",
                "wtproj",
                "--root",
                str(wt_root),
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    wt_clean = Path(created["worktree_path"])
    assert wt_clean.is_dir()
    assert created["base_commit"] == latest_sha
    assert created["branch"] == "dcp/cli-48"
    assert _git(wt_clean, "rev-parse", "HEAD") == latest_sha

    # Create a second worktree with uncommitted changes
    assert (
        cli_main(
            [
                "worktree",
                "create",
                "CLI-49",
                "--project",
                "wtproj",
                "--root",
                str(wt_root),
                "--no-fetch",
            ]
        )
        == 0
    )
    wt_dirty = Path(json.loads(capsys.readouterr().out)["worktree_path"])
    (wt_dirty / "wip.txt").write_text("do not delete\n", encoding="utf-8")

    # Dry-run gc reports clean merged worktree as removable, dirty as NOT removable, removes nothing
    dead = tmp_path / "missing checkout"
    _git(mirror, "worktree", "add", "--detach", str(dead), "HEAD")
    shutil.rmtree(dead)
    metadata = _git(mirror, "worktree", "list", "--porcelain")
    assert "prunable" in metadata
    assert cli_main(["worktree", "gc", "--dry-run", "--project", "wtproj"]) == 0
    assert _git(mirror, "worktree", "list", "--porcelain") == metadata
    dry = json.loads(capsys.readouterr().out)
    assert dry["apply"] is False
    wts_by_path = {w["path"]: w for w in dry["projects"][0]["linked_worktrees"]}
    assert wts_by_path[str(wt_clean.resolve())]["removable_candidate"] is True
    assert wts_by_path[str(wt_dirty.resolve())]["removable_candidate"] is False
    assert wt_clean.exists() and wt_dirty.exists()

    # `--apply` removes ONLY clean merged worktree and preserves dirty worktree intact
    assert cli_main(["worktree", "gc", "--project", "wtproj", "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["projects"][0]["removed_count"] == 1
    assert not wt_clean.exists()
    assert wt_dirty.exists()
    assert (wt_dirty / "wip.txt").read_text(encoding="utf-8") == "do not delete\n"


def test_gc_detached_worktrees_requires_a_retained_ref(tmp_path: Path) -> None:
    registry = tmp_path / "mirrors.json"
    _, mirror, pusher = _init_canonical_and_mirror(tmp_path)
    register_local_mirror("demo", mirror, registry_path=registry)

    unique = tmp_path / "unique"
    merged = tmp_path / "merged"
    saved = tmp_path / "saved"
    for path in (unique, saved):
        _git(mirror, "worktree", "add", "--detach", str(path), "HEAD")
    _git(unique, "commit", "--allow-empty", "-m", "unique commit")
    unique_head = _git(unique, "rev-parse", "HEAD")
    _git(mirror, "update-ref", "refs/stash", unique_head)
    _git(saved, "commit", "--allow-empty", "-m", "saved commit")
    # Only a descendant of the detached HEAD is named by a local branch.
    _git(saved, "switch", "-c", "keep")
    _git(saved, "commit", "--allow-empty", "-m", "descendant")
    _git(saved, "switch", "--detach", "HEAD^")

    fresh = gc_worktrees(registry_path=registry, stale_commits=2, apply=True)["projects"][0]
    fresh_reports = {Path(row["path"]): row for row in fresh["linked_worktrees"]}
    active = fresh_reports[saved.resolve()]
    assert not active["merged_into_main"] and active["behind_count"] == 0
    assert not active["removable_candidate"] and not active["removed"]
    assert saved.is_dir()
    assert "No retained ref" in fresh_reports[unique.resolve()]["retain_reason"]

    _git(mirror, "worktree", "add", "--detach", str(merged), "HEAD")
    for n in (1, 2):
        _push_commit(pusher, "README.md", f"revision {n}\n", f"main {n}")
    _git(mirror, "fetch", "canonical-local")

    project = gc_worktrees(registry_path=registry, stale_commits=2, apply=True)["projects"][0]
    reports = {Path(row["path"]): row for row in project["linked_worktrees"]}
    kept = reports[unique.resolve()]
    assert kept["behind_count"] == 2
    assert kept["dirty_files"] == 0
    assert not kept["removable_candidate"] and not kept["removed"]
    assert "No retained ref contains the detached HEAD" in kept["retain_reason"]
    assert _git(unique, "rev-parse", "HEAD") == unique_head
    assert project["removed_count"] == 2
    assert reports[merged.resolve()]["merged_into_main"]
    assert reports[saved.resolve()]["behind_count"] == 2
    assert not reports[saved.resolve()]["merged_into_main"]
    for path in (merged, saved):
        assert reports[path.resolve()]["removable_candidate"] and reports[path.resolve()]["removed"]
        assert not path.exists()


@pytest.mark.parametrize("missing_head", [True, False], ids=["missing-head", "ref-query-error"])
def test_gc_keeps_unverifiable_detached_head(tmp_path: Path, monkeypatch, missing_head: bool) -> None:
    from dcp.cli import workspace_guard

    registry = tmp_path / "mirrors.json"
    _, mirror, _ = _init_canonical_and_mirror(tmp_path)
    register_local_mirror("demo", mirror, registry_path=registry)
    wt = tmp_path / "detached"
    _git(mirror, "worktree", "add", "--detach", str(wt))
    _git(wt, "commit", "--allow-empty", "-m", "work in progress")
    git_text = workspace_guard._git_text

    def incomplete_result(repo, *args, timeout):
        if args[0] == "for-each-ref":
            return subprocess.CompletedProcess(args, 1, stdout="refs/heads/partial\n", stderr="query failed")
        result = git_text(repo, *args, timeout=timeout)
        if missing_head and args == ("worktree", "list", "--porcelain"):
            result.stdout = "\n".join(line for line in result.stdout.splitlines() if not line.startswith("HEAD "))
        return result

    monkeypatch.setattr(workspace_guard, "_git_text", incomplete_result)
    project = gc_worktrees(registry_path=registry, stale_commits=0, apply=True)["projects"][0]
    report, = project["linked_worktrees"]
    assert not report["removable_candidate"] and not report["removed"]
    assert ("missing" if missing_head else "Could not verify") in report["retain_reason"]
    assert wt.is_dir()


# ---------------------------------------------------------------------------
# 7. `dcp land` triggers non-blocking background mirror sync
# ---------------------------------------------------------------------------


def test_land_triggers_non_blocking_background_mirror_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.delenv("DCP_NO_AUTO_MIRROR_SYNC", raising=False)

    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "landproj")
    register_local_mirror("landproj", mirror, registry_path=mirrors_file)

    spawned: list[list[str]] = []
    real_popen = subprocess.Popen

    def _intercept_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and "mirror" in cmd and "sync" in cmd:
            assert kwargs.get("start_new_session") is True
            spawned.append(list(cmd))
            return object()
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("dcp.cli.workspace_guard.subprocess.Popen", _intercept_popen)

    # Direct trigger test
    ok = trigger_background_mirror_sync(
        "landproj",
        operation_id="land:op-1",
        operation_state="queued",
        core_url="http://127.0.0.1:8780",
        registry_path=mirrors_file,
    )
    assert ok is True
    assert len(spawned) == 1
    assert spawned[0][-6:] == ["mirror", "sync", "--project", "landproj", "--quiet", "--wait-op"][:4] or (
        "--project" in spawned[0] and "--wait-op" in spawned[0] and "land:op-1" in spawned[0]
    )

    # Opt-out via DCP_NO_AUTO_MIRROR_SYNC=1
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    assert trigger_background_mirror_sync("landproj", registry_path=mirrors_file) is False
    assert len(spawned) == 1
    monkeypatch.delenv("DCP_NO_AUTO_MIRROR_SYNC", raising=False)

    # End-to-end remote `dcp land` invocation triggers background hook
    db_path = tmp_path / "land.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec.from_dict(
            {
                "project_id": "landproj",
                "provider": "local",
                "host": "localhost",
                "repository_id": "org/landproj",
                "repository_slug": "org/landproj",
                "default_branch": "main",
                "adapter": "generic.v1",
                "config": {
                    "delivery_mode": "local_main",
                    "merge": {"allow_authorized_skip_ci": True, "auto_merge": True},
                    "verify": {"repo_path": str(mirror), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                },
            }
        )
    )
    with _test_core_endpoint(app, monkeypatch) as base_url:
        head_sha = _git(mirror, "rev-parse", "HEAD")
        rc = fast_cli_main(
            [
                "--core-url",
                base_url,
                "land",
                "--project",
                "landproj",
                "--commit",
                head_sha,
                "--skip-ci-reason",
                "test land trigger",
            ]
        )
        assert rc == 0
        body = json.loads(capsys.readouterr().out)
        assert body["operation"]["operation_id"]
        assert len(spawned) == 2
        assert "--project" in spawned[1] and "landproj" in spawned[1]


@pytest.mark.parametrize("profile", [True, False])
def test_task_watch_hook_linked_worktree_cache_and_fail_open(tmp_path: Path, monkeypatch, profile) -> None:
    import subprocess
    import threading
    from dcp.cli.workspace_guard import (
        evaluate_task_watch,
        read_local_claim_state,
        update_local_claim_ack_rev,
        write_local_claim_state,
    )
    from dcp.core import ProjectSpec, StateDB, TaskSpec
    from dcp.server import ControlPlaneApp, create_http_server

    # Create a real git repo + linked worktree (where .git is a FILE, not a dir!)
    repo = tmp_path / "repo"
    wt = tmp_path / "wt-linked"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "worktree", "add", "-b", "feat", str(wt), "main"], cwd=repo, check=True, capture_output=True)
    assert (wt / ".git").is_file()

    # No claim file -> silent {} with zero network I/O
    assert evaluate_task_watch({"cwd": str(wt)}, host="codex") == {}

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Work", owned_paths=("a.txt",)))
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread="w1", harness="codex")
    claim_path = write_local_claim_state("demo", "T-1", claimed.claim_token or "", acked_spec_rev=1, cwd=wt)
    assert claim_path is not None and claim_path.is_file()
    assert read_local_claim_state(cwd=wt)["task_id"] == "T-1"

    with _test_core_endpoint(app, monkeypatch) as base_url:
        # Unchanged spec_rev -> silent {}
        assert evaluate_task_watch({"cwd": str(wt)}, host="codex", core_url=base_url, cache_seconds=0) == {}

        app.tasks.update_task("demo", "T-1", description="先复用已有产物，只跑最小失败单测。", reason="停止盲目全量重跑")
        config = tmp_path / "profile with spaces.toml"
        config.write_text(f'core_url = "{base_url}"')
        options = {"config_path": config} if profile else {"core_url": base_url}
        out = evaluate_task_watch({"cwd": str(wt)}, host="codex", cache_seconds=0, token_env="WATCH_AUTH", **options)
        ctx_msg = out["hookSpecificOutput"]["additionalContext"]
        assert "rev 1 -> 2" in ctx_msg
        assert "停止盲目全量重跑" in ctx_msg
        context, ack = (shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", ctx_msg))
        target = ["--config", str(config)] if profile else ["--core-url", base_url]
        prefix = ["dcp", *target, "--token-env", "WATCH_AUTH", "task"]
        task = ["--project", "demo", "--id", "T-1"]
        assert context == [*prefix, "context", *task]
        assert ack == [*prefix, "ack", *task, "--rev", "2"]

        # After ack + local update -> silent again
        app.tasks.ack_task_spec("demo", "T-1", claim_token=claimed.claim_token or "", expected_rev=2)
        update_local_claim_ack_rev("demo", "T-1", 2, cwd=wt)
        assert evaluate_task_watch({"cwd": str(wt)}, host="codex", core_url=base_url, cache_seconds=0) == {}

        # Unreachable server -> fail-open {}
        assert evaluate_task_watch({"cwd": str(wt)}, host="codex", core_url="http://127.0.0.1:1", cache_seconds=0) == {}


@pytest.mark.parametrize("host", ["antigravity", "claude", "codex"])
def test_task_watch_install_inspect_uninstall_preserves_other_handlers(tmp_path, host, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "hooks.json"
    flag = {"codex": "--codex-hooks-config", "claude": "--claude-config", "antigravity": "--antigravity-config"}[host]
    group = "dcp-workspace-guard" if host == "antigravity" else "hooks"
    event = "PreInvocation" if host == "antigravity" else "PreToolUse"
    other = {"command": "another-tool"}
    existing = {"command": f"/custom/dcp hook session-start --host {host}", "timeout": 29}
    sessions = [other, existing] if host == "antigravity" else [
        {"hooks": [other]}, {"matcher": "custom", "hooks": [other, existing]}]
    others = [other] if host == "antigravity" else [{"matcher": "Bash", "hooks": [other]}]
    path.write_text(json.dumps({group: {"SessionStart": sessions, event: others}}))
    canonical_host = "claude-code" if host == "claude" else host
    expected_existing = {"command": f"/new/dcp hook session-start --host {canonical_host}", "timeout": 29}
    expected_sessions = [other, expected_existing] if host == "antigravity" else [
        {"hooks": [other]}, {"matcher": "custom", "hooks": [other, expected_existing]}]
    for _ in range(2):
        assert cli_main(["hook", "install", "--hosts", host, flag, str(path), "--dcp-bin", "/new/dcp"]) == 0
        capsys.readouterr()
        config = json.loads(path.read_text())[group]
        assert config["SessionStart"] == expected_sessions
        assert config[event][:-1] == others
        assert len(config[event]) == 2
    assert cli_main(["hook", "inspect", flag, str(path)]) == 0
    info = json.loads(capsys.readouterr().out)["claude-code" if host == "claude" else host]["task_watch"]
    assert info["installed"] and info["event"] == event
    for removed in (True, False):
        assert cli_main(["hook", "uninstall", "--hosts", host, flag, str(path)]) == 0
        assert json.loads(capsys.readouterr().out)["results"][0]["removed"] is removed
        config = json.loads(path.read_text())[group]
        assert config[event] == others
        assert config["SessionStart"][0] == sessions[0]
        if host != "antigravity":
            assert config["SessionStart"][1]["hooks"] == [other]


def test_watch_config_precedence_matches_client(tmp_path, monkeypatch):
    from argparse import Namespace
    from dcp.cli.client import _resolve_remote_client
    from dcp.cli.workspace_guard import _resolve_task_watch_endpoint

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    config = tmp_path / ".config/dcp/client.toml"
    config.parent.mkdir(parents=True)
    secret = tmp_path / "secret"
    secret.write_text("from-file\n")
    config.write_text(f'origin = "https://test.invalid/"\ntoken_env_ref = "WATCH_AUTH"\ntoken_file = "{secret}"\n')
    args = Namespace(command="task")
    for token in ("from-env", None):
        if token:
            monkeypatch.setenv("WATCH_AUTH", token)
        else:
            monkeypatch.delenv("WATCH_AUTH")
        client = _resolve_remote_client(args)
        assert _resolve_task_watch_endpoint() == (client.base_url, client.token) == (
            "https://test.invalid", token or "from-file")
    monkeypatch.setenv("DCP_CONFIG", str(tmp_path / "missing"))
    assert _resolve_task_watch_endpoint() == (None, None)
    assert _resolve_task_watch_endpoint(config_path=config, core_url="http://ignored") == (
        "https://test.invalid", "from-file")


def test_claim_context_and_worktree_bind_real_epoch(tmp_path, monkeypatch, capsys):
    from dcp.cli.workspace_guard import read_local_claim_state
    from dcp.core import TaskSpec

    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "demo")
    monkeypatch.chdir(mirror)
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = tmp_path / "mirrors.json"
    register_local_mirror("demo", mirror, registry_path=registry)
    db = tmp_path / "tasks.db"
    app = ControlPlaneApp(StateDB(db))
    app.projects.register(ProjectSpec.from_dict(dict(project_id="demo", provider="local", host="localhost",
                                                    repository_id="demo", repository_slug="org/demo",
                                                    adapter="generic.v1", default_branch="main", config={})))
    for tid in ("T-1", "T-2"):
        app.tasks.add_task("demo", TaskSpec(task_id=tid, title=tid))
    wt = tmp_path / "first"
    _git(mirror, "worktree", "add", "-b", "dcp/t-1", str(wt))
    claim = ["--db", str(db), "task", "claim", "--project", "demo", "--owner", "dev", "--harness", "human"]
    assert cli_main([*claim, "--id", "T-1"]) == 0
    task = json.loads(capsys.readouterr().out)["task"]
    pointer = read_local_claim_state(wt)
    assert (pointer["project_id"], pointer["task_id"], pointer["claim_token"], pointer["claimed_at"]) == (
        "demo", "T-1", app.tasks.get("demo", "T-1").claim_token, task["context"]["claimed_at"])
    assert pointer["claim_token"] not in json.dumps(task)
    assert read_local_claim_state(mirror) is None
    pointer_path = Path(_git(wt, "rev-parse", "--git-path", "dcp-claim.json"))
    pointer_path.unlink()
    context = ["--db", str(db), "task", "context", "--project", "demo", "--id", "T-1"]
    assert cli_main(context) == 0
    assert read_local_claim_state(mirror) is None
    monkeypatch.chdir(wt)
    assert cli_main(context) == 0
    # A recycled dcp/<task> branch alone cannot establish a new claim.
    assert read_local_claim_state(wt) is None
    assert cli_main([*context, "--bind"]) == 0
    assert read_local_claim_state(wt)["claimed_at"] == pointer["claimed_at"]
    monkeypatch.chdir(mirror)
    assert cli_main([*context, "--bind"]) == 0
    assert read_local_claim_state(mirror)["claim_token"] == pointer["claim_token"]
    assert cli_main([*claim, "--id", "T-2"]) == 0
    capsys.readouterr()
    assert cli_main(["--db", str(db), "worktree", "create", "T-2", "--project", "demo", "--no-fetch",
                     "--root", str(tmp_path), "--mirrors-file", str(registry)]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["claim_bound"] is True
    assert read_local_claim_state(Path(created["worktree_path"]))["claim_token"] == app.tasks.get("demo", "T-2").claim_token

    # An explicit target works from outside the checkout, including project inference.
    (wt / ".dcp.toml").write_text('project = "demo"')
    pointer_path.unlink()
    monkeypatch.chdir(tmp_path)
    assert cli_main(["--db", str(db), "task", "context", "--worktree", str(wt), "--id", "T-1"]) == 0
    assert read_local_claim_state(wt)["claim_token"] == pointer["claim_token"]
    capsys.readouterr()

    # With no configured client, worktree create can carry a pre-existing mirror binding.
    monkeypatch.chdir(mirror)
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    assert cli_main(["worktree", "create", "T-2", "--branch", "custom-branch", "--project", "demo",
                     "--no-fetch", "--root", str(tmp_path / "offline"), "--mirrors-file", str(registry)]) == 0
    offline = json.loads(capsys.readouterr().out)
    assert offline["claim_bound"]
    assert read_local_claim_state(Path(offline["worktree_path"]))["claimed_at"] == read_local_claim_state(mirror)["claimed_at"]


def test_watch_failures_stale_claim_and_diagnostics(tmp_path, monkeypatch, capsys):
    from dcp.cli.workspace_guard import evaluate_task_watch, write_local_claim_state

    _git(tmp_path, "init")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "client.json"
    cfg.write_text(json.dumps({"origin": "https://test.invalid", "token_env_ref": "WATCH_AUTH"}))
    monkeypatch.setenv("DCP_CONFIG", str(cfg))
    monkeypatch.setenv("WATCH_AUTH", "private-bearer")
    write_local_claim_state("demo", "T-1", "private-claim", claimed_at=11)
    def denied(request, timeout):
        assert request.get_header("Authorization") == "Bearer private-bearer"
        raise urllib.error.HTTPError(request.full_url, 403, "denied", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", denied)
    for _ in range(2):
        assert evaluate_task_watch({}, cache_seconds=0) == {}
    assert evaluate_task_watch({}) == {}  # a cached failure does not count as a new read
    for args in (["hook", "inspect"], ["doctor"]):
        assert cli_main(args) == (1 if args == ["doctor"] else 0)
        captured = capsys.readouterr()
        raw = captured.err if args == ["doctor"] else captured.out
        assert "private-" not in raw
        status = json.loads(raw)["task_watch"]
        assert status["bound"] and status["config_resolved"] and status["token_resolved"]
        assert status["consecutive_failures"] == 2 and status["last_failure_reason"] == "HTTPError 403"

    ctx = dict(state="claimed", project_id="demo", task_id="T-1", notes={"claimed_at": 11},
               claim_token="other", spec_rev=2, acked_spec_rev=1, spec_changed=True,
               last_spec_change=None)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(json.dumps({"context": ctx}).encode()))
    for updates in ({"claim_token": "other"}, {"claim_token": "private-claim", "notes": {"claimed_at": 12}},
                    {"notes": {"claimed_at": 11}, "state": "escalated"}):
        ctx.update(updates)
        assert evaluate_task_watch({}, cache_seconds=0) == {}
        assert cli_main(["hook", "status"]) == 0
        health = json.loads(capsys.readouterr().out)["task_watch"]
        assert health["stale"] and health["consecutive_failures"] == 0 and health["last_failure_reason"] is None
    write_local_claim_state("demo", "T-1", "new-claim", claimed_at=13)
    ctx.update(state="claimed", claim_token="new-claim", notes={"claimed_at": 13})
    assert "UPDATED" in str(evaluate_task_watch({}))  # previous epoch's cache must miss


def test_watch_slow_reader_has_bounded_wait(tmp_path, monkeypatch):
    from dcp.cli import workspace_guard as guard
    _git(tmp_path, "init")
    guard.write_local_claim_state("p", "T-1", "token", cwd=tmp_path)
    release = threading.Event()
    monkeypatch.setattr(guard, "_fetch_watch_context", lambda *_: release.wait(3))
    try:
        start = time.monotonic()
        assert guard.evaluate_task_watch({"cwd": str(tmp_path)}, timeout_seconds=10) == {}
        assert time.monotonic() - start < 0.55
        cache = json.loads((tmp_path / ".git/dcp-task-watch-cache.json").read_text())
        assert cache["last_failure_reason"] == "timeout"
    finally:
        release.set()


def test_task_watch_prefers_spec_rev_with_context_fallback(tmp_path, monkeypatch):
    from dcp.cli import workspace_guard as guard

    _git(tmp_path, "init")
    guard.write_local_claim_state("demo", "T-1", "tok-sr", claimed_at=77, acked_spec_rev=1, cwd=tmp_path)
    cfg = tmp_path / "client.json"
    cfg.write_text(json.dumps({"origin": "https://test.invalid"}))
    monkeypatch.setenv("DCP_CONFIG", str(cfg))

    seen_urls: list[str] = []

    def new_server(request, timeout):
        seen_urls.append(request.full_url)
        return io.BytesIO(
            json.dumps(
                {
                    "project_id": "demo",
                    "task_id": "T-1",
                    "state": "claimed",
                    "claim_token": "tok-sr",
                    "claimed_at": 77,
                    "spec_rev": 2,
                    "acked_spec_rev": 1,
                    "spec_changed": True,
                    "last_spec_change": {"source": "task_update", "summary": "Narrow test"},
                    "patrol_guidance": [{"kind": "human_decision_guidance", "directive": "Run targeted pytest"}],
                }
            ).encode()
        )

    monkeypatch.setattr(urllib.request, "urlopen", new_server)
    out = guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=0)
    assert "Narrow test" in json.dumps(out)
    assert "人工决策指导：Run targeted pytest" in json.dumps(out, ensure_ascii=False)
    assert seen_urls == ["https://test.invalid/v1/projects/demo/tasks/T-1/spec-rev"]

    # Older server omitting claim_token from /spec-rev falls back cleanly to /context
    seen_urls.clear()

    def old_server(request, timeout):
        seen_urls.append(request.full_url)
        if request.full_url.endswith("/spec-rev"):
            return io.BytesIO(json.dumps({"project_id": "demo", "task_id": "T-1", "state": "claimed", "spec_rev": 2}).encode())
        return io.BytesIO(
            json.dumps(
                {
                    "context": {
                        "project_id": "demo",
                        "task_id": "T-1",
                        "state": "claimed",
                        "claim_token": "tok-sr",
                        "notes": {"claimed_at": 77},
                        "spec_rev": 2,
                        "acked_spec_rev": 1,
                        "spec_changed": True,
                        "last_spec_change": {"source": "task_update", "summary": "Fallback ok"},
                    }
                }
            ).encode()
        )

    monkeypatch.setattr(urllib.request, "urlopen", old_server)
    out_fb = guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=0)
    assert "Fallback ok" in json.dumps(out_fb)
    assert seen_urls == [
        "https://test.invalid/v1/projects/demo/tasks/T-1/spec-rev",
        "https://test.invalid/v1/projects/demo/tasks/T-1/context",
    ]


def test_task_watch_same_revision_remind_cooldown_and_ack_reset(tmp_path, monkeypatch):
    from dcp.cli import workspace_guard as guard

    _git(tmp_path, "init")
    guard.write_local_claim_state("demo", "T-1", "tok-1", claimed_at=10, acked_spec_rev=1, cwd=tmp_path)
    state = {
        "spec_rev": 2,
        "acked_spec_rev": 1,
        "spec_changed": True,
        "last_spec_change": {"source": "task_update", "summary": "Spec v2"},
    }
    monkeypatch.setattr(guard, "_fetch_watch_context", lambda *_a, **_k: dict(state))
    now_box = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now_box[0])

    # 1. First sight of rev 2 notifies immediately
    first = guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0)
    assert "rev 1 -> 2" in json.dumps(first)

    # 2. After fetch cache expires (20s) but inside 180s remind cooldown, same rev 2 stays silent
    now_box[0] = 1020.0
    assert guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0) == {}

    # 3. New revision (rev 3) bypasses rev 2 cooldown and notifies immediately
    now_box[0] = 1040.0
    state["spec_rev"] = 3
    third = guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0)
    assert "rev 1 -> 3" in json.dumps(third)

    # 4. Same rev 3 stays silent until 180s elapse, then reminds again
    now_box[0] = 1100.0
    assert guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0) == {}
    now_box[0] = 1230.0
    reminded = guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0)
    assert "rev 1 -> 3" in json.dumps(reminded)

    # 5. Acking rev 3 clears last_notified_rev/at and stays silent
    now_box[0] = 1260.0
    guard.update_local_claim_ack_rev("demo", "T-1", 3, claim_token="tok-1", cwd=tmp_path)
    state.update(acked_spec_rev=3, spec_changed=False)
    assert guard.evaluate_task_watch({"cwd": str(tmp_path)}, host="codex", cache_seconds=15.0, remind_cooldown_seconds=180.0) == {}
    cache = json.loads((tmp_path / ".git/dcp-task-watch-cache.json").read_text())
    assert "last_notified_rev" not in cache and "last_notified_at" not in cache


def test_canonical_remote_resolution_is_local_and_ordered(tmp_path):
    from dcp.cli.workspace_guard import resolve_canonical_remote
    assert resolve_canonical_remote(tmp_path) == "canonical-local"
    _git(tmp_path, "init")
    for name in ("zeta", "alpha", "origin", "dcp-backup", "canonical-other", "dcp-local", "canonical-local"):
        _git(tmp_path, "remote", "add", name, f"https://offline.invalid/{name}.git")
    assert resolve_canonical_remote(tmp_path, repo_path_hint="/zeta.git") == "zeta"
    _git(tmp_path, "config", "dcp.canonicalRemote", "alpha")
    _git(tmp_path, "config", "dcp.landRemote", "origin")
    assert resolve_canonical_remote(tmp_path, repo_path_hint="/zeta.git") == "origin"
    (tmp_path / ".dcp.toml").write_text('land_remote = "alpha"\n[workspace_guard]\ncanonical_remote = "zeta"\n')
    assert resolve_canonical_remote(tmp_path) == "zeta"
    assert resolve_canonical_remote(tmp_path, raw_doc={"land_remote": "alpha"}) == "alpha"
    _git(tmp_path, "config", "--unset", "dcp.landRemote")
    assert resolve_canonical_remote(tmp_path, raw_doc={}) == "alpha"
    _git(tmp_path, "config", "--unset", "dcp.canonicalRemote")
    for name in ("canonical-local", "dcp-local", "canonical-other", "dcp-backup", "origin", "alpha", "zeta"):
        assert resolve_canonical_remote(tmp_path, raw_doc={}) == name
        _git(tmp_path, "remote", "remove", name)


def test_case_distinct_remote_paths_preserve_exact_checkout_hint(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "remote", "add", "archive", "/srv/Repo.git")
    _git(tmp_path, "remote", "add", "origin", "/srv/repo.git")
    registry = tmp_path / "mirrors.json"
    with pytest.raises(ValueError, match="ambiguous canonical remote"):
        register_local_mirror("sample", tmp_path, repo_path_hint="/srv/REPO.git", registry_path=registry)
    assert not registry.exists()
    register_local_mirror("sample", tmp_path, repo_path_hint="/srv/repo.git", registry_path=registry)
    entry = load_mirrors_registry(registry)["sample"]
    assert entry["canonical_remote"] == "origin"
    assert entry["remote_urls"] == ["/srv/Repo", "/srv/repo"]


def test_failed_cancelled_uncertain_land_never_passes_land_commit_or_marks_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import importlib
    cli_mod = importlib.import_module("dcp.cli.main")
    from dcp.cli.worktree_gc import read_landed_commit

    mirrors_file = tmp_path / "local_mirrors.json"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.delenv("DCP_NO_AUTO_MIRROR_SYNC", raising=False)
    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "landfail")
    register_local_mirror("landfail", mirror, registry_path=mirrors_file)

    wt = tmp_path / "landfail-wt"
    _git(mirror, "worktree", "add", "-b", "dcp/t-fail", str(wt), "HEAD")
    head_sha = _git(wt, "rev-parse", "HEAD")

    spawned: list[list[str]] = []
    real_popen = subprocess.Popen

    def _intercept_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and "mirror" in cmd and "sync" in cmd:
            spawned.append(list(cmd))
            return object()
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("dcp.cli.workspace_guard.subprocess.Popen", _intercept_popen)

    for bad_state in ("failed", "cancelled", "uncertain", "cancel_requested"):
        spawned.clear()
        ok = trigger_background_mirror_sync(
            "landfail",
            operation_id="op-bad",
            operation_state=bad_state,
            registry_path=mirrors_file,
            land_worktree=wt,
            land_commit=head_sha,
        )
        assert ok is True
        assert "--land-worktree" not in spawned[0]
        assert "--land-commit" not in spawned[0]

    for good_state in ("succeeded", "queued", "running"):
        spawned.clear()
        ok = trigger_background_mirror_sync(
            "landfail",
            operation_id="op-ok",
            operation_state=good_state,
            registry_path=mirrors_file,
            land_worktree=wt,
            land_commit=head_sha,
        )
        assert ok is True
        assert "--land-worktree" in spawned[0]
        assert "--land-commit" in spawned[0]

    # End-to-end `cmd == "land"` with failed/cancelled/uncertain response must not trigger sync or mark landed
    triggered: list[dict[str, Any]] = []
    monkeypatch.setattr(cli_mod, "trigger_background_mirror_sync", lambda *a, **kw: triggered.append(kw) or True)
    monkeypatch.chdir(wt)
    for bad_state in ("failed", "cancelled", "uncertain"):
        fake_client = type(
            "FakeRemoteClient",
            (),
            {
                "is_local": False,
                "request": lambda self, method, path, payload=None, _st=bad_state: {
                    "operation": {"operation_id": f"op-{_st}", "state": _st, "payload": {"commit_sha": head_sha}}
                },
            },
        )()
        args = cli_mod.build_parser().parse_args(
            ["--core-url", "http://127.0.0.1:9", "land", "--project", "landfail", "--commit", head_sha, "--no-preflight"]
        )
        rc = cli_mod._dispatch_command(args, fake_client)
        capsys.readouterr()
        assert rc != 0
        assert triggered == []
        assert read_landed_commit(wt, "landfail") is None


def test_workspace_guard_boundary_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from dcp.cli import workspace_guard as guard
    from dcp.cli import worktree_env, worktree_hooks

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))

    # 1. Explicit core_url takes precedence in read_client_origin_and_token even with config_path
    cfg = tmp_path / "client.toml"
    cfg.write_text('origin = "https://from-config.invalid"\n', encoding="utf-8")
    monkeypatch.setenv("EXPLICIT_TOK", "tok-override")
    assert guard.read_client_origin_and_token(
        config_path=cfg, core_url="https://explicit.invalid", token_env="EXPLICIT_TOK"
    ) == ("https://explicit.invalid", "tok-override")

    # 2. Linux systemd ExecStart escapes %, $, \, ", and spaces
    sd_dir = tmp_path / "systemd"
    lin = install_mirror_daemon(
        dcp_bin='/opt/my dir/100%$bin/d"cp',
        platform_override="linux",
        systemd_user_dir=sd_dir,
        load_service=False,
    )
    svc_text = Path(lin["service_path"]).read_text(encoding="utf-8")
    assert 'ExecStart="/opt/my dir/100%%$$bin/d\\"cp" "mirror" "sync" "--all" "--quiet"' in svc_text

    # 3. Malformed behind_warn_commits in local_mirrors.json falls back without crashing
    reg = tmp_path / "bad_behind.json"
    reg.write_text(
        json.dumps(
            {
                "version": 1,
                "projects": {
                    "p1": {"mirror_repo_path": str(tmp_path), "behind_warn_commits": "bad"},
                    "p2": {"mirror_repo_path": str(tmp_path), "behind_warn_commits": True},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_mirrors_registry(reg)
    assert loaded["p1"]["behind_warn_commits"] == guard.DEFAULT_BEHIND_WARN_COMMITS
    assert loaded["p2"]["behind_warn_commits"] == guard.DEFAULT_BEHIND_WARN_COMMITS

    # 4. Concurrent register_local_mirror calls lose zero entries under file lock
    conc_reg = tmp_path / "concurrent_mirrors.json"
    repos = []
    for idx in range(6):
        r = tmp_path / f"repo-{idx}"
        r.mkdir()
        _git(r, "init", "-b", "main")
        repos.append((f"proj-{idx}", r))

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda pair: register_local_mirror(pair[0], pair[1], registry_path=conc_reg), repos))
    assert set(load_mirrors_registry(conc_reg)) == {f"proj-{idx}" for idx in range(6)}

    # 5. evaluate_task_watch starts HTTP deadline AFTER evaluate_guard_watch_message
    watch_repo = tmp_path / "watch-repo"
    watch_repo.mkdir()
    _git(watch_repo, "init", "-b", "main")
    guard.write_local_claim_state("demo", "T-1", "tok-w", claimed_at=1, acked_spec_rev=1, cwd=watch_repo)
    monkeypatch.setattr(
        guard,
        "evaluate_guard_watch_message",
        lambda *a, **kw: (time.sleep(0.12), None)[1],
    )
    monkeypatch.setattr(
        guard,
        "_fetch_watch_context",
        lambda *a, **kw: (
            time.sleep(0.03),
            {"spec_rev": 2, "acked_spec_rev": 1, "spec_changed": True, "last_spec_change": {"summary": "ok"}},
        )[1],
    )
    out = guard.evaluate_task_watch({"cwd": str(watch_repo)}, host="codex", cache_seconds=0, timeout_seconds=0.1)
    assert "rev 1 -> 2" in json.dumps(out)

    # 6. create_worktree rolls back worktree, branch, and port slot on unexpected hydrate failure
    _, primary, _ = _init_canonical_and_mirror(tmp_path, "rollback")
    rb_reg = tmp_path / "rb_mirrors.json"
    register_local_mirror("rollback", primary, registry_path=rb_reg)
    wt_root = tmp_path / "rb-wts"
    monkeypatch.setattr(worktree_env, "hydrate", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("hydrate exploded")))
    with pytest.raises(RuntimeError, match="hydrate exploded"):
        guard.create_worktree("T-boom", project_id="rollback", root_dir=wt_root, registry_path=rb_reg, fetch=False)
    assert not (wt_root / "rollback-t-boom").exists()
    assert _git(primary, "branch", "--list", "dcp/t-boom") == ""
    assert worktree_hooks.snapshot(prune=False) == {}
