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


def test_shared_bare_mirror_compaction_preserves_borrowed_alternates_objects(tmp_path: Path):
    state_dir = tmp_path / "state"
    bare, work = _init_bare_and_mirror(tmp_path)
    c1 = _git(work, "rev-parse", "HEAD")

    # Commit c2 (packed in mirror) and c3 (loose in mirror)
    (work / "b.txt").write_text("borrowed-packed\n", encoding="utf-8")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-m", "c2")
    _git(work, "push", "origin", "main")
    c2 = _git(work, "rev-parse", "HEAD")

    synced1 = daemon_mirror.sync_shared_daemon_mirror("demo", str(bare), state_dir=state_dir)
    mirror_path = Path(synced1["mirror_path"])
    subprocess.run(["git", "--git-dir", str(mirror_path), "repack", "-ad", "--quiet"], check=True)
    subprocess.run(["git", "--git-dir", str(mirror_path), "prune-packed", "--quiet"], check=True)

    (work / "c.txt").write_text("borrowed-loose\n", encoding="utf-8")
    _git(work, "add", "c.txt")
    _git(work, "commit", "-m", "c3")
    _git(work, "push", "origin", "main")
    c3 = _git(work, "rev-parse", "HEAD")
    daemon_mirror.sync_shared_daemon_mirror("demo", str(bare), state_dir=state_dir)

    # Satellite borrows objects from shared bare mirror and drops local duplicates
    satellite = state_dir / "preland-repos" / "demo"
    subprocess.run(["git", "clone", str(bare), str(satellite)], check=True, capture_output=True)
    assert daemon_mirror.attach_mirror_alternates(satellite, mirror_path, repack_local=True) is True
    assert _git(satellite, "rev-parse", "HEAD") == c3

    # Rewind canonical bare main back to c1 so c2/c3 become unreachable inside mirror_path
    subprocess.run(["git", "--git-dir", str(bare), "update-ref", "refs/heads/main", c1], check=True)
    daemon_mirror.sync_shared_daemon_mirror("demo", str(bare), state_dir=state_dir)
    assert _git(mirror_path, "rev-parse", "refs/heads/main") == c1

    # Compact both via compact_all_daemon_repos and direct compact_repo_if_needed
    summary = daemon_mirror.compact_all_daemon_repos(state_dir=state_dir, force=True)
    mirror_row = next(r for r in summary["repos"] if r["group"] == "daemon-mirrors")
    assert mirror_row["status"] == "compacted"
    assert mirror_row["prune_allowed"] is False

    direct = daemon_mirror.compact_repo_if_needed(mirror_path, force=True, allow_prune=True)
    assert direct["status"] == "compacted"
    assert direct["prune_allowed"] is False
    assert daemon_mirror.count_packfiles(mirror_path) <= 1

    # Satellite repository must remain 100% intact with all borrowed objects readable
    fsck = subprocess.run(["git", "-C", str(satellite), "fsck", "--full"], capture_output=True, text=True)
    assert fsck.returncode == 0, fsck.stderr
    assert _git(satellite, "show", f"{c2}:b.txt") == "borrowed-packed"
    assert _git(satellite, "show", f"{c3}:c.txt") == "borrowed-loose"


def test_unified_repo_lock_blocks_concurrent_compaction(tmp_path: Path):
    import fcntl

    state_dir = tmp_path / "state"
    bare, _ = _init_bare_and_mirror(tmp_path)
    mirror_path = daemon_mirror.shared_daemon_mirror_path("demo", state_dir=state_dir)
    lock_before = daemon_mirror.repo_gc_lock_path(mirror_path)
    daemon_mirror.sync_shared_daemon_mirror("demo", str(bare), state_dir=state_dir)
    lock_after = daemon_mirror.repo_gc_lock_path(mirror_path)
    assert lock_before == lock_after

    with lock_after.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = daemon_mirror.compact_repo_if_needed(mirror_path, force=True)
            assert res["status"] == "skipped_locked"
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_pre_land_candidate_checkout_locks_gc_and_pins_inflight_refs(tmp_path: Path):
    import threading

    bare, work = _init_bare_and_mirror(tmp_path)
    base = _git(work, "rev-parse", "HEAD")

    # Create prior and head commits on non-main candidate refs only
    _git(work, "checkout", "-b", "cand")
    (work / "p.txt").write_text("prior\n", encoding="utf-8")
    _git(work, "add", "p.txt")
    _git(work, "commit", "-m", "prior")
    prior = _git(work, "rev-parse", "HEAD")

    (work / "h.txt").write_text("head\n", encoding="utf-8")
    _git(work, "add", "h.txt")
    _git(work, "commit", "-m", "head")
    head = _git(work, "rev-parse", "HEAD")

    fp = "a" * 64
    ref = f"refs/dcp/pre-land/{fp[:16]}"
    _git(work, "push", "origin", f"{prior}:{ref}-prev", f"{head}:{ref}")

    worker_repo = tmp_path / "worker"
    subprocess.run(["git", "clone", "--no-local", "--single-branch", "-b", "main", str(bare), str(worker_repo)],
                   check=True, capture_output=True)

    job = {
        "authoritative_base_sha": base,
        "commit_sha": head,
        "fingerprint": fp,
        "git_ref": ref,
        "prior_review_commit_sha": prior,
        "prior_review_git_ref": f"{ref}-prev",
    }
    cancel = threading.Event()
    git_lock = threading.Lock()

    with pre_land_worker.candidate_checkout(worker_repo, job, git_lock, cancel) as (tree, got_base, got_head):
        assert got_base == base and got_head == head
        assert (tree / "h.txt").read_text(encoding="utf-8") == "head\n"

        # Concurrent `dcp mirror gc` must see the shared GC lock and skip
        assert daemon_mirror.compact_repo_if_needed(worker_repo, force=True)["status"] == "skipped_locked"

        # Temporary keep refs must pin head, base, and prior against even unlocked `git gc --prune=now`
        inflight = _git(worker_repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/dcp-inflight")
        pinned_shas = {line.split()[1] for line in inflight.splitlines() if line.strip()}
        assert {head, base, prior}.issubset(pinned_shas)

        subprocess.run(["git", "-C", str(worker_repo), "gc", "--prune=now", "--quiet"], check=True)
        for sha in (head, base, prior):
            assert subprocess.run(["git", "-C", str(worker_repo), "cat-file", "-e", f"{sha}^{{commit}}"]).returncode == 0

    # After exit, keep refs are cleaned up and compaction can proceed
    assert _git(worker_repo, "for-each-ref", "refs/dcp-inflight") == ""
    assert daemon_mirror.compact_repo_if_needed(worker_repo, force=True)["status"] == "compacted"
