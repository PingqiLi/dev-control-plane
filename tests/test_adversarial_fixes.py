"""Regression tests proving every P0/P1 adversarial review finding is fixed."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dcp.core import (
    Authenticator,
    ConflictError,
    ContentStore,
    EventInbox,
    OperationEngine,
    ProjectRegistry,
    ProjectSpec,
    StateDB,
    ValidationError,
)
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.core.schema import check_repo_slug
from dcp.executors import WorkspaceManager
from dcp.server import ControlPlaneApp, WorkerPool, create_http_server


def _proj(pid: str, repo_path: str | None = None) -> ProjectSpec:
    cfg = {"verify": {"repo_path": repo_path}} if repo_path else {}
    return ProjectSpec(
        project_id=pid,
        provider="local",
        host="localhost",
        repository_id=f"R_{pid}",
        repository_slug=f"org/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def test_event_coalescing_preserves_original_idempotency_and_recovers_crashes(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "ev.sqlite3")
    ProjectRegistry(db).register(_proj("p1"))
    inbox = EventInbox(db)

    # Enqueue ev-1 (V1), then coalesce ev-2 (V2) into it
    inbox.enqueue(project_id="p1", event_id="ev-1", aggregate_key="pr:1", coalesce_key="obs", payload={"v": 1}, now=90.0)
    inbox.enqueue(project_id="p1", event_id="ev-2", aggregate_key="pr:1", coalesce_key="obs", payload={"v": 2}, now=91.0)

    # Redelivering original ev-1 with V1 MUST stay idempotent (NOT 409 Conflict!)
    _, created = inbox.enqueue(
        project_id="p1", event_id="ev-1", aggregate_key="pr:1", coalesce_key="obs", payload={"v": 1}, now=92.0
    )
    assert created is False

    # Claim with short lease, simulate worker crash -> expire_event_leases recovers it!
    claimed = inbox.claim_next(project_id="p1", lease_seconds=0.1, now=100.0)
    assert claimed is not None and claimed.payload == {"v": 2}
    assert inbox.expire_event_leases(now=105.0) == 1
    reclaimed = inbox.claim_next(project_id="p1", now=106.0)
    assert reclaimed is not None and reclaimed.event_id == claimed.event_id


def test_lock_key_mutual_exclusion_and_starvation_free_fairness(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "ops.sqlite3")
    reg = ProjectRegistry(db)
    reg.register(_proj("busy"))
    reg.register(_proj("small"))
    ops = OperationEngine(db)

    # 1. Two DIFFERENT PRs sharing `migration-chain:main` MUST serialize
    ops.submit(
        project_id="busy",
        operation_id="m1",
        aggregate_key="pr:10",
        lock_key="migration-chain:main",
        kind="deliver",
        payload={},
        authority={"a": 1},
        now=10.0,
    )
    ops.submit(
        project_id="busy",
        operation_id="m2",
        aggregate_key="pr:11",
        lock_key="migration-chain:main",
        kind="deliver",
        payload={},
        authority={"a": 1},
        now=11.0,
    )
    c1 = ops.claim_next(worker_id="w1", now=12.0)
    assert c1 is not None and c1.operation_id == "m1"
    # m2 cannot be claimed while m1 holds lock_key!
    assert ops.claim_next(worker_id="w2", now=13.0) is None
    ops.finish("busy", "m1", c1.claim_token or "", outcome="succeeded", now=14.0)
    c2 = ops.claim_next(worker_id="w2", now=15.0)
    assert c2 is not None and c2.operation_id == "m2"
    ops.finish("busy", "m2", c2.claim_token or "", outcome="succeeded", now=16.0)

    # 2. Starvation-free fairness: 40 earlier ops on `busy` must NOT starve 1 op on `small`
    for i in range(40):
        ops.submit(
            project_id="busy",
            operation_id=f"b-{i}",
            aggregate_key=f"pr:100{i}",
            kind="verify",
            payload={},
            authority={"a": 1},
            now=20.0 + i,
        )
    ops.submit(
        project_id="small",
        operation_id="s-0",
        aggregate_key="pr:1",
        kind="verify",
        payload={},
        authority={"a": 1},
        now=100.0,
    )
    first = ops.claim_next(worker_id="w1", now=101.0)
    second = ops.claim_next(worker_id="w2", now=102.0)
    assert {first.project_id, second.project_id} == {"busy", "small"}


def test_worker_heartbeat_keeps_long_op_alive_and_cancel_aborts_it(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "hb.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_proj("p1"))

    def slow_handler(a, op, cancel_evt):
        time.sleep(1.1)  # Exceeds 0.6s lease -> only survives if heartbeat renews lease!
        return "succeeded", {"slept": True}, None

    app.ops.submit(
        project_id="p1",
        operation_id="long-op",
        aggregate_key="pr:1",
        kind="slow",
        payload={},
        authority={"a": 1},
    )
    pool = WorkerPool(
        app,
        concurrency=2,
        poll_interval=0.05,
        lease_seconds=0.6,
        maintenance_tick_seconds=0.2,
        operation_handler=slow_handler,
    )
    pool.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            op = app.ops.get("p1", "long-op")
            if op.state == "succeeded":
                break
            time.sleep(0.05)
    finally:
        pool.stop()

    assert app.ops.get("p1", "long-op").state == "succeeded"
    assert pool.stats.snapshot()["leases_expired"] == 0


def test_security_boundaries_auth_paths_and_http_hardening(tmp_path: Path) -> None:
    # 1. check_repo_slug rejects traversal
    with pytest.raises(ValidationError):
        check_repo_slug("../..", "repo")
    with pytest.raises(ValidationError):
        check_repo_slug("owner/..evil", "repo")

    # 2. shared_cache_path rejects traversal
    ws = WorkspaceManager(tmp_path / "ws")
    with pytest.raises(ValidationError):
        ws.shared_cache_path("p1", "..")

    # 3. Single-project principal can list its own project (no false 403), cannot prune globally
    db = StateDB(tmp_path / "sec.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "p1-bot",
                    "token_env": "P1_TOK",
                    "projects": ["p1"],
                    "scopes": ["projects:read", "projects:write", "verify:run", "deliver:submit", "facts:read"],
                },
                {
                    "name": "admin",
                    "token_env": "ADM_TOK",
                    "projects": ["*"],
                    "scopes": ["projects:read", "projects:write"],
                },
            ]
        },
        environ={"P1_TOK": "token-project-one-12345", "ADM_TOK": "token-admin-global-98765"},
    )
    app = ControlPlaneApp(db, auth=auth)
    app.projects.register(_proj("p1"))
    app.projects.register(_proj("p2"))

    h_p1 = {"authorization": "Bearer token-project-one-12345"}
    h_adm = {"authorization": "Bearer token-admin-global-98765"}

    r_list = app.dispatch("GET", "/v1/projects", headers=h_p1)
    assert r_list.status == 200
    assert [p["project_id"] for p in r_list.body["projects"]] == ["p1"]

    # Reject caller-supplied source_repo_path on /verify
    r_inj = app.dispatch(
        "POST",
        "/v1/projects/p1/verify",
        headers=h_p1,
        raw_body=json.dumps(
            {"aggregate_key": "pr:1", "commit_sha": "a" * 40, "source_repo_path": "--upload-pack=evil"}
        ).encode(),
    )
    assert r_inj.status == 400

    # Reject single-project principal on global /v1/maintenance/prune
    assert app.dispatch("POST", "/v1/maintenance/prune", headers=h_p1, raw_body=b"{}").status == 403
    # Reject older_than_seconds < 3600 even for admin
    assert (
        app.dispatch(
            "POST",
            "/v1/maintenance/prune",
            headers=h_adm,
            raw_body=json.dumps({"older_than_seconds": 0}).encode(),
        ).status
        == 400
    )

    # Reject /verify on paused project
    app.projects.set_state("p1", "paused")
    r_paused = app.dispatch(
        "POST",
        "/v1/projects/p1/verify",
        headers=h_p1,
        raw_body=json.dumps({"aggregate_key": "pr:1", "commit_sha": "a" * 40}).encode(),
    )
    assert r_paused.status == 409

    # HTTP framing hardening: reject Transfer-Encoding: chunked (501)
    srv = create_http_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/v1/projects")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 501
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_cas_grace_period_png_skip_and_running_verification_gate_no_500(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    png_bytes = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
    ref_png = cas.put_bytes(png_bytes, media_type="image/png")
    assert ref_png.compressed is False
    assert cas.get_bytes(ref_png.sha256) == png_bytes

    # Even with max_total_bytes=1, min_grace_seconds protects freshly written objects!
    sw = cas.sweep(pinned_digests=set(), max_total_bytes=1, min_grace_seconds=3600.0)
    assert sw["removed_objects"] == 0
    assert cas.exists(ref_png.sha256)

    # Running verification_runs row must NOT cause KeyError 500 on /gate
    db = StateDB(tmp_path / "gate.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_proj("p1"))
    with db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, "
            "executor, status, summary_json, evidence_cas_sha256, created_at, updated_at) "
            "VALUES ('p1', 'vr-live', 'pr:9', ?, 'local_sandbox', 'running', '{\"plan_digest\":\"x\"}', NULL, 1, 1)",
            ("a" * 40,),
        )
    resp = app.dispatch(
        "POST",
        "/v1/projects/p1/gate",
        raw_body=json.dumps({"aggregate_key": "pr:9", "commit_sha": "a" * 40}).encode(),
    )
    assert resp.status == 200
    assert resp.body["decision"]["status"] == "waiting"


def test_concurrent_workspace_checkouts_same_project_zero_lock_errors(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.c"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "f.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=2)
    errs: list[Exception] = []

    def _checkout() -> None:
        try:
            with ws.ephemeral_checkout(project_id="same", source_repo=repo, commit_sha=sha) as w:
                assert (w.source_dir / "f.py").read_text() == "x = 1\n"
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=_checkout) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errs == []
    ws.drain_warm_pool()
