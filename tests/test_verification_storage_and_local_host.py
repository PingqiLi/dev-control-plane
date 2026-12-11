import hashlib
import hmac
import http.client
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.executors.local_sandbox import LocalSandboxExecutor
from dcp.executors.workspace import PreparedWorkspace
from dcp.server import ControlPlaneApp, create_http_server
from dcp.server.http import DCPHTTPServer


@pytest.fixture
def app(tmp_path):
    return ControlPlaneApp(StateDB(tmp_path / "state.db"))


@pytest.fixture
def local_plan(app, tmp_path, monkeypatch):
    spec = ProjectSpec.from_dict({"id": "demo"})
    app.projects.register(spec)
    workspace = PreparedWorkspace(tmp_path, tmp_path, None, 0)
    monkeypatch.setattr(app.workspaces, "ephemeral_checkout", lambda **kw: nullcontext(workspace))
    commands = tuple(
        CheckCommand(name, (sys.executable, "-c",
                            f"import sys; print('{name} out'); print('{name} err', file=sys.stderr)"),
                     stage=i)
        for i, name in enumerate(("early", "late"))
    )
    plan = RunSpec("demo", "task:1", "a" * 40, "local_sandbox", commands, str(tmp_path))
    return spec, plan


@pytest.mark.parametrize("interrupted", [False, True])
def test_attempt_roots_survive_long_run_and_settle(app, local_plan, monkeypatch, interrupted):
    spec, plan = local_plan
    in_second_stage = threading.Event()
    resume = threading.Event()
    run_one = LocalSandboxExecutor._run_one

    class Interrupted(BaseException):
        pass

    def pause_late_lane(executor, command, **kwargs):
        if command.stage == 1:
            in_second_stage.set()
            assert resume.wait(15)
            if interrupted:
                raise Interrupted
        return run_one(executor, command, **kwargs)

    monkeypatch.setattr(LocalSandboxExecutor, "_run_one", pause_late_lane)
    collector = StateDB(app.db.path)
    cas = collector.cas
    orphan = cas.put_text("unreferenced").sha256

    def sweep():
        cas.sweep(pinned_provider=collector.active_cas_digests,
                  max_total_bytes=0, now=time.time() + 7200)

    def pins(owner_type, rid):
        with collector.read() as conn:
            return {row[0] for row in conn.execute(
                "SELECT sha256 FROM cas_pins WHERE owner_type=? AND owner_id=?",
                (owner_type, f"demo:{rid}"),
            )}

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(app.verifier.execute_spec, spec, plan)
        try:
            assert in_second_stage.wait(10)
            rid, = app.verifier.reconcile_running_runs()["active_run_ids"]
            early = pins("verification_attempt", rid)
            assert not pins("verification_run", rid)
            sweep()
            assert not cas.exists(orphan)
            assert {cas.get_text(d) for d in early} == {"early out\n", "early err\n"}
        finally:
            resume.set()
        if interrupted:
            with pytest.raises(Interrupted):
                future.result()
            assert pins("verification_attempt", rid) == early
            restarted = ControlPlaneApp(collector)
            assert restarted.verifier.reconcile_running_runs()["interrupted_run_ids"] == [rid]
            sweep()
            assert not any(cas.exists(d) for d in early)
        else:
            result = future.result()
            assert result.run_id == rid and result.status == "passed"
            assert pins("verification_run", rid) == set(result.all_cas_digests())
            sweep()
            assert cas.get_json(result.evidence_cas_sha256)["run_id"] == rid
            assert len(result.steps) == 2
            for step in result.steps:
                assert cas.get_text(step.stdout_cas_sha256) == f"{step.name} out\n"
                assert cas.get_text(step.stderr_cas_sha256) == f"{step.name} err\n"
        assert not pins("verification_attempt", rid)


def test_reconcile_removes_only_orphan_attempt_pins(app, monkeypatch):
    app.projects.register(ProjectSpec.from_dict({"id": "demo"}))
    with app.db.write() as conn:
        for rid, status in (("active", "running"), ("finished", "passed")):
            conn.execute(
                "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
                "status, summary_json, owner_id, boot_epoch, created_at, updated_at) "
                "VALUES ('demo', ?, 'task:1', ?, 'local_sandbox', ?, '{}', ?, ?, 0, 0)",
                (rid, "a" * 40, status, app.workspaces.owner_id, app.verifier.docker_executor.boot_epoch),
            )
        for owner in ("demo:active", "demo:finished", "other:active"):
            app.db.pin_cas(conn, "verification_attempt", owner, ["a" * 64])
        app.db.pin_cas(conn, "verification_run", "demo:finished", ["a" * 64])

    expected = {"active_run_ids": ["active"], "interrupted_run_ids": []}
    assert app.verifier.reconcile_running_runs() == expected
    with app.db.read() as conn:
        assert {tuple(row) for row in conn.execute("SELECT owner_type, owner_id FROM cas_pins")} == {
            ("verification_attempt", "demo:active"), ("verification_run", "demo:finished"),
        }
    monkeypatch.setattr(app.db, "write", lambda: pytest.fail("clean reconcile opened a write transaction"))
    assert app.verifier.reconcile_running_runs() == expected


def test_stream_pin_failure_cannot_pass_verification(app, local_plan):
    stdout = hashlib.sha256(b"early out\n").hexdigest()
    with app.db.write() as conn:
        conn.execute("CREATE TRIGGER reject_pin BEFORE INSERT ON cas_pins "
                     f"WHEN NEW.owner_type = 'verification_attempt' AND NEW.sha256 = '{stdout}' "
                     "BEGIN SELECT RAISE(ABORT, 'cannot persist pin'); END")
    result = app.verifier.execute_spec(*local_plan)
    assert result.status == "uncertain"
    assert "cannot persist pin" in result.error
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins").fetchone()


@pytest.fixture
def reconciled_app(app, monkeypatch, caplog):
    ws = app.workspaces
    old_clone = ws.mirrors_dir / ".legacy.proj.a1b2c3d4.git"

    # Leave exactly the directory this version of ensure_commit would leave on SIGKILL.
    class InterruptedClone(BaseException):
        pass

    def interrupt_clone(argv):
        assert argv[:2] == ["clone", "--bare"]
        Path(argv[-1]).mkdir()
        raise InterruptedClone

    with monkeypatch.context() as patch:
        patch.setattr("dcp.executors.workspace._run_git", interrupt_clone)
        with pytest.raises(InterruptedClone):
            ws.ensure_commit("new.proj", ws.root, "a" * 40)
    new_clone, = ws.clone_staging_dir.iterdir()
    assert ws.mirrors_dir not in new_clone.parents
    broken = ws.mirrors_dir / "broken.git"
    healthy = ws.mirrors_dir / "healthy.git"
    for path in (old_clone, broken, ws.mirrors_dir / ".invalid.git"):
        path.mkdir()
    subprocess.run(["git", "init", "--bare", str(healthy)], capture_output=True, check=True)
    monkeypatch.setattr(app.verifier.docker_executor, "list_managed_containers",
                        lambda: {"containers": []})
    assert app.reconcile_on_startup()["mirrors_pruned"] == 1
    assert not old_clone.exists() and not new_clone.exists()
    assert healthy.is_dir() and broken.is_dir()
    assert "Cannot prune mirror for broken" in caplog.text
    return app


def test_gc_continues_past_invalid_mirrors(reconciled_app, caplog):
    ws = reconciled_app.workspaces
    (ws.mirrors_dir / "alias.git").symlink_to(ws.mirrors_dir / "healthy.git")
    (ws.mirrors_dir / "bad slug.git").mkdir()
    caplog.clear()
    assert ws.gc_mirrors() == 1
    for name in (".invalid.git", "alias.git", "bad slug.git", "broken.git"):
        assert name in caplog.text


def test_http_requests_after_reconcile(reconciled_app, monkeypatch):
    # Exercise the HTTP parser and dispatcher independently of TCP bind permissions.
    monkeypatch.setattr("dcp.server.http.DCPHTTPServer",
                        lambda addr, handler: DCPHTTPServer(addr, handler, bind_and_activate=False))
    with create_http_server(reconciled_app, port=0) as server:
        for host, status in (("localhost", 200), ("evil.example:8780", 403)):
            client, peer = socket.socketpair()
            with client, peer:
                client.settimeout(3)
                client.sendall(f"GET /v1/projects HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
                server.finish_request(peer, ("127.0.0.1", 12345))
                with http.client.HTTPResponse(client) as response:
                    response.begin()
                    assert response.status == status


def test_http_listens_after_interrupted_clones(reconciled_app):
    with create_http_server(reconciled_app, port=0) as server:
        with ThreadPoolExecutor(1) as pool:
            server.timeout = 5
            served = pool.submit(server.handle_request)
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request("GET", "/v1/projects")
                assert conn.getresponse().status == 200
            finally:
                conn.close()
            served.result()


def test_local_network_requests_require_loopback_host(app):
    for method, path in (("GET", "/v1/projects"), ("HEAD", "/health"), ("GET", "/"),
                         ("OPTIONS", "/v1/projects"), ("POST", "/v1/projects")):
        assert app.dispatch(method, path, headers={"Host": "evil.example:8780"}).status == 403
    assert app.dispatch("GET", "/v1/projects", client_host="127.0.0.1").status == 403
    for invalid in ("", "user@localhost", "localhost/path", "[::1]suffix", "localhost:65536",
                    "localhost:0", "127.0.0.1:0", "[::1]:0", "[::ffff:192.168.1.1]:8780"):
        assert app.dispatch("GET", "/v1/projects", headers={"Host": invalid}).status == 403
    for valid in ("127.0.0.1:8780", "localhost:8780", "[::1]:8780", "[::1]", "localhost",
                  "LOCALHOST:8780", "localhost.:8780", "[::ffff:127.0.0.1]:8780", " \tlocalhost:8780\t "):
        assert app.dispatch("GET", "/v1/projects", headers={"Host": valid},
                            client_host="127.0.0.1").status == 200
    assert _LocalAppClient(app).request("GET", "/v1/projects") == {"projects": []}


@pytest.mark.parametrize("headers", [{}, {"host": "tunnel.example"}, {"host": "localhost"}])
def test_local_webhook_post_uses_hmac(app, headers):
    app.projects.register(ProjectSpec.from_dict({"id": "demo"}))
    app.webhook_secrets["demo"] = "test-secret"
    path = "/v1/projects/demo/webhooks/github"
    signature = "sha256=" + hmac.digest(b"test-secret", b"{}", "sha256").hex()

    def post(headers):
        return app.dispatch("POST", path, headers=headers, raw_body=b"{}", client_host="127.0.0.1").status

    assert post(headers) == 401
    assert post({**headers, "x-hub-signature-256": "sha256=" + "0" * 64}) == 401
    assert post({**headers, "x-hub-signature-256": signature}) == 202


@pytest.mark.parametrize("headers", [{}, {"host": "tunnel.example"}])
def test_local_webhook_non_post_requires_loopback_host(app, headers):
    for method in ("GET", "HEAD", "OPTIONS", "PUT", "DELETE"):
        response = app.dispatch(method, "/v1/projects/demo/webhooks/github", headers=headers,
                                client_host="127.0.0.1")
        assert response.status == 403
