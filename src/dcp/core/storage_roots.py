"""CAS ownership in one SQLite snapshot, shared by collection and backup."""
from __future__ import annotations

import errno
import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import NotFoundError, ValidationError
from .schema import loads_strict_json

_DIGEST = re.compile("[0-9a-f]{64}")
_TEXT = {
    "stdout_cas_sha256",
    "stderr_cas_sha256",
    "test_events_cas_sha256",
    "description_cas_sha256",
    "issue_body_cas_sha256",
}
_RUNNER_LOCAL = {"stdout_cas_sha256", "stderr_cas_sha256", "test_events_cas_sha256", "evidence_cas_sha256"}


# Only document expansions are shared. Each mark reads the current SQLite roots.
_sweep_refs = ContextVar("sweep_document_refs", default=None)
_LOG = logging.getLogger(__name__)


@contextmanager
def cache_sweep_document_refs():
    token = _sweep_refs.set(({}, {}))
    try:
        yield
    finally:
        _sweep_refs.reset(token)


def _object_version(cas, digest):
    """A missing or broken object can be repaired between two marks."""
    try:
        stat = cas._path_for(digest).stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_ctime_ns, stat.st_size


def _references(value):
    if isinstance(value, list):
        for child in value:
            yield from _references(child)
    elif isinstance(value, dict):
        for name, child in value.items():
            if isinstance(child, str):
                if (name == "cas_sha256" or name.endswith("_cas_sha256")) and not name.startswith("remote_"):
                    if _DIGEST.fullmatch(child):
                        yield name, child
            else:
                yield from _references(child)


def _document_refs(cas, digest, json_required):
    raw = cas.get_bytes(digest)
    if json_required:
        document = loads_strict_json(raw, max_bytes=cas.max_object_bytes)
    elif raw.lstrip().startswith((b"{", b"[")):
        # Evidence may also be opaque bytes, including partial JSON chunks.
        try:
            document = json.loads(raw)
        except ValueError:
            return frozenset()
    else:
        return frozenset()
    return frozenset(_references(document))


def snapshot_roots(conn, cas, *, verify_documents=False):
    """Follow typed documents to their leaves. Task bodies and command output are opaque."""
    roots = {r[0] for r in conn.execute("SELECT sha256 FROM cas_pins")}
    documents = {}
    packed_json = set()
    visited = set()

    cache, failed_versions = (_sweep_refs.get() if not verify_documents else None) or ({}, None)

    def visit(refs, source, *, remote=False):
        for field, digest in refs:
            if remote and field in _RUNNER_LOCAL:
                # The raw runner receipt retains host-local addresses. The normalized
                # verification row and its pins own any centrally published copies.
                continue
            roots.add(digest)
            if field not in _TEXT and digest not in visited:
                documents.setdefault(digest, source)

    def expand(digest, source, *, json_required=False, remote=False):
        try:
            if digest not in cache:
                if failed_versions is not None:
                    version = _object_version(cas, digest)
                    if digest in failed_versions and failed_versions[digest] == version:
                        return
                    failed_versions[digest] = version
                cache[digest] = _document_refs(cas, digest, json_required)
                if failed_versions is not None:
                    del failed_versions[digest]
            visit(cache[digest], digest, remote=remote)
        except (NotFoundError, ValidationError, OSError, ValueError, RecursionError) as exc:
            if verify_documents:
                raise
            _LOG.warning("Skipping unreadable CAS root %s from %s during garbage collection: %s", digest, source, exc)

    for table, inline, cold in (
        ("tasks", "context_json", None),
        ("verification_runs", "summary_json", None),
        ("lane_cache", "result_json", None),
        ("patrol_action_receipts", "result_json", None),
        ("schedule_dispatch", "payload_json", None),
        ("schedules", "payload_json", None),
        ("audit_log", "diff_inline", "diff_cas_sha256"),
        ("operations", "payload_inline", "payload_cas_sha256"),
        ("events", "payload_inline", "payload_cas_sha256"),
        ("pre_land_records", "value_inline", "value_cas_sha256"),
        ("kv_state", "value_inline", "value_cas_sha256"),
        ("wake_outbox", "payload_inline", "payload_cas_sha256"),
        ("operator_notifications", "payload_inline", "payload_cas_sha256"),
        ("merge_intents", None, "settlement_cas_sha256"),
        ("verification_runs", None, "evidence_cas_sha256"),
        ("pre_land_records", None, "packet_sha256"),
        ("pre_land_records", None, "evidence_sha256"),
    ):
        if cold:
            addresses = {r[0] for r in conn.execute(f"SELECT {cold} FROM {table} WHERE {cold} IS NOT NULL")}
            documents.update(dict.fromkeys(addresses, f"{table}.{cold}"))
            if cold not in ("evidence_cas_sha256", "packet_sha256", "evidence_sha256"):
                packed_json.update(addresses)
        if inline:
            for (raw,) in conn.execute(f"SELECT {inline} FROM {table} WHERE instr({inline},'cas_sha256')>0"):
                visit(_references(json.loads(raw)), f"{table}.{inline}")

    # A pull runner has a frozen attempt snapshot. Both its raw operation result
    # and historical execution attempt may refer to logs stored only on that host.
    for inline, cold, remote in conn.execute(
        "SELECT o.result_inline,o.result_cas_sha256,o.kind='verify' AND EXISTS ("
        " SELECT 1 FROM execution_attempts a JOIN cas_pins p ON p.owner_type='attempt_snapshot' "
        " AND p.owner_id=a.claim_token WHERE a.project_id=o.project_id AND a.operation_id=o.operation_id "
        " AND a.attempt_no=o.attempts) FROM operations o WHERE o.result_cas_sha256 IS NOT NULL "
        " OR instr(o.result_inline,'cas_sha256')>0 UNION ALL "
        "SELECT NULL,a.result_cas_sha256,o.kind='verify' AND EXISTS (SELECT 1 FROM cas_pins p "
        " WHERE p.owner_type='attempt_snapshot' AND p.owner_id=a.claim_token) FROM execution_attempts a "
        " JOIN operations o USING(project_id,operation_id) WHERE a.result_cas_sha256 IS NOT NULL"
    ):
        if inline:
            visit(_references(json.loads(inline)), "operations.result_inline", remote=remote)
        if cold and remote:
            roots.add(cold)
            expand(cold, "runner result", json_required=True, remote=True)
        elif cold:
            documents[cold] = "operation result"
            packed_json.add(cold)

    while documents:
        digest, source = documents.popitem()
        roots.add(digest)
        if digest in visited:
            continue
        visited.add(digest)
        expand(digest, source, json_required=digest in packed_json)
    return roots


def migrate_legacy_objects(db):
    """Link this database's reachable immutable objects into its own GC namespace."""
    legacy_root = db.path.resolve().parent / "cas"
    marker = db.cas.root / ".legacy-imported"
    if marker.exists() or not (legacy_root / "objects").is_dir():
        return
    legacy = type(db.cas)(legacy_root)
    with legacy.gc_boundary(), db.cas.gc_boundary(collecting=True):
        if marker.exists():
            return
        with db.read() as conn:
            conn.execute("BEGIN")
            roots = snapshot_roots(conn, legacy)
        for digest in roots:
            source = legacy._path_for(digest)
            target = db.cas._path_for(digest)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, target)
            except (FileExistsError, FileNotFoundError):
                # Historical evidence may already be missing from the legacy store.
                pass
            except OSError as exc:
                if exc.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EPERM):
                    raise
                # A legacy CAS may be mounted on another volume. Its decoded object
                # is hash-verified and published atomically through the normal writer.
                if legacy.exists(digest) and not db.cas.exists(digest):
                    db.cas.put_bytes(legacy.get_bytes(digest))
        marker.touch()
