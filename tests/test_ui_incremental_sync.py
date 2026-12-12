"""Request-level regressions for project revisions, public assets, and deferred panels."""
import hashlib
import io
import re
import time
from unittest.mock import Mock

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.http import create_http_server
from dcp.server.ui import ASSETS, asset_url
from dcp.server.ui_revision import install_board_revisions


@pytest.fixture
def app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    for pid in ("alpha", "beta"):
        app.projects.register(ProjectSpec.from_dict({"project": {"id": pid}}))
    yield app
    app.db.close()


def test_500_task_unchanged_version_cost(app, record_property):
    path = "/ui/api/projects/alpha/board-version"
    with app.db.write() as conn:
        conn.executemany(
            "INSERT INTO tasks(project_id,task_id,title,state,created_at,updated_at) VALUES('alpha',?,?,'ready',0,0)",
            [(f"T-{i}", f"Task {i}") for i in range(500)],
        )
    statements = []
    rounds = 100
    with app.db.read() as conn:
        conn.set_trace_callback(statements.append)
        try:
            start = time.perf_counter()
            revisions = {app.dispatch("GET", path).body["revision"] for _ in range(rounds)}
            elapsed = time.perf_counter() - start
        finally:
            conn.set_trace_callback(None)
        assert len(revisions) == 1
        assert len(statements) == rounds and len(set(statements)) == 1
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statements[0])]
        assert any("SEARCH p USING" in step and "project_id=?" in step for step in plan)
        assert any("SEARCH kv_state USING INDEX" in step and "project_id=? AND namespace=? AND key=?" in step for step in plan)
        assert not any("SCAN " in step for step in plan)
    record_property("microseconds_per_probe", elapsed * 1_000_000 / rounds)
    print(f"500 tasks, {rounds} probes, {len(statements)} indexed reads, {elapsed * 1000:.2f} ms total")
    assert elapsed < 2  # generous CI ceiling; the query count and plan are the complexity guard


def test_revision_tracks_transactions_across_writers_and_projects(app):
    rev = app._compute_board_revision
    other = rev("beta")
    with StateDB(app.db.path).write() as conn:
        for event in ("INSERT", "UPDATE", "DELETE"):
            before = conn.execute("SELECT version FROM kv_state WHERE project_id='alpha' AND namespace='ui'").fetchone()[0]
            if event == "INSERT":
                conn.execute("INSERT INTO tasks(project_id,task_id,title,state,created_at,updated_at) "
                             "VALUES('alpha','T-1','first','ready',0,0)")
            elif event == "UPDATE":
                conn.execute("UPDATE tasks SET title='second' WHERE project_id='alpha' AND task_id='T-1'")
            else:
                conn.execute("DELETE FROM tasks WHERE project_id='alpha' AND task_id='T-1'")
            assert conn.execute("SELECT version FROM kv_state WHERE project_id='alpha' AND namespace='ui'").fetchone()[0] > before
    for namespace, key in (("acceptance_review", "requested"), ("compound", "current"), ("patrol", "health")):
        before = rev("alpha")
        app.db.kv_cas_put("alpha", namespace, key, {"changed": 1})
        assert rev("alpha") > before
    before = rev("alpha")
    with pytest.raises(RuntimeError), app.db.write() as conn:
        conn.execute("DELETE FROM kv_state WHERE project_id='alpha' AND namespace='compound'")
        raise RuntimeError("rollback")
    assert rev("alpha") == before and rev("beta") == other
    with app.db.read() as conn:
        conn.execute("PRAGMA query_only=ON")
        try:
            install_board_revisions(app.db)
            assert rev("alpha") == before
        finally:
            conn.execute("PRAGMA query_only=OFF")


def test_hashed_assets_over_http_and_lazy_panel(app, monkeypatch):
    monkeypatch.setattr("dcp.server.http.DCPHTTPServer", lambda address, handler: handler)
    handler = create_http_server(app)

    def request(path, *, method="GET", extra=""):
        conn = Mock()
        conn.makefile.return_value = io.BytesIO(
            f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n{extra}Connection: close\r\n\r\n".encode()
        )
        stream = io.BytesIO()
        conn.sendall.side_effect = stream.write
        handler(conn, ("127.0.0.1", 1234), Mock())
        headers, body = stream.getvalue().split(b"\r\n\r\n", 1)
        return headers.decode(), body

    build = Mock(wraps=app._ui_compound_overview)
    monkeypatch.setattr(app, "_ui_compound_overview", build)
    for query in ("", "?layout=list", "?layout=dag", "?view=compound"):
        headers, page = request("/ui/projects/alpha" + query)
        assert "Cache-Control: no-store" in headers
        assert re.findall(rb'<script src="([^"]+)"', page) == [asset_url(name).encode() for name in ("theme.js", "app.js")]
        assert asset_url("app.css").encode() in page and b"dag.js" not in page
        assert b'data-compound-scope-panel="project"' not in page
    build.assert_not_called()
    headers, body = request("/ui/api/compound/overview?active_pid=alpha")
    assert "Cache-Control: no-store" in headers and b"data-compound-scope-panel" in body
    build.assert_called_once()
    for name, asset in ASSETS.items():
        url = asset_url(name)
        headers, body = request(url)
        assert hashlib.sha256(body).hexdigest().startswith(url.split("?v=")[1])
        assert headers.count("Cache-Control:") == 1
        cache = "Cache-Control: public, max-age=31536000, immutable"
        assert cache in headers and f'ETag: W/"{asset.version}"' in headers
        for method in ("GET", "HEAD"):
            headers, body = request(url, method=method, extra=f'If-None-Match: "{asset.version}"\r\n')
            assert headers.startswith("HTTP/1.1 304") and cache in headers and not body
        headers, _ = request(url.split("?")[0] + "?v=bad")
        assert "Cache-Control: no-store" in headers
    core = ASSETS["app.js"].data
    assert asset_url("dag.js").encode() in core and asset_url("dag.css").encode() in core
    assert b"function computeGraphModel" not in core and b"function formatElapsedShort" in core


def test_claim_from_detail_uses_browser_identity(app):
    app.tasks.add_task("alpha", TaskSpec("T-1", "claimable"))
    url = "/ui/api/projects/alpha/tasks/T-1"
    assert "认领任务" in app.dispatch("GET", "/ui/projects/alpha").raw_bytes.decode()
    assert "认领任务" in app.dispatch("GET", url + "/detail").body["html"]
    assert app.dispatch("POST", url + "/claim", headers={"Host": "localhost", "Origin": "https://third.test"}).status == 403
    response = app.dispatch("POST", url + "/claim", raw_body=b'{"owner_thread":"someone-else"}')
    assert response.body == {"task_id": "T-1", "state": "claimed"}
    task = app.tasks.get("alpha", "T-1")
    assert task.owner_thread == "local" and task.context["last_owner_harness"] == "human"
    assert app.dispatch("POST", url + "/claim").status == 409


def test_patrol_operation_lifecycle_does_not_invalidate_board(app):
    revision = app._compute_board_revision("alpha")
    with app.db.write() as conn:
        conn.execute("""INSERT INTO operations(project_id, operation_id, aggregate_key, kind, authority_json,
                      state, available_at, created_at, updated_at)
                      VALUES ('alpha', 'op', 'key', 'patrol', '{}', 'queued', 0, 0, 0)""")
        assert app._compute_board_revision("alpha") == revision
        for state in ("running", "succeeded"):
            conn.execute("UPDATE operations SET state=? WHERE operation_id='op'", (state,))
            assert app._compute_board_revision("alpha") == revision
        for kind in ("verify", "patrol"):
            conn.execute("UPDATE operations SET kind=? WHERE operation_id='op'", (kind,))
            updated = app._compute_board_revision("alpha")
            assert updated > revision
            revision = updated
        conn.execute("DELETE FROM operations WHERE operation_id='op'")
        assert app._compute_board_revision("alpha") == revision


def test_readonly_server_observes_other_writer_install_and_advance(tmp_path):
    from dcp.core import ProjectRegistry

    db = StateDB(tmp_path / "old.db")
    ProjectRegistry(db).register(ProjectSpec.from_dict({"project": {"id": "existing"}}))
    with db.read() as conn:
        conn.execute("PRAGMA query_only=ON")
        try:
            readonly = ControlPlaneApp(db)
            url = "/ui/api/projects/existing/board-version"
            assert int(readonly.dispatch("GET", url).body["revision"], 16) == 0
            assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'board_revision_*'").fetchone()
            writer_db = StateDB(db.path)
            try:
                writer = ControlPlaneApp(writer_db)
                initial = writer._compute_board_revision("existing")
                assert int(initial, 16) > 0
                assert readonly.dispatch("GET", url).body["revision"] == initial
                writer.tasks.add_task("existing", TaskSpec("T-1", "new task"))
                updated = readonly.dispatch("GET", url).body["revision"]
                assert updated == writer._compute_board_revision("existing") and updated > initial
            finally:
                writer_db.close()
        finally:
            conn.execute("PRAGMA query_only=OFF")
    app = ControlPlaneApp(db)
    initial = app._compute_board_revision("existing")
    assert ControlPlaneApp(db)._compute_board_revision("existing") == initial
    with db.write() as conn:
        conn.execute("DROP TRIGGER board_revision_tasks_update")
    assert install_board_revisions(db)
    assert app._compute_board_revision("existing") > initial
    db.close()
