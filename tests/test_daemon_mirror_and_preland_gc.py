"""Tests for daemon_mirror pack compaction, shared bare mirrors, pre-land post-drain GC & compound_auto."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from dcp.cli import daemon_mirror, pre_land_worker
from dcp.cli.main import main
from test_guide_worktree_ux import _git, _init_bare_and_mirror


def _create_multiple_packs(repo: Path, count: int) -> int:
    """Create `count` distinct Git packfiles in `repo` via repack-free commits + git pack-objects."""
    for idx in range(count):
        (repo / f"f{idx}.txt").write_text(f"payload-{idx}\n", encoding="utf-8")
        _git(repo, "add", f"f{idx}.txt")
        _git(repo, "commit", "-m", f"commit {idx}")
        rev = _git(repo, "rev-parse", "HEAD")
        pack_dir = repo / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["git", "-C", str(repo), "pack-objects", "--quiet", str(pack_dir / f"pack-manual-{idx}")],
            input=f"{rev}\n",
            text=True,
            capture_output=True,
            check=True,
        )
        assert proc.returncode == 0
    return daemon_mirror.count_packfiles(repo)


def test_compact_repo_threshold_and_force_behavior(tmp_path: Path):
    _, repo = _init_bare_and_mirror(tmp_path)
    packs = _create_multiple_packs(repo, 4)
    assert packs >= 4

    # Below threshold -> skipped
    skipped = daemon_mirror.compact_repo_if_needed(repo, pack_threshold=packs + 5)
    assert skipped["status"] == "skipped_below_threshold"
    assert daemon_mirror.count_packfiles(repo) == packs

    # Threshold disabled (0) -> disabled
    disabled = daemon_mirror.compact_repo_if_needed(repo, pack_threshold=0)
    assert disabled["status"] == "disabled"

    # At/above threshold -> compacted down to 1 packfile
    compacted = daemon_mirror.compact_repo_if_needed(repo, pack_threshold=4)
    assert compacted["status"] == "compacted"
    assert compacted["packs_before"] >= 4
    assert compacted["packs_after"] <= 1


def test_shared_daemon_mirror_sync_and_alternates_deduplication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))
    bare, work = _init_bare_and_mirror(tmp_path)

    # Create shared bare mirror via CLI `dcp mirror gc --sync-shared-project`
    rc = main([
        "mirror", "gc",
        "--state-dir", str(state_dir),
        "--sync-shared-project", "demo",
        "--remote-url", str(bare),
        "--branch", "main",
    ])
    assert rc == 0
    first = json.loads(capsys.readouterr().out)
    mirror_path = Path(first["mirror_path"])
    assert first["created"] is True
    assert (mirror_path / "HEAD").is_file()

    # Push a new commit to canonical bare repo, sync again -> updated without recreating
    (work / "README.md").write_text("# updated\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "update readme")
    _git(work, "push", "origin", "main")
    new_sha = _git(work, "rev-parse", "HEAD")

    synced = daemon_mirror.sync_shared_daemon_mirror("demo", str(bare), state_dir=state_dir)
    assert synced["created"] is False
    assert _git(mirror_path, "rev-parse", "refs/heads/main") == new_sha

    # Attach alternates from a satellite daemon repo and repack locally
    satellite = state_dir / "preland-repos" / "demo"
    subprocess.run(["git", "clone", str(bare), str(satellite)], check=True, capture_output=True)
    assert daemon_mirror.attach_mirror_alternates(satellite, mirror_path, repack_local=True) is True
    alt_text = (satellite / ".git" / "objects" / "info" / "alternates").read_text(encoding="utf-8")
    assert str((mirror_path / "objects").resolve()) in alt_text
    assert _git(satellite, "rev-parse", "HEAD") == new_sha

    # Compact all daemon repos via CLI `dcp mirror gc --force`
    rc2 = main(["mirror", "gc", "--state-dir", str(state_dir), "--force"])
    assert rc2 == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["scanned"] >= 2
    assert summary["compacted"] >= 2


def test_pre_land_drain_compacts_workdir_once_slots_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, repo = _init_bare_and_mirror(tmp_path)
    packs = _create_multiple_packs(repo, 3)
    assert packs >= 3

    monkeypatch.setenv("DCP_PRELAND_GC_PACK_THRESHOLD", "3")
    calls = {"n": 0}

    def claim(_worker_id):
        if calls["n"] >= 2:
            return None
        calls["n"] += 1
        return {"job": {"fingerprint": f"fp-{calls['n']}"}}

    def review(worker_id, item, _git_lock):
        return {"worker_id": worker_id, "fp": item["job"]["fingerprint"]}

    args = SimpleNamespace(concurrency=2, max_jobs=4, worker_id="w", workdir=repo)
    results = pre_land_worker.drain_pre_land_slots(args, claim, review)
    assert len(results) == 2
    assert daemon_mirror.count_packfiles(repo) <= 1


def test_compound_auto_script_syntax_and_pack_gc_guard():
    script = Path(__file__).resolve().parents[1] / "scripts" / "compound_auto.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    text = script.read_text(encoding="utf-8")
    assert "DCP_COMPOUND_GC_PACK_THRESHOLD" in text
    assert "daemon-mirrors" in text
    assert "gc --prune=now" in text
