"""Regression tests for CORE-13: async event auth, runner project isolation & bind guards."""

from __future__ import annotations

import json
import socket
import sys
import threading
from contextlib import ExitStack
from http.client import HTTPResponse
from pathlib import Path
from queue import Queue

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import (
    Authenticator,
    AuthorizationError,
    ProjectSpec,
    StateDB,
    ValidationError,
)
from dcp.server import ControlPlaneApp, TrustedProxyConfig, WorkerPool, create_http_server
from dcp.server import http as http_mod
from dcp.server.http import is_loopback_host, validate_http_bind
from dcp.server.routers.deliver import EVENT_DISPATCH_AUTH_KEY
from dcp.server.worker import default_event_handler


def _proj(pid: str, repo_path: str | None = None) -> ProjectSpec:
    cfg = {"verify": {"commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}}
    if repo_path:
        cfg["verify"]["repo_path"] = repo_path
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


def _make_auth() -> Authenticator:
    return Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "event-writer",
                    "token_env": "EV_TOK",
                    "projects": ["proj-a"],
                    "scopes": ["events:write"],
                },
                {
                    "name": "event-verifier",
                    "token_env": "EV_VER_TOK",
                    "projects": ["proj-a"],
                    "scopes": ["events:write", "verify:run"],
                },
                {
                    "name": "event-deliverer",
                    "token_env": "EV_DEL_TOK",
                    "projects": ["proj-a"],
                    "scopes": ["events:write", "deliver:submit"],
                },
                {
                    "name": "runner-a",
                    "token_env": "RUN_A_TOK",
                    "projects": ["proj-a"],
                    "scopes": ["runner:execute"],
                },
                {
                    "name": "runner-all",
                    "token_env": "RUN_ALL_TOK",
                    "projects": ["*"],
                    "scopes": ["runner:execute"],
                },
            ]
        },
        environ={
            "EV_TOK": "event-writer-secret-token-01",
            "EV_VER_TOK": "event-verifier-secret-token-02",
            "EV_DEL_TOK": "event-deliverer-secret-token-03",
            "RUN_A_TOK": "runner-proj-a-secret-token-04",
            "RUN_ALL_TOK": "runner-wildcard-secret-token-05",
        },
    )


def test_event_dispatch_authorization_blocks_escalation_and_allows_authorized(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "events-auth.sqlite3")
    app = ControlPlaneApp(db, auth=_make_auth())
    app.projects.register(_proj("proj-a"))

    h_ev_only = {"authorization": "Bearer event-writer-secret-token-01"}
    h_ev_verify = {"authorization": "Bearer event-verifier-secret-token-02"}
    h_ev_deliver = {"authorization": "Bearer event-deliverer-secret-token-03"}

    # 1. Low-privilege events:write principal trying to dispatch `deliver` -> 403
    r_del = app.dispatch(
        "POST",
        "/v1/projects/proj-a/events",
        headers=h_ev_only,
        raw_body=json.dumps(
            {
                "event_id": "ev-del-1",
                "aggregate_key": "pr:1",
                "payload": {
                    "dispatch_operation": "deliver",
                    "operation_payload": {"commit_sha": "a" * 40},
                },
            }
        ).encode(),
    )
    assert r_del.status == 403

    # 2. Even events:write + deliver:submit cannot dispatch `deliver` via /events (must use /deliver or /land) -> 403
    r_del_high = app.dispatch(
        "POST",
        "/v1/projects/proj-a/events",
        headers=h_ev_deliver,
        raw_body=json.dumps(
            {
                "event_id": "ev-del-2",
                "aggregate_key": "pr:1",
                "payload": {
                    "dispatch_operation": "deliver",
                    "operation_payload": {
                        "commit_sha": "a" * 40,
                        "skip_ci_attestation": {"authorized": True, "commit_sha": "a" * 40, "reason": "forged"},
                    },
                },
            }
        ).encode(),
    )
    assert r_del_high.status == 403

    # 3. Low-privilege events:write principal trying to dispatch `verify` (even with forged internal key) -> 403
    r_ver_denied = app.dispatch(
        "POST",
        "/v1/projects/proj-a/events",
        headers=h_ev_only,
        raw_body=json.dumps(
            {
                "event_id": "ev-ver-denied",
                "aggregate_key": "pr:2",
                "payload": {
                    "dispatch_operation": "verify",
                    "operation_payload": {"commit_sha": "a" * 40},
                    EVENT_DISPATCH_AUTH_KEY: {
                        "principal": "event-verifier",
                        "scope": "verify:run",
                        "kind": "verify",
                        "project_id": "proj-a",
                    },
                },
            }
        ).encode(),
    )
    assert r_ver_denied.status == 403

    # 4. Unknown / malformed dispatch_operation kind -> 400
    for bad_kind in ("evil_custom_op", "", 123):
        r_bad = app.dispatch(
            "POST",
            "/v1/projects/proj-a/events",
            headers=h_ev_verify,
            raw_body=json.dumps(
                {
                    "event_id": f"ev-bad-{bad_kind}",
                    "aggregate_key": "pr:3",
                    "payload": {"dispatch_operation": bad_kind},
                }
            ).encode(),
        )
        assert r_bad.status == 400

    # 5. source_repo_path injection in event operation_payload -> 400
    r_inj = app.dispatch(
        "POST",
        "/v1/projects/proj-a/events",
        headers=h_ev_verify,
        raw_body=json.dumps(
            {
                "event_id": "ev-inj-1",
                "aggregate_key": "pr:4",
                "payload": {
                    "dispatch_operation": "verify",
                    "operation_payload": {"commit_sha": "a" * 40, "source_repo_path": "/tmp/evil"},
                },
            }
        ).encode(),
    )
    assert r_inj.status == 400

    # 6. Plain event without dispatch_operation with events:write -> 202 and processed cleanly with 0 ops
    r_plain = app.dispatch(
        "POST",
        "/v1/projects/proj-a/events",
        headers=h_ev_only,
        raw_body=json.dumps(
            {
                "event_id": "ev-plain-1",
                "aggregate_key": "pr:5",
                "payload": {"note": "status update"},
            }
        ).encode(),
    )
    assert r_plain.status == 202
    assert r_plain.body["created"] is True

    # 7. Authorized principal (events:write + verify:run) dispatching `verify` -> 202 + idempotent retry + op submitted
    verify_body = json.dumps(
        {
            "event_id": "ev-ver-ok",
            "aggregate_key": "pr:6",
            "payload": {
                "dispatch_operation": "verify",
                "operation_payload": {"commit_sha": "b" * 40, "changed_files": ["a.py"]},
            },
        }
    ).encode()
    r_ver_ok = app.dispatch("POST", "/v1/projects/proj-a/events", headers=h_ev_verify, raw_body=verify_body)
    assert r_ver_ok.status == 202
    assert r_ver_ok.body["created"] is True

    r_ver_dup = app.dispatch("POST", "/v1/projects/proj-a/events", headers=h_ev_verify, raw_body=verify_body)
    assert r_ver_dup.status == 202
    assert r_ver_dup.body["created"] is False

    # Process events directly through default_event_handler
    ev1 = app.inbox.claim_next(project_id="proj-a")
    assert ev1 is not None and ev1.event_id == "ev-plain-1"
    default_event_handler(app, ev1)
    app.inbox.complete("proj-a", ev1.event_id, ev1.claim_token or "")
    assert app.ops.list(project_id="proj-a") == []

    ev2 = app.inbox.claim_next(project_id="proj-a")
    assert ev2 is not None and ev2.event_id == "ev-ver-ok"
    default_event_handler(app, ev2)
    app.inbox.complete("proj-a", ev2.event_id, ev2.claim_token or "")

    ops = app.ops.list(project_id="proj-a")
    assert len(ops) == 1
    assert ops[0].kind == "verify"
    assert ops[0].authority["principal"] == "event-verifier"
    assert ops[0].authority["scope"] == "verify:run"
    assert EVENT_DISPATCH_AUTH_KEY not in ops[0].payload


def test_default_event_handler_defense_in_depth_on_direct_or_webhook_events(tmp_path: Path) -> None:
    # A. Even with auth=None, directly enqueued `deliver` or unknown op kind is blocked by default_event_handler
    app_local = ControlPlaneApp(StateDB(tmp_path / "local.sqlite3"))
    app_local.projects.register(_proj("p1"))
    app_local.inbox.enqueue(
        project_id="p1",
        event_id="direct-deliver",
        aggregate_key="pr:1",
        payload={"dispatch_operation": "deliver", "operation_payload": {"commit_sha": "a" * 40}},
        max_attempts=1,
    )
    app_local.inbox.enqueue(
        project_id="p1",
        event_id="direct-unknown",
        aggregate_key="pr:2",
        payload={"dispatch_operation": "drop_all"},
        max_attempts=1,
    )

    pool = WorkerPool(app_local, concurrency=1)
    assert pool.run_once("w1") is True
    assert pool.run_once("w1") is True
    assert pool.stats.snapshot()["events_failed"] == 2
    assert app_local.ops.list(project_id="p1") == []

    # B. With auth enabled, direct inbox.enqueue without server dispatch authority cannot escalate to `verify`,
    # while authenticated `github_webhook` events may ONLY dispatch `observe_pr`.
    app_auth = ControlPlaneApp(StateDB(tmp_path / "auth.sqlite3"), auth=_make_auth())
    app_auth.projects.register(_proj("proj-a"))

    app_auth.inbox.enqueue(
        project_id="proj-a",
        event_id="unattested-verify",
        aggregate_key="pr:10",
        payload={"dispatch_operation": "verify", "operation_payload": {"commit_sha": "a" * 40}},
        source="api",
        max_attempts=1,
    )
    ev_unatt = app_auth.inbox.claim_next(project_id="proj-a")
    assert ev_unatt is not None
    with pytest.raises(AuthorizationError):
        default_event_handler(app_auth, ev_unatt)
    app_auth.inbox.fail("proj-a", ev_unatt.event_id, ev_unatt.claim_token or "", "blocked")

    app_auth.inbox.enqueue(
        project_id="proj-a",
        event_id="gh-bad-kind",
        aggregate_key="pr:11",
        payload={"dispatch_operation": "verify", "operation_payload": {"commit_sha": "a" * 40}},
        source="github_webhook",
        max_attempts=1,
    )
    ev_gh_bad = app_auth.inbox.claim_next(project_id="proj-a")
    assert ev_gh_bad is not None
    with pytest.raises(AuthorizationError):
        default_event_handler(app_auth, ev_gh_bad)
    app_auth.inbox.fail("proj-a", ev_gh_bad.event_id, ev_gh_bad.claim_token or "", "blocked")

    app_auth.inbox.enqueue(
        project_id="proj-a",
        event_id="gh-observe-ok",
        aggregate_key="pr:12",
        payload={"dispatch_operation": "observe_pr", "operation_payload": {"pr": 12, "head_sha": "c" * 40}},
        source="github_webhook",
        max_attempts=1,
    )
    ev_gh_ok = app_auth.inbox.claim_next(project_id="proj-a")
    assert ev_gh_ok is not None
    default_event_handler(app_auth, ev_gh_ok)
    app_auth.inbox.complete("proj-a", ev_gh_ok.event_id, ev_gh_ok.claim_token or "")

    ops = app_auth.ops.list(project_id="proj-a")
    assert len(ops) == 1
    assert ops[0].kind == "observe_pr"


def test_runner_claim_enforces_project_isolation_and_claimable_kinds(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "runner-iso.sqlite3")
    app = ControlPlaneApp(db, auth=_make_auth())
    app.projects.register(_proj("proj-a"))
    app.projects.register(_proj("proj-b"))

    h_runner_a = {"authorization": "Bearer runner-proj-a-secret-token-04"}
    h_runner_all = {"authorization": "Bearer runner-wildcard-secret-token-05"}

    # Queue a verify op ONLY on proj-b
    app.ops.submit(
        project_id="proj-b",
        operation_id="ver-b-1",
        aggregate_key="pr:1",
        kind="verify",
        payload={"commit_sha": "b" * 40, "changed_files": ["secret.py"]},
        authority={"principal": "admin"},
    )

    # 1. OperationEngine.claim_next unit guards: empty sets & mismatched project_ids return None without mutating
    assert app.ops.claim_next(worker_id="r", project_ids=set()) is None
    assert app.ops.claim_next(worker_id="r", kinds=set()) is None
    assert app.ops.claim_next(worker_id="r", project_id="proj-b", project_ids={"proj-a"}) is None
    assert app.ops.claim_next(worker_id="r", project_ids={"proj-a"}) is None
    assert app.ops.get("proj-b", "ver-b-1").state == "queued"

    # 2. Scoped runner (`projects=["proj-a"]`) calling /runners/claim with project_id=None MUST NOT see or claim proj-b
    r_iso = app.dispatch(
        "POST",
        "/v1/runners/claim",
        headers=h_runner_a,
        raw_body=json.dumps({"runner_id": "node-a", "kinds": ["verify"]}).encode(),
    )
    assert r_iso.status == 200
    assert r_iso.body["work"] is None
    assert app.ops.get("proj-b", "ver-b-1").state == "queued"

    # 3. Scoped runner explicitly requesting project_id="proj-b" -> 403
    r_forbid = app.dispatch(
        "POST",
        "/v1/runners/claim",
        headers=h_runner_a,
        raw_body=json.dumps({"runner_id": "node-a", "project_id": "proj-b", "kinds": ["verify"]}).encode(),
    )
    assert r_forbid.status == 403
    assert app.ops.get("proj-b", "ver-b-1").state == "queued"

    # 4. Queue a deliver op AND a verify op on proj-a
    app.ops.submit(
        project_id="proj-a",
        operation_id="del-a-1",
        aggregate_key="pr:2",
        kind="deliver",
        payload={"commit_sha": "d" * 40},
        authority={"principal": "admin"},
    )
    # Runner requesting kinds=["deliver"] MUST NOT claim deliver op (even wildcard runner!)
    for hdrs in (h_runner_a, h_runner_all):
        r_del = app.dispatch(
            "POST",
            "/v1/runners/claim",
            headers=hdrs,
            raw_body=json.dumps({"runner_id": "node-x", "kinds": ["deliver"]}).encode(),
        )
        assert r_del.status == 200
        assert r_del.body["work"] is None
    assert app.ops.get("proj-a", "del-a-1").state == "queued"

    # Queue a verify op on proj-a; runner requesting ["deliver", "verify"] claims ONLY proj-a's verify op
    app.ops.submit(
        project_id="proj-a",
        operation_id="ver-a-1",
        aggregate_key="pr:3",
        kind="verify",
        payload={"commit_sha": "a" * 40, "changed_files": ["ok.py"]},
        authority={"principal": "admin"},
    )
    r_claim_a = app.dispatch(
        "POST",
        "/v1/runners/claim",
        headers=h_runner_a,
        raw_body=json.dumps({"runner_id": "node-a", "kinds": ["deliver", "verify"]}).encode(),
    )
    assert r_claim_a.status == 200
    work = r_claim_a.body["work"]
    assert work is not None
    assert work["operation"]["project_id"] == "proj-a"
    assert work["operation"]["operation_id"] == "ver-a-1"
    assert work["operation"]["kind"] == "verify"
    assert app.ops.get("proj-b", "ver-b-1").state == "queued"
    assert app.ops.get("proj-a", "del-a-1").state == "queued"


def test_non_loopback_bind_guard_and_trusted_proxy_boundaries(tmp_path: Path, monkeypatch, capsys) -> None:
    # 1. is_loopback_host matrix
    for ok_host in ("127.0.0.1", "127.1.2.3", "localhost", "LOCALHOST", "::1", "[::1]", "::ffff:127.0.0.1"):
        assert is_loopback_host(ok_host) is True, ok_host
    for bad_host in ("0.0.0.0", "", "::", "[::]", "10.0.0.1", "192.168.1.5", "100.64.0.1", "example.com"):
        assert is_loopback_host(bad_host) is False, bad_host

    app_no_auth = ControlPlaneApp(StateDB(tmp_path / "no-auth.sqlite3"))
    app_with_auth = ControlPlaneApp(StateDB(tmp_path / "with-auth.sqlite3"), auth=_make_auth())

    # 2. Unauthenticated non-loopback create_http_server MUST fail BEFORE socket bind
    bind_called = False
    orig_srv = http_mod.DCPHTTPServer

    def _fail_if_bound(*args, **kwargs):
        nonlocal bind_called
        bind_called = True
        return orig_srv(*args, **kwargs)

    monkeypatch.setattr(http_mod, "DCPHTTPServer", _fail_if_bound)
    for bad_host in ("0.0.0.0", "", "::", "192.168.1.5"):
        with pytest.raises(ValidationError, match="non-loopback"):
            create_http_server(app_no_auth, host=bad_host, port=0)
    assert bind_called is False
    monkeypatch.setattr(http_mod, "DCPHTTPServer", orig_srv)

    # 3. Unauthenticated loopback IS allowed
    srv_local = create_http_server(app_no_auth, host="127.0.0.1", port=0)
    try:
        assert srv_local.server_address[1] > 0
    finally:
        srv_local.server_close()

    # 4. Authenticated non-loopback IS allowed (when trusted proxy mode is disabled)
    srv_auth = create_http_server(app_with_auth, host="0.0.0.0", port=0)
    try:
        assert srv_auth.server_address[1] > 0
    finally:
        srv_auth.server_close()

    # 5. CLI `dcp serve --host 0.0.0.0` without --auth-config fails closed before startup reconcile
    reconcile_ran = False

    def _forbid_reconcile(self):
        nonlocal reconcile_ran
        reconcile_ran = True
        return {}

    monkeypatch.setattr(ControlPlaneApp, "reconcile_on_startup", _forbid_reconcile)
    rc = cli_main(["--db", str(tmp_path / "cli.sqlite3"), "serve", "--host", "0.0.0.0", "--port", "0"])
    assert rc == 1
    assert reconcile_ran is False
    out = json.loads(capsys.readouterr().err)
    assert out["code"] == "validation_error"
    assert "non-loopback" in out["message"]

    # 6. Trusted proxy access boundary: must bind strictly to loopback (even if auth is configured),
    # and rejects spoofed X-Forwarded-User headers from non-loopback client_host!
    proxy = TrustedProxyConfig.from_dict(
        {
            "enabled": True,
            "origin": "https://proxy.example.test:8448",
            "portal_url": "https://proxy.example.test/",
            "allowed_users": ["owner@example.com"],
        }
    )
    app_proxy = ControlPlaneApp(StateDB(tmp_path / "proxy.sqlite3"), auth=_make_auth(), proxy_access=proxy)
    with pytest.raises(ValidationError, match="Trusted proxy access"):
        validate_http_bind(app_proxy, "0.0.0.0")
    with pytest.raises(ValidationError, match="Trusted proxy access"):
        create_http_server(app_proxy, host="0.0.0.0", port=0)

    srv_proxy = create_http_server(app_proxy, host="127.0.0.1", port=0)
    srv_proxy.server_close()

    spoof_hdrs = {
        "Host": "proxy.example.test:8448",
        "X-Forwarded-User": "owner@example.com",
        "Origin": "https://proxy.example.test:8448",
    }
    r_spoof = app_proxy.dispatch("GET", "/", headers=spoof_hdrs, client_host="10.0.0.9")
    assert r_spoof.status == 403
    r_ok = app_proxy.dispatch("GET", "/", headers=spoof_hdrs, client_host="127.0.0.1")
    assert r_ok.status == 200


def test_connection_limit_before_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "connections.sqlite3"))
    with create_http_server(app, port=0, max_connections=2, socket_timeout=10) as server, ExitStack() as clients:
        server.timeout = 2
        started: Queue[threading.Thread] = Queue()
        process = server.process_request_thread

        def track_thread(request, address):
            started.put(threading.current_thread())
            process(request, address)

        monkeypatch.setattr(server, "process_request_thread", track_thread)

        def connect():
            client = clients.enter_context(socket.create_connection(server.server_address, timeout=2))
            server.handle_request()
            return client

        # An idle connection and an unfinished header each occupy a worker.
        first, second = connect(), connect()
        second.sendall(b"GET /health HTTP/1.1\r\nX-Slow: ")
        workers = [started.get(timeout=2) for _ in range(2)]
        with HTTPResponse(connect()) as busy:
            busy.begin()
            assert busy.status == 503
            assert busy.getheader("Connection") == "close"
            assert json.loads(busy.read())["error"] == "unavailable"
        assert started.empty()
        assert all(worker.is_alive() for worker in workers)

        first.close()
        second.shutdown(socket.SHUT_WR)
        for worker in workers:
            worker.join(timeout=2)
            assert not worker.is_alive()
        second.close()

        recovered = connect()
        recovered.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        with HTTPResponse(recovered) as response:
            response.begin()
            assert response.status == 200


def test_dispatch_start_failure_releases_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    address = ("127.0.0.1", 0)

    def fail_start(thread):
        raise RuntimeError("cannot start worker")

    with http_mod.DCPHTTPServer(address, http_mod.BaseHTTPRequestHandler, bind_and_activate=False) as server:
        server.max_connections = 1
        client, request = socket.socketpair()
        with client, request, monkeypatch.context() as mp:
            client.settimeout(2)
            mp.setattr(threading.Thread, "start", fail_start)
            with pytest.raises(RuntimeError, match="cannot start worker"):
                server.process_request(request, address)
            assert client.recv(1) == b""
        assert server._connection_slots.acquire(blocking=False)
        server._connection_slots.release()
