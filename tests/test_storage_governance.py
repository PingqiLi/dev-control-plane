import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dcp.cli.main import main
from dcp.core import ConflictError, ProjectSpec, ReleaseManager, StateDB, TaskSpec
from dcp.core import backup as snapshots
from dcp.core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from dcp.core.errors import NotFoundError, ValidationError
from dcp.core.db import SCHEMA_VERSION
from dcp.core.releases import STAGE_TTL
from dcp.core.schema import DEFAULT_JSON_MAX_BYTES
from dcp.executors.acceptance_checkpoint import AcceptanceCheckpointStore, ReviewerCooldownStore
from dcp.executors.capacity import HostBudget, HostCapacityGate
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.compound.cadence import _collect_audit_pages
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.maintenance import prune_staging, run_storage_maintenance
from dcp.server.worker import default_event_handler


@pytest.fixture
def app(tmp_path):
    db = StateDB(tmp_path / "live" / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(ProjectSpec.from_dict({"id": "p"}))
    yield app
    db.close()


def _verify(app, monkeypatch, excerpt="ok"):
    db = app.db
    log = db.cas.put_text("verification stdout").sha256
    plan = RunSpec("p", "task:1", "a" * 40, "local_sandbox", (CheckCommand("one", ("true",)),))
    def execute(spec, rid, run_spec, **kwargs):
        step = StepResult("one", ("true",), 0, .1, stdout_cas_sha256=log, tail_excerpt=excerpt)
        return VerificationResult(rid, "p", "task:1", plan.commit_sha, "local_sandbox", "passed", (step,), .1)
    monkeypatch.setattr(app.verifier, "_dispatch_executor", execute)
    return app.verifier.execute_spec(app.projects.get("p").spec, plan)


def _finish(app, oid, outcome, result):
    app.ops.submit(project_id="p", operation_id=oid, kind="deliver", aggregate_key=oid,
                   payload={"commit_sha": "a" * 40}, authority={})
    op = app.ops.claim_next(worker_id="w")
    assert op.operation_id == oid
    return app.ops.finish("p", oid, op.claim_token, outcome=outcome, result=result)


def test_online_backup_with_pin_replacement_and_concurrent_gc(app, tmp_path, monkeypatch):
    db = app.db
    task = app.tasks.add_task("p", TaskSpec("T-1", "snapshot", description="before"))
    original_body = task.context["description_cas_sha256"]
    app.tasks.bind_github_issue("p", "T-1", issue_number=1, issue_url="https://example.test/1", issue_body="issue snapshot")
    diff = {"note": "offline diff" * 1000}
    db.append_audit(project_id="p", entity_type="task", entity_id="T-1",
                    action="custom", actor="operator", diff=diff)
    ev = app.inbox.enqueue(project_id="p", event_id="one", aggregate_key="task:1", payload=diff)[0]
    run = _verify(app, monkeypatch)
    evidence = db.cas.put_text("nested receipt").sha256
    receipt = {"padding": "x" * 5000, "report": {"cas_sha256": evidence}}
    failed = _finish(app, "fail", "failed", receipt)
    unsettled = _finish(app, "pending", "uncertain", {"reason": "lease lost"})
    db.kv_cas_put("p", "history", "receipt", receipt)
    target = tmp_path / "backup"
    copying, changed, gc_started = (threading.Event() for _ in range(3))
    original_copy = snapshots._copy_object

    def wait_for_update(*args):
        copying.set()
        assert changed.wait(5)
        return original_copy(*args)

    monkeypatch.setattr(snapshots, "_copy_object", wait_for_update)
    def collect():
        gc_started.set()
        return db.cas.sweep(pinned_provider=db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
    with ThreadPoolExecutor(2) as pool:
        backup = pool.submit(main, ["--db", str(db.path), "backup", str(target)])
        try:
            assert copying.wait(5)
            with (db.cas.root / ".gc.lock").open("rb") as probe:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            app.tasks.update_task("p", "T-1", description="after")
            gc = pool.submit(collect)
            assert gc_started.wait(2)
            assert not gc.done()
        finally:
            changed.set()
        assert backup.result(timeout=5) == 0
        gc.result(timeout=5)
        assert not db.cas.exists(original_body)
    assert db.cas.get_text(evidence) == "nested receipt"
    destination = tmp_path / "offline"
    assert main(["restore", str(target), str(destination)]) == 0
    recovered = StateDB(destination / "state.sqlite3")
    try:
        restored = ControlPlaneApp(recovered)
        assert restored.tasks.read_task_text("p", "T-1", "description")["text"] == "before"
        assert restored.tasks.read_task_text("p", "T-1", "issue_body")["text"] == "issue snapshot"
        assert recovered.list_audit("p", action="custom")[0]["diff"] == diff
        assert restored.inbox.claim_next().payload == ev.payload
        assert restored.ops.get("p", "pending") == unsettled
        assert restored.ops.get("p", "fail") == failed
        assert recovered.cas.get_text(recovered.kv_get("p", "history", "receipt")[1]["report"]["cas_sha256"]) == "nested receipt"
        step = restored.verifier.latest_for_commit("p", run.commit_sha).steps[0]
        assert recovered.cas.get_text(step.stdout_cas_sha256) == "verification stdout"
    finally:
        recovered.close()


@pytest.mark.parametrize("damage", ["object", "missing", "manifest", "marker", "state"])
def test_invalid_restore_preserves_existing_directory(app, tmp_path, damage):
    app.tasks.add_task("p", TaskSpec("T", "sample", description="cold"))
    target, dest = tmp_path / "backup", tmp_path / "destination"
    snapshots.backup(app.db, target)
    dest.mkdir()
    sentinel = dest / "keep"
    sentinel.write_text("original")
    obj = next((target / "cas").rglob("*.obj"))
    if damage == "object":
        obj.write_bytes(b"Rwrong content")
    elif damage == "missing":
        obj.unlink()
    elif damage == "marker":
        (target / "COMPLETE").unlink()
    elif damage == "manifest":
        (target / "manifest.json").write_text("{}")
    else:
        (target / "state.sqlite3").write_bytes(b"not SQLite")
    assert main(["restore", str(target), str(dest), "--force"]) == 1
    assert list(dest.iterdir()) == [sentinel] and sentinel.read_text() == "original"


def test_git_inventory_and_force_restore(app, tmp_path):
    repo, oid = git_repo(tmp_path)
    app.projects.register(ProjectSpec.from_dict({"id": "git", "config": {"merge": {"repo_path": str(repo)}}}))
    target, dest = tmp_path / "backup", tmp_path / "destination"
    manifest = snapshots.backup(app.db, target)
    project = next(item for item in manifest["projects"] if item["project_id"] == "git")
    assert project["git"]["head_sha"] == project["git"]["refs"]["refs/heads/main"] == oid
    dest.mkdir()
    (dest / "old").touch()
    assert main(["restore", str(target), str(dest)]) == 4
    assert main(["restore", str(target), str(dest), "--force"]) == 0
    assert (dest / "old").is_file()
    with sqlite3.connect(dest / "state.sqlite3") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_four_indexed_plans_and_incremental_upgrade(app):
    db = app.db
    queries = {
        "idx_audit_project_seq": "SELECT * FROM audit_log WHERE project_id='p' AND seq>1 ORDER BY seq LIMIT 50",
        "idx_tasks_active": "SELECT * FROM tasks WHERE project_id='p' AND state='ready' ORDER BY priority,created_at,task_id",
        "idx_verification_created": "SELECT * FROM verification_runs WHERE project_id='p' ORDER BY created_at DESC",
        "idx_schedules_due": "SELECT s.* FROM schedules s JOIN projects p USING(project_id) WHERE "
                             "p.state='active' AND enabled=1 AND next_run_at<100 ORDER BY next_run_at",
    }
    db.kv_cas_put("p", "test", "sentinel", {"v": 1})
    with db.write() as conn:
        for name in queries:
            conn.execute(f"DROP INDEX {name}")
        conn.execute("PRAGMA user_version=10")
    upgraded = StateDB(db.path)
    assert upgraded.kv_get("p", "test", "sentinel") == (1, {"v": 1})
    with upgraded.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 12
        for index, sql in queries.items():
            plan = "\n".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
            assert index in plan and "SEARCH" in plan
            assert "SCAN " not in plan and "TEMP B-TREE" not in plan
    upgraded.close()


def test_released_capacity_and_independent_maintenance(app, monkeypatch):
    gate = app.capacity_gate = HostCapacityGate(app.db.path.parent / "host_capacity.sqlite3", HostBudget("h", 8, 800))
    for name in ("done", "done2", "unverified", "active", "recent"):
        gate.acquire(name, owner=name, cpu_cores=1, memory_mb=1, now=100)
        if name != "active":
            gate.release(name, cleanup_verified=name != "unverified", now=1000 if name == "recent" else 101)
    assert gate.prune_released_leases(200, now=1001, batch_size=1) == 1
    assert gate.prune_released_leases(200, now=1001) == 1
    with gate._connect() as conn:
        assert {r[0] for r in conn.execute("SELECT lease_id FROM host_leases")} == {"unverified", "active", "recent"}
    pool = WorkerPool(app)
    def fail(**kwargs):
        raise OSError("mirror offline")
    monkeypatch.setattr(app.workspaces, "gc_mirrors", fail)
    run_storage_maintenance(pool)
    metrics = app._refresh_storage_metrics()
    ledger = metrics["maintenance"]
    assert ledger["mirrors"]["error"] == "mirror offline"
    assert ledger["mirrors"]["last_failure_at"] and ledger["wal"]["last_success_at"]
    assert ledger["capacity"]["result"] == 1 and ledger["cas_gc"]["duration_seconds"] >= 0
    assert metrics["capacity_db_bytes"] > 0


def test_schedule_and_event_dispatch_survive_crash(app):
    app.schedules.upsert(project_id="p", schedule_id="once", kind="verify", interval_seconds=60,
                         next_run_at=500.25, payload={"plan": "frozen"})
    assert app.schedules.claim_due(now=501)
    retry = ControlPlaneApp(StateDB(app.db.path))
    assert not retry.schedules.claim_due(now=502)
    retry.schedules.dispatch_pending(retry.ops, patrol_enabled=lambda pid: True)
    retry.schedules.dispatch_pending(retry.ops, patrol_enabled=lambda pid: True)
    scheduled, = retry.ops.list(project_id="p")
    assert scheduled.authority["due_at"] == 500.25 and scheduled.payload == {"plan": "frozen"}
    retry.schedules.upsert(project_id="p", schedule_id="once", kind="verify", interval_seconds=60,
                           next_run_at=500.25, payload={"plan": "edited after dispatch"})
    retry.schedules.claim_due(now=503)
    retry.schedules.dispatch_pending(retry.ops, patrol_enabled=lambda pid: True)
    assert retry.ops.list(project_id="p") == [scheduled]

    app.inbox.enqueue(project_id="p", event_id="delivery", aggregate_key="incoming",
                      payload={"dispatch_operation": "verify"})
    claimed = app.inbox.claim_next()
    default_event_handler(app, claimed)  # external handler crashed before ACK
    app.inbox.expire_event_leases(now=claimed.lease_until + 1)
    again = retry.inbox.claim_next(now=claimed.lease_until + 2)
    assert again.attempts == 2
    default_event_handler(retry, again, acknowledge=True)
    assert retry.inbox.stats()["succeeded"] == 1
    assert len(retry.ops.list(project_id="p")) == 2
    retry.db.close()


def test_publication_pin_precedes_heavy_io_and_transfers(app, monkeypatch):
    import dcp.core.cas as cas_module
    db = app.db
    original = cas_module.zlib.compress
    writes = []
    def check(raw, **kwargs):
        assert not db._write_lock.locked()
        with db.read() as conn:
            assert conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
        writes.append(len(raw))
        return original(raw, **kwargs)
    monkeypatch.setattr(cas_module.zlib, "compress", check)
    app.inbox.enqueue(project_id="p", event_id="big", aggregate_key="one", payload="event" * 2000)
    db.kv_cas_put("p", "test", "big", "kv" * 3000)
    assert len(writes) == 2
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()


def test_audit_gap_is_reported_and_failed_receipt_survives_gc(app):
    db = app.db
    for i in range(2):
        seq = db.append_audit(project_id="p", entity_type="task", entity_id="t", actor="u", action="updated", now=i)
    db.kv_cas_put("p", "compound", "current", {"cursor_audit_seq": seq - 1, "pad": "x" * 4000})
    evidence = db.cas.put_text("failed pre-land review").sha256
    _finish(app, "rejected", "failed", {"report": {"cas_sha256": evidence}, "padding": "x"*4000})
    db.prune_terminal(now=time.time()+86400, min_grace_seconds=0, cas_max_bytes=0)
    assert db.cas.get_text(evidence) == "failed pre-land review"
    state = {"cursor_audit_seq": seq - 1, "coverage_gaps": []}
    _collect_audit_pages(db, "p", state, time.time())
    assert state["coverage_gaps"] == [{"kind":"audit_pruned", "after_seq":seq-1, "through_seq":seq}]


def test_summary_spill_is_readable_after_gc(app, monkeypatch):
    excerpt = "many steps 詳細" * 45000
    run = _verify(app, monkeypatch, excerpt)
    with app.db.read() as conn:
        raw = conn.execute("SELECT summary_json FROM verification_runs").fetchone()[0]
        assert len(raw.encode()) <= DEFAULT_JSON_MAX_BYTES and json.loads(raw)["summary_parts"]
    app.db.cas.sweep(pinned_provider=app.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
    assert app.verifier.latest_for_commit("p", run.commit_sha).steps[0].tail_excerpt == excerpt


def test_health_returns_while_cold_scan_is_blocked(app, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = app.db.cas.stats
    def slow():
        entered.set()
        assert release.wait(4)
        return original()
    monkeypatch.setattr(app.db.cas, "stats", slow)
    try:
        health = app.dispatch("GET", "/health")
        assert entered.wait(2)
        assert health.body["storage"]["sampled_at"] is None
        assert app.dispatch("GET", "/health").status == 200
    finally:
        release.set()
    snapshot = app._cached_storage_metrics()
    assert snapshot["sampled_at"] and snapshot["sqlite_bytes"] > 0 and snapshot["wal_bytes"] >= 0
    assert set(snapshot["wal_checkpoint"]) == {"busy", "log", "checkpointed"}


def git_repo(root):
    repo = root / "repo"
    subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=t@example.test",
                    "commit", "-qm", "base", "--allow-empty"], check=True)
    return repo, subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def test_abandoned_staging_oid_expires_after_observed_14_days(app, tmp_path):
    work, base = git_repo(tmp_path)
    bare = tmp_path / "authority.git"
    subprocess.run(["git", "clone", "--bare", str(work), str(bare)], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=test", "-c", "user.email=t@example.test",
                    "commit", "-qm", "abandoned", "--allow-empty"], check=True)
    subprocess.run(["git", "-C", str(work), "push", str(bare), "HEAD:refs/staging/wip"], check=True)
    app.projects.register(ProjectSpec.from_dict({"id": "git", "config": {"merge": {"repo_path": str(bare)}}}))
    assert prune_staging(app)["refs_deleted"] == 0
    with app.db.write() as conn:
        ref, oid = conn.execute("SELECT ref,oid FROM staging_observations").fetchone()
        assert ref == "refs/staging/wip" and oid != base
        conn.execute("UPDATE staging_observations SET first_seen=first_seen-?", (15*86400,))
    restarted = ControlPlaneApp(StateDB(app.db.path))
    restarted.ops.submit(project_id="git", operation_id="hold", aggregate_key="branch", kind="verify",
                         payload={"commit_sha": oid}, authority={})
    assert prune_staging(restarted)["refs_deleted"] == 0
    op = restarted.ops.claim_next(worker_id="w")
    restarted.ops.finish("git", "hold", op.claim_token, outcome="succeeded")
    summary = prune_staging(restarted)
    assert summary["reports"][0]["deleted_expired"] == summary["gc_runs"] == 1
    with restarted.db.read() as conn:
        assert not conn.execute("SELECT * FROM staging_observations").fetchall()
    restarted.db.close()


def test_two_warm_jobs_have_private_disposable_home_tmp_and_cache(app, tmp_path):
    repo, head = git_repo(tmp_path)
    code = ("import os,pathlib,json; paths=[os.environ[k] for k in "
            "('HOME','TMPDIR','XDG_CACHE_HOME','UV_CACHE_DIR')]; "
            "p=pathlib.Path(paths[0])/'marker'; assert not p.exists(); p.touch(); "
            "print(json.dumps([os.getcwd(),paths]))")
    plan = RunSpec("p", "task:1", head, "local_sandbox",
                   (CheckCommand("paths", (sys.executable, "-c", code)),), str(repo))
    runs = [app.verifier.local_executor.execute(str(i), plan) for i in range(2)]
    records = [json.loads(app.db.cas.get_text(r.steps[0].stdout_cas_sha256)) for r in runs]
    assert records[0][0] == records[1][0]
    assert set(records[0][1]).isdisjoint(records[1][1])
    assert all(not Path(path).exists() for _, paths in records for path in paths)


def test_cache_lease_visible_to_other_process(tmp_path):
    work, sha = git_repo(tmp_path)
    manager = WorkspaceManager(tmp_path / "workspace")
    def evict():
        return int(subprocess.check_output([sys.executable, "-c",
            "from pathlib import Path; import sys; from dcp.executors.workspace import WorkspaceManager; "
            "print(WorkspaceManager(Path(sys.argv[1])).evict_shared_caches(max_bytes=0))", str(manager.root)]))
    with manager.ephemeral_checkout(project_id="p", source_repo=work, commit_sha=sha, shared_cache_key="tool") as ws:
        cache = ws.shared_cache_dir
        (cache / "payload").write_bytes(b"cache" * 500)
        assert evict() == 0 and cache.is_dir()
    assert evict() == 1 and not cache.exists()


def test_release_generation_slot_content_and_abandoned_upload(tmp_path):
    root, src = tmp_path / "releases", tmp_path / "pkg"
    src.mkdir()
    (src / "wheel").write_text("release")
    a, b = ReleaseManager(root), ReleaseManager(root)
    one = a.stage(src, version="1", commit_sha="a")
    two = b.stage(src, version="2", commit_sha="b")
    assert one.slot != two.slot
    with pytest.raises(ConflictError):
        b.activate(one.slot, generation=two.generation, commit_sha=one.commit_sha, digest=one.digest)
    (one.path / "wheel").write_text("changed")
    with pytest.raises(ConflictError):
        a.activate(one.slot)
    b.activate(two.slot, generation=two.generation, commit_sha=two.commit_sha, digest=two.digest)
    stale = root / ".staging.abandoned"
    stale.mkdir()
    fresh = root / ".staging.live"
    fresh.mkdir()
    old = time.time() - STAGE_TTL - 1
    os.utime(stale, (old, old))
    assert a.prune_legacy_dirs() == [stale.name] and fresh.is_dir()


def test_checkpoint_multi_process_merge_and_old_tmp(tmp_path):
    script = """
from pathlib import Path
import sys, time
from dcp.executors.acceptance_checkpoint import AcceptanceCheckpointStore, ReviewerCooldownStore
store = AcceptanceCheckpointStore(sys.argv[1], 'p')
read = store._read_raw_unlocked
def slow(path):
    doc = read(path)
    time.sleep(.1)
    return doc
store._read_raw_unlocked = slow
store.save_slot('task', 'fp', sys.argv[2], {'ok': True, 'payload': {'results': [1]}})
"""
    processes = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(i)]) for i in range(5)]
    assert all(proc.wait(timeout=10) == 0 for proc in processes)
    store = AcceptanceCheckpointStore(tmp_path, "p")
    assert len(store.load_task_slots("task", "fp")) == 5
    orphan = store.project_dir / ".task.json.123.456.tmp"
    orphan.touch()
    os.utime(orphan, (1, 1))
    assert store.prune_expired() == 1 and not orphan.exists()


def test_post_commit_ref_cleanup_releases_writer_and_skips_rollback(app, monkeypatch):
    from dcp.server.services import acceptance_service as acceptance

    db = app.db
    spec = app.projects.get("p").spec
    job = {"fingerprint": "1"*64, "commit_sha": "a"*40, "status": "pending"}
    calls = []
    def cleanup(project, candidate):
        # A second writer must be able to commit while the Git command runs.
        db.kv_cas_put("p", "probe", "ref", candidate["commit_sha"])
        calls.append(candidate["fingerprint"])
    monkeypatch.setattr(acceptance, "_delete_pre_land_refs", cleanup)
    with pytest.raises(RuntimeError, match="abort"):
        with db.write() as conn:
            acceptance.fail_pre_land_job(db, conn, spec, dict(job), "expired", time.time())
            raise RuntimeError("abort")
    assert not calls
    with db.write() as conn:
        acceptance.fail_pre_land_job(db, conn, spec, dict(job), "expired", time.time())
        assert not calls
    assert calls == [job["fingerprint"]]


def test_dispatch_ack_and_operation_rollback_together(app):
    app.inbox.enqueue(project_id="p", event_id="event", aggregate_key="inbox",
                      payload={"dispatch_operation": "verify"})
    event = app.inbox.claim_next()
    app.schedules.upsert(project_id="p", schedule_id="s", kind="verify", interval_seconds=30, next_run_at=1)
    app.schedules.claim_due(now=2)
    with app.db.write() as conn:
        conn.execute("CREATE TRIGGER reject_op BEFORE INSERT ON operations "
                     "BEGIN SELECT RAISE(ABORT,'insert failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        default_event_handler(app, event, acknowledge=True)
    app.schedules.dispatch_pending(app.ops, patrol_enabled=lambda pid: True)
    assert app.inbox.stats()["running"] == 1
    with app.db.write() as conn:
        assert conn.execute("SELECT count(*) FROM schedule_dispatch").fetchone()[0] == 1
        conn.execute("DROP TRIGGER reject_op")
    default_event_handler(app, event, acknowledge=True)
    app.schedules.dispatch_pending(app.ops, patrol_enabled=lambda pid: True)
    assert app.inbox.stats()["succeeded"] == 1 and len(app.ops.list(project_id="p")) == 2


def test_expired_slot_reuse_rejects_old_stage_receipt(tmp_path):
    src = tmp_path / "pkg"
    src.mkdir()
    mgr = ReleaseManager(tmp_path / "releases")
    old = mgr.stage(src, version="1", commit_sha="a")
    meta = old.path / ".release.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "lease_until": 1}))
    new = mgr.stage(src, version="2", commit_sha="a")
    assert old.slot == new.slot and old.digest == new.digest and new.generation != old.generation
    with pytest.raises(ConflictError):
        mgr.activate(old.slot, generation=old.generation, commit_sha=old.commit_sha, digest=old.digest)
    with pytest.raises(ConflictError):
        mgr.activate(new.slot, expected_current_sha="other",
                     generation=new.generation, commit_sha=new.commit_sha, digest=new.digest)
    assert mgr.activate(new.slot, expected_current_sha="other", allow_rollback=True,
                        generation=new.generation, commit_sha=new.commit_sha, digest=new.digest) == new


def test_transitive_receipt_and_runner_local_addresses(app, tmp_path):
    db = app.db
    stdout = db.cas.put_text("leaf in central CAS").sha256
    report = db.cas.put_json({"details": {"stdout_cas_sha256": stdout}}).sha256
    db.kv_cas_put("p", "review", "current", {"report": {"cas_sha256": report}, "padding": "x"*4000})
    app.ops.submit(project_id="p", operation_id="verify", aggregate_key="v", kind="verify", payload={}, authority={})
    op = app.ops.claim_next(worker_id="runner")
    with db.write() as conn:
        db.pin_cas(conn, "attempt_snapshot", op.claim_token, [db.cas.put_json({"run_spec": {}}).sha256])
    app.ops.finish("p", "verify", op.claim_token, outcome="failed",
                   result={"evidence_cas_sha256": "a"*64, "steps": [{"stdout_cas_sha256": "b"*64}], "pad": "y"*5000})
    db.prune_terminal(cas_max_bytes=0, min_grace_seconds=0)
    manifest = snapshots.backup(db, tmp_path / "backup")
    assert stdout in manifest["objects"] and report in manifest["objects"]
    assert "a"*64 not in manifest["objects"] and "b"*64 not in manifest["objects"]


def test_reclaimed_event_adopts_matching_pre_upgrade_operation(app):
    payload = {"dispatch_operation": "verify", "operation_payload": {"task": 1}}
    app.inbox.enqueue(project_id="p", event_id="old", aggregate_key="v", payload=payload)
    claimed = app.inbox.claim_next()
    app.ops.submit(project_id="p", operation_id="evop:old:1", aggregate_key="v", kind="verify",
                   payload=payload["operation_payload"], authority={"source": "api", "event_id": "old"})
    app.inbox.expire_event_leases(now=claimed.lease_until + 1)
    default_event_handler(app, app.inbox.claim_next(now=claimed.lease_until + 2), acknowledge=True)
    assert [op.operation_id for op in app.ops.list(project_id="p")] == ["evop:old:1"]


def test_publication_pin_survives_zero_grace_gc_before_kv_commit(app, monkeypatch):
    from dcp.core.cas import ContentStore

    published, resume = threading.Event(), threading.Event()
    put = ContentStore._put_bytes
    def pause(writer, raw, media_type):
        ref = put(writer, raw, media_type)
        published.set()
        assert resume.wait(5)
        return ref
    monkeypatch.setattr(ContentStore, "_put_bytes", pause)
    db = app.db
    payload = {"value": "data" * 2000}
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(db.kv_cas_put, "p", "test", "paused", payload)
        try:
            assert published.wait(3)
            assert db.kv_get("p", "test", "paused") is None
            assert db.cas.sweep(pinned_provider=db.active_cas_digests, min_grace_seconds=0,
                                max_total_bytes=0)["removed_objects"] == 0
        finally:
            resume.set()
        assert future.result() == 1
    assert db.kv_get("p", "test", "paused") == (1, payload)


def test_failed_backup_never_publishes_success_marker(app, tmp_path):
    task = app.tasks.add_task("p", TaskSpec("T", "task", description="original"))
    obj = app.db.cas._path_for(task.context["description_cas_sha256"])
    obj.write_bytes(b"Rcorruption")
    target = tmp_path / "backup"
    assert main(["--db", str(app.db.path), "backup", str(target)]) == 1
    assert not target.exists()


def test_concurrent_release_stages_exclusively_reserve_three_slots(tmp_path):
    src = tmp_path / "payload"
    src.mkdir()
    ready = threading.Barrier(4)
    def stage(i):
        manager = ReleaseManager(tmp_path / "slots")
        ready.wait(timeout=5)
        try:
            return manager.stage(src, version=str(i), commit_sha=str(i))
        except ConflictError:
            return None
    with ThreadPoolExecutor(4) as pool:
        records = [r for r in pool.map(stage, range(4)) if r]
    assert len({r.slot for r in records}) == len({r.generation for r in records}) == 3
    for record in records:
        meta = json.loads((record.path / ".release.json").read_bytes())
        assert (meta["commit_sha"], meta["generation"]) == (record.commit_sha, record.generation)


def test_abort_stage_fences_retries_in_only_inactive_slot(tmp_path):
    src = tmp_path / "pkg"
    src.mkdir()
    mgr = ReleaseManager(tmp_path / "releases")
    previous = mgr.install(src, version="1", commit_sha="a")
    current = mgr.install(src, version="2", commit_sha="b")
    staged = mgr.stage(src, version="3", commit_sha="c")
    other = ReleaseManager(mgr.root)
    assert not other.abort_stage(current.slot, current.generation)
    assert not other.abort_stage(previous.slot, previous.generation)
    assert not other.abort_stage(staged.slot, "wrong")
    with pytest.raises(ConflictError, match="reserved"):
        other.stage(src, version="3", commit_sha="c")
    assert other.abort_stage(staged.slot, staged.generation)
    assert not staged.path.exists()
    retry = other.stage(src, version="3", commit_sha="c")
    assert retry.slot == staged.slot and retry.generation != staged.generation
    assert not mgr.abort_stage(staged.slot, staged.generation)
    assert mgr.current_slot() == current.slot and mgr.previous_slot() == previous.slot


def _historical_run(db, run_id, *, summary="{}", evidence=None):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id,run_id,aggregate_key,commit_sha,executor,status,"
            "summary_json,evidence_cas_sha256,created_at,updated_at) VALUES('p',?,'task:1',?,"
            "'local_sandbox','failed',?,?,1,1)", (run_id, "a" * 40, summary, evidence),
        )


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_gc_skips_unreadable_historical_root_but_backup_fails(app, tmp_path, damage, caplog):
    db = app.db
    dead = db.cas.put_json({"result": "old"}).sha256
    obj = db.cas._path_for(dead)
    if damage == "missing":
        obj.unlink()
    else:
        obj.write_bytes(b"broken")
    leaf = db.cas.put_text("live stdout").sha256
    live = db.cas.put_json({"stdout_cas_sha256": leaf}).sha256
    garbage = db.cas.put_text("reclaim").sha256
    _historical_run(db, "old", evidence=dead)
    _historical_run(db, "live", evidence=live)
    result = db.cas.sweep(pinned_provider=db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
    assert result["removed_objects"] == 1 and not db.cas.exists(garbage)
    assert db.cas.exists(live) and db.cas.exists(leaf) and caplog.text.count(f"Skipping unreadable CAS root {dead}") == 1
    with pytest.raises((NotFoundError, ValidationError), match=dead):
        snapshots.backup(db, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


def test_gc_expands_each_immutable_document_once_across_batches(app, monkeypatch):
    db = app.db
    leaf = db.cas.put_text("output").sha256
    child = db.cas.put_json({"stdout_cas_sha256": leaf}).sha256
    parent = db.cas.put_json({"cas_sha256": child}).sha256
    _historical_run(db, "live", evidence=parent)
    garbage = [db.cas.put_text(f"garbage {i}").sha256 for i in range(605)]
    late_leaf = db.cas.put_text("late output").sha256
    late_doc = db.cas.put_json({"stdout_cas_sha256": late_leaf}).sha256
    # These objects start unowned and sort after the first batch's candidates.
    for digest in garbage:
        os.utime(db.cas._path_for(digest), (1, 1))

    reads = Counter()
    get = db.cas.get_bytes

    def counted(digest):
        reads[digest] += 1
        return get(digest)

    first = min(garbage)
    published = False

    def roots():
        nonlocal published
        if not published and not db.cas.exists(first):
            _historical_run(db, "published-between-batches", evidence=late_doc)
            published = True
        return db.active_cas_digests()

    monkeypatch.setattr(db.cas, "get_bytes", counted)
    result = db.cas.sweep(pinned_provider=roots, min_grace_seconds=0, max_total_bytes=0)
    assert result["removed_objects"] == 605
    assert reads == {child: 1, parent: 1, late_doc: 1}
    assert all(db.cas.exists(digest) for digest in (leaf, late_doc, late_leaf))


def test_schedule_poison_and_sync_failure_do_not_starve_maintenance(app, monkeypatch, caplog):
    with app.db.write() as conn:
        conn.executemany("INSERT INTO schedule_dispatch VALUES(?,?,1,?,?)", [
            ("p", "corrupt", "verify", "{"), ("absent", "missing", "patrol", "{}"),
            ("p", "healthy", "verify", "{}"),
        ])
    pool = WorkerPool(app, maintenance_tick_seconds=0, prune_interval_seconds=0)
    phases = []

    def broken_sync(now):
        phases.append("sync")
        raise RuntimeError("unavailable")

    monkeypatch.setattr(pool, "_maybe_trigger_github_sync", broken_sync)
    monkeypatch.setattr(pool, "_maybe_trigger_git_backup", lambda now: phases.append("backup"))
    pool._coordinator_tick()
    assert [op.aggregate_key for op in app.ops.list(project_id="p")] == ["schedule:healthy"]
    assert phases == ["sync", "backup"]
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM schedule_dispatch").fetchone()
        receipt = conn.execute("SELECT value FROM meta WHERE key='maintenance.cas_gc'").fetchone()
        assert json.loads(receipt[0])["last_success_at"]
    assert "p/corrupt" in caplog.text and "absent/missing" in caplog.text


@pytest.mark.parametrize("present", [False, True], ids=["missing", "non-git"])
def test_backup_and_restore_with_unavailable_paused_repository(app, tmp_path, present):
    repo = tmp_path / "retired"
    if present:
        repo.mkdir()
    app.projects.register(ProjectSpec.from_dict({"id": "paused", "config": {"merge": {"repo_path": str(repo)}}}))
    app.projects.set_state("paused", "paused")
    source, restored = tmp_path / "backup", tmp_path / "restored"
    snapshots.backup(app.db, source)
    manifest = json.loads((source / "manifest.json").read_bytes())
    info = next(p["git"] for p in manifest["projects"] if p["project_id"] == "paused")
    assert info["repository"] == str(repo) and info["available"] is False and info["error"]
    assert snapshots.restore(source, restored) == manifest
    with sqlite3.connect(restored / "state.sqlite3") as conn:
        assert conn.execute("SELECT state FROM projects WHERE project_id='paused'").fetchone() == ("paused",)


def test_patrol_counts_wiring_failures_in_spilled_summaries(app):
    from dcp.pipeline.patrol_signals import extract_historical_patterns
    from dcp.pipeline.verification_summary import pack_summary

    summary = {"steps": [{"name": "ok"}] * 16 + [{"name": "wiring_guard", "passed": False}],
               "padding": "x" * DEFAULT_JSON_MAX_BYTES}
    for run_id in ("one", "two"):
        raw, parts = pack_summary(summary, app.db.cas)
        assert parts and len(json.loads(raw)["steps"]) == 16
        _historical_run(app.db, run_id, summary=raw)
    failure, = extract_historical_patterns(app.db, "p")["recurring_wiring_failures"]
    assert failure["count"] == 2 and failure["run_ids"] == ["one", "two"]
    app.db.cas._path_for(parts[0]).unlink()
    assert not extract_historical_patterns(app.db, "p")["recurring_wiring_failures"]


def test_publication_cleanup_on_summary_pack_interrupt(app, monkeypatch):
    plan = RunSpec("p", "task:1", "a"*40, "local_sandbox", (CheckCommand("one", ("true",)),))

    def interrupt(summary, writer):
        writer.put_text("partially packed summary")
        raise KeyboardInterrupt

    monkeypatch.setattr("dcp.pipeline.verify.pack_summary", interrupt)
    with pytest.raises(KeyboardInterrupt):
        app.verifier.execute_spec(app.projects.get("p").spec, plan)
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()


def test_after_commit_callback_errors_are_isolated(app, caplog):
    called = []
    def fail():
        raise ValueError("failed side effect")

    with pytest.raises(RuntimeError, match="requires an active"):
        app.db.after_commit(fail)
    with app.db.write():
        app.db.after_commit(fail)
        app.db.after_commit(lambda: called.append(True))
    assert called == [True] and "failed side effect" in caplog.text


def test_health_failed_refresh_reuses_previous_sample(app, monkeypatch, caplog):
    calls = []
    def fail():
        calls.append(True)
        raise OSError("unavailable")
    monkeypatch.setattr(app.db.cas, "stats", fail)
    initial = app._cached_storage_metrics()
    assert initial["sampled_at"] is None and "Could not refresh" in caplog.text
    assert app.dispatch("GET", "/health").body["storage"] == initial
    assert calls == [True]


def test_checkpoint_cleanup_only_prunes_owned_atomic_files(tmp_path):
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    cooldown = ReviewerCooldownStore(tmp_path)
    checkpoint = AcceptanceCheckpointStore(tmp_path, "p")
    for path in (
        tmp_path / ".reviewer_cooldowns.json.1.2.tmp", tmp_path / ".unrelated.json.1.2.tmp",
        project_dir / ".task.json.1.2.tmp", project_dir / "notes.tmp", project_dir / ".task.json.bad.2.tmp",
    ):
        path.touch()
        os.utime(path, (1, 1))
    (project_dir / ".task.json.3.4.tmp").mkdir()
    assert cooldown.prune_expired() == 1
    assert checkpoint.prune_expired() == 1
    assert (tmp_path / ".unrelated.json.1.2.tmp").exists()
    assert {p.name for p in project_dir.iterdir()} == {"notes.tmp", ".task.json.bad.2.tmp", ".task.json.3.4.tmp"}


def test_reconcile_rolls_back_all_publication_pins_after_db_failure(app):
    from dcp.pipeline.verification_summary import pack_summary

    db = app.db
    for rid in ("one", "two"):
        text, _ = pack_summary({"padding": rid * DEFAULT_JSON_MAX_BYTES}, db.cas)
        _historical_run(db, rid, summary=text)
    with db.write() as conn:
        conn.execute("UPDATE verification_runs SET status='running'")
        conn.execute("CREATE TRIGGER reject_second BEFORE UPDATE ON verification_runs WHEN new.run_id='two' "
                     "BEGIN SELECT RAISE(ABORT,'cannot reconcile'); END")
    with pytest.raises(sqlite3.IntegrityError, match="cannot reconcile"):
        app.verifier.reconcile_running_runs()
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
        assert conn.execute("SELECT count(*) FROM verification_runs WHERE status='running'").fetchone()[0] == 2


@pytest.mark.parametrize("legacy", [None, "same-volume", "cross-volume"])
def test_neighbor_database_gc_isolated_even_when_importing_shared_legacy_objects(tmp_path, legacy, monkeypatch):
    import errno
    from dcp.core.cas import ContentStore

    if legacy == "cross-volume":
        def cannot_link(*args):
            raise OSError(errno.EXDEV, "cross-device link")
        monkeypatch.setattr(os, "link", cannot_link)

    shared = ContentStore(tmp_path / "cas") if legacy else None
    bodies = {}
    for name in ("a.sqlite3", "b.sqlite3", "a.db"):
        db = StateDB(tmp_path / name, cas=shared)
        app = ControlPlaneApp(db)
        app.projects.register(ProjectSpec.from_dict({"id": "p"}))
        task = app.tasks.add_task("p", TaskSpec("T", "task", description=name))
        bodies[name] = task.context["description_cas_sha256"]
        db.close()

    a = StateDB(tmp_path / "a.sqlite3")
    garbage = a.cas.put_text("unreferenced").sha256
    old = time.time() - 15 * 86400
    os.utime(a.cas._path_for(garbage), (old, old))
    for name in ("b.sqlite3", "a.db"):
        b = StateDB(tmp_path / name)
        assert a.cas.root != b.cas.root
        assert not a.cas.exists(bodies[name])
        os.utime(b.cas._path_for(bodies[name]), (old, old))
        a.cas.sweep(max_age_seconds=14 * 86400, pinned_digests={bodies["a.sqlite3"]})
        assert not a.cas.exists(garbage)
        assert ControlPlaneApp(b).tasks.read_task_text("p", "T", "description")["text"] == name
        if legacy:
            assert shared.get_text(bodies[name]) == name
        b.close()
    assert a.cas.get_text(bodies["a.sqlite3"]) == "a.sqlite3"
    a.close()


def test_legacy_preview_and_forced_restore_preserve_neighbor_database(tmp_path):
    from dcp.cli.preview import local_preview_client
    from dcp.core.cas import ContentStore

    dest = tmp_path / "live"
    shared = ContentStore(dest / "cas")
    for name in ("state.sqlite3", "neighbor.sqlite3"):
        db = StateDB(dest / name, cas=shared)
        app = ControlPlaneApp(db)
        app.projects.register(ProjectSpec.from_dict({"id": "p"}))
        app.tasks.add_task("p", TaskSpec("T", "task", description=name))
        db.close()

    state = dest / "state.sqlite3"
    with local_preview_client(state) as client:
        assert client.app.tasks.read_task_text("p", "T", "description")["text"] == state.name
    assert not (dest / "state.cas").exists()
    db = StateDB(state)
    backup_dir = tmp_path / "backup"
    snapshots.backup(db, backup_dir)
    db.close()
    snapshots.restore(backup_dir, dest, force=True)
    for name in ("state.sqlite3", "neighbor.sqlite3"):
        db = StateDB(dest / name)
        app = ControlPlaneApp(db)
        assert app.tasks.read_task_text("p", "T", "description")["text"] == name
        db.close()


@pytest.mark.parametrize("code", [0, 1])
def test_local_command_uses_private_child_of_configured_scratch(app, tmp_path, code):
    repo, head = git_repo(tmp_path)
    scratch = tmp_path / "chosen scratch"
    scratch.mkdir()
    sentinel = scratch / "unrelated"
    sentinel.write_text("keep")
    probe = ("import os,json,pathlib,sys; p=pathlib.Path(os.environ['TMPDIR']); "
             "print(json.dumps([str(p), os.environ['PYTEST_BASETEMP'], p.stat().st_mode & 0o777])); "
             "p.joinpath('file').touch(); sys.exit(int(sys.argv[1]))")
    commands = tuple(CheckCommand(f"check-{i}", (sys.executable, "-c", probe, str(code)),
                                  env={"TMPDIR": str(scratch)}) for i in range(2))
    plan = RunSpec("p", "task:1", head, "local_sandbox", commands, str(repo))
    run = app.verifier.local_executor.execute("scratch", plan)
    assert run.status == ("failed" if code else "passed")
    dirs = set()
    for step in run.steps:
        folder, pytest_dir, permissions = json.loads(app.db.cas.get_text(step.stdout_cas_sha256))
        assert Path(folder).parent == scratch and Path(pytest_dir).parent == Path(folder)
        assert permissions == 0o700 and not Path(folder).exists()
        dirs.add(folder)
    assert len(dirs) == 2 and list(scratch.iterdir()) == [sentinel]
