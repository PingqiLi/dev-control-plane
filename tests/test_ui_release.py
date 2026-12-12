"""Real private UI workers, isolated from any running DCP instance."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from dcp.server.ui_protocol import RPCError
from dcp.server.ui_release import build, probe, switch, verify
from dcp.server.ui_transport import call, read_active, socket_path

SRC = Path(__file__).resolve().parents[1] / "src"
UI = SRC / "dcp/server/ui"


@contextmanager
def worker(root, label, *, broken=False):
    source = root / ("source-" + label)
    shutil.copytree(UI, source, ignore=shutil.ignore_patterns("__pycache__"))
    with (source / "assets/app.css").open("a") as f:
        f.write(f"\n/* release {label} */")
    with (source / "renderer.py").open("a") as f:
        f.write("""
_original = render
def render(method, data):
    result = _original(method, data)
    if method == "live":
        result["ui_test"] = %r
    if isinstance(result, str):
        return result + %r
    return result
""" % (label, "<!-- release " + label + " -->"))
        if broken:
            f.write("\ndef render(method, data): return None\n")
    bundle = root / ("bundle-" + label)
    digest = build(source, bundle)
    sock = socket_path(root, digest)
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "dcp.server.ui_release", "serve", "--root", str(root),
         "--bundle", str(bundle), "--release", digest], cwd=root,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(SRC)},
    ) as proc:
        try:
            for _ in range(300):
                if proc.poll() is not None:
                    pytest.fail(f"UI worker exited {proc.returncode}")
                if sock.is_socket():
                    break
                time.sleep(.025)
            assert sock.is_socket()
            yield digest
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_only_ui_sources_and_verified_contents(tmp_path):
    bundle = tmp_path / "bundle"
    digest = build(UI, bundle)
    assert digest == build(UI, tmp_path / "second")
    files = verify(bundle, digest)
    assert "renderer.py" in files and "assets/modules/compound_modal.js" in files
    assert all("__pycache__" not in name for name in files)
    with pytest.raises(FileExistsError):
        build(UI, bundle)
    with pytest.raises(RPCError):
        verify(bundle, "0"*64)
    (bundle / "ui/assets/app.js").write_text("tampering")
    with pytest.raises(RPCError):
        verify(bundle, digest)
    extra = bundle / "ui/ops.toml"
    extra.touch()
    with pytest.raises(RPCError, match="unexpected"):
        build(bundle / "ui", tmp_path / "bad")
    extra.unlink()
    extra.symlink_to(UI / "common.py")
    with pytest.raises(RPCError, match="links"):
        verify(bundle, digest)


def test_invalid_protocol_permissions_and_pointer(tmp_path):
    bundle = tmp_path / "bundle"
    digest = build(UI, bundle)
    path = bundle / "bundle.json"
    change = json.loads(path.read_bytes())
    path.write_text(json.dumps({**change, "protocol": 999}, sort_keys=True))
    with pytest.raises(RPCError, match="mismatch"):
        verify(bundle, digest)
    bundle.chmod(0o755)
    with pytest.raises(RPCError, match="private"):
        verify(bundle, digest)
    (tmp_path / "active.json").write_text('{"current": "../unsafe", "previous": null}')
    with pytest.raises(RPCError):
        read_active(tmp_path)


def test_activate_probe_stale_publish_and_rollback():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        with worker(root, "A") as a, worker(root, "B") as b, worker(root, "bad", broken=True) as bad:
            assert read_active(root)["current"] is None
            assert switch(root, None, release=a)["current"] == a
            with pytest.raises(RPCError, match="changed"):
                switch(root, None, release=b)
            with pytest.raises(RPCError, match="incompatible"):
                switch(root, a, release=bad)
            with pytest.raises(RPCError):
                switch(root, a, release="0"*64)
            assert read_active(root)["current"] == a
            assert switch(root, a, release=b) == {"current": b, "previous": a}
            assert (root / a / "app.css").read_bytes() == probe(root, a)["app.css"]
            assert (root / b / "app.css").read_bytes().endswith(b"release B */")
            assert "release B" in call(socket_path(root, b), b, "error",
                                       dict(status=404, title="Error", message="test"))
            assert switch(root, b, rollback=True)["current"] == a
            with pytest.raises(RPCError):
                switch(root, b, rollback=True)


def test_first_release_can_revert_to_builtin_even_after_worker_exit():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        with worker(root, "A") as a:
            switch(root, None, release=a)
        assert not socket_path(root, a).exists()
        assert switch(root, a, rollback=True) == {"current": None, "previous": a}
