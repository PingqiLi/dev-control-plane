"""Private renderer protocol, independent of any registered DCP instance."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import pytest

from dcp.server.ui_protocol import PROTOCOL, RPCError, request_for
from dcp.server.ui_transport import call


@contextmanager
def renderer():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = Path(tmp) / "test.sock"
        code = """
import sys
from pathlib import Path
from dcp.server.ui_transport import serve
from dcp.server.ui.renderer import render
serve(Path(sys.argv[1]), 'test', render)
"""
        with subprocess.Popen([sys.executable, "-c", code, str(path)], cwd=tmp,
                              env={"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(__file__).resolve().parents[1]/"src")}) as proc:
            try:
                for _ in range(200):
                    if path.exists() or proc.poll() is not None:
                        break
                    time.sleep(.025)
                assert path.is_socket()
                yield path
                assert list(Path(tmp).iterdir()) == [path]
            finally:
                proc.terminate()
                proc.wait(timeout=5)


def test_contract_rejects_unknown_or_sensitive_input():
    with pytest.raises(RPCError):
        request_for("run_task", {})
    with pytest.raises(RPCError):
        request_for("board", {"headers": {"Authorization": "do not send"}})
    packet = request_for("board", {"tasks": [{"claim_token": "private", "title": "safe",
        "context": {"payload": {"access_token": "private", "secret": "private"}}}],
        "active_project": {"config": {"verify": {"repo_path": "private", "commands": [
            {"name": "lint", "cmd": ["pytest", "private"], "env": {"KEY": "private"}}]}}},
        "ready_next_ids": {"A", "B"}})
    assert "private" not in json.dumps(packet)
    assert packet["data"]["tasks"][0]["title"] == "safe"
    assert packet["data"]["ready_next_ids"] == ["A", "B"]


def test_private_process_and_concurrent_rendering():
    with renderer() as path:
        assert call(path, "test", "info", {})["protocol"] == PROTOCOL
        def page(i):
            return call(path, "test", "error", dict(status=404, title="Missing", message=f"<task-{i}>"))
        with ThreadPoolExecutor(4) as pool:
            for i, markup in enumerate(pool.map(page, range(12))):
                assert f"&lt;task-{i}&gt;" in markup and "<task-" not in markup
        for method, args in [("asset", {"name": "../private"}), ("board", {})]:
            with pytest.raises(RPCError):
                call(path, "test", method, args)
        with pytest.raises(RPCError):
            call(path, "other", "info", {})
        assert call(path, "test", "board", dict(projects=[], active_project=None, tasks=[], progress=None,
                    ready_next_ids=set(), operations=[], health={})).startswith("<!DOCTYPE html>")
        assert call(path, "test", "asset", {"name": "app.css"})["version"]
        assert not list(path.parent.glob("*.sqlite*"))


def test_bad_frames_and_deadlines(monkeypatch):
    from dcp.server import ui_transport as wire
    client, peer = socket.socketpair()
    with client, peer:
        with pytest.raises(TimeoutError):
            wire.receive(peer, time.monotonic()+.05)
        client.sendall(b"\xff"*4)
        with pytest.raises(RPCError):
            wire.receive(peer, time.monotonic()+2)
    monkeypatch.setattr(wire, "MAX_FRAME", 12)
    with pytest.raises(RPCError):
        wire.encode({"message": "oversized"})


def test_incompatible_protocol_and_world_readable_socket_parent():
    from dcp.server.ui_transport import encode, receive
    client, peer = socket.socketpair()
    with client, peer:
        client.sendall(encode({"protocol": PROTOCOL + 1, "method": "info", "data": {}}))
        with pytest.raises(RPCError, match="incompatible"):
            receive(peer, time.monotonic()+1)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        with pytest.raises(RPCError, match="private"):
            call(root / "test.sock", "test", "info", {})


def test_wire_contract_matches_declared_render_parameters():
    import inspect
    from dcp.server.ui_protocol import FIELDS
    from dcp.server.ui.renderer import _RENDER, render_task_details_html

    for name in ("board", "live", "settings", "system", "error", "compound", "asset"):
        assert FIELDS[name] == set(inspect.signature(_RENDER[name]).parameters)
    assert FIELDS["detail"] == (set(inspect.signature(render_task_details_html).parameters)
                                - {"navigation"}) | {"tasks_by_id", "goal_catalog"}
