"""Unit and HTTP tests for lightweight HEAD probes on TaskBoard UI routes."""

from __future__ import annotations

import http.client
import threading
from pathlib import Path

import pytest

from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp, TrustedProxyConfig, create_http_server
from dcp.server.routers import settings as settings_router
from dcp.server.routers import ui as ui_router


def _make_project(pid: str = "demo") -> ProjectSpec:
    return ProjectSpec(
        project_id=pid,
        provider="local",
        host="localhost",
        repository_id=pid,
        repository_slug=f"org/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config={},
    )


def _forbid_heavy_paths(app: ControlPlaneApp, monkeypatch: pytest.MonkeyPatch) -> None:
    def _bomb(name: str):
        def _fn(*args, **kwargs):
            raise AssertionError(f"HEAD probe must not call {name}")
        return _fn

    monkeypatch.setattr(app.projects, "list", _bomb("projects.list"))
    monkeypatch.setattr(app.tasks, "list_tasks", _bomb("tasks.list_tasks"))
    monkeypatch.setattr(app.tasks, "progress_summary", _bomb("tasks.progress_summary"))
    monkeypatch.setattr(app.tasks, "project_state_counts", _bomb("tasks.project_state_counts"))
    monkeypatch.setattr(app, "_progress_with_overall", _bomb("_progress_with_overall"))
    monkeypatch.setattr(app.ops, "delivery_board", _bomb("ops.delivery_board"))
    monkeypatch.setattr(app.ui_renderer, "render", _bomb("ui_renderer.render"))
    monkeypatch.setattr(ui_router, "load_task_receipts", _bomb("load_task_receipts"))
    monkeypatch.setattr(ui_router, "board_health", _bomb("board_health"))
    monkeypatch.setattr(ui_router, "render_board_page", _bomb("render_board_page"))
    monkeypatch.setattr(settings_router, "project_settings", _bomb("project_settings"))


def test_head_board_routes_skip_heavy_queries_and_preserve_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_project("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Visible on GET", priority=10))

    for path in ("/", "/ui/projects/demo"):
        get_resp = app.dispatch("GET", path)
        assert get_resp.status == 200
        assert get_resp.content_type == "text/html; charset=utf-8"
        body = get_resp.raw_bytes.decode("utf-8")
        assert body.lstrip().lower().startswith("<!doctype html>")
        assert "Visible on GET" in body

    _forbid_heavy_paths(app, monkeypatch)

    for path, query in (
        ("/", {}),
        ("/ui/", {}),
        ("/ui/projects/demo", {}),
        ("/ui/projects/demo", {"view": "settings"}),
    ):
        resp = app.dispatch("HEAD", path, query=query)
        assert resp.status == 200
        assert resp.content_type == "text/html; charset=utf-8"
        assert resp.headers.get("Cache-Control") == "no-store"
        assert "Content-Security-Policy" in resp.headers
        assert resp.raw_bytes == b""

    for query in ({}, {"view": "settings"}):
        missing = app.dispatch("HEAD", "/ui/projects/unknown", query=query)
        assert missing.status == 404
        assert missing.content_type == "text/html; charset=utf-8"
        assert missing.headers.get("Cache-Control") == "no-store"
        assert missing.raw_bytes == b""


def test_head_board_bearer_auth_matrix_and_no_visible_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "full", "token_env": "TOK_FULL", "projects": ["*"], "scopes": ["projects:read", "tasks:read"]},
                {"name": "scoped", "token_env": "TOK_SCOPED", "projects": ["demo"], "scopes": ["projects:read", "tasks:read"]},
                {"name": "proj_only", "token_env": "TOK_PROJ", "projects": ["*"], "scopes": ["projects:read"]},
                {"name": "ghost_proj", "token_env": "TOK_GHOST", "projects": ["ghost"], "scopes": ["projects:read"]},
                {"name": "tasks_only", "token_env": "TOK_TASKS", "projects": ["demo"], "scopes": ["tasks:read"]},
                {"name": "ops_only", "token_env": "TOK_OPS", "projects": ["*"], "scopes": ["operations:read"]},
            ]
        },
        environ={
            "TOK_FULL": "tok-full-0123456789abcdef",
            "TOK_SCOPED": "tok-scoped-0123456789abcd",
            "TOK_PROJ": "tok-proj-0123456789abcdef",
            "TOK_GHOST": "tok-ghost-0123456789abcde",
            "TOK_TASKS": "tok-tasks-0123456789abcde",
            "TOK_OPS": "tok-ops-0123456789abcdef0",
        },
    )
    app = ControlPlaneApp(StateDB(tmp_path / "auth.sqlite3"), auth=auth)

    def _hdr(tok: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tok}"}

    # With no projects registered, projects:read alone matches GET / -> 200
    assert app.dispatch("GET", "/", headers=_hdr("tok-proj-0123456789abcdef")).status == 200
    _forbid_heavy_paths(app, monkeypatch)
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-proj-0123456789abcdef")).status == 200

    app.projects.register(_make_project("demo"))
    app.projects.register(_make_project("other"))

    # Scoped principal with zero visible registered projects matches GET / -> 200 (no tasks:read required)
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-ghost-0123456789abcde")).status == 200
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=_hdr("tok-ghost-0123456789abcde")).status == 403

    # Unauthenticated -> 401
    assert app.dispatch("HEAD", "/").status == 401
    assert app.dispatch("HEAD", "/ui/projects/demo").status == 401
    # Missing projects:read -> 403
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-ops-0123456789abcdef0")).status == 403
    # Has projects:read + visible project, missing tasks:read -> 403
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-proj-0123456789abcdef")).status == 403
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=_hdr("tok-proj-0123456789abcdef")).status == 403
    # Has tasks:read only -> 403 on board, 200 on settings view
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=_hdr("tok-tasks-0123456789abcde")).status == 403
    assert app.dispatch(
        "HEAD", "/ui/projects/demo", headers=_hdr("tok-tasks-0123456789abcde"), query={"view": "settings"}
    ).status == 200
    # Scoped principal -> 200 on allowed project, 403 on disallowed project
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-scoped-0123456789abcd")).status == 200
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=_hdr("tok-scoped-0123456789abcd")).status == 200
    assert app.dispatch("HEAD", "/ui/projects/other", headers=_hdr("tok-scoped-0123456789abcd")).status == 403
    # Full principal -> 200 on existing, 404 on unknown
    assert app.dispatch("HEAD", "/", headers=_hdr("tok-full-0123456789abcdef")).status == 200
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=_hdr("tok-full-0123456789abcdef")).status == 200
    assert app.dispatch("HEAD", "/ui/projects/missing", headers=_hdr("tok-full-0123456789abcdef")).status == 404


def test_head_board_trusted_proxy_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy_cfg = TrustedProxyConfig.from_dict(
        {
            "enabled": True,
            "origin": "https://board.example.test:8443",
            "portal_url": "https://board.example.test/",
            "allowed_users": ["alice@example.com"],
        }
    )
    app = ControlPlaneApp(StateDB(tmp_path / "proxy.sqlite3"), proxy_access=proxy_cfg)
    app.projects.register(_make_project("demo"))
    good_headers = {"Host": "board.example.test:8443", "X-Forwarded-User": "alice@example.com"}

    _forbid_heavy_paths(app, monkeypatch)

    for bad_hdrs, peer in (
        ({"Host": "evil.example.test:8443", "X-Forwarded-User": "alice@example.com"}, "127.0.0.1"),
        ({"Host": "board.example.test:8443"}, "127.0.0.1"),
        ({"Host": "board.example.test:8443", "X-Forwarded-User": "tag:probe"}, "127.0.0.1"),
        ({"Host": "board.example.test:8443", "X-Forwarded-User": "mallory@example.com"}, "127.0.0.1"),
        (good_headers, "10.0.0.5"),
    ):
        r = app.dispatch("HEAD", "/", headers=bad_hdrs, client_host=peer)
        assert r.status == 403
        assert r.content_type == "text/html; charset=utf-8"
        assert r.raw_bytes == b""

    assert app.dispatch("HEAD", "/", headers=good_headers, client_host="127.0.0.1").status == 200
    assert app.dispatch("HEAD", "/ui/projects/demo", headers=good_headers, client_host="127.0.0.1").status == 200
    assert app.dispatch("HEAD", "/ui/projects/missing", headers=good_headers, client_host="127.0.0.1").status == 404


def test_head_probe_e2e_over_dcp_http_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "http.sqlite3"))
    app.projects.register(_make_project("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="HTTP E2E task", priority=10))

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        _forbid_heavy_paths(app, monkeypatch)

        # Placeholder-empty HEAD responses omit Content-Length (RFC 9110 §8.6)
        for path, hdrs, expected_status in (
            ("/", {"Accept-Encoding": "gzip"}, 200),
            ("/ui/projects/demo", {"Accept-Encoding": "gzip"}, 200),
            ("/ui/projects/missing", {"Accept-Encoding": "gzip"}, 404),
            ("/", {"Host": "evil.example:8780"}, 403),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("HEAD", path, headers=hdrs)
                resp = conn.getresponse()
                assert resp.status == expected_status
                assert resp.getheader("Content-Type") == "text/html; charset=utf-8"
                assert resp.getheader("Cache-Control") == "no-store"
                assert resp.getheader("Content-Length") is None
                assert resp.getheader("Content-Encoding") is None
                assert resp.read() == b""
            finally:
                conn.close()

        # Non-empty HEAD responses (e.g. /health) retain exact Content-Length
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("HEAD", "/health")
            health_resp = conn.getresponse()
            assert health_resp.status == 200
            assert int(health_resp.getheader("Content-Length") or "0") > 0
            assert health_resp.read() == b""
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
