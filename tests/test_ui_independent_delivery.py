"""An actual HTTP listener, two UI processes and an ordinary gated Git delivery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import tempfile
import threading

import pytest

from dcp.core import Authenticator
from dcp.server import create_http_server, worker
from dcp.server.ui import ASSETS, UI_SECURITY_HEADERS
from dcp.server.ui_client import UIClient
from dcp.server.ui_release import switch
from test_land_fencing import _git
from test_pre_land_gated_review import gated
from test_pre_land_shadow_review import candidate, run, submit
from test_ui_release import worker as ui_worker

BOARD = "/ui/projects/demo"
API = "/ui/api/projects/demo"
CSS = rb"/ui/assets/app\.css\?v=[0-9a-f]{16}"


@contextmanager
def listener(app):
    with create_http_server(app, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, status=200, *, method="GET", body=None, **headers):
            conn = HTTPConnection(*server.server_address, timeout=8)
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                raw = response.read()
                assert response.status == status, (path, response.status, raw[:160])
                return raw, response.headers
            finally:
                conn.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join(timeout=5)


def check_pages(request, label):
    marker = f"<!-- release {label} -->".encode()
    page, headers = request(BOARD)
    assert marker in page
    assert headers["Content-Security-Policy"] == UI_SECURITY_HEADERS["Content-Security-Policy"]
    assert marker in request(BOARD + "?view=settings")[0]
    assert marker in request("/ui/system")[0]
    assert marker in request("/ui/projects/missing", 404)[0]
    assert marker in request(API + "/tasks/T/detail")[0]
    assert marker in request("/ui/api/compound/overview")[0]
    live = json.loads(request(API + "/live-state")[0])
    assert live["ui_test"] == label and live["project_id"] == "demo"
    assert request(json.loads(request("/app.webmanifest")[0])["icons"][0]["src"])[0]
    css = re.search(CSS, page)[0].decode()
    data, headers = request(css)
    assert data.endswith(f"release {label} */".encode())
    assert "immutable" in headers["Cache-Control"]
    assert request(css, 304, **{"If-None-Match": headers["ETag"]})[0] == b""
    assert request(css, method="HEAD")[0] == b""
    return css


def test_switch_and_rollback_while_same_worker_lands(gated, monkeypatch):
    app, _, bare, _, _, head = gated
    started, resume = threading.Event(), threading.Event()
    pid, epoch, start = os.getpid(), app.db.writer_epoch(), app.started_monotonic
    lease = app.tasks.get("demo", "T").claim_token

    def review(**kwargs):
        started.set()
        assert resume.wait(40)
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        app.ui_renderer = UIClient(root)
        with ui_worker(root, "A") as a, ui_worker(root, "B") as b, listener(app) as request:
            assert b"<!-- release" not in request(BOARD)[0]
            switch(root, None, release=a)
            operation = submit(app, head, task_id="T")
            with ThreadPoolExecutor(1) as pool:
                delivery = pool.submit(run, app, operation)
                try:
                    assert started.wait(15)
                    urls = {}
                    for current, label in [(None, "A"), (a, "B"), (b, "A")]:
                        if current == a:
                            switch(root, a, release=b)
                        elif current == b:
                            switch(root, b, rollback=True)
                        urls[label] = check_pages(request, label)
                        for old, url in urls.items():
                            assert request(url)[0].endswith(f"release {old} */".encode())
                        assert json.loads(request("/health")[0])["writer_epoch"] == epoch
                        assert app.projects.get("demo").state == "active"
                        assert app.tasks.get("demo", "T").claim_token == lease
                        assert app.ops.get("demo", operation["operation_id"]).state == "running"
                        assert os.getpid() == pid and app.started_monotonic == start
                    assert urls["A"] != urls["B"]
                finally:
                    resume.set()
                result = delivery.result(timeout=30)
            assert result.state == "succeeded", result.error
            assert app.tasks.get("demo", "T").state == "done"
            assert _git(bare, "rev-parse", "main^{tree}") == _git(bare, "rev-parse", f"{head}^{{tree}}")


def test_auth_csrf_writes_and_missing_renderer(candidate, monkeypatch):
    app = candidate[0]
    token = "temporary-test-credential"
    app.auth = Authenticator.from_dict({"principals": [
        {"name": "reader", "token_env": "READ", "projects": ["demo"],
         "scopes": ["tasks:read", "projects:read"]},
        {"name": "writer", "token_env": "WRITE", "projects": ["demo"], "scopes": ["tasks:write"]},
    ]}, environ={"READ": token, "WRITE": token + "-writer"})
    auth = {"Authorization": "Bearer " + token}
    post = dict(method="POST", body='{"title":"First","priority":60}', **{"Content-Type": "application/json"})
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, listener(app) as request:
        root = Path(tmp)
        monkeypatch.setenv("DCP_UI_DIR", tmp)
        app.ui_renderer = UIClient.configured()
        with ui_worker(root, "A") as a:
            switch(root, None, release=a)
            request(API + "/live-state", 401)
            request(BOARD, 401)
            request(API + "/tasks", 403, **post, **auth)
            writer = {"Authorization": "Bearer " + token + "-writer"}
            request(API + "/tasks", 403, **post, **writer, Origin="https://invalid.example")
            page = request(BOARD, **auth)[0]
            assert b"<!-- release A -->" in page and token.encode() not in page
            css = re.search(CSS, page)[0].decode()
        assert b"<!-- release" not in request(BOARD, **auth)[0]
        assert b"release A" in request(css)[0]
        request("/ui/assets/app.css?v=unknown", 404)
        request(API + "/tasks", 201, **post, **writer)
        assert len(app.tasks.list_tasks("demo")) == 2
        (root / a / "app.css").write_bytes(b"corrupt")
        request(css, 404)
        (root / "active.json").write_text("invalid")
        assert ASSETS["app.css"].data == request("/ui/assets/app.css")[0]
        assert b"<!DOCTYPE html>" in request(BOARD, **auth)[0]
        assert json.loads(request("/health")[0])["status"] == "ok"


@pytest.mark.parametrize("bad", [None, {}, {"project_id": "other"}, "invalid"])
def test_invalid_renderer_response_falls_back(tmp_path, monkeypatch, bad):
    import dcp.server.ui_client as client
    monkeypatch.setattr(client, "read_active", lambda root: {"current": "a" * 64})
    monkeypatch.setattr(client, "call", lambda *args, **kwargs: bad)
    assert UIClient(tmp_path).render("live", active_project={"project_id": "demo"},
                                     fallback=lambda **kw: "builtin") == "builtin"
