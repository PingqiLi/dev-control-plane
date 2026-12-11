"""Tests for multi-threaded WorkerPool event->operation execution and periodic pruning."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from dcp.core import ProjectSpec, StateDB
from dcp.server import ControlPlaneApp, WorkerPool


def test_worker_pool_dispatches_events_and_runs_verification(tmp_path: Path) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "w@x.y"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "W"], check=True, capture_output=True)
    (repo / "t.py").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    app = ControlPlaneApp(StateDB(tmp_path / "pool.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="svc",
            provider="local",
            host="localhost",
            repository_id="R_svc",
            repository_slug="org/svc",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [{"name": "ok", "cmd": [sys.executable, "t.py"]}],
                }
            },
        )
    )

    # Enqueue 8 independent PR events that trigger verify operations
    for i in range(8):
        app.inbox.enqueue(
            project_id="svc",
            event_id=f"ev-{i}",
            aggregate_key=f"pr:{i}",
            payload={
                "dispatch_operation": "verify",
                "operation_payload": {"commit_sha": sha, "changed_files": ["t.py"]},
            },
        )

    pool = WorkerPool(app, concurrency=4, poll_interval=0.05)
    pool.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = pool.stats.snapshot()
            if snap["events_processed"] >= 8 and snap["operations_succeeded"] >= 8:
                break
            time.sleep(0.05)
    finally:
        pool.stop()

    snap = pool.stats.snapshot()
    assert snap["events_processed"] == 8
    assert snap["operations_succeeded"] == 8
    assert snap["events_failed"] == 0
    assert snap["operations_failed"] == 0
    app.workspaces.drain_warm_pool()
    assert app.workspaces.disk_usage_bytes()["ephemeral_runs"] == 0


def _init_bare_with_work(tmp_path: Path) -> tuple[Path, Path, str]:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "w@x.y"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "W"], check=True, capture_output=True)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/main"], check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return bare, work, base_sha


def _push_feature(work: Path, base_sha: str, branch: str, files: dict[str, str], msg: str) -> str:
    subprocess.run(["git", "-C", str(work), "checkout", "-B", branch, base_sha], check=True, capture_output=True)
    for rel, content in files.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", msg], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "origin", f"HEAD:refs/heads/{branch}"], check=True, capture_output=True)
    return sha


def test_deliver_pre_verify_fails_fast_when_expected_base_moved(tmp_path: Path) -> None:
    import json

    bare, work, base_sha = _init_bare_with_work(tmp_path)
    # Advance main past base_sha
    moved_sha = _push_feature(work, base_sha, "main", {"moved.py": "x = 1\n"}, "advance main")
    assert moved_sha != base_sha
    # Feature built on stale base_sha
    feat_sha = _push_feature(work, base_sha, "feat/stale", {"feat.py": "y = 2\n"}, "stale feature")

    sentinel = tmp_path / "verify_should_not_run.flag"
    app = ControlPlaneApp(StateDB(tmp_path / "precheck.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="R_demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(bare),
                    "commands": [
                        {
                            "name": "sentinel-check",
                            "cmd": [
                                sys.executable,
                                "-c",
                                f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')",
                            ],
                        }
                    ],
                },
            },
        )
    )

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": feat_sha,
                "expected_base_sha": base_sha,
                "aggregate_key": "pr:stale",
            }
        ).encode(),
    )
    assert resp.status == 202, resp.body
    op_id = resp.body["operation"]["operation_id"]

    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-precheck") is True

    op = app.ops.get("demo", op_id)
    assert op.state == "failed"
    assert "base branch moved before verify" in (op.error or "")
    assert isinstance(op.result, dict) and op.result.get("pre_verify_base_mismatch") is True
    assert op.result.get("actual_base_sha") == moved_sha
    # Verification command MUST NOT have executed at all!
    assert not sentinel.exists()


def test_deliver_parallel_verify_with_narrow_branch_merge_lock(tmp_path: Path) -> None:
    import json

    bare, work, base_sha = _init_bare_with_work(tmp_path)
    sha_a = _push_feature(work, base_sha, "feat/a", {"a.py": "A = 1\n"}, "add a")
    sha_b = _push_feature(work, base_sha, "feat/b", {"b.py": "B = 2\n"}, "add b")
    sha_mig = _push_feature(work, base_sha, "feat/mig", {"alembic/versions/001.py": "M = 1\n"}, "add migration")

    # File-based 2-party rendezvous: BOTH verifies MUST run simultaneously to proceed within 5s!
    # If deliver still held branch:main lock across verify, worker 1 would time out waiting for worker 2.
    rendezvous_dir = tmp_path / "rendezvous"
    rendezvous_dir.mkdir()
    barrier_script = (
        "import os, time\n"
        "from pathlib import Path\n"
        f"d = Path({str(rendezvous_dir)!r})\n"
        "me = d / f'p-{os.getpid()}.ready'\n"
        "me.write_text('1')\n"
        "deadline = time.monotonic() + 6.0\n"
        "while len(list(d.glob('p-*.ready'))) < 2 and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "assert len(list(d.glob('p-*.ready'))) >= 2, 'delivers were serialized during verify!'\n"
    )

    app = ControlPlaneApp(StateDB(tmp_path / "parallel.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="R_demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "merge": {
                    "strategy": "squash",
                    "target_branch": "main",
                    "local_only": True,
                    "migration_prefixes": ["alembic/versions/"],
                },
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(bare),
                    "commands": [{"name": "parallel-barrier", "cmd": [sys.executable, "-c", barrier_script]}],
                },
            },
        )
    )

    ra = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": sha_a, "aggregate_key": "pr:a"}).encode(),
    )
    rb = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": sha_b, "aggregate_key": "pr:b"}).encode(),
    )
    assert ra.status == 202 and rb.status == 202
    # Non-migration delivers do NOT hold branch:main lock during read-only verify
    assert ra.body["lock_key"] is None and ra.body["merge_lock_key"] == "branch:main"
    assert rb.body["lock_key"] is None and rb.body["merge_lock_key"] == "branch:main"

    # Migration delivers STILL serialize end-to-end via migration-chain:main
    rmig = app.dispatch(
        "POST",
        "/v1/projects/demo/deliver",
        raw_body=json.dumps(
            {
                "aggregate_key": "pr:mig",
                "commit_sha": sha_mig,
                "changed_files": ["alembic/versions/001.py"],
            }
        ).encode(),
    )
    assert rmig.status == 202
    assert rmig.body["lock_key"] == "migration-chain:main"

    # Run only the two non-migration delivers in parallel (cancel mig first so it doesn't interfere with barrier)
    app.ops.request_cancel("demo", rmig.body["operation"]["operation_id"])
    op_a = ra.body["operation"]["operation_id"]
    op_b = rb.body["operation"]["operation_id"]

    pool = WorkerPool(app, concurrency=2, poll_interval=0.05)
    pool.start()
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            oa = app.ops.get("demo", op_a)
            ob = app.ops.get("demo", op_b)
            if oa.state in ("succeeded", "failed") and ob.state in ("succeeded", "failed"):
                break
            time.sleep(0.05)
    finally:
        pool.stop()

    oa = app.ops.get("demo", op_a)
    ob = app.ops.get("demo", op_b)
    assert oa.state == "succeeded", oa.error
    assert ob.state == "succeeded", ob.error

    # Both non-conflicting files landed cleanly onto main through the narrow branch merge lock!
    tree_files = set(
        subprocess.check_output(
            ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "refs/heads/main"],
            text=True,
        ).splitlines()
    )
    assert {"base.txt", "a.py", "b.py"}.issubset(tree_files)
    app.workspaces.drain_warm_pool()


def test_worker_pool_scheduled_patrol_runs_and_persists_snapshot(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo-off",
            provider="local",
            host="localhost",
            repository_id="demo-off",
            repository_slug="org/demo-off",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"patrol": {"enabled": True}},
        )
    )
    for pid in ("demo-off", "demo"):
        app.schedules.upsert(
            project_id=pid,
            schedule_id="patrol",
            kind="patrol",
            interval_seconds=1800.0,
            payload={},
            enabled=True,
            next_run_at=time.time() - 5.0,
        )
    pool = WorkerPool(app, concurrency=1, poll_interval=0.05, maintenance_tick_seconds=0.01)
    pool._coordinator_tick()
    assert pool.run_once(worker_id="w-patrol") is True
    assert pool.run_once(worker_id="w-patrol") is False
    # Disabled project had its due patrol schedule skipped with zero ops or KV snapshots
    assert db.kv_get("demo-off", "patrol", "health") is None
    assert app.ops.delivery_board("demo-off") == []
    # Enabled project persisted its patrol snapshot cleanly
    kv = db.kv_get("demo", "patrol", "health")
    assert kv is not None
    _, snap = kv
    assert snap["project_id"] == "demo"
    assert snap["findings"] == []
    assert snap["enabled"]

    # Failed verify op triggers coalesced event patrol ONLY on enabled project
    app.ops.submit(
        project_id="demo",
        operation_id="verify:fail-trigger",
        aggregate_key="task:T-1",
        kind="verify",
        payload={"commit_sha": "a" * 40, "mode": "targeted"},
        authority={"principal": "local"},
    )
    app.ops.submit(
        project_id="demo-off",
        operation_id="verify:fail-no-trigger",
        aggregate_key="task:T-1",
        kind="verify",
        payload={"commit_sha": "a" * 40, "mode": "targeted"},
        authority={"principal": "local"},
    )
    pool_fail = WorkerPool(
        app,
        concurrency=1,
        operation_handler=lambda _a, _o, _c: ("failed", {"status": "failed"}, "verify_failed"),
    )
    assert pool_fail.run_once(worker_id="w-f1", run_maintenance=False) is True
    assert pool_fail.run_once(worker_id="w-f2", run_maintenance=False) is True
    assert any(o.kind == "patrol" for o in app.ops.list_by_states(project_id="demo", states=("queued",)))
    assert not any(o.kind == "patrol" for o in app.ops.list_by_states(project_id="demo-off", states=("queued",)))
