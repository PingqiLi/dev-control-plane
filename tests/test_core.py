"""Unit, concurrency, and storage-efficiency tests for DCP v2 core."""

from __future__ import annotations

import hashlib
import hmac
import subprocess
import threading
import time
from pathlib import Path

import pytest

from dcp.core import (
    AuthenticationError,
    Authenticator,
    AuthorizationError,
    ConflictError,
    ContentStore,
    EventInbox,
    ImmutableCache,
    OperationEngine,
    ProjectRegistry,
    ProjectSpec,
    ReleaseManager,
    StaleClaimError,
    StateDB,
    ValidationError,
    verify_github_hmac,
)
from dcp.core.schema import loads_strict_json


def _make_project(pid: str = "demo", repo: str | None = None) -> ProjectSpec:
    slug = repo or f"org/{pid}"
    return ProjectSpec(
        project_id=pid,
        provider="github",
        host="github.com",
        repository_id=f"repo-{pid}",
        repository_slug=slug,
        default_branch="main",
        adapter="generic.v1",
    )


def test_strict_json_rejects_duplicate_keys_and_nan() -> None:
    with pytest.raises(ValidationError):
        loads_strict_json('{"a": 1, "a": 2}')
    with pytest.raises(ValidationError):
        loads_strict_json('{"x": NaN}')
    assert loads_strict_json('{"a": 1}') == {"a": 1}


def test_cas_dedup_compression_and_sweep(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    big_log = ("pytest passed line 12345\n" * 4000).encode("utf-8")
    ref1 = cas.put_bytes(big_log)
    ref2 = cas.put_bytes(big_log)

    assert ref1.sha256 == ref2.sha256
    assert ref1.stored_bytes < len(big_log) * 0.05  # >95% compression on repetitive logs
    assert cas.get_bytes(ref1.sha256) == big_log

    other = cas.put_text("temporary output")
    # Sweep with ref1 pinned and grace elapsed deletes only `other`
    res = cas.sweep(
        pinned_digests={ref1.sha256},
        max_age_seconds=0.0,
        min_grace_seconds=0.0,
        now=time.time() + 10,
    )
    assert res["removed_objects"] == 1
    assert cas.exists(ref1.sha256)
    assert not cas.exists(other.sha256)


def test_db_hot_cold_separation_keeps_sqlite_tiny(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    reg = ProjectRegistry(db)
    reg.register(_make_project("p1"))
    engine = OperationEngine(db)

    # Submit 200 operations each carrying a 64 KiB payload (~12.8 MiB raw)
    heavy_payload = {"log": "x" * 65_000, "idx": 0}
    for i in range(200):
        heavy_payload["idx"] = i
        engine.submit(
            project_id="p1",
            operation_id=f"op-{i}",
            aggregate_key=f"pr:{i}",
            kind="verify",
            payload=heavy_payload,
            authority={"actor": "test"},
        )

    # SQLite hot DB should remain well under 1 MiB because payloads are offloaded to CAS
    assert db.db_size_bytes() < 1_000_000
    assert db.cas.stats().object_count == 200
    assert db.cas.stats().total_stored_bytes < 500_000  # highly compressed

    # Verify round-trip readback from CAS is transparent
    op = engine.get("p1", "op-42")
    assert op.payload["idx"] == 42
    assert len(op.payload["log"]) == 65_000


def test_event_coalescing_eliminates_reconcile_storms(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    ProjectRegistry(db).register(_make_project("alpha"))
    inbox = EventInbox(db)

    # Burst of 50 rapid GitHub webhook events for the same PR observation
    for i in range(50):
        inbox.enqueue(
            project_id="alpha",
            event_id=f"gh-delivery-{i}",
            aggregate_key="pr:100",
            coalesce_key="observe",
            payload={"seq": i, "head": f"{i:040x}"},
            source="github_webhook",
        )

    stats = inbox.stats(project_id="alpha")
    assert stats["pending"] == 1
    assert stats["coalesced"] == 0  # Folded into event_dedup without writing 49 dead rows!

    # Only ONE observation work item is claimed, carrying the latest payload!
    claimed = inbox.claim_next(project_id="alpha")
    assert claimed is not None
    assert claimed.coalesced_count == 50
    assert claimed.payload["seq"] == 49
    assert inbox.claim_next(project_id="alpha") is None

    # Idempotent redelivery of an already-coalesced delivery ID does not error or duplicate
    _, created = inbox.enqueue(
        project_id="alpha",
        event_id="gh-delivery-10",
        aggregate_key="pr:100",
        coalesce_key="observe",
        payload={"seq": 10, "head": f"{10:040x}"},
        source="github_webhook",
    )
    assert created is False


def test_operation_lease_uncertain_fencing_and_cas_resolve(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    ProjectRegistry(db).register(_make_project("p1"))
    engine = OperationEngine(db)

    engine.submit(
        project_id="p1",
        operation_id="merge-1",
        aggregate_key="pr:7",
        kind="merge",
        payload={"head": "a" * 40},
        authority={"actor": "bot"},
        now=100.0,
    )
    engine.submit(
        project_id="p1",
        operation_id="merge-2",
        aggregate_key="pr:7",
        kind="merge",
        payload={"head": "b" * 40},
        authority={"actor": "bot"},
        now=101.0,
    )
    engine.submit(
        project_id="p1",
        operation_id="other-pr",
        aggregate_key="pr:8",
        kind="verify",
        payload={},
        authority={"actor": "bot"},
        now=102.0,
    )

    op1 = engine.claim_next(worker_id="w1", lease_seconds=10.0, now=105.0)
    assert op1 is not None and op1.operation_id == "merge-1"

    # Lease expires -> transitions to `uncertain`, NOT auto-requeued
    expired = engine.expire_leases(now=120.0)
    assert [e.operation_id for e in expired] == ["merge-1"]
    assert expired[0].state == "uncertain"

    # Late worker trying to finish with expired token is rejected
    with pytest.raises(StaleClaimError):
        engine.finish("p1", "merge-1", op1.claim_token or "", outcome="succeeded", now=121.0)

    # pr:7 successor (merge-2) is fenced by uncertain merge-1, while pr:8 proceeds freely!
    op_other = engine.claim_next(worker_id="w2", now=122.0)
    assert op_other is not None and op_other.operation_id == "other-pr"
    assert engine.claim_next(worker_id="w2", now=123.0) is None

    # Resolve uncertain op1 via version CAS -> unblocks merge-2
    uncertain = engine.get("p1", "merge-1")
    with pytest.raises(ConflictError):
        engine.resolve_uncertain(
            "p1", "merge-1", expected_version=uncertain.version - 1, outcome="succeeded", evidence={}
        )
    resolved = engine.resolve_uncertain(
        "p1",
        "merge-1",
        expected_version=uncertain.version,
        outcome="succeeded",
        evidence={"observed_merged": True},
        now=125.0,
    )
    assert resolved.state == "succeeded"

    op2 = engine.claim_next(worker_id="w2", now=126.0)
    assert op2 is not None and op2.operation_id == "merge-2"


def test_eight_concurrent_workers_zero_sqlite_busy(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    reg = ProjectRegistry(db)
    for p in ("p1", "p2", "p3", "p4"):
        reg.register(_make_project(p))
    engine = OperationEngine(db)

    total_ops = 120
    for i in range(total_ops):
        pid = f"p{(i % 4) + 1}"
        engine.submit(
            project_id=pid,
            operation_id=f"op-{i}",
            aggregate_key=f"pr:{i}",
            kind="verify",
            payload={"i": i},
            authority={"actor": "bench"},
        )

    completed: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            while True:
                op = engine.claim_next(worker_id=f"w-{idx}", lease_seconds=30.0)
                if op is None:
                    return
                engine.finish(
                    op.project_id,
                    op.operation_id,
                    op.claim_token or "",
                    outcome="succeeded",
                    result={"worker": idx},
                )
                with lock:
                    completed.append(op.operation_id)
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(completed) == total_ops
    assert len(set(completed)) == total_ops


def test_auth_webhook_and_immutable_cache(tmp_path: Path) -> None:
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "ci-bot",
                    "token_env": "TEST_TOKEN",
                    "projects": ["alpha"],
                    "scopes": ["facts:read", "verify:run"],
                }
            ]
        },
        environ={"TEST_TOKEN": "super-secret-token-123456"},
    )
    principal = auth.authenticate_header("Bearer super-secret-token-123456")
    principal.require("facts:read", "alpha")
    with pytest.raises(AuthorizationError):
        principal.require("facts:read", "beta")
    with pytest.raises(AuthenticationError):
        auth.authenticate_header("Bearer wrong-token-1234567890")

    body = b'{"action":"opened"}'
    secret = "webhook-secret-xyz"
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    verify_github_hmac(body, sig, secret)
    with pytest.raises(AuthenticationError):
        verify_github_hmac(body, "sha256=" + "0" * 64, secret)

    cache = ImmutableCache(ContentStore(tmp_path / "cas"), memory_entries=4)
    digest = cache.put_json("alpha", "gh-artifact", "art-1", {"ok": True})
    assert len(digest) == 64
    assert cache.get_json("alpha", "gh-artifact", "art-1") == {"ok": True}


def test_rolling_release_slots_cap_at_three_and_rollback(tmp_path: Path) -> None:
    mgr = ReleaseManager(tmp_path / "releases")
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "app.py").write_text("print('v')\n", encoding="utf-8")

    # Install 20 consecutive releases; disk slots never exceed 3!
    for i in range(1, 21):
        (src / "version.txt").write_text(f"2.0.{i}", encoding="utf-8")
        mgr.install(src, version=f"2.0.{i}", commit_sha=f"{i:040x}")

    slots = mgr.list_slots()
    assert len(slots) == 3
    curr = mgr.current_slot()
    assert curr is not None
    assert (tmp_path / "releases" / "current" / "version.txt").read_text() == "2.0.20"

    rolled = mgr.rollback()
    assert rolled.version == "2.0.19"
    assert (tmp_path / "releases" / "current" / "version.txt").read_text() == "2.0.19"


def _init_git_history_fixture(root: Path) -> tuple[Path, Path, dict[str, str]]:
    """Create a real git repo (plus bare clone) with c1 -> c2 -> c3 and diverged c_stale off c1."""
    repo = root / "work-repo"
    repo.mkdir()

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Bot")

    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c1")
    c1 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-b", "stale-branch")
    (repo / "stale.txt").write_text("stale\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "c_stale")
    c_stale = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "main")
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "c2")
    c2 = _git(repo, "rev-parse", "HEAD")

    (repo / "app.txt").write_text("v3\n", encoding="utf-8")
    _git(repo, "commit", "-am", "c3")
    c3 = _git(repo, "rev-parse", "HEAD")

    bare = root / "bare-repo.git"
    subprocess.run(["git", "clone", "--bare", str(repo), str(bare)], check=True, capture_output=True)
    return repo, bare, {"c1": c1, "c2": c2, "c3": c3, "c_stale": c_stale}


def test_release_manager_ancestry_and_cas_guards(tmp_path: Path) -> None:
    repo, bare, shas = _init_git_history_fixture(tmp_path)
    mgr = ReleaseManager(tmp_path / "releases")
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "payload.txt").write_text("v1", encoding="utf-8")

    # Initial install with empty-baseline CAS succeeds
    r1 = mgr.install(src, version="1.0.0-c1", commit_sha=shas["c1"], expected_current_sha="")
    assert r1.commit_sha == shas["c1"]
    curr = mgr.current_release()
    assert curr is not None and curr.commit_sha == shas["c1"]

    # Wrong expected_current_sha is blocked by ConflictError without mutating current slot
    (src / "payload.txt").write_text("v2", encoding="utf-8")
    with pytest.raises(ConflictError, match="CAS conflict"):
        mgr.install(
            src,
            version="1.0.0-c2",
            commit_sha=shas["c2"],
            expected_current_sha="0" * 40,
            repo_path=repo,
        )
    assert mgr.current_release() is not None
    assert mgr.current_release().commit_sha == shas["c1"]  # type: ignore[union-attr]

    # Normal descendant upgrade passes against working tree repo
    r2 = mgr.install(
        src,
        version="1.0.0-c2",
        commit_sha=shas["c2"],
        expected_current_sha=shas["c1"],
        repo_path=repo,
    )
    assert r2.commit_sha == shas["c2"]

    # Descendant upgrade also passes against bare repository
    (src / "payload.txt").write_text("v3", encoding="utf-8")
    r3 = mgr.install(
        src,
        version="1.0.0-c3",
        commit_sha=shas["c3"],
        expected_current_sha=shas["c2"],
        repo_path=bare,
    )
    assert r3.commit_sha == shas["c3"]

    # Re-installing same commit with matching CAS is allowed
    r3_again = mgr.install(
        src,
        version="1.0.0-c3-redeploy",
        commit_sha=shas["c3"],
        expected_current_sha=shas["c3"],
        repo_path=repo,
    )
    assert r3_again.commit_sha == shas["c3"]

    # Older ancestor commit is rejected without allow_rollback=True
    with pytest.raises(ConflictError, match="allow_rollback=True"):
        mgr.install(
            src,
            version="1.0.0-c1",
            commit_sha=shas["c1"],
            expected_current_sha=shas["c3"],
            repo_path=repo,
        )
    assert mgr.current_release().commit_sha == shas["c3"]  # type: ignore[union-attr]

    # Diverged stale branch commit is rejected against bare repo
    with pytest.raises(ConflictError, match="allow_rollback=True"):
        mgr.install(
            src,
            version="1.0.0-stale",
            commit_sha=shas["c_stale"],
            expected_current_sha=shas["c3"],
            repo_path=bare,
        )
    assert mgr.current_release().commit_sha == shas["c3"]  # type: ignore[union-attr]

    # Explicit allow_rollback=True permits rolling back to older commit
    rb = mgr.install(
        src,
        version="1.0.0-c1-rollback",
        commit_sha=shas["c1"],
        expected_current_sha="mismatch-ignored-on-rollback",
        repo_path=repo,
        allow_rollback=True,
    )
    assert rb.commit_sha == shas["c1"]
    assert mgr.current_release().commit_sha == shas["c1"]  # type: ignore[union-attr]






def test_numbered_migration_restores_legacy_schema(tmp_path):
    from dcp.core.db import SCHEMA_VERSION

    path = tmp_path / "legacy.db"
    db = StateDB(path)
    ProjectRegistry(db).register(_make_project())
    with db.write() as conn:
        conn.execute("PRAGMA user_version = 2")
        conn.execute("DROP TABLE pre_land_records")
        conn.execute("DROP TABLE resource_epochs")
        conn.execute("DROP TABLE task_messages")
        conn.execute("ALTER TABLE merge_intents DROP COLUMN expected_result_sha")
        conn.execute("ALTER TABLE resource_leases DROP COLUMN grant_token")
        conn.execute("DROP INDEX idx_op_notify_reconcile_due")
        conn.execute("ALTER TABLE operator_notifications DROP COLUMN next_reconcile_at")
    with StateDB(path).read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT project_id FROM projects").fetchone()[0] == "demo"
        for table, column in (("merge_intents", "expected_result_sha"), ("resource_leases", "grant_token"),
                              ("operator_notifications", "next_reconcile_at")):
            assert column in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        assert {"idx_pre_land_claim", "idx_path_leases_proj", "idx_message_active_expiry",
                "idx_op_notify_reconcile_due"}.issubset(indexes)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_failure_rolls_back_ddl_data_and_version(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / "legacy.db"
    with StateDB(path).write() as conn:
        conn.execute("PRAGMA user_version = 2")
        conn.execute("DROP TABLE resource_epochs")

    def fail(self, conn):
        assert conn.in_transaction
        conn.execute("INSERT INTO meta VALUES ('unfinished', '1')")
        raise RuntimeError("interrupted migration")

    monkeypatch.setattr(StateDB, "_import_pre_land_kv", fail)
    with pytest.raises(RuntimeError, match="interrupted migration"):
        StateDB(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT name FROM sqlite_schema WHERE name='resource_epochs'").fetchone() is None
        assert conn.execute("SELECT value FROM meta WHERE key='unfinished'").fetchone() is None


def test_current_schema_reopens_without_sqlite_writer(tmp_path, monkeypatch):
    path = tmp_path / "current.db"
    db = StateDB(path)
    statements = []
    connect = StateDB._connect

    def trace(self):
        conn = connect(self)
        conn.execute("PRAGMA query_only = ON")
        conn.set_trace_callback(statements.append)
        return conn

    with db.write():
        monkeypatch.setattr(StateDB, "_connect", trace)
        StateDB(path, busy_timeout_ms=0)
    assert "PRAGMA user_version" in statements
    assert all(sql.startswith(("SELECT ", "PRAGMA user_version", "PRAGMA application_id")) and "=" not in sql.split("WHERE")[0]
               for sql in statements)


@pytest.mark.parametrize("change", ["task", "project"])
def test_worker_reloads_settlement_catalog_after_concurrent_change(tmp_path, monkeypatch, change):
    from dataclasses import replace
    from dcp.core import TaskSpec
    from dcp.server import ControlPlaneApp, worker

    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = _make_project()
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="task"))
    head = "a" * 40
    app.tasks.update_task_context("demo", "T-1", {"delivery_fence": {"commit_sha": head}})
    loads = []

    def load(snapshot):
        assert not app.db._write_lock.locked()
        loads.append(object())
        if len(loads) == 1:
            if change == "project":
                app.projects.update_config(replace(snapshot, config={"tasks": {}}))
            else:
                app.tasks.update_task_context("demo", "T-1", {"spec_rev": 2})
        return loads[-1]

    monkeypatch.setattr(worker, "load_project_goal_catalog", load)
    with worker._settlement_transaction(app, "demo", "T-1", head) as (conn, live_spec, task, catalog):
        assert conn.in_transaction and len(loads) == 2 and catalog is loads[1]
        if change == "project":
            assert live_spec.config == {"tasks": {}}
        else:
            assert task.context["spec_rev"] == 2
    with pytest.raises(StaleClaimError, match="head changed"):
        with worker._settlement_transaction(app, "demo", "T-1", "b" * 40):
            pytest.fail("settled a different commit")


def test_land_uses_updated_catalog_commit_before_releasing_dependents(tmp_path, monkeypatch):
    import json
    from dcp.core import TaskSpec
    from dcp.server import ControlPlaneApp, WorkerPool, worker
    from test_land_fencing import _git, _init_bare_and_work, _make_project as land_project, _push_branch_commit

    bare, work, base = _init_bare_and_work(tmp_path)
    node = {"id": "g1", "weight": 1, "earned": 1, "evidence": "initial", "tasks": ["A"]}
    catalog = {"groups": [{"id": "G", "nodes": [node]}]}
    old = _push_branch_commit(work, base, "goals", {"goals.json": json.dumps(catalog)}, "goals")
    node.update(earned=0, evidence="")
    new = _push_branch_commit(work, old, "revised", {"goals.json": json.dumps(catalog)}, "update goals")
    head = _push_branch_commit(work, base, "feature", {"feature.py": "value = 1"}, "feature")
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = land_project(bare)
    spec.config["goal_catalog"] = {"repo_relpath": "goals.json", "ref": "refs/heads/goals"}
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("A", "Feature", owned_paths=("feature.py",)))
    app.tasks.add_task("demo", TaskSpec("B", "Depends on A", depends_on=("A",)))
    claim = app.tasks.claim_task("demo", "A", owner_thread="owner", harness="human")
    resp = app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps({
        "commit_sha": head, "task_id": "A", "claim_token": claim.claim_token, "skip_ci_reason": "tested",
    }).encode())
    assert resp.status == 202, resp.body
    commits = []
    load = worker.load_project_goal_catalog

    def advance_catalog(spec):
        assert not app.db._write_lock.locked()
        loaded = load(spec)
        commits.append(loaded.source_commit)
        if len(commits) == 1:
            _git(bare, "update-ref", "refs/heads/goals", new, old)
        return loaded

    monkeypatch.setattr(worker, "load_project_goal_catalog", advance_catalog)
    assert WorkerPool(app).run_once("worker", run_maintenance=False)
    assert commits == [old, new]
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"
    assert app.tasks.get("demo", "B").state == "pending"


@pytest.mark.parametrize(("start", "committed"), [(0, 0), (2, 3)])
def test_latest_migration_failure_preserves_last_committed_version(tmp_path, monkeypatch, start, committed):
    import sqlite3

    path = tmp_path / "state.db"
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {start}")

    def fail(conn):
        assert conn.in_transaction
        conn.execute("CREATE INDEX interrupted_index ON task_messages(seq)")
        raise RuntimeError("cannot finish mailbox migration")

    with monkeypatch.context() as patch:
        patch.setattr(StateDB, "_add_message_indexes", staticmethod(fail))
        with pytest.raises(RuntimeError, match="cannot finish mailbox"):
            StateDB(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == committed
        objects = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema")}
        assert "interrupted_index" not in objects
        assert ("pre_land_records" in objects) == bool(committed)
    from dcp.core.db import SCHEMA_VERSION
    with StateDB(path).read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_v4_to_v5_task_messages_migration_preserves_rows_and_seq_watermark(tmp_path):
    import sqlite3
    from dcp.core import CoordinationStore, ProjectRegistry, ProjectSpec, TaskBoard, TaskSpec
    from dcp.core.db import APPLICATION_ID, SCHEMA_VERSION

    path = tmp_path / "v4.db"
    # Bootstrap a real DB, then downgrade task_messages to the v4 NOT NULL layout with a high seq watermark.
    db0 = StateDB(path)
    ProjectRegistry(db0).register(
        ProjectSpec("demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1")
    )
    board = TaskBoard(db0)
    board.add_task("demo", TaskSpec(task_id="T-1", title="legacy"), now=90)
    board.claim_task("demo", "T-1", owner_thread="11111111-1111-1111-1111-111111111111", harness="codex", now=95)
    store0 = CoordinationStore(db0)
    legacy_msg = store0.send_message(
        "demo", target_task_id="T-1", body="legacy body", message_id="legacy-1", now=100,
    )
    db0.close()

    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("ALTER TABLE task_messages RENAME TO task_messages_new")
        conn.execute(
            """
            CREATE TABLE task_messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL UNIQUE,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                target_task_id TEXT NOT NULL,
                target_owner_thread TEXT,
                target_owner_gen INTEGER NOT NULL DEFAULT 0,
                target_harness TEXT,
                from_task_id TEXT,
                from_owner_gen INTEGER,
                from_principal TEXT NOT NULL,
                from_harness TEXT,
                from_thread TEXT,
                kind TEXT NOT NULL CHECK (kind IN ('note','request','reply','commitment','reject')),
                in_reply_to TEXT,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL CHECK (length(CAST(body AS BLOB)) <= 16384),
                payload_sha256 TEXT NOT NULL,
                commitment_json TEXT,
                state TEXT NOT NULL CHECK (state IN ('pending','delivered','acknowledged','expired','suppressed')),
                delivery_state TEXT NOT NULL CHECK (delivery_state IN (
                    'unclaimed','delivering','wake_enqueued','turn_started','start_unconfirmed',
                    'uncertain','failed','hook_only','suppressed'
                )),
                delivery_claim_token TEXT,
                delivery_claimed_by TEXT,
                delivery_lease_until REAL,
                delivery_attempts INTEGER NOT NULL DEFAULT 0,
                external_ref TEXT,
                last_delivery_error TEXT,
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(task_messages)"))
        conn.execute(f"INSERT INTO task_messages ({cols}) SELECT {cols} FROM task_messages_new")
        conn.execute("DROP TABLE task_messages_new")
        conn.execute("UPDATE sqlite_sequence SET seq = 42 WHERE name = 'task_messages'")
        conn.execute("DROP INDEX IF EXISTS idx_message_thread_seq")
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute("PRAGMA user_version = 4")
        conn.commit()

    migrated = StateDB(path)
    with migrated.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "idx_message_thread_seq" in indexes
        row = conn.execute("SELECT * FROM task_messages WHERE message_id = 'legacy-1'").fetchone()
        assert row is not None and row["seq"] == legacy_msg["seq"] and row["body"] == "legacy body"

    store = CoordinationStore(migrated)
    # Existing task-addressed message preserves idempotent replay hash after upgrade.
    replayed = store.send_message(
        "demo", target_task_id="T-1", body="legacy body", message_id="legacy-1", now=105,
    )
    assert replayed["idempotent_replay"] is True
    # New session-addressed message advances seq strictly beyond the legacy watermark (42).
    direct = store.send_message(
        "demo",
        target_thread="22222222-2222-2222-2222-222222222222",
        target_harness="antigravity",
        body="direct hello",
        message_id="direct-1",
        now=110,
    )
    assert direct["target_task_id"] is None
    assert direct["seq"] == 43

    # Table-level CHECK rejects rows with neither target_task_id nor (target_owner_thread, target_harness).
    with pytest.raises(sqlite3.IntegrityError):
        with migrated.write() as conn:
            conn.execute(
                "INSERT INTO task_messages(message_id, project_id, target_task_id, target_owner_thread, "
                "target_owner_gen, target_harness, from_principal, kind, subject, body, payload_sha256, "
                "state, delivery_state, expires_at, created_at, updated_at) "
                "VALUES ('bad', 'demo', NULL, NULL, 0, NULL, 'op', 'note', '', 'x', 'h', 'pending', 'unclaimed', 999, 1, 1)"
            )
    migrated.close()
    # Re-opening is idempotent.
    reopened = StateDB(path)
    assert CoordinationStore(reopened).read_message("demo", "direct-1", now=115)["seq"] == 43
    reopened.close()
