import gc
import io
import json
import sqlite3
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

import pytest

from dcp.core.db import StateDB, is_sqlite_lock_error
from dcp.server.app import ControlPlaneApp
from dcp.server.http import create_http_server


def test_connection_reuse_and_transaction_scopes(tmp_path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    connect = Mock(wraps=db._connect)
    monkeypatch.setattr(db, "_connect", connect)
    statements = []
    with db.read() as first:
        assert db.busy_timeout_ms == first.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        first.set_trace_callback(statements.append)
        first.execute("BEGIN")
    assert not first.in_transaction
    with db.write() as writer:
        writer.execute("INSERT INTO meta VALUES ('test', '1')")
        with db.read() as nested:
            assert nested is writer is first
            assert nested.execute("SELECT value FROM meta WHERE key='test'").fetchone()[0] == "1"
        assert writer.in_transaction
    with db.read() as reader:
        assert reader is first
    connect.assert_called_once_with()
    assert not any(stmt.startswith("PRAGMA") for stmt in statements)

    with db.read() as closed:
        closed.close()
    assert not db._open_conns
    with db.read() as replacement:
        assert replacement is not first
    db.close()
    db.close()
    assert not db._open_conns
    with db.read() as reopened:
        assert reopened is not replacement
    db.close()


def test_concurrent_reads_and_writes_release_connections(tmp_path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    connect = Mock(wraps=db._connect)
    monkeypatch.setattr(db, "_connect", connect)
    workers = 8
    barrier = threading.Barrier(workers)

    def work(_):
        with db.read() as first:
            barrier.wait(timeout=10)
        for _ in range(20):
            with db.write() as conn:
                assert conn is first
                conn.execute("UPDATE meta SET value=value+1 WHERE key='writer_epoch'")
            with db.read() as conn:
                assert conn is first
                assert int(conn.execute("SELECT value FROM meta WHERE key='writer_epoch'").fetchone()[0]) > 1
        return first

    with ThreadPoolExecutor(workers) as pool:
        conns = set(pool.map(work, range(workers)))
        assert len(conns) == connect.call_count == workers
        db.close()
        assert not db._open_conns
        for conn in conns:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                conn.execute("SELECT 1")
    assert db.writer_epoch() == 1 + workers * 20


def test_thread_exit_and_instance_gc_close_connections(tmp_path):
    db = StateDB(tmp_path / "state.db")
    with ThreadPoolExecutor(1) as pool:
        pool.submit(db.writer_epoch).result()
    assert not db._open_conns
    with db.read() as conn:
        pass
    ref = weakref.ref(db)
    del db
    gc.collect()
    assert ref() is None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_close_during_write_preserves_active_transaction(tmp_path):
    db = StateDB(tmp_path / "state.db")
    with db.write() as conn:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(db.close).result(timeout=5)
        with db.read() as nested:
            assert nested is conn
            assert nested.in_transaction
        conn.execute("INSERT INTO meta VALUES ('test', 'ok')")
    assert not db._open_conns
    with db.read() as fresh:
        assert fresh is not conn
        assert fresh.execute("SELECT value FROM meta WHERE key='test'").fetchone()[0] == "ok"


def test_read_retries_connect_only(tmp_path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    conn = db._connect()
    connect = Mock(side_effect=[sqlite3.OperationalError("database BUSY"), conn])
    monkeypatch.setattr(db, "_connect", connect)
    with pytest.raises(sqlite3.OperationalError, match="body locked"):
        with db.read() as reader:
            assert reader is conn
            raise sqlite3.OperationalError("body locked")
    assert connect.call_count == 2
    db.close()


def test_begin_retries_once_and_body_is_rolled_back(tmp_path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    conn = db._connect()
    wrapped = Mock(wraps=conn)
    attempts = []

    def execute(sql):
        if sql == "BEGIN IMMEDIATE":
            attempts.append(sql)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
        return conn.execute(sql)

    wrapped.execute.side_effect = execute
    monkeypatch.setattr(db, "_connect", lambda: wrapped)
    with db.write():
        assert len(attempts) == 2
    with pytest.raises(sqlite3.OperationalError, match="busy in caller"):
        with db.write() as writer:
            writer.execute("INSERT INTO meta VALUES ('rolled-back', '1')")
            raise sqlite3.OperationalError("busy in caller")
    assert len(attempts) == 3
    assert conn.execute("SELECT * FROM meta WHERE key='rolled-back'").fetchone() is None
    db.close()


@pytest.mark.parametrize("statement", ["COMMIT", "ROLLBACK"])
def test_failed_transaction_cleanup_discards_connection(tmp_path, monkeypatch, statement):
    db = StateDB(tmp_path / "state.db")
    conn = db._connect()
    wrapped = Mock(wraps=conn)

    def execute(sql):
        if sql == statement:
            raise sqlite3.OperationalError("cleanup failure")
        return conn.execute(sql)

    wrapped.execute.side_effect = execute
    with monkeypatch.context() as patch:
        patch.setattr(db, "_connect", lambda: wrapped)
        error = sqlite3.OperationalError if statement == "COMMIT" else ValueError
        with pytest.raises(error, match="cleanup failure" if statement == "COMMIT" else "caller failure"):
            with db.write():
                if statement == "ROLLBACK":
                    raise ValueError("caller failure")
    assert not db._open_conns
    with db.write() as fresh:
        assert fresh is not wrapped
    db.close()


def test_persistent_external_lock_returns_503(tmp_path, monkeypatch, caplog):
    db = StateDB(tmp_path / "state.db", busy_timeout_ms=5)
    app = ControlPlaneApp(db)
    monkeypatch.setattr("dcp.server.http.DCPHTTPServer", lambda address, handler: handler)
    handler = create_http_server(app)

    def request():
        connection = Mock()
        connection.makefile.return_value = io.BytesIO(
            b"POST /v1/maintenance/prune HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        )
        output = io.BytesIO()
        connection.sendall.side_effect = output.write
        handler(connection, ("127.0.0.1", 12345), Mock())
        headers, body = output.getvalue().split(b"\r\n\r\n", 1)
        return headers.split(b"\r\n"), json.loads(body)

    with closing(sqlite3.connect(db.path)) as external:
        external.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as caught:
            with db.write():
                pytest.fail("entered transaction while another writer held the lock")
        assert is_sqlite_lock_error(caught.value)
        headers, body = request()
    assert headers[0] == b"HTTP/1.1 503 Service Unavailable"
    assert b"Retry-After: 2" in headers
    assert body == {"error": "database_busy", "message": "database temporarily busy; retry shortly"}
    assert any(r.levelname == "WARNING" and r.exc_info is None for r in caplog.records)
    for _ in range(2):
        assert request()[0][0] == b"HTTP/1.1 200 OK"

    def broken(**kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "prune_terminal", broken)
    headers, body = request()
    assert headers[0] == b"HTTP/1.1 500 Internal Server Error"
    assert body == {"error": "internal_error", "message": "OperationalError"}

    monkeypatch.setattr(db, "prune_terminal", Mock(side_effect=sqlite3.OperationalError("SQLITE_BUSY")))
    headers, body = request()
    assert headers[0] == b"HTTP/1.1 503 Service Unavailable"
    assert b"Retry-After: 2" in headers
    assert body["error"] == "database_busy"
