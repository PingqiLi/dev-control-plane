"""Operator-only UI delivery. No DCP configuration, project or operation mutations."""
from __future__ import annotations

import argparse
from base64 import b64decode
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import importlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile

from .ui_protocol import ASSET_NAMES, PROTOCOL, RPCError
from .ui_transport import call, private_root, read_active, release_id, serve, socket_path

MAX_BYTES = 16 * 1024 * 1024


def _sources(source, *, building=False):
    if source.is_symlink() or not source.is_dir():
        raise RPCError("expected UI source directory")
    remaining = MAX_BYTES
    files = {}
    for path in source.rglob("*"):
        name = path.relative_to(source)
        if path.is_symlink():
            raise RPCError("links are not UI files")
        if building and ("__pycache__" in name.parts or name.name == ".DS_Store"):
            continue
        if path.is_dir() and name.as_posix() in ("assets", "assets/modules"):
            continue
        module = name.parent == Path(".") and name.suffix == ".py" and name.stem.isidentifier()
        asset = name.parent.as_posix() in ("assets", "assets/modules") and name.suffix in (".js", ".css", ".png")
        if not (module or asset or name.as_posix() == "assets/__init__.py") or not path.is_file():
            raise RPCError(f"unexpected UI file: {name}")
        if len(files) >= 512 or path.stat().st_size > remaining:
            raise RPCError("UI bundle exceeds limits")
        with path.open("rb") as stream:
            content = stream.read(remaining + 1)
        remaining -= len(content)
        if remaining < 0:
            raise RPCError("UI bundle exceeds limits")
        files[name.as_posix()] = content
    if not {"__init__.py", "renderer.py", "assets/__init__.py"} <= files.keys():
        raise RPCError("incomplete UI package")
    return files


def _manifest(files):
    index = {name: sha256(content).hexdigest() for name, content in files.items()}
    return json.dumps({"protocol": PROTOCOL, "files": index}, sort_keys=True).encode()


def _write_files(target, files):
    for name, content in files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def build(source, output):
    files = _sources(source, building=True)
    manifest = _manifest(files)
    output.mkdir(mode=0o700)
    _write_files(output / "ui", files)
    (output / "bundle.json").write_bytes(manifest)
    return sha256(manifest).hexdigest()


def verify(bundle, release):
    private_root(bundle)
    path = bundle / "bundle.json"
    if path.is_symlink() or not path.is_file() or set(bundle.iterdir()) != {path, bundle / "ui"}:
        raise RPCError("unexpected UI bundle layout")
    files = _sources(bundle / "ui")
    manifest = _manifest(files)
    if (sha256(manifest).hexdigest() != release_id(release) or path.stat().st_size != len(manifest)
            or path.read_bytes() != manifest):
        raise RPCError("UI bundle digest or protocol mismatch")
    return files


@contextmanager
def _lock(root, name):
    private_root(root)
    with (root / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def run_renderer(root, bundle, release):
    """Import an exact verified snapshot only in the dedicated foreground process."""
    path = socket_path(root, release)
    with _lock(root, path.stem), tempfile.TemporaryDirectory() as tmp:
        package = Path(tmp) / "ui"
        _write_files(package, verify(bundle, release))
        name = "dcp.server._standalone_ui"
        spec = importlib.util.spec_from_file_location(name, package / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        render = importlib.import_module(name + ".renderer").render
        if path.exists() and stat.S_ISSOCK(path.lstat().st_mode):
            path.unlink()  # Per-release lock excludes a live owner after a supervisor restart.
        def stop(signum, frame):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stop)
        serve(path, release, render)


def probe(root, release):
    path = socket_path(root, release)
    info = call(path, release, "info", {})
    if (not isinstance(info, dict) or info.get("protocol") != PROTOCOL
            or not isinstance(info.get("assets"), dict) or info["assets"].keys() != ASSET_NAMES):
        raise RPCError("incompatible UI renderer")
    project = {"project_id": "ui-probe", "config": {}}
    snapshot = dict(active_project=project, tasks=[], progress=None, ready_next_ids=[], operations=[])
    live = call(path, release, "live", snapshot)
    if not isinstance(live, dict) or live.get("project_id") != project["project_id"]:
        raise RPCError("UI live probe failed")
    page = call(path, release, "board", dict(snapshot, projects=[project], health={}))
    if not isinstance(page, str) or not page.startswith("<!DOCTYPE html>"):
        raise RPCError("UI page probe failed")
    assets = {}
    for name, version in info["assets"].items():
        response = call(path, release, "asset", {"name": name})
        if not isinstance(response, dict) or not isinstance(response.get("data"), str):
            raise RPCError("missing UI asset")
        raw = b64decode(response["data"], validate=True)
        if not raw or version != sha256(raw).hexdigest()[:16] or response.get("version") != version:
            raise RPCError("UI asset digest mismatch")
        if name in ("app.js", "app.css") and f"/ui/assets/{name}?v={version}" not in page:
            raise RPCError("UI page references a different release")
        assets[name] = raw
    return assets


def _atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def switch(root, expected, *, release=None, rollback=False):
    """Only the pointer is authoritative. A failed probe never changes it."""
    with _lock(root, "publish"):
        current = read_active(root)
        if expected != current["current"]:
            raise RPCError("active UI changed, refresh status")
        target = current["previous"] if rollback else release_id(release)
        if target == expected:
            raise RPCError("no UI change")
        if target is not None:
            assets = probe(root, target)
            cache = root / target
            cache.mkdir(mode=0o700, exist_ok=True)
            private_root(cache)
            for name, data in assets.items():
                _atomic_write(cache / name, data)
            versions = {name: sha256(data).hexdigest() for name, data in assets.items()}
            _atomic_write(cache / "versions.json", json.dumps(versions).encode())
        state = {"current": target, "previous": expected}
        _atomic_write(root / "active.json", json.dumps(state).encode())
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("build")
    create.add_argument("--source", type=Path, default=Path(__file__).with_name("ui"))
    create.add_argument("--output", type=Path, required=True)
    for action in ("serve", "verify", "probe", "activate", "rollback", "status"):
        cmd = commands.add_parser(action)
        if action != "verify":
            cmd.add_argument("--root", type=Path, required=True)
        if action in ("serve", "verify"):
            cmd.add_argument("--bundle", type=Path, required=True)
        if action not in ("status", "rollback"):
            cmd.add_argument("--release", required=True)
        if action in ("activate", "rollback"):
            cmd.add_argument("--expected", required=True, help="current SHA-256, or none for built-in")
    args = parser.parse_args()
    try:
        if args.action == "build":
            print(build(args.source, args.output))
        elif args.action == "serve":
            run_renderer(args.root, args.bundle, args.release)
        elif args.action == "verify":
            verify(args.bundle, args.release)
            print(args.release)
        elif args.action == "status":
            print(json.dumps(read_active(args.root)))
        elif args.action == "probe":
            probe(args.root, args.release)
            print(args.release)
        else:
            expected = None if args.expected == "none" else release_id(args.expected)
            print(json.dumps(switch(args.root, expected, release=getattr(args, "release", None),
                                    rollback=args.action == "rollback")))
    except (OSError, RPCError, ValueError, ImportError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
