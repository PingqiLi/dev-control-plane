"""Crash-restart reconciliation tests for verification runs, containers, capacity leases, and merge_intents."""

from __future__ import annotations

import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core import ConflictError, ProjectSpec, StateDB
from dcp.core.schema import canonical_text, loads_strict_json
from dcp.executors import HostBudget, HostCapacityGate, WorkspaceManager
from dcp.pipeline import merge as merge_mod
from dcp.pipeline.merge import merge_local_cas, reconcile_pending_merge_intents
from dcp.server.app import ControlPlaneApp


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_work(tmp_path: Path) -> tuple[Path, Path, str]:
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test User")
    (work / "README.md").write_text("base\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "origin", "main")
    base_sha = _git(work, "rev-parse", "HEAD")
    return bare, work, base_sha


def _register_demo(app: ControlPlaneApp, repo_path: Path | None = None) -> ProjectSpec:
    cfg: dict = {"merge": {"target_branch": "main", "local_only": True}}
    if repo_path is not None:
        cfg["verify"] = {"repo_path": str(repo_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}
    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo-1",
        repository_slug="local/demo",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )
    app.projects.register(spec)
    return spec


def test_startup_reconcile_converges_crashed_boot_runs_containers_and_capacity_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    ws = WorkspaceManager(tmp_path / "ws")
    cap = HostCapacityGate(
        tmp_path / "capacity.sqlite3",
        HostBudget(host_id="host-1", max_cpu_cores=16.0, max_memory_mb=32768),
    )
    app = ControlPlaneApp(db, workspaces=ws, capacity_gate=cap)
    _register_demo(app)

    owner_id = ws.owner_id
    curr_boot = app.verifier.docker_executor.boot_epoch
    dead_boot = "b-dead-prev-01"
    other_owner = "dcp-other-worker-99"
    other_boot = "b-other-live-02"
    now = time.time()

    # 1. Seed verification_runs covering all startup states:
    # - vr-dead-same-owner: crashed previous boot of THIS owner (even with an unexpired op lease!)
    # - vr-dead-unremovable: crashed previous boot whose container fails `docker rm -f`
    # - vr-dead-legacy: legacy row with NULL owner/boot and no active lease
    # - vr-curr-boot: live run from THIS current boot
    # - vr-other-live: live run from ANOTHER active owner holding an unexpired operation lease
    # - vr-other-expired: dead run from ANOTHER owner whose operation lease expired
    sha = "a" * 40
    with db.write() as conn:
        for rid, agg, r_owner, r_boot in (
            ("vr-dead-same-owner", "task:T-1", owner_id, dead_boot),
            ("vr-dead-unremovable", "task:T-2", owner_id, dead_boot),
            ("vr-dead-legacy", "task:T-3", None, None),
            ("vr-curr-boot", "task:T-4", owner_id, curr_boot),
            ("vr-other-live", "task:T-5", other_owner, other_boot),
            ("vr-other-expired", "task:T-6", other_owner, "b-other-dead"),
        ):
            summary = {
                "run_id": rid,
                "project_id": "demo",
                "aggregate_key": agg,
                "commit_sha": sha,
                "executor": "docker_host",
                "status": "running",
                "steps": [],
                "owner_id": r_owner,
                "boot_epoch": r_boot,
            }
            conn.execute(
                "INSERT INTO verification_runs("
                "project_id, run_id, aggregate_key, commit_sha, executor, status, "
                "summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at"
                ") VALUES ('demo', ?, ?, ?, 'docker_host', 'running', ?, NULL, ?, ?, ?, ?)",
                (rid, agg, sha, canonical_text(summary), r_owner, r_boot, now - 10.0, now - 5.0),
            )

        # Active unexpired operation leases for task:T-1 (our crashed boot!) and task:T-5 (other live owner),
        # plus an expired operation lease for task:T-6 (dead other owner).
        for op_id, agg, worker, lease_until in (
            ("op-1", "task:T-1", "worker-self-prev", now + 120.0),
            ("op-5", "task:T-5", other_owner, now + 120.0),
            ("op-6", "task:T-6", other_owner, now - 60.0),
        ):
            conn.execute(
                "INSERT INTO operations("
                "project_id, operation_id, aggregate_key, kind, authority_json, state, "
                "worker_id, lease_until, available_at, created_at, updated_at"
                ") VALUES ('demo', ?, ?, 'verify', '{}', 'running', ?, ?, ?, ?, ?)",
                (op_id, agg, worker, lease_until, now - 10.0, now - 10.0, now - 5.0),
            )

    # 2. Seed capacity leases matching those runs
    cap.acquire(
        "lease-dead-reaped",
        owner=f"{owner_id}:{dead_boot}:vr-dead-same-owner:unit",
        cpu_cores=2.0,
        memory_mb=4096,
        lease_seconds=300.0,
        now=now,
    )
    cap.acquire(
        "lease-dead-stuck",
        owner=f"{owner_id}:{dead_boot}:vr-dead-unremovable:integration",
        cpu_cores=2.0,
        memory_mb=4096,
        lease_seconds=300.0,
        now=now,
    )
    cap.acquire(
        "lease-curr-boot",
        owner=f"{owner_id}:{curr_boot}:vr-curr-boot:unit",
        cpu_cores=2.0,
        memory_mb=2048,
        lease_seconds=300.0,
        now=now,
    )
    cap.acquire(
        "lease-other-owner",
        owner=f"{other_owner}:{other_boot}:vr-other-live:unit",
        cpu_cores=2.0,
        memory_mb=2048,
        lease_seconds=300.0,
        now=now,
    )

    # 3. Mock Docker ps & rm:
    # - cid-dead-1 & cid-dead-pg belong to vr-dead-same-owner -> rm succeeds
    # - cid-dead-stuck belongs to vr-dead-unremovable -> rm FAILS (must keep its capacity lease!)
    # - cid-dead-legacy belongs to vr-dead-legacy -> rm succeeds
    # - cid-curr belongs to vr-curr-boot -> preserved (current_boot)
    rm_targets: list[str] = []

    def fake_docker_run(args, **_kwargs):
        if args[0] == "docker" and args[1] == "ps":
            assert f"label=dcp.owner={owner_id}" in args
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    f"cid-dead-1\tvr-dead-same-owner\ttest\t{dead_boot}\tunit\trunning\n"
                    f"cid-dead-pg\tvr-dead-same-owner\tpostgres\t{dead_boot}\tunit\trunning\n"
                    f"cid-dead-stuck\tvr-dead-unremovable\ttest\t{dead_boot}\tintegration\trunning\n"
                    f"cid-dead-legacy\tvr-dead-legacy\ttest\t{dead_boot}\tunit\trunning\n"
                    f"cid-curr\tvr-curr-boot\ttest\t{curr_boot}\tunit\trunning\n"
                ),
                stderr="",
            )
        if args[0] == "docker" and args[1] == "rm":
            cid = args[-1]
            rm_targets.append(cid)
            if cid == "cid-dead-stuck":
                return SimpleNamespace(returncode=1, stdout="", stderr="device or resource busy")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_docker_run)

    report = app.reconcile_on_startup()

    # Dead runs interrupted; only truly live runs remain active!
    assert set(report["active_running_runs"]) == {"vr-curr-boot", "vr-other-live"}
    assert set(report["interrupted_running_runs"]) == {
        "vr-dead-same-owner",
        "vr-dead-unremovable",
        "vr-dead-legacy",
        "vr-other-expired",
    }

    # Dead containers reaped; stuck container reported in failed; current boot preserved
    assert set(report["containers"]["reaped"]) == {"cid-dead-1", "cid-dead-pg", "cid-dead-legacy"}
    assert report["containers"]["failed"] == ["cid-dead-stuck"]
    assert {p["id"] for p in report["containers"]["preserved"]} == {"cid-curr"}
    assert set(rm_targets) == {"cid-dead-1", "cid-dead-pg", "cid-dead-stuck", "cid-dead-legacy"}

    # Capacity leases:
    # - lease-dead-reaped CLEARED (container reaped!)
    # - lease-dead-stuck PRESERVED (container removal failed -> keep capacity billed!)
    # - lease-curr-boot PRESERVED (current boot!)
    # - lease-other-owner PRESERVED (different owner!)
    assert report["stale_capacity_leases_cleared"] == 1
    cap_summary = cap.summary(now=now + 1.0)
    assert cap_summary["active_leases"] == 3
    assert cap_summary["used_cpu_cores"] == 6.0
    assert cap_summary["used_memory_mb"] == 8192

    # Inspect verification_runs statuses & error metadata in SQLite
    with db.read() as conn:
        rows = {
            r["run_id"]: (r["status"], loads_strict_json(r["summary_json"]))
            for r in conn.execute("SELECT run_id, status, summary_json FROM verification_runs").fetchall()
        }
    for dead_rid in ("vr-dead-same-owner", "vr-dead-unremovable", "vr-dead-legacy"):
        status, summary = rows[dead_rid]
        assert status == "failed"
        assert summary["status"] == "failed"
        assert summary["error"] == "interrupted_by_restart"
        assert isinstance(summary.get("finished_at"), float)
    assert rows["vr-other-expired"][0] == "failed"
    assert rows["vr-other-expired"][1]["error"] == "interrupted_stale_run"
    assert rows["vr-curr-boot"][0] == "running"
    assert rows["vr-other-live"][0] == "running"

    # Second startup reconciliation is idempotent on DB rows
    report2 = app.reconcile_on_startup()
    assert report2["interrupted_running_runs"] == []
    assert set(report2["active_running_runs"]) == {"vr-curr-boot", "vr-other-live"}


def test_merge_local_cas_persists_expected_result_sha_before_update_ref_for_squash_and_ff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    _register_demo(app, repo_path=bare)

    # Create a feature commit for squash
    _git(work, "checkout", "-b", "feat-squash", base_sha)
    (work / "feat.txt").write_text("squash content\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "feat squash")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-squash")
    squash_src_sha = _git(work, "rev-parse", "HEAD")

    observed_before_update_ref: list[tuple[str, str | None, str]] = []
    real_git = merge_mod._git

    def spying_git(repo: Path, *args: str, timeout: float = 60.0):
        if args and args[0] == "update-ref" and len(args) >= 4 and args[1] == "refs/heads/main":
            new_oid = args[2]
            with db.read() as conn:
                row = conn.execute(
                    "SELECT state, expected_result_sha FROM merge_intents WHERE state = 'pending'"
                ).fetchone()
            assert row is not None
            observed_before_update_ref.append((row["state"], row["expected_result_sha"], new_oid))
        return real_git(repo, *args, timeout=timeout)

    monkeypatch.setattr(merge_mod, "_git", spying_git)

    res_sq = merge_local_cas(
        bare,
        source_commit=squash_src_sha,
        target_branch="main",
        expected_base_sha=base_sha,
        strategy="squash",
        db=db,
        project_id="demo",
        aggregate_key="task:T-sq",
        intent_id="mi-sq-1",
    )
    assert res_sq.merged is True
    assert res_sq.new_head_sha != squash_src_sha
    assert len(observed_before_update_ref) == 1
    assert observed_before_update_ref[0] == ("pending", res_sq.new_head_sha, res_sq.new_head_sha)

    # Now create an ff-only commit on top of the new main
    _git(work, "fetch", "origin", "main")
    _git(work, "checkout", "-b", "feat-ff", res_sq.new_head_sha)
    (work / "ff.txt").write_text("ff content\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "feat ff")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-ff")
    ff_src_sha = _git(work, "rev-parse", "HEAD")

    res_ff = merge_local_cas(
        bare,
        source_commit=ff_src_sha,
        target_branch="main",
        expected_base_sha=res_sq.new_head_sha,
        strategy="ff-only",
        db=db,
        project_id="demo",
        aggregate_key="task:T-ff",
        intent_id="mi-ff-1",
    )
    assert res_ff.merged is True
    assert res_ff.new_head_sha == ff_src_sha
    assert len(observed_before_update_ref) == 2
    assert observed_before_update_ref[1] == ("pending", ff_src_sha, ff_src_sha)


def test_startup_reconciles_pending_merge_intents_committed_aborted_and_uncertain(
    tmp_path: Path,
) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    _register_demo(app, repo_path=bare)

    # --- Case A: Squash commit WAS applied to refs/heads/main (and another commit landed after it),
    #     but process crashed before updating merge_intents to 'merged'. ---
    _git(work, "checkout", "-b", "feat-a", base_sha)
    (work / "a.txt").write_text("from squash a\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "feat a")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-a")
    src_a = _git(work, "rev-parse", "HEAD")

    tree_a = _git(bare, "merge-tree", "--write-tree", base_sha, src_a).splitlines()[0]
    squash_a = _git(
        bare,
        "-c",
        "user.name=DCP",
        "-c",
        "user.email=dcp@local",
        "commit-tree",
        tree_a,
        "-p",
        base_sha,
        "-m",
        "squash a",
    )
    _git(bare, "update-ref", "refs/heads/main", squash_a, base_sha)

    # Land a subsequent commit on main so squash_a is a strict ancestor (not tip) of refs/heads/main!
    _git(work, "fetch", "origin", "main")
    _git(work, "checkout", "-b", "after-a", squash_a)
    (work / "after.txt").write_text("after a\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "commit after squash a")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    after_a = _git(work, "rev-parse", "HEAD")

    # --- Case A2: ff-only commit reached main; legacy rows have incomplete preparation evidence. ---
    _git(work, "checkout", "-b", "feat-ff", after_a)
    (work / "ff.txt").write_text("ff landed\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "ff landed")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    ff_landed = _git(work, "rev-parse", "HEAD")

    # --- Case B: Branch is STILL at expected_base_sha (crash BEFORE update-ref) on branch 'release' ---
    _git(bare, "update-ref", "refs/heads/release", base_sha)
    _git(work, "checkout", "-b", "feat-b", base_sha)
    (work / "b.txt").write_text("never applied\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "feat b")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-b")
    src_b = _git(work, "rev-parse", "HEAD")
    tree_b = _git(bare, "merge-tree", "--write-tree", base_sha, src_b).splitlines()[0]
    unapplied_b = _git(
        bare,
        "-c",
        "user.name=DCP",
        "-c",
        "user.email=dcp@local",
        "commit-tree",
        tree_b,
        "-p",
        base_sha,
        "-m",
        "unapplied squash b",
    )

    # --- Case C: Branch moved to unrelated commit & expected_result_sha is NOT an ancestor (or missing) ---
    _git(bare, "update-ref", "refs/heads/diverged", after_a)
    _git(work, "checkout", "-b", "feat-c", base_sha)
    (work / "c.txt").write_text("diverged squash\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "feat c")
    _git(work, "push", "origin", "HEAD:refs/staging/feat-c")
    src_c = _git(work, "rev-parse", "HEAD")
    tree_c = _git(bare, "merge-tree", "--write-tree", base_sha, src_c).splitlines()[0]
    unrelated_c = _git(
        bare,
        "-c",
        "user.name=DCP",
        "-c",
        "user.email=dcp@local",
        "commit-tree",
        tree_c,
        "-p",
        base_sha,
        "-m",
        "unrelated squash c",
    )

    now = time.time()
    with db.write() as conn:
        for iid, branch, exp_base, src, strat, exp_res in (
            ("mi-applied-squash", "main", base_sha, src_a, "squash", squash_a),
            ("mi-applied-ff", "main", after_a, ff_landed, "ff-only", ff_landed),
            ("mi-legacy-ff", "main", after_a, ff_landed, "ff-only", None),
            ("mi-unprepared-ff", "main", after_a, ff_landed, "ff-only", ff_landed),
            ("mi-backward-ff", "main", after_a, squash_a, "ff-only", squash_a),
            ("mi-unapplied-backward", "diverged", after_a, squash_a, "ff-only", squash_a),
            ("mi-old-base", "release", base_sha, base_sha, "ff-only", base_sha),
            ("mi-aborted-not-applied", "release", base_sha, src_b, "squash", unapplied_b),
            ("mi-uncertain-moved", "diverged", base_sha, src_c, "squash", unrelated_c),
            ("mi-uncertain-missing-sha", "diverged", base_sha, src_c, "squash", None),
        ):
            conn.execute(
                "INSERT INTO merge_intents("
                "project_id, intent_id, aggregate_key, target_branch, expected_base_sha, "
                "source_commit, strategy, state, expected_result_sha, created_at, updated_at"
                ") VALUES ('demo', ?, 'task:T-m', ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (iid, branch, exp_base, src, strat, exp_res, now - 30.0, now - 30.0 if iid == "mi-unprepared-ff" else now),
            )

    startup = app.reconcile_on_startup()
    mi_report = startup["merge_intents"]
    assert mi_report["checked"] == 10
    assert set(mi_report["merged"]) == {"mi-applied-squash", "mi-applied-ff"}
    assert set(mi_report["aborted"]) == {"mi-aborted-not-applied", "mi-old-base", "mi-unapplied-backward"}
    assert set(mi_report["uncertain"]) == {"mi-uncertain-moved", "mi-uncertain-missing-sha",
                                           "mi-legacy-ff", "mi-unprepared-ff", "mi-backward-ff"}

    with db.read() as conn:
        rows = {
            r["intent_id"]: (r["state"], r["resulting_head_sha"], r["error"])
            for r in conn.execute(
                "SELECT intent_id, state, resulting_head_sha, error FROM merge_intents"
            ).fetchall()
        }
    assert rows["mi-applied-squash"] == ("merged", squash_a, None)
    assert rows["mi-applied-ff"] == ("merged", ff_landed, None)
    assert rows["mi-aborted-not-applied"][0] == "failed"
    assert rows["mi-aborted-not-applied"][1] is None
    assert rows["mi-aborted-not-applied"][2] == "aborted_not_applied_on_restart"
    assert rows["mi-uncertain-moved"][0] == "uncertain"
    assert "branch_moved_without_expected_result" in (rows["mi-uncertain-moved"][2] or "")
    assert rows["mi-uncertain-missing-sha"][0] == "uncertain"
    assert "missing_expected_result_sha_and_branch_moved" in (rows["mi-uncertain-missing-sha"][2] or "")

    # Staging ref for feat-a was cleaned up because squash_a / src_a was reconciled
    staging_refs = _git(bare, "for-each-ref", "--format=%(refname)", "refs/staging").splitlines()
    assert "refs/staging/feat-b" in staging_refs

    # Re-running reconciliation is idempotent (0 pending remaining)
    rep2 = reconcile_pending_merge_intents(db, app.projects)
    assert rep2 == {"checked": 0, "merged": [], "aborted": [], "uncertain": []}


def test_prune_terminal_prunes_aged_settled_merge_intents_and_preserves_pending_and_uncertain(
    tmp_path: Path,
) -> None:
    db = StateDB(tmp_path / "prune.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    _register_demo(app)

    now = 100_000.0
    sha1 = "1" * 40
    sha2 = "2" * 40
    with db.write() as conn:
        for iid, state, updated_at in (
            ("mi-old-merged", "merged", now - 10_000.0),
            ("mi-fresh-merged", "merged", now - 100.0),
            ("mi-old-failed", "failed", now - 20_000.0),
            ("mi-fresh-failed", "failed", now - 500.0),
            ("mi-old-pending", "pending", now - 50_000.0),
            ("mi-old-uncertain", "uncertain", now - 50_000.0),
        ):
            conn.execute(
                "INSERT INTO merge_intents("
                "project_id, intent_id, aggregate_key, target_branch, expected_base_sha, "
                "source_commit, strategy, state, expected_result_sha, resulting_head_sha, created_at, updated_at"
                ") VALUES ('demo', ?, 'task:T-p', 'main', ?, ?, 'squash', ?, ?, ?, ?, ?)",
                (
                    iid,
                    sha1,
                    sha2,
                    state,
                    sha2,
                    sha2 if state == "merged" else None,
                    updated_at,
                    updated_at,
                ),
            )

    pruned = db.prune_terminal(
        older_than_seconds=3600.0,
        failed_older_than_seconds=7200.0,
        min_grace_seconds=0.0,
        now=now,
    )
    assert pruned["pruned_merge_intents"] == 2

    with db.read() as conn:
        remaining = {
            r["intent_id"]: r["state"]
            for r in conn.execute("SELECT intent_id, state FROM merge_intents").fetchall()
        }
    assert remaining == {
        "mi-fresh-merged": "merged",
        "mi-fresh-failed": "failed",
        "mi-old-pending": "pending",
        "mi-old-uncertain": "uncertain",
    }


def test_state_db_migrates_legacy_verification_runs_and_merge_intents_in_place(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    # First create a normal DB, then drop the 3 new columns via table rebuild to simulate a pre-CORE-15 DB.
    db1 = StateDB(db_path)
    del db1

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE verification_runs")
        conn.execute(
            """
            CREATE TABLE verification_runs (
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                run_id TEXT NOT NULL,
                aggregate_key TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                executor TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'passed', 'failed', 'uncertain')),
                summary_json TEXT NOT NULL,
                evidence_cas_sha256 TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (project_id, run_id)
            )
            """
        )
        conn.execute("DROP TABLE merge_intents")
        conn.execute(
            """
            CREATE TABLE merge_intents (
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                intent_id TEXT NOT NULL,
                aggregate_key TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                expected_base_sha TEXT NOT NULL,
                source_commit TEXT NOT NULL,
                strategy TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('pending', 'merged', 'failed', 'uncertain')),
                resulting_head_sha TEXT,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (project_id, intent_id)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Re-opening with StateDB must idempotently add owner_id, boot_epoch, and expected_result_sha!
    db2 = StateDB(db_path)
    with db2.read() as rconn:
        vcols = {str(r["name"]) for r in rconn.execute("PRAGMA table_info(verification_runs)").fetchall()}
        mcols = {str(r["name"]) for r in rconn.execute("PRAGMA table_info(merge_intents)").fetchall()}
    assert {"owner_id", "boot_epoch"}.issubset(vcols)
    assert "expected_result_sha" in mcols


def test_ff_only_direction_checked_before_publishing_intent(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    db = StateDB(tmp_path / "db")
    app = ControlPlaneApp(db)
    _register_demo(app, bare)
    _git(work, "commit", "--allow-empty", "-m", "forward")
    forward = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "other", base)
    _git(work, "commit", "--allow-empty", "-m", "diverged")
    other = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "other")
    for invalid in (base, other):
        with pytest.raises(ConflictError, match="fast-forward"):
            merge_local_cas(bare, source_commit=invalid, db=db, project_id="demo", aggregate_key="test")
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM merge_intents").fetchall()

    _git(bare, "update-ref", "refs/heads/main", base, forward)
    real_git = merge_mod._git

    def crash_before_update(repo, *args, **kwargs):
        if args[:2] == ("update-ref", "refs/heads/main"):
            raise SystemExit
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(merge_mod, "_git", crash_before_update)
    with pytest.raises(SystemExit):
        merge_local_cas(bare, source_commit=forward, db=db, project_id="demo",
                        aggregate_key="test", intent_id="pre-cas")
    assert reconcile_pending_merge_intents(db, app.projects) == {
        "checked": 1, "merged": [], "aborted": ["pre-cas"], "uncertain": [],
    }
    assert _git(bare, "rev-parse", "main") == base
