"""Online control-plane snapshots and verified, offline directory restores."""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from .version import __version__

from .cas import ContentStore
from .db import APPLICATION_ID, SCHEMA_VERSION, StateDB
from .errors import ConflictError, ValidationError
from .projects import ProjectRegistry, project_repo_targets
from .schema import check_sha256
from .storage_roots import snapshot_roots


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_tree(root):
    for directory, _, files in os.walk(root, topdown=False):
        for name in files:
            _sync(Path(directory) / name)
        _sync(directory)


def _snapshot(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True))


def _git_metadata(project):
    targets = project_repo_targets(project)
    if not targets:
        return None
    repo = next((path for path, _ in targets if path.is_dir()), targets[0][0])

    def unavailable(reason):
        logging.getLogger(__name__).warning("Git metadata unavailable for %s: %s", repo, reason)
        return {"repository": str(repo), "available": False, "error": reason}

    if not repo.is_dir():
        return unavailable("repository directory not found")
    try:
        proc = subprocess.run(["git", "-C", str(repo), "show-ref", "--head"], capture_output=True,
                              timeout=30, text=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if project.state != "active" or not repo.is_dir():
            return unavailable(str(exc))
        raise
    if proc.returncode and (proc.returncode != 1 or proc.stderr.strip()):
        reason = proc.stderr.strip() or f"git show-ref exited with {proc.returncode}"
        if project.state != "active" or not ((repo / ".git").exists() or (repo / "HEAD").is_file()):
            return unavailable(reason)
        raise ValidationError(f"cannot snapshot Git refs in {repo}: {reason}")
    refs = {}
    for line in proc.stdout.splitlines():
        oid, ref = line.split(" ", 1)
        refs[ref] = oid
    return {"repository": str(repo), "available": True, "observed_at": time.time(), "head_sha": refs.pop("HEAD", None), "refs": refs}


def _copy_object(source, dest, digest):
    target = dest._path_for(digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    dest.get_bytes(digest)
    return _hash(target)


def _validate_state(path, cas):
    with _snapshot(path) as conn:
        if (conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or StateDB._schema_version(conn) != SCHEMA_VERSION):
            raise ValidationError("incompatible state.sqlite3")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValidationError("SQLite integrity check failed")
        return snapshot_roots(conn, cas, verify_documents=True)


def backup(db: StateDB, target: Path):
    target = Path(target).absolute()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ConflictError("backup destination must be new or empty")
    if target.resolve().is_relative_to(db.cas.root.resolve()):
        raise ValidationError("backup destination overlaps the content store")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=target.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir(mode=0o700)
        cas = ContentStore(stage / "cas")
        state = stage / "state.sqlite3"
        with db.cas.gc_boundary():
            with db.read() as source, closing(sqlite3.connect(state)) as dest:
                # Freeze the WAL read view while no pin-before-put writer is
                # between registering a pin and publishing its object.
                with db.cas.publication_boundary(snapshot=True):
                    source.execute("BEGIN")
                    source.execute("SELECT value FROM meta LIMIT 1").fetchone()
                source.backup(dest, pages=256)
                dest.execute("PRAGMA journal_mode=DELETE")
            with _snapshot(state) as conn:
                conn.row_factory = sqlite3.Row
                projects = [ProjectRegistry._row_to_project(row) for row in
                            conn.execute("SELECT * FROM projects ORDER BY project_id")]
            roots = _validate_state(state, db.cas)
            objects = {}
            for digest in sorted(roots):
                source = db.cas._path_for(digest)
                objects[digest] = _copy_object(source, cas, digest)
        manifest = {"schema_version": SCHEMA_VERSION, "dcp_version": __version__,
                    "created_at": time.time(), "state_sha256": _hash(state), "objects": objects,
                    "projects": [{"project_id": p.spec.project_id, "git": _git_metadata(p)} for p in projects]}
        meta = stage / "manifest.json"
        meta.write_text(json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8")
        _sync_tree(stage)
        marker = stage / "COMPLETE"
        marker.write_text(_hash(meta) + "\n", encoding="ascii")
        _sync(marker)
        _sync(stage)
        os.replace(stage, target)
        _sync(target.parent)
    return manifest


def _exchange(left, right):
    """Atomically exchange two directory names on supported local executor platforms."""
    libc = ctypes.CDLL(None, use_errno=True)
    paths = os.fsencode(left), os.fsencode(right)
    if sys.platform == "darwin":
        result = libc.renamex_np(*paths, 2)  # RENAME_SWAP
    else:
        result = libc.renameat2(-100, paths[0], -100, paths[1], 2)  # RENAME_EXCHANGE
    if result:
        raise OSError(ctypes.get_errno(), "could not atomically exchange restore directories")


_STATE_FILES = {"state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal", "state.cas"}


def _preserve_other_entries(target, stage):
    """An offline restore replaces only the database and CAS. Link other files
    into the replacement directory so an atomic exchange preserves their bytes.
    """
    for entry in target.iterdir():
        if entry.name in _STATE_FILES:
            continue
        dest = stage / entry.name
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, dest, symlinks=True, copy_function=os.link)
            for directory, _, _ in os.walk(dest, topdown=False):
                _sync(directory)
        else:
            os.link(entry, dest, follow_symlinks=False)
    _sync(stage)


def restore(source: Path, target: Path, *, force: bool = False):
    source, target = Path(source).resolve(), Path(target).absolute()
    if target.is_symlink() or target.resolve().is_relative_to(source) or source.is_relative_to(target.resolve()):
        raise ValidationError("backup and restore directories must be disjoint")
    meta = (source / "manifest.json").read_bytes()
    if (source / "COMPLETE").read_text().strip() != hashlib.sha256(meta).hexdigest():
        raise ValidationError("backup completion marker does not match manifest")
    manifest = json.loads(meta)
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION
            or not isinstance(manifest.get("objects"), dict)):
        raise ValidationError("incompatible backup manifest")
    if target.exists() and (not target.is_dir() or (not force and any(target.iterdir()))):
        raise ConflictError("restore destination must be new or empty (or use --force)")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=target.parent) as tmp:
        stage = Path(tmp) / "restored"
        stage.mkdir(mode=0o700)
        cas = ContentStore(stage / "cas")
        state = stage / "state.sqlite3"
        shutil.copyfile(source / "state.sqlite3", state)
        if _hash(state) != manifest["state_sha256"]:
            raise ValidationError("SQLite snapshot checksum mismatch")
        for digest, checksum in manifest["objects"].items():
            check_sha256(digest, "manifest object")
            relpath = cas._path_for(digest).relative_to(stage)
            if _copy_object(source / relpath, cas, digest) != checksum:
                raise ValidationError(f"CAS file checksum mismatch: {digest}")
        if _validate_state(state, cas) != set(manifest["objects"]):
            raise ValidationError("manifest object inventory differs from SQLite references")
        restored_cas = ContentStore.database_root(state)
        cas.root.rename(restored_cas)
        (restored_cas / ".legacy-imported").touch()
        # The transport file is standalone. Reinstate the live database's WAL
        # mode before publication, including for an already-current schema.
        with closing(sqlite3.connect(state)) as conn:
            if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValidationError("could not enable WAL on restored database")
        _sync_tree(stage)
        if target.exists() and force:
            _preserve_other_entries(target, stage)
            _exchange(stage, target)
        else:
            os.replace(stage, target)
        _sync(target.parent)
    return manifest
