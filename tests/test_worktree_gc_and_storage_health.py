"""Tests for worktree landed-head GC, ignored-dir staging, orphan sweeps, auto-GC, and storage health."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from dcp.cli import storage_health, worktree_gc, worktree_hooks
from dcp.cli.land_receipt import finish_land
from dcp.cli.main import main
from dcp.cli.workspace_guard import (
    create_worktree,
    gc_worktrees,
    register_local_mirror,
    run_doctor,
    sync_mirrors,
)
from test_guide_worktree_ux import _git, _init_bare_and_mirror


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "local_mirrors.json"))
    monkeypatch.setenv("DCP_WORKTREES_FILE", str(tmp_path / "worktrees.toml"))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    monkeypatch.delenv("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", raising=False)
    bare, primary = _init_bare_and_mirror(tmp_path)
    (primary / ".dcp.toml").write_text(
        f'project = "demo"\n[worktree]\nroot_dir = "{(tmp_path / "wt-root").as_posix()}"\n',
        encoding="utf-8",
    )
    (primary / ".gitignore").write_text(".venv/\nnode_modules/\n", encoding="utf-8")
    _git(primary, "add", ".dcp.toml", ".gitignore")
    _git(primary, "commit", "-m", "configure worktree root and gitignore")
    _git(primary, "push", "origin", "main")
    register_local_mirror("demo", primary)
    monkeypatch.chdir(tmp_path)
    return tmp_path, bare, primary


def test_landed_exact_head_enables_squash_merged_gc_and_revokes_on_new_commit(env_setup):
    tmp_path, _, primary = env_setup
    created = create_worktree("T-1", project_id="demo", fetch=False)
    wt = Path(created["worktree_path"])

    # Make a branch commit that is NOT an ancestor of main (simulates squash merge).
    (wt / "feature.txt").write_text("v1\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "feature commit")
    head_sha = _git(wt, "rev-parse", "HEAD")

    # Primary checkout must never be marked as a landed linked worktree.
    assert worktree_gc.mark_landed_worktree("demo", head_sha, cwd=primary) is None

    # Before marking, unmerged & behind=0 worktree is NOT removable.
    before = gc_worktrees(project_id="demo", apply=False)["projects"][0]["linked_worktrees"][0]
    assert not before["merged_into_main"]
    assert not before["landed_exact_head"]
    assert not before["removable_candidate"]

    # Mark exact landed commit via finish_land path (also keeps working tree clean).
    emitted = []
    old_cwd = Path.cwd()
    os.chdir(wt)
    try:
        rc = finish_land(
            client=None,
            args=type("A", (), {"wait": None, "task_id": "T-1", "commit": head_sha})(),
            pid="demo",
            receipt={"operation": {"operation_id": "op-1", "state": "succeeded", "payload": {"commit_sha": head_sha}}},
            emit=emitted.append,
        )
    finally:
        os.chdir(old_cwd)
    assert rc == 0
    assert _git(wt, "status", "--porcelain") == ""

    # Within default grace window (10 min), recently landed worktree is safely retained;
    # once past grace (or landed_grace_seconds=0), it is eligible without waiting stale_commits.
    held = gc_worktrees(project_id="demo", apply=False)["projects"][0]["linked_worktrees"][0]
    assert held["landed_exact_head"] is True
    assert held["removable_candidate"] is False

    ready = gc_worktrees(project_id="demo", apply=False, landed_grace_seconds=0)["projects"][0]["linked_worktrees"][0]
    assert ready["landed_exact_head"] is True
    assert ready["removable_candidate"] is True

    # Any new commit revokes landed_exact_head immediately.
    (wt / "feature.txt").write_text("v2\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "follow-up commit")
    after_new_commit = gc_worktrees(project_id="demo", apply=False, landed_grace_seconds=0)["projects"][0]["linked_worktrees"][0]
    assert after_new_commit["landed_exact_head"] is False
    assert after_new_commit["removable_candidate"] is False

    # Re-mark the new HEAD and verify apply removes it cleanly once grace elapses.
    new_head = _git(wt, "rev-parse", "HEAD")
    assert worktree_gc.mark_landed_worktree("demo", new_head, cwd=wt) is not None
    applied = gc_worktrees(project_id="demo", apply=True, landed_grace_seconds=0)["projects"][0]
    assert applied["removed_count"] == 1
    assert not wt.exists()


def test_ignored_heavy_dir_staging_and_empty_wrapper_parent_cleanup(env_setup):
    tmp_path, _, primary = env_setup
    wrapper = tmp_path / "codex-style" / "task-123"
    wrapper.mkdir(parents=True)
    wt = wrapper / "demo"
    _git(primary, "worktree", "add", "-b", "dcp/wrap-1", str(wt), "origin/main")

    # Populate a git-ignored .venv with a read-only file inside.
    venv_lib = wt / ".venv" / "lib"
    venv_lib.mkdir(parents=True)
    ro_file = venv_lib / "readonly.so"
    ro_file.write_bytes(b"binary")
    ro_file.chmod(0o444)

    res = gc_worktrees(project_id="demo", apply=True)["projects"][0]
    assert res["removed_count"] == 1
    assert not wt.exists()
    # Wrapper parent became empty and was removed, while grandparent remains intact.
    assert not wrapper.exists()
    assert wrapper.parent.is_dir()
    # Zero leftover staged trash directories.
    assert not list(wrapper.parent.glob(f"{worktree_gc.TRASH_PREFIX}*"))


def test_ignored_dir_staging_rolls_back_when_git_remove_fails(env_setup):
    tmp_path, _, primary = env_setup
    created = create_worktree("T-rb", project_id="demo", fetch=False)
    wt = Path(created["worktree_path"])
    (wt / ".venv" / "bin").mkdir(parents=True)
    (wt / ".venv" / "bin" / "marker").write_text("keep", encoding="utf-8")

    def fake_git(repo, *args, timeout=15):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(["git", *args], 1, stdout="", stderr="simulated remove failure")
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)

    receipt = worktree_hooks.collect(
        primary,
        wt,
        "demo",
        "refs/heads/dcp/t-rb",
        None,
        remove=True,
        enabled=False,
        force=False,
        git=fake_git,
    )
    assert receipt["removed"] is False
    assert "simulated remove failure" in receipt["remove_error"]
    assert (wt / ".venv" / "bin" / "marker").read_text(encoding="utf-8") == "keep"
    assert not list(wt.parent.glob(f"{worktree_gc.TRASH_PREFIX}*"))


def test_orphan_and_trash_directory_sweep(env_setup):
    tmp_path, _, _ = env_setup
    wt_root = tmp_path / "wt-root"
    wt_root.mkdir(parents=True, exist_ok=True)
    old_ts = time.time() - 48 * 3600

    stale_orphan = wt_root / "demo-stale-orphan"
    stale_orphan.mkdir()
    (stale_orphan / "junk.txt").write_text("x", encoding="utf-8")
    os.utime(stale_orphan, (old_ts, old_ts))

    fresh_orphan = wt_root / "demo-fresh-orphan"
    fresh_orphan.mkdir()

    with_git = wt_root / "demo-has-git"
    with_git.mkdir()
    (with_git / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    os.utime(with_git, (old_ts, old_ts))

    stale_trash = wt_root / f"{worktree_gc.TRASH_PREFIX}abc123-.venv"
    stale_trash.mkdir()
    os.utime(stale_trash, (old_ts, old_ts))

    dry = gc_worktrees(project_id="demo", apply=False)["projects"][0]
    found = {Path(c["path"]).name: c["kind"] for c in dry["orphan_candidates"]}
    assert found == {"demo-stale-orphan": "orphan", f"{worktree_gc.TRASH_PREFIX}abc123-.venv": "trash"}
    assert dry["orphans_removed"] == 0

    applied = gc_worktrees(project_id="demo", apply=True)["projects"][0]
    assert applied["orphans_removed"] == 2
    assert not stale_orphan.exists()
    assert not stale_trash.exists()
    assert fresh_orphan.exists()
    assert with_git.exists()


def _age_worktree(wt: Path, age_seconds: float) -> None:
    old_ts = time.time() - age_seconds
    for p in (wt, wt / ".git"):
        if p.exists():
            os.utime(p, (old_ts, old_ts))
    git_head = Path(_git(wt, "rev-parse", "--git-path", "HEAD"))
    if not git_head.is_absolute():
        git_head = (wt / git_head).resolve()
    if git_head.exists():
        os.utime(git_head, (old_ts, old_ts))


def test_sync_mirrors_throttled_auto_gc_and_land_mark(env_setup, monkeypatch: pytest.MonkeyPatch):
    tmp_path, _, _ = env_setup
    created_aged = create_worktree("T-auto", project_id="demo", fetch=False)
    wt_aged = Path(created_aged["worktree_path"])
    _age_worktree(wt_aged, 7200)

    created_fresh = create_worktree("T-fresh", project_id="demo", fetch=False)
    wt_fresh = Path(created_fresh["worktree_path"])

    # Disable auto-gc via env
    monkeypatch.setenv("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", "0")
    res_disabled = sync_mirrors(sync_all=True)
    assert res_disabled["auto_worktree_gc"]["status"] == "disabled"
    assert wt_aged.exists() and wt_fresh.exists()

    # Enable auto-gc: first run cleans aged merged worktree, retains freshly created worktree,
    # and second run is throttled.
    monkeypatch.setenv("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", "3600")
    res_first = sync_mirrors(sync_all=True)
    assert res_first["auto_worktree_gc"]["status"] == "completed"
    assert res_first["auto_worktree_gc"]["removed_worktrees"] == 1
    assert not wt_aged.exists()
    assert wt_fresh.exists()

    res_second = sync_mirrors(sync_all=True)
    assert res_second["auto_worktree_gc"]["status"] == "throttled"

    # Single-project sync with --land-worktree / --land-commit marks dcp-landed.json
    created2 = create_worktree("T-async", project_id="demo", fetch=False)
    wt2 = Path(created2["worktree_path"])
    (wt2 / "x.txt").write_text("ok\n", encoding="utf-8")
    _git(wt2, "add", "x.txt")
    _git(wt2, "commit", "-m", "async land commit")
    sha2 = _git(wt2, "rev-parse", "HEAD")

    res_mark = sync_mirrors(project_id="demo", land_worktree=str(wt2), land_commit=sha2)
    assert res_mark.get("landed_worktree_marked") is True
    assert worktree_gc.read_landed_commit(wt2, "demo") == sha2


def test_storage_health_and_doctor_advisories(env_setup, capsys: pytest.CaptureFixture[str]):
    tmp_path, _, _ = env_setup
    state_dir = tmp_path / "state"
    pack_dir = state_dir / "preland-repos" / "demo" / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for idx in range(26):
        (pack_dir / f"pack-{idx:02d}.pack").write_bytes(b"p")

    wt_root = tmp_path / "wt-root"
    wt_root.mkdir(parents=True, exist_ok=True)
    (wt_root / "demo-stray").mkdir()

    report = storage_health.inspect_local_storage(
        [{"project_id": "demo", "mirror_repo_path": str(tmp_path / "mirror"), "worktree_count": 20, "prunable_worktrees": 0}],
        registry_path=tmp_path / "local_mirrors.json",
        state_dir=state_dir,
        min_free_gib=1e9,  # force low-disk warning deterministically
        warn_worktrees=15,
        warn_pack_count=25,
    )
    assert report["healthy"] is False
    assert any("Low local disk" in w for w in report["warnings"])
    assert any("20 linked worktrees" in w for w in report["warnings"])
    assert any("orphan" in w for w in report["warnings"])
    assert any("26 Git packfiles" in w for w in report["warnings"])

    doc = run_doctor(
        registry_path=tmp_path / "local_mirrors.json",
        antigravity_config=tmp_path / "agy.json",
        codex_hooks_config=tmp_path / "codex.json",
        codex_toml_config=tmp_path / "codex.toml",
        claude_config=tmp_path / "claude.json",
        launch_agents_dir=tmp_path / "LaunchAgents",
        platform_override="darwin",
        check_runtime=False,
    )
    assert "storage" in doc
    assert doc["storage"]["daemon_repos"][0]["pack_count"] == 26
    assert main(["mirror", "sync", "--project", "demo", "--no-auto-gc"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "auto_worktree_gc" not in out


def test_doctor_cli_includes_local_storage_advisories_without_breaking_delivery(
    env_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from test_docs_as_caller import make_app

    tmp_path, bare, primary = env_setup
    state_dir = tmp_path / "state"
    pack_dir = state_dir / "preland-repos" / "demo" / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for idx in range(30):
        (pack_dir / f"pack-{idx:02d}.pack").write_bytes(b"p")

    app = make_app(tmp_path)
    proj = app.projects.get("demo").spec
    proj.config["verify"] = {
        "executor": "local_sandbox",
        "repo_path": str(bare),
        "commands": [{"name": "ok", "cmd": ["true"]}],
    }
    app.projects.update_config(proj)
    _git(primary, "remote", "add", "dcp-local", str(bare))
    _git(bare, "config", "--local", "dcp.source", str(primary))
    (primary / ".dcp.toml").write_text('project = "demo"\nland_remote = "dcp-local"\n', encoding="utf-8")
    monkeypatch.chdir(primary)
    rc = main(["--db", str(app.db.path), "doctor", "--project", "demo", "--mirrors-file", str(tmp_path / "local_mirrors.json")])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["local_storage"]["healthy"] is False
    assert payload["local_storage"]["daemon_repos"][0]["pack_count"] == 30
    assert any("30 Git packfiles" in msg for msg in payload["advisories"])
    assert any("dcp mirror gc" in msg for msg in payload["advisories"])
    assert not any("gc --prune=now" in msg for msg in payload["advisories"])


def test_gc_protects_active_claim_unmerged_ahead_branch_and_honors_grace_overrides(
    env_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from dcp.cli.workspace_guard import write_local_claim_state

    tmp_path, _, primary = env_setup

    # 1. Active claim on a zero-commit worktree must NEVER be deleted before landing
    wt_claimed = Path(create_worktree("T-claim", project_id="demo", fetch=False)["worktree_path"])
    assert write_local_claim_state("demo", "T-claim", "tok-live", cwd=wt_claimed) is not None
    res_claim = gc_worktrees(project_id="demo", apply=True)["projects"][0]["linked_worktrees"]
    row_claim = next(r for r in res_claim if r["path"] == str(wt_claimed.resolve()))
    assert row_claim["removable_candidate"] is False
    assert row_claim["removed"] is False
    assert "Active DCP claim" in row_claim.get("retain_reason", "")
    assert wt_claimed.exists()

    # 2. Named branch with unmerged commits ahead of canonical main must NEVER be deleted even when stale
    wt_ahead = Path(create_worktree("T-ahead", project_id="demo", fetch=False)["worktree_path"])
    (wt_ahead / "wip.txt").write_text("unmerged work\n", encoding="utf-8")
    _git(wt_ahead, "add", "wip.txt")
    _git(wt_ahead, "commit", "-m", "unmerged feature commit")

    for idx in range(3):
        (primary / f"main-{idx}.txt").write_text(f"{idx}\n", encoding="utf-8")
        _git(primary, "add", f"main-{idx}.txt")
        _git(primary, "commit", "-m", f"advance main {idx}")
    _git(primary, "push", "origin", "main")
    _git(primary, "fetch", "origin", "main")

    res_ahead = gc_worktrees(project_id="demo", stale_commits=2, apply=True)["projects"][0]["linked_worktrees"]
    row_ahead = next(r for r in res_ahead if r["path"] == str(wt_ahead.resolve()))
    assert row_ahead["behind_count"] >= 3
    assert row_ahead["ahead_count"] == 1
    assert row_ahead["removable_candidate"] is False
    assert row_ahead["removed"] is False
    assert "unmerged commit" in row_ahead.get("retain_reason", "")
    assert wt_ahead.exists()

    # 3. Freshly landed stale worktree is still protected within grace, then immediately reclaimed via
    # reclaim_landed_worktree() and CLI `--landed-grace-seconds 0`
    ahead_sha = _git(wt_ahead, "rev-parse", "HEAD")
    worktree_gc.mark_landed_worktree("demo", ahead_sha, cwd=wt_ahead)
    held = gc_worktrees(project_id="demo", stale_commits=2, apply=True)["projects"][0]["linked_worktrees"]
    row_held = next(r for r in held if r["path"] == str(wt_ahead.resolve()))
    assert row_held["landed_exact_head"] is True
    assert row_held["removable_candidate"] is False
    assert wt_ahead.exists()

    reclaimed = worktree_gc.reclaim_landed_worktree("demo", wt_ahead, ahead_sha)
    assert reclaimed["target_removed"] is True
    assert not wt_ahead.exists()

    # 4. `maybe_auto_gc_worktrees` honors `DCP_WORKTREE_LANDED_GRACE_SECONDS=0`
    wt_env = Path(create_worktree("T-envgrace", project_id="demo", fetch=False)["worktree_path"])
    (wt_env / "e.txt").write_text("env\n", encoding="utf-8")
    _git(wt_env, "add", "e.txt")
    _git(wt_env, "commit", "-m", "env grace commit")
    worktree_gc.mark_landed_worktree("demo", _git(wt_env, "rev-parse", "HEAD"), cwd=wt_env)
    monkeypatch.setenv("DCP_WORKTREE_LANDED_GRACE_SECONDS", "0")
    auto = worktree_gc.maybe_auto_gc_worktrees(interval_seconds=60.0)
    assert auto["status"] == "completed"
    assert auto["removed_worktrees"] == 1
    assert not wt_env.exists()

    # 5. CLI `--landed-grace-seconds 0` immediately reclaims a freshly landed worktree
    monkeypatch.delenv("DCP_WORKTREE_LANDED_GRACE_SECONDS", raising=False)
    wt_cli = Path(create_worktree("T-cligrace", project_id="demo", fetch=False)["worktree_path"])
    (wt_cli / "c.txt").write_text("cli\n", encoding="utf-8")
    _git(wt_cli, "add", "c.txt")
    _git(wt_cli, "commit", "-m", "cli grace commit")
    worktree_gc.mark_landed_worktree("demo", _git(wt_cli, "rev-parse", "HEAD"), cwd=wt_cli)
    assert main(["worktree", "gc", "--project", "demo", "--apply", "--landed-grace-seconds", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["projects"][0]["removed_count"] == 1
    assert not wt_cli.exists()


def test_orphan_sweep_skips_registered_ancestors_and_cwd_and_rm_readonly_preserves_symlink_target(env_setup):
    tmp_path, _, primary = env_setup
    wt_root = tmp_path / "wt-root"
    wt_root.mkdir(parents=True, exist_ok=True)
    old_ts = time.time() - 48 * 3600

    # Nested active worktree inside a project-prefixed wrapper directory
    wrapper = wt_root / "demo-wrapper"
    nested_wt = wrapper / "nested-wt"
    wrapper.mkdir()
    _git(primary, "worktree", "add", "-b", "dcp/nested", str(nested_wt), "origin/main")
    (nested_wt / "wip.txt").write_text("keep\n", encoding="utf-8")
    os.utime(wrapper, (old_ts, old_ts))

    # Directory containing current working directory
    cwd_orphan = wt_root / "demo-active-cwd"
    cwd_sub = cwd_orphan / "subdir"
    cwd_sub.mkdir(parents=True)
    os.utime(cwd_orphan, (old_ts, old_ts))

    res = gc_worktrees(project_id="demo", apply=True, cwd=cwd_sub)["projects"][0]
    assert res["orphans_removed"] == 0
    assert res["orphan_candidates"] == []
    assert wrapper.is_dir() and nested_wt.is_dir()
    assert cwd_sub.is_dir()

    # safe_rmtree on a read-only directory containing a symlink must NOT chmod the symlink target
    shared_target_dir = tmp_path / "shared-ro-target"
    shared_target_dir.mkdir()
    shared_file = shared_target_dir / "model.bin"
    shared_file.write_bytes(b"weights")
    shared_file.chmod(0o444)
    shared_target_dir.chmod(0o555)

    ro_tree = tmp_path / "to-delete"
    ro_tree.mkdir()
    (ro_tree / "link-dir").symlink_to(shared_target_dir)
    (ro_tree / "link-file").symlink_to(shared_file)
    ro_tree.chmod(0o555)
    try:
        assert worktree_gc.safe_rmtree(ro_tree) is True
        assert not ro_tree.exists()
        assert (shared_file.stat().st_mode & 0o777) == 0o444
        assert (shared_target_dir.stat().st_mode & 0o777) == 0o555
    finally:
        shared_target_dir.chmod(0o755)
        shared_file.chmod(0o644)


def test_storage_health_empty_mirror_path_does_not_resolve_cwd(env_setup, monkeypatch: pytest.MonkeyPatch):
    tmp_path, _, primary = env_setup
    monkeypatch.chdir(primary)
    report = storage_health.inspect_local_storage(
        [{"project_id": "missing-path", "mirror_repo_path": "", "worktree_count": 0, "prunable_worktrees": 0}],
        registry_path=tmp_path / "local_mirrors.json",
        state_dir=tmp_path / "state",
        min_free_gib=0.0,
    )
    assert report["worktrees"][0]["worktree_root"] is None
    assert report["worktrees"][0]["orphan_dirs"] == 0
