"""Tests for hot-scratch storage separation, serve warm-pool auto-scaling, and bind-access performance."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import dcp.executors.workspace as ws_mod
from dcp.cli.main import _build_local_app, build_parser, main
from dcp.cli.runtime_paths import (
    CAPACITY_DB_ENV,
    WARM_POOL_SIZE_ENV,
    WORKSPACE_DIR_ENV,
    resolve_runtime_storage,
    resolve_warm_pool_size,
)
from dcp.core import StateDB, ValidationError
from dcp.executors.capacity import HostBudget, HostCapacityGate
from dcp.executors.workspace import WorkspaceManager


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(repo: Path) -> tuple[Path, str]:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "DCP Test")
    _git(repo, "config", "user.email", "test@example.test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_file(repo: Path, relpath: str, content: str, message: str) -> str:
    target = repo / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", relpath)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _clear_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (WORKSPACE_DIR_ENV, CAPACITY_DB_ENV, WARM_POOL_SIZE_ENV):
        monkeypatch.delenv(name, raising=False)


def test_runtime_storage_defaults_and_serve_warm_pool_autoscaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_storage_env(monkeypatch)
    parser = build_parser()
    db_path = tmp_path / "cold" / "state.sqlite3"

    # Backward-compatible defaults & serve auto-scaling: min(max(2, workers), 8)
    expected_scale = [(0, 2), (1, 2), (2, 2), (4, 4), (6, 6), (8, 8), (12, 8), (16, 8)]
    for workers, expected_pool in expected_scale:
        args = parser.parse_args(["--db", str(db_path), "serve", "--workers", str(workers)])
        app = _build_local_app(args)
        try:
            assert app.workspaces.root == (db_path.parent / "workspaces").resolve()
            assert app.workspaces.warm_pool_size == expected_pool
            assert app.capacity_gate is not None
            assert app.capacity_gate.db_path == db_path.parent / "host_capacity.sqlite3"
            assert app.capacity_gate.budget.scratch_dir == db_path.parent / "workspaces"
            assert app.capacity_db_path == db_path.parent / "host_capacity.sqlite3"
        finally:
            app.db.close()

    # One-off CLI commands keep default warm_pool_size=2 when unset
    for argv in (
        ["--db", str(db_path), "status"],
        ["--db", str(db_path), "recover", "prune"],
        ["--db", str(db_path), "recover", "expire-leases"],
        ["--db", str(db_path), "worker", "--once", "--workers", "8"],
    ):
        args = parser.parse_args(argv)
        app = _build_local_app(args)
        try:
            assert app.workspaces.warm_pool_size == 2
        finally:
            app.db.close()

    # Long-running standalone worker auto-scales like serve
    wrk_args = parser.parse_args(["--db", str(db_path), "worker", "--workers", "8"])
    wrk_app = _build_local_app(wrk_args)
    try:
        assert wrk_app.workspaces.warm_pool_size == 8
        assert wrk_app.capacity_gate is not None
    finally:
        wrk_app.db.close()


def test_runtime_storage_cli_and_env_precedence_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_storage_env(monkeypatch)
    parser = build_parser()
    db_path = tmp_path / "cold" / "state.sqlite3"
    env_ws = tmp_path / "env-hot" / "workspaces"
    env_cap = tmp_path / "env-hot" / "host_capacity.sqlite3"
    cli_ws = tmp_path / "cli-hot" / "workspaces"
    cli_cap = tmp_path / "cli-hot" / "host_capacity.sqlite3"

    monkeypatch.setenv(WORKSPACE_DIR_ENV, str(env_ws))
    monkeypatch.setenv(CAPACITY_DB_ENV, str(env_cap))
    monkeypatch.setenv(WARM_POOL_SIZE_ENV, "5")

    # Env vars apply across serve, status, and recover
    for argv in (
        ["--db", str(db_path), "serve", "--workers", "16"],
        ["--db", str(db_path), "status"],
        ["--db", str(db_path), "recover", "prune"],
    ):
        app = _build_local_app(parser.parse_args(argv))
        try:
            assert app.workspaces.root == env_ws.resolve()
            assert app.workspaces.warm_pool_size == 5
            assert app.capacity_db_path == env_cap
            if argv[2] == "serve":
                assert app.capacity_gate is not None
                assert app.capacity_gate.db_path == env_cap
                assert app.capacity_gate.budget.scratch_dir == env_ws
        finally:
            app.db.close()

    # CLI flags override env vars (both after and before subcommand), including explicit 0
    for argv in (
        [
            "--db", str(db_path), "serve", "--workers", "8",
            "--workspace-dir", str(cli_ws), "--capacity-db", str(cli_cap), "--warm-pool-size", "0",
        ],
        [
            "--db", str(db_path), "--workspace-dir", str(cli_ws), "--capacity-db", str(cli_cap),
            "serve", "--workers", "8", "--warm-pool-size", "0",
        ],
    ):
        app = _build_local_app(parser.parse_args(argv))
        try:
            assert app.workspaces.root == cli_ws.resolve()
            assert app.workspaces.warm_pool_size == 0
            assert app.capacity_gate is not None
            assert app.capacity_gate.db_path == cli_cap
            assert app.capacity_gate.budget.scratch_dir == cli_ws
        finally:
            app.db.close()

    # Explicit large override > 8 is respected
    args_big = parser.parse_args(["--db", str(db_path), "serve", "--workers", "8", "--warm-pool-size", "12"])
    assert resolve_warm_pool_size(args_big) == 12

    # Runner and up accept runtime storage flags cleanly
    run_args = parser.parse_args(["--core-url", "http://127.0.0.1:8780", "runner", "--capacity-db", str(cli_cap)])
    assert run_args.capacity_db == cli_cap
    up_args = parser.parse_args([
        "--db", str(db_path), "up", "--workspace-dir", str(cli_ws), "--capacity-db", str(cli_cap), "--warm-pool-size", "6"
    ])
    assert (up_args.workspace_dir, up_args.capacity_db, up_args.warm_pool_size) == (cli_ws, cli_cap, 6)

    # Validation rejects negative/malformed warm pool size and empty paths
    for bad_cli in (
        ["serve", "--warm-pool-size", "-1"],
        ["serve", "--warm-pool-size", "abc"],
        ["serve", "--workspace-dir", "   "],
        ["serve", "--capacity-db", ""],
    ):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(bad_cli)
        assert exc_info.value.code == 2

    for bad_env in ("-1", "abc", "2.5"):
        with pytest.raises(ValidationError):
            resolve_runtime_storage(
                parser.parse_args(["--db", str(db_path), "serve"]),
                db_path,
                env={WARM_POOL_SIZE_ENV: bad_env},
            )


def test_local_status_and_recover_prune_target_configured_hot_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_storage_env(monkeypatch)
    cold_dir = tmp_path / "cold"
    hot_dir = tmp_path / "hot"
    db_path = cold_dir / "state.sqlite3"
    hot_ws = hot_dir / "workspaces"
    hot_cap = hot_dir / "host_capacity.sqlite3"
    StateDB(db_path).close()

    # Absent capacity DB is reported as 0 bytes and NOT created by read-only status
    assert main([
        "--db", str(db_path), "status", "--workspace-dir", str(hot_ws), "--capacity-db", str(hot_cap),
    ]) == 0
    out_empty = json.loads(capsys.readouterr().out)
    assert out_empty["status"] == "ok"
    assert not hot_cap.exists()
    assert not (cold_dir / "host_capacity.sqlite3").exists()

    # Populate capacity DB on hot storage and verify status reports its size via env vars
    HostCapacityGate(hot_cap, HostBudget("h", 4, 4096, scratch_dir=hot_ws))
    monkeypatch.setenv(WORKSPACE_DIR_ENV, str(hot_ws))
    monkeypatch.setenv(CAPACITY_DB_ENV, str(hot_cap))
    assert main(["--db", str(db_path), "status", "--raw"]) == 0
    _ = json.loads(capsys.readouterr().out)
    app = _build_local_app(build_parser().parse_args(["--db", str(db_path), "status"]))
    try:
        metrics = app._refresh_storage_metrics()
        assert metrics["capacity_db_bytes"] > 0
        assert not (cold_dir / "host_capacity.sqlite3").exists()
    finally:
        app.db.close()

    # Put stale ephemeral run in hot workspace and sentinel in cold workspace; recover prune targets hot only
    hot_stale = hot_ws / "ephemeral-runs" / "stale-job"
    hot_stale.mkdir(parents=True)
    cold_keep = cold_dir / "workspaces" / "ephemeral-runs" / "cold-keep"
    cold_keep.mkdir(parents=True)
    old_ts = time.time() - 7200
    os.utime(hot_stale, (old_ts, old_ts))
    os.utime(cold_keep, (old_ts, old_ts))

    assert main(["--db", str(db_path), "recover", "prune"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["stale_workspaces_removed"] == 1
    assert not hot_stale.exists()
    assert cold_keep.is_dir()


def test_source_walk_runs_outside_mirror_lock_and_overlaps_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sha = _init_repo(tmp_path / "repo")
    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=2)
    container_user = f"{os.getuid() + 1}:{os.getgid()}"
    mirror = ws.bare_mirror_path("demo")

    observed: list[tuple[Path, bool]] = []
    orig_walk = ws_mod._grant_tree_bind_access

    def recording_walk(root: Path, *args, **kwargs) -> None:
        observed.append((root, ws._project_mem_lock("demo").locked()))
        return orig_walk(root, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_grant_tree_bind_access", recording_walk)

    # 1. Cold checkout: source_dir, worktree admin dir, and cache_dir all walk OUTSIDE _mirror_locked
    with ws.ephemeral_checkout(
        project_id="demo", source_repo=repo, commit_sha=sha, shared_cache_key="deps", container_user=container_user
    ) as prep1:
        source_locks = [locked for root, locked in observed if root == prep1.source_dir]
        admin_locks = [locked for root, locked in observed if root == mirror / "worktrees" / prep1.source_dir.name]
        cache_locks = [locked for root, locked in observed if root == prep1.shared_cache_dir]
        mirror_locks = [locked for root, locked in observed if root == mirror]
        assert source_locks == [False]
        assert admin_locks == [False]
        assert cache_locks == [False]
        assert mirror_locks == [True]

    # 2. Warm checkout: incremental bind access runs OUTSIDE _mirror_locked without full-tree walk
    observed.clear()
    inc_observed: list[tuple[Path, bool]] = []
    orig_inc = ws_mod.grant_incremental_bind_access

    def recording_inc(source_dir: Path, *args, **kwargs) -> None:
        inc_observed.append((source_dir, ws._project_mem_lock("demo").locked()))
        return orig_inc(source_dir, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "grant_incremental_bind_access", recording_inc)
    with ws.ephemeral_checkout(
        project_id="demo", source_repo=repo, commit_sha=sha, shared_cache_key="deps", container_user=container_user
    ) as prep2:
        assert prep2.used_warm_pool is True
        assert [root for root, _ in observed if root == prep2.source_dir] == []
        assert inc_observed == [(prep2.source_dir, False)]
        assert [root for root, _ in observed if root == mirror] == []
        assert [root for root, _ in observed if root == prep2.shared_cache_dir] == []

    # 3. True concurrency: two workers prepare their own source_dir in parallel (barrier inside bind prep!)
    # Even if worker 2 needs _mirror_locked for ensure_commit / git worktree add while worker 1 is
    # paused at the barrier inside bind prep, both reach the barrier simultaneously without deadlock.
    barrier = threading.Barrier(2, timeout=5.0)
    mirror_lock_holder: dict[str, int | None] = {"tid": None}
    orig_mirror_locked = ws._mirror_locked

    from contextlib import contextmanager

    @contextmanager
    def tracked_mirror_locked(pid: str):
        with orig_mirror_locked(pid):
            mirror_lock_holder["tid"] = threading.get_ident()
            try:
                yield
            finally:
                mirror_lock_holder["tid"] = None

    monkeypatch.setattr(ws, "_mirror_locked", tracked_mirror_locked)

    def parallel_walk(root: Path, *args, **kwargs) -> None:
        if root.parent.parent in (ws.warm_dir, ws.runs_dir):
            assert mirror_lock_holder["tid"] != threading.get_ident()
            barrier.wait()
        return orig_walk(root, *args, **kwargs)

    def parallel_inc(source_dir: Path, *args, **kwargs) -> None:
        assert mirror_lock_holder["tid"] != threading.get_ident()
        barrier.wait()
        return orig_inc(source_dir, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_grant_tree_bind_access", parallel_walk)
    monkeypatch.setattr(ws_mod, "grant_incremental_bind_access", parallel_inc)

    def run_worker() -> Path:
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=sha, shared_cache_key="deps", container_user=container_user
        ) as prep:
            return prep.source_dir

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_worker)
        f2 = pool.submit(run_worker)
        s1, s2 = f1.result(timeout=10), f2.result(timeout=10)
    assert s1 != s2


def test_mirror_and_cache_not_rewalked_across_cold_and_warm_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, c1 = _init_repo(tmp_path / "repo")
    c2 = _commit_file(repo, "src/app.py", "VALUE = 2\n", "second commit")
    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=2)
    container_user = f"{os.getuid() + 1}:{os.getgid()}"
    mirror = ws.bare_mirror_path("demo")

    walked: list[Path] = []
    fetch_refreshes: list[Path] = []
    orig_walk = ws_mod._grant_tree_bind_access
    orig_fetch_grant = ws_mod._grant_mirror_fetch_bind_access

    def count_walk(root: Path, *args, **kwargs) -> None:
        walked.append(root)
        return orig_walk(root, *args, **kwargs)

    def count_fetch(path: Path, *args, **kwargs) -> None:
        fetch_refreshes.append(path)
        return orig_fetch_grant(path, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_grant_tree_bind_access", count_walk)
    monkeypatch.setattr(ws_mod, "_grant_mirror_fetch_bind_access", count_fetch)

    old_mask = os.umask(0o077)
    try:
        # Pre-seed a file inside shared cache before first checkout
        cache_path = ws.shared_cache_path("demo", "deps")
        (cache_path / "wheel.whl").write_bytes(b"wheel")

        # Checkout 1 (cold) + concurrent Checkout 2 (cold, creates second worktree admin dir)
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c1, shared_cache_key="deps", container_user=container_user
        ) as p1:
            assert walked.count(mirror) == 1
            assert walked.count(cache_path) == 1
            assert walked.count(mirror / "worktrees" / p1.source_dir.name) == 1
            assert fetch_refreshes == []

            walked.clear()
            with ws.ephemeral_checkout(
                project_id="demo", source_repo=repo, commit_sha=c1, shared_cache_key="deps", container_user=container_user
            ) as p2:
                assert p2.used_warm_pool is False
                # Second cold worktree does NOT re-walk full mirror or shared cache!
                assert mirror not in walked
                assert cache_path not in walked
                assert fetch_refreshes == []
                assert walked.count(mirror / "worktrees" / p2.source_dir.name) == 1
                assert walked.count(p2.source_dir) == 1
                # Newly created worktree admin dir is readable by container_user
                wt2_admin = mirror / "worktrees" / p2.source_dir.name
                for entry in (mirror / "worktrees", wt2_admin, *wt2_admin.rglob("*")):
                    assert entry.stat().st_mode & 0o040
                    assert not entry.stat().st_mode & 0o022
                    if entry.is_dir():
                        assert entry.stat().st_mode & 0o010

        # Checkout 3 (warm reuse switching to c2, already in mirror -> no fetch, no mirror lock!)
        walked.clear()
        mirror_lock_acquires = 0
        orig_mirror_locked = ws._mirror_locked

        def counting_mirror_lock(pid: str):
            nonlocal mirror_lock_acquires
            mirror_lock_acquires += 1
            return orig_mirror_locked(pid)

        monkeypatch.setattr(ws, "_mirror_locked", counting_mirror_lock)
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, shared_cache_key="deps", container_user=container_user
        ) as p3:
            assert p3.used_warm_pool is True
            # Only ensure_commit acquired _mirror_locked (1 time); bind-access took 0 mirror locks!
            assert mirror_lock_acquires == 1
            assert mirror not in walked
            assert cache_path not in walked
            assert fetch_refreshes == []
            assert walked.count(mirror / "worktrees" / p3.source_dir.name) == 1
            assert walked.count(p3.source_dir) == 0
            assert (p3.source_dir / "src" / "app.py").stat().st_mode & 0o060 == 0o060
            # Full mirror tree & cache remain readable even after warm git checkout rewrote HEAD/index
            for path in (mirror, *mirror.rglob("*"), cache_path, *cache_path.rglob("*")):
                assert path.stat().st_mode & 0o040
                assert not path.stat().st_mode & 0o022
                if path.is_dir():
                    assert path.stat().st_mode & 0o010
    finally:
        os.umask(old_mask)


def test_fetch_gc_cache_eviction_and_symlink_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, c1 = _init_repo(tmp_path / "repo")
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    secret.chmod(0o600)
    (repo / "ext_link").symlink_to(secret)
    (repo / "broken_link").symlink_to(tmp_path / "does-not-exist")
    _git(repo, "add", "ext_link", "broken_link")
    _git(repo, "commit", "-qm", "add symlinks")
    c1 = _git(repo, "rev-parse", "HEAD")

    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=1)
    container_user = f"{os.getuid() + 1}:{os.getgid()}"
    mirror = ws.bare_mirror_path("demo")

    walked: list[Path] = []
    fetch_refreshes: list[Path] = []
    orig_walk = ws_mod._grant_tree_bind_access
    orig_fetch_grant = ws_mod._grant_mirror_fetch_bind_access

    monkeypatch.setattr(
        ws_mod, "_grant_tree_bind_access", lambda root, *a, **kw: (walked.append(root), orig_walk(root, *a, **kw))[1]
    )
    monkeypatch.setattr(
        ws_mod,
        "_grant_mirror_fetch_bind_access",
        lambda path, *a, **kw: (fetch_refreshes.append(path), orig_fetch_grant(path, *a, **kw))[1],
    )

    old_mask = os.umask(0o077)
    try:
        # 1. Initial checkout prepares full mirror + cache and ignores symlinks safely
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c1, shared_cache_key="deps", container_user=container_user
        ) as p1:
            assert secret.stat().st_mode & 0o777 == 0o600
            assert (p1.source_dir / "src" / "app.py").stat().st_mode & 0o060 == 0o060
            assert (p1.source_dir / ".git").stat().st_mode & 0o040
            assert not (p1.source_dir / ".git").stat().st_mode & 0o022
            assert walked.count(mirror) == 1

        # 2. New commit fetched directly via ensure_commit (without container_user!) invalidates fetch gen
        c2 = _commit_file(repo, "src/new_module.py", "NEW = True\n", "post-clone commit")
        ws.ensure_commit("demo", repo, c2)

        walked.clear()
        fetch_refreshes.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, shared_cache_key="deps", container_user=container_user
        ) as p2:
            assert p2.used_warm_pool is True
            # Incremental fetch refresh ran; full mirror walk did NOT re-run
            assert fetch_refreshes == [mirror]
            assert mirror not in walked
            assert (p2.source_dir / "src" / "new_module.py").stat().st_mode & 0o060 == 0o060
            # Every object, ref, FETCH_HEAD and worktree admin file in mirror is readable by container_user
            for path in (mirror, *mirror.rglob("*")):
                assert path.stat().st_mode & 0o040
                assert not path.stat().st_mode & 0o022
                if path.is_dir():
                    assert path.stat().st_mode & 0o010
            assert secret.stat().st_mode & 0o777 == 0o600

        # 3. Subsequent checkout of c2 does NOT re-run fetch refresh
        fetch_refreshes.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, shared_cache_key="deps", container_user=container_user
        ):
            assert fetch_refreshes == []

        # 4. gc_mirrors marks fetch gen so repacked objects stay readable on next checkout
        assert ws.gc_mirrors(strict=True) == 1
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, shared_cache_key="deps", container_user=container_user
        ):
            assert fetch_refreshes == [mirror]
            for path in (mirror, *mirror.rglob("*")):
                assert path.stat().st_mode & 0o040
                assert not path.stat().st_mode & 0o022

        # 5. Evicted and recreated shared cache (new inode) triggers cache re-preparation
        cache_dir = ws.shared_cache_path("demo", "deps")
        (cache_dir / "old.bin").write_bytes(b"old")
        assert ws.evict_shared_caches(max_bytes=0) == 1
        assert not cache_dir.exists()
        recreated = ws.shared_cache_path("demo", "deps")
        (recreated / "fresh.bin").write_bytes(b"fresh")
        walked.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, shared_cache_key="deps", container_user=container_user
        ) as p5:
            assert walked.count(recreated) == 1
            assert (p5.shared_cache_dir / "fresh.bin").stat().st_mode & 0o040
            assert not (p5.shared_cache_dir / "fresh.bin").stat().st_mode & 0o022
    finally:
        os.umask(old_mask)
