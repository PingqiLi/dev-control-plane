"""Unit tests for OPS-12 storage rolling cleanup:
1) Auto-pruning merged `refs/staging/*` & periodic bare-repo staging ref pruning + git gc --auto
2) Bounded rotating file logging (`dcp serve --log-file`) & HTTP access log routing
3) Safe legacy non-slot release directory pruning in `ReleaseManager`
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import build_parser
from dcp.core import ProjectSpec, ReleaseManager, StateDB, ValidationError
from dcp.core.logging import (
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_MAX_BYTES,
    close_rotating_handler,
    configure_rotating_file_logging,
)
from dcp.pipeline import merge as merge_mod
from dcp.pipeline.merge import (
    merge_local_cas,
    prune_bare_repo_staging_refs,
)
from dcp.server import ControlPlaneApp, WorkerPool, create_http_server


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=merged_env,
    )
    return proc.stdout.strip()


def _init_bare_and_work_repo(root: Path) -> tuple[Path, Path, str]:
    bare = root / "authority.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)

    work = root / "work"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "Test Author")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-B", "main")
    (work / "README.md").write_text("base\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "initial base")
    base_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    return bare, work, base_sha


def _list_refs(repo: Path, prefix: str = "refs/staging") -> set[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname)", prefix)
    return {line.strip() for line in out.splitlines() if line.strip()}


def test_merge_local_cas_auto_prunes_merged_staging_refs_ff_and_squash(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work_repo(tmp_path)

    # Create an unmerged recent WIP staging ref (must NEVER be deleted on unrelated merges)
    _git(work, "checkout", "-B", "wip-branch", base_sha)
    (work / "wip.txt").write_text("in progress\n", encoding="utf-8")
    _git(work, "add", "wip.txt")
    _git(work, "commit", "-m", "wip commit")
    _git(work, "push", "origin", "HEAD:refs/staging/wip-recent")

    # 1) Fast-forward merge should delete its staging ref immediately
    _git(work, "checkout", "-B", "ff-branch", base_sha)
    (work / "ff.txt").write_text("ff change\n", encoding="utf-8")
    _git(work, "add", "ff.txt")
    _git(work, "commit", "-m", "ff commit")
    ff_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "HEAD:refs/staging/task-ff")

    res_ff = merge_local_cas(bare, source_commit=ff_sha, target_branch="main", strategy="ff-only")
    assert res_ff.merged is True
    assert res_ff.new_head_sha == ff_sha
    assert _list_refs(bare) == {"refs/staging/wip-recent"}

    # 2) Squash merge creates a new commit whose parent is old_base (not source_commit),
    #    yet exact source_commit match must still delete its staging ref immediately!
    _git(work, "checkout", "-B", "squash-branch", base_sha)
    (work / "sq.txt").write_text("squash change\n", encoding="utf-8")
    _git(work, "add", "sq.txt")
    _git(work, "commit", "-m", "squash commit")
    sq_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "HEAD:refs/staging/task-squash")

    res_sq = merge_local_cas(bare, source_commit=sq_sha, target_branch="main", strategy="squash")
    assert res_sq.merged is True
    assert res_sq.new_head_sha != sq_sha
    assert _list_refs(bare) == {"refs/staging/wip-recent"}


def test_merge_local_cas_ref_cleanup_failure_never_fails_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, work, base_sha = _init_bare_and_work_repo(tmp_path)
    _git(work, "checkout", "-B", "feat", base_sha)
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "feat commit")
    feat_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-1")

    def _boom(*_args: Any, **_kwargs: Any) -> list[str]:
        raise RuntimeError("simulated ref cleanup error")

    monkeypatch.setattr(merge_mod, "delete_merged_staging_refs", _boom)

    res = merge_local_cas(bare, source_commit=feat_sha, target_branch="main", strategy="ff-only")
    assert res.merged is True
    assert res.new_head_sha == feat_sha
    assert _git(bare, "rev-parse", "refs/heads/main") == feat_sha


def test_prune_bare_repo_staging_refs_merged_expired_and_keeps_recent_unmerged(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work_repo(tmp_path)
    now_ts = time.time()

    # 1) Already-merged staging ref (recent commit, already on main) -> MUST be pruned
    _git(bare, "update-ref", "refs/staging/already-merged", base_sha)

    # 2) Newly pushed unmerged staging ref whose commit has a 30-day-old committerdate
    #    (e.g. cherry-pick / rebase) -> MUST BE KEPT by default (never delete by committerdate!)
    old_ts = int(now_ts - 30 * 86400)
    old_env = {
        "GIT_AUTHOR_DATE": f"{old_ts} +0000",
        "GIT_COMMITTER_DATE": f"{old_ts} +0000",
    }
    _git(work, "checkout", "-B", "stale-exp", base_sha)
    (work / "stale.txt").write_text("stale\n", encoding="utf-8")
    _git(work, "add", "stale.txt")
    _git(work, "commit", "-m", "old unmerged commit", env=old_env)
    _git(work, "push", "origin", "HEAD:refs/staging/stale-expired")
    # Also push as a regular branch to confirm non-staging refs are NEVER deleted
    _git(work, "push", "origin", "HEAD:refs/heads/feature-old")

    # 3) Recent unmerged staging ref (committer date 1 hour ago) -> MUST be kept
    recent_ts = int(now_ts - 3600)
    recent_env = {
        "GIT_AUTHOR_DATE": f"{recent_ts} +0000",
        "GIT_COMMITTER_DATE": f"{recent_ts} +0000",
    }
    _git(work, "checkout", "-B", "active-wip", base_sha)
    (work / "active.txt").write_text("active\n", encoding="utf-8")
    _git(work, "add", "active.txt")
    _git(work, "commit", "-m", "recent unmerged commit", env=recent_env)
    active_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "HEAD:refs/staging/active-wip")

    # Default call (no ref_observed_at): deletes ONLY already-merged staging refs;
    # keeps newly pushed unmerged commit even though its committerdate is 30 days old!
    rep = prune_bare_repo_staging_refs(
        bare,
        target_branch="main",
        older_than_seconds=14 * 86400,
        run_gc=True,
        now=now_ts,
    )
    assert rep["skipped"] is False
    assert rep["gc_ran"] is True
    assert rep["deleted_merged"] == 1
    assert rep["deleted_expired"] == 0
    assert rep["kept"] == 2
    assert set(rep["deleted"]) == {"refs/staging/already-merged"}
    assert _list_refs(bare) == {"refs/staging/stale-expired", "refs/staging/active-wip"}
    assert "refs/heads/feature-old" in _list_refs(bare, "refs/heads")

    # With control-plane first-seen tracking (`ref_observed_at`):
    # First observation records both unmerged refs without deleting them.
    observed: dict[tuple[str, str], float] = {}
    rep_obs1 = prune_bare_repo_staging_refs(
        bare,
        target_branch="main",
        older_than_seconds=14 * 86400,
        run_gc=False,
        now=now_ts,
        active_oids={active_sha},
        ref_observed_at=observed,
    )
    assert rep_obs1["deleted"] == []
    assert rep_obs1["kept"] == 2
    assert len(observed) == 2

    # 15 days after first observation: idle unmerged ref NOT in `active_oids` expires,
    # while ref protected by `active_oids` stays intact.
    rep_obs2 = prune_bare_repo_staging_refs(
        bare,
        target_branch="main",
        older_than_seconds=14 * 86400,
        run_gc=False,
        now=now_ts + 15 * 86400,
        active_oids={active_sha},
        ref_observed_at=observed,
    )
    assert rep_obs2["deleted_merged"] == 0
    assert rep_obs2["deleted_expired"] == 1
    assert rep_obs2["kept"] == 1
    assert rep_obs2["deleted"] == ["refs/staging/stale-expired"]
    assert _list_refs(bare) == {"refs/staging/active-wip"}
    assert "refs/heads/feature-old" in _list_refs(bare, "refs/heads")


def test_worker_pool_coordinator_tick_prunes_bare_repos_resiliently(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work_repo(tmp_path)
    _git(bare, "update-ref", "refs/staging/merged-old", base_sha)

    _git(work, "checkout", "-B", "recent-unmerged", base_sha)
    (work / "r.txt").write_text("recent\n", encoding="utf-8")
    _git(work, "add", "r.txt")
    _git(work, "commit", "-m", "recent")
    _git(work, "push", "origin", "HEAD:refs/staging/recent-unmerged")

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="proj-bare",
            provider="local",
            host="localhost",
            repository_id="proj-bare",
            repository_slug="local/proj-bare",
            default_branch="main",
            adapter="generic",
            config={"verify": {"repo_path": str(bare)}},
        )
    )
    # Non-existent repo path must be handled resiliently without aborting the tick
    app.projects.register(
        ProjectSpec(
            project_id="proj-missing",
            provider="local",
            host="localhost",
            repository_id="proj-missing",
            repository_slug="local/proj-missing",
            default_branch="main",
            adapter="generic",
            config={"verify": {"repo_path": str(tmp_path / "does-not-exist.git")}},
        )
    )

    pool = WorkerPool(app, concurrency=1, prune_interval_seconds=0.0)
    pool._last_prune = 0.0
    pool._coordinator_tick()

    snap = pool.stats.snapshot()
    assert snap["prune_runs"] == 1
    assert snap["staging_refs_pruned"] == 1
    assert _list_refs(bare) == {"refs/staging/recent-unmerged"}


def test_rotating_file_logging_creates_parents_caps_size_and_backups(tmp_path: Path) -> None:
    log_path = tmp_path / "nested" / "logs" / "core.log"
    logger_name = f"dcp.test.rotating.{id(tmp_path)}"
    logger = logging.getLogger(logger_name)
    logger.propagate = False

    with pytest.raises(ValidationError):
        configure_rotating_file_logging(log_path, max_bytes=0, logger_name=logger_name)
    with pytest.raises(ValidationError):
        configure_rotating_file_logging(log_path, max_bytes=1024, backup_count=0, logger_name=logger_name)
    with pytest.raises(ValidationError):
        configure_rotating_file_logging(log_path, max_bytes=1024, backup_count=-1, logger_name=logger_name)

    handler = configure_rotating_file_logging(
        log_path,
        max_bytes=1024,
        backup_count=3,
        logger_name=logger_name,
    )
    try:
        assert log_path.parent.is_dir()
        for i in range(120):
            logger.info("event-%03d %s", i, "x" * 120)
        handler.flush()

        assert log_path.is_file()
        backups = sorted(log_path.parent.glob("core.log.*"))
        assert len(backups) == 3
        assert not (log_path.parent / "core.log.4").exists()
        for f in [log_path, *backups]:
            # RotatingFileHandler rotates before writing a record that would exceed maxBytes
            assert f.stat().st_size <= 1024 + 256

        # Re-configuring replaces the prior handler instead of duplicating lines
        handler2 = configure_rotating_file_logging(
            log_path,
            max_bytes=2048,
            backup_count=2,
            logger_name=logger_name,
        )
        assert len(logger.handlers) == 1
        assert logger.handlers[0] is handler2
        handler = handler2
    finally:
        close_rotating_handler(handler, logger_name=logger_name)


def test_http_server_access_logging_routes_through_rotating_logger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)

    # 1) Default server (no access_logger) stays silent on stderr
    srv_default = create_http_server(app, host="127.0.0.1", port=0)
    t_def = threading.Thread(target=srv_default.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t_def.start()
    try:
        port_def = srv_default.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port_def}/health", timeout=5.0) as resp:
            assert resp.status == 200
    finally:
        srv_default.shutdown()
        t_def.join(timeout=3.0)
        srv_default.server_close()
    assert capsys.readouterr().err == ""

    # 2) Server with rotating access_logger routes HTTP access logs to bounded file
    log_path = tmp_path / "logs" / "http_access.log"
    logger_name = f"dcp.test.http.{id(tmp_path)}"
    access_logger = logging.getLogger(logger_name)
    access_logger.propagate = False
    handler = configure_rotating_file_logging(
        log_path,
        max_bytes=4096,
        backup_count=2,
        logger_name=logger_name,
    )
    srv = create_http_server(app, host="127.0.0.1", port=0, access_logger=access_logger)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5.0) as resp:
            assert resp.status == 200
        handler.flush()
    finally:
        srv.shutdown()
        t.join(timeout=3.0)
        srv.server_close()
        close_rotating_handler(handler, logger_name=logger_name)

    content = log_path.read_text(encoding="utf-8")
    assert '"method": "GET"' in content and '"route": "/health"' in content
    assert '"status": 200' in content and '"request_id"' in content


def test_cli_serve_parser_log_flags_and_env_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DCP_LOG_FILE", raising=False)
    parser = build_parser()
    args_default = parser.parse_args(["serve"])
    assert args_default.log_file is None
    assert args_default.log_max_bytes == DEFAULT_LOG_MAX_BYTES
    assert args_default.log_backup_count == DEFAULT_LOG_BACKUP_COUNT

    args_explicit = parser.parse_args(
        ["serve", "--log-file", "/tmp/dcp-core.log", "--log-max-bytes", "4096", "--log-backup-count", "3"]
    )
    assert args_explicit.log_file == "/tmp/dcp-core.log"
    assert args_explicit.log_max_bytes == 4096
    assert args_explicit.log_backup_count == 3

    monkeypatch.setenv("DCP_LOG_FILE", "/var/log/dcp/core.log")
    parser_env = build_parser()
    args_env = parser_env.parse_args(["serve"])
    assert args_env.log_file == "/var/log/dcp/core.log"


def test_release_manager_prune_legacy_dirs_safety_and_selective_cleanup(tmp_path: Path) -> None:
    releases_root = tmp_path / "releases"
    mgr = ReleaseManager(releases_root)
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "app.py").write_text("v1\n", encoding="utf-8")

    # Install two rolling slots (slot-a = previous, slot-b = current)
    mgr.install(src, version="1.0.0", commit_sha="a" * 40)
    mgr.install(src, version="1.0.1", commit_sha="b" * 40)
    assert mgr.current_slot() == "slot-b"
    assert mgr.previous_slot() == "slot-a"

    # Legacy DCP release directories that MUST be pruned
    legacy_dirs = [
        "0.8.77",
        "v0.8.76-abc123",
        "release-20260401",
        "20260401-deadbeef",
        "custom-meta-old",
        "wheel-file-old",
        "wheel-dir-old",
    ]
    for name in legacy_dirs:
        (releases_root / name).mkdir()
    (releases_root / "custom-meta-old" / "release.json").write_text("{}", encoding="utf-8")
    (releases_root / "wheel-file-old" / "dcp-0.8.77-py3-none-any.whl").write_bytes(b"whl")
    (releases_root / "wheel-dir-old" / "wheel").mkdir()

    # Unrelated & hidden directories that MUST NEVER be touched
    unrelated_dirs = ["experiments", "user_backups", "notes", ".internal_cache"]
    for name in unrelated_dirs:
        d = releases_root / name
        d.mkdir()
        (d / "keep.txt").write_text("important\n", encoding="utf-8")

    removed = mgr.prune_legacy_dirs()
    assert set(removed) == set(legacy_dirs)
    for name in legacy_dirs:
        assert not (releases_root / name).exists()
    for name in unrelated_dirs:
        assert (releases_root / name / "keep.txt").read_text(encoding="utf-8") == "important\n"
    assert (releases_root / "slot-a").is_dir()
    assert (releases_root / "slot-b").is_dir()
    assert mgr.current_slot() == "slot-b"
    assert mgr.previous_slot() == "slot-a"


def test_release_manager_never_deletes_active_legacy_symlink_targets_and_cleans_on_rollout(
    tmp_path: Path,
) -> None:
    releases_root = tmp_path / "releases"
    mgr = ReleaseManager(releases_root)
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "app.py").write_text("new\n", encoding="utf-8")

    # Simulate pre-slot host with 3 historical versioned dirs and current/previous symlinks
    for ver in ("0.8.75", "0.8.76", "0.8.77"):
        d = releases_root / ver
        d.mkdir()
        (d / "marker.txt").write_text(ver, encoding="utf-8")
    os.symlink("0.8.77", releases_root / "current")
    os.symlink("0.8.76", releases_root / "previous")

    # Direct prune removes ONLY 0.8.75; active current (0.8.77) and previous (0.8.76) are protected
    removed_initial = mgr.prune_legacy_dirs()
    assert removed_initial == ["0.8.75"]
    assert not (releases_root / "0.8.75").exists()
    assert (releases_root / "0.8.76").is_dir()
    assert (releases_root / "0.8.77").is_dir()

    # First slot install: current -> slot-a, previous -> 0.8.77
    # Best-effort prune during install removes 0.8.76 (no longer previous) and keeps 0.8.77 (now previous)
    r1 = mgr.install(src, version="1.0.0", commit_sha="1" * 40)
    assert r1.slot == "slot-a"
    assert mgr.current_slot() == "slot-a"
    assert mgr.previous_slot() == "0.8.77"
    assert not (releases_root / "0.8.76").exists()
    assert (releases_root / "0.8.77").is_dir()

    # Second slot install: current -> slot-b, previous -> slot-a
    # Now 0.8.77 is no longer active in current/previous, so install prunes it automatically
    r2 = mgr.install(src, version="1.0.1", commit_sha="2" * 40)
    assert r2.slot == "slot-b"
    assert mgr.current_slot() == "slot-b"
    assert mgr.previous_slot() == "slot-a"
    assert not (releases_root / "0.8.77").exists()


def test_central_pre_land_prune_preserves_reachable_legacy_and_typed_evidence(tmp_path):
    import json
    from dcp.core import TaskSpec
    from dcp.core.db import PRE_LAND_ATTEMPT, PRE_LAND_QUEUE, PRE_LAND_REPORT

    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    app.projects.register(ProjectSpec.from_dict({"id": "p"}))
    start = time.time()
    cases = ("running", "uncertain", "context", "kv", "finished")
    evidence = {}
    for case in cases:
        packet = db.cas.put_json({"packet": case}).sha256
        body = db.cas.put_json({"evidence": case}).sha256
        evidence[case] = (packet, body)
        report = {"fingerprint": case, "verdict": "pass", "task_id": case, "recorded_at": start,
                  "commit_sha": "1" * 40, "cas_sha256": body}
        job = {"fingerprint": case, "status": "completed", "task_id": case, "operation_id": "op-" + case,
               "commit_sha": "1" * 40, "completed_at": start, "task_packet_cas_sha256": packet}
        records = [(PRE_LAND_QUEUE, case, job), (PRE_LAND_REPORT, case, report),
                   (PRE_LAND_ATTEMPT, "attempt-" + case, {"report": report}),
                   (PRE_LAND_REPORT, "alias-" + case, report)]
        with db.write() as conn:
            for ns, key, value in records:
                if case in ("running", "finished"):
                    # Simulate leftover KV values, including a cold receipt.
                    inline, sha = (None, db.cas.put_json(value).sha256) if ns == PRE_LAND_ATTEMPT else (json.dumps(value), None)
                    conn.execute("INSERT INTO kv_state VALUES (?,?,?,?,?,?,?)", ("p", ns, key, 3, inline, sha, start))
                else:
                    db.kv_cas_put_in_tx(conn, "p", ns, key, value, now=start)
                db.pin_cas(conn, ns, key, [packet if ns == PRE_LAND_QUEUE else body])

    for case in ("running", "uncertain"):
        app.ops.submit(project_id="p", operation_id="op-" + case if case == "running" else "separate",
                       aggregate_key="delivery", kind="deliver", payload={}, authority={})
    replaced = db.cas.put_text("earlier uncertain observation").sha256
    with db.write() as conn:
        conn.execute("UPDATE operations SET state='running' WHERE operation_id='op-running'")
        result_sha = db.cas.put_json({"pre_land_review": {"fingerprint": "uncertain", "cas_sha256": replaced}}).sha256
        conn.execute("UPDATE operations SET state='uncertain',result_cas_sha256=? WHERE operation_id='separate'",
                     (result_sha,))
        db.pin_cas(conn, PRE_LAND_QUEUE, "orphan", [db.cas.put_text("orphan").sha256])
    app.tasks.add_task("p", TaskSpec("context", "Needs settlement"))
    app.tasks.record_merged_pending_settlement("p", "context", {"commit_sha": "1" * 40, "operation_id": "lost"})
    db.kv_cas_put("p", "merged_pending_settlement", "other:lost",
                  {"summary": {"pre_land_review_fingerprint": "alias-kv"}, "padding": "x" * 3000})

    future = start + 31 * 86400
    stats = db.prune_terminal(now=future, cas_max_bytes=0)
    assert stats["pruned_pre_land_jobs"] == stats["pruned_pre_land_attempts"] == 1
    assert stats["pruned_pre_land_reports"] == 2
    for case in cases:
        packet, body = evidence[case]
        if case == "finished":
            assert not db.cas.exists(packet) and not db.cas.exists(body)
            continue
        assert db.cas.get_json(packet) == {"packet": case}
        assert db.cas.get_json(body) == {"evidence": case}
        assert db.kv_get("p", PRE_LAND_REPORT, "alias-" + case)[1]["cas_sha256"] == body
    assert db.cas.get_text(replaced) == "earlier uncertain observation"
    with db.write() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_id IN ('orphan','finished')").fetchone()
        assert conn.execute("SELECT count(*) FROM pre_land_records").fetchone()[0] == 16
        conn.execute("UPDATE operations SET state='succeeded'")
        conn.execute("DELETE FROM kv_state WHERE namespace='merged_pending_settlement'")
    app.tasks.update_task_context("p", "context", {"merged_pending_settlement": None})
    stats = db.prune_terminal(now=future, cas_max_bytes=0)
    assert stats["pruned_pre_land_jobs"] == stats["pruned_pre_land_attempts"] == 4
    assert stats["pruned_pre_land_reports"] == 8
    assert not db.cas.exists(replaced)
    assert not any(db.cas.exists(sha) for pair in evidence.values() for sha in pair)
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM kv_state WHERE namespace LIKE 'pre_land_%'").fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type LIKE 'pre_land_%'").fetchone()
