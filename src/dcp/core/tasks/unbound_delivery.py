"""Short-lived reservations for delivery operations which have no task claim.

The operation is the sole lifetime authority. Keep a fence after lease loss
until the uncertain external effect is reconciled, including across a restart.
"""

from __future__ import annotations

import time

from .path_scope import requires_path_declaration
from ..errors import ConflictError, DetailedConflictError, StaleClaimError, ValidationError

OPERATION_PREFIX = "operation:"  # A colon is never valid in a task identifier.
MAX_PATHS = 4096
MAX_PATH_BYTES = 256 * 1024


def _install(conn):
    # An additive, optional index of active reservations. No DDL on read paths.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS unbound_delivery_paths (
            project_id TEXT NOT NULL, operation_id TEXT NOT NULL, attempt INTEGER NOT NULL,
            path TEXT NOT NULL, shared INTEGER NOT NULL CHECK(shared IN (0,1)),
            PRIMARY KEY(project_id, operation_id, path),
            FOREIGN KEY(project_id, operation_id) REFERENCES operations(project_id, operation_id) ON DELETE CASCADE
        ) WITHOUT ROWID
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS clear_unbound_delivery_paths AFTER UPDATE OF state ON operations
        WHEN OLD.kind='deliver' AND NEW.state IN ('queued','succeeded','failed','cancelled')
        BEGIN
            DELETE FROM unbound_delivery_paths WHERE project_id=OLD.project_id AND operation_id=OLD.operation_id;
        END
    """)


def active_unbound(conn, project_id):
    """Query live attempts only. Uncertain writes survive until explicit resolution."""
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='unbound_delivery_paths'").fetchone():
        return ()
    return conn.execute(
        "SELECT p.operation_id, p.path, p.shared FROM unbound_delivery_paths p JOIN operations o "
        "ON o.project_id=p.project_id AND o.operation_id=p.operation_id AND o.attempts=p.attempt "
        "WHERE p.project_id=? AND o.kind='deliver' AND o.state IN ('running','cancel_requested','uncertain')",
        (project_id,),
    )


def _files(paths):
    if isinstance(paths, (str, bytes)) or paths is None:
        raise ValidationError("a complete delivery path list is required")
    files = set()
    total = 0
    for count, path in enumerate(paths, start=1):
        if count > MAX_PATHS:
            raise ValidationError("unbound delivery file count exceeded, split the change or use a task")
        if (not isinstance(path, str) or not path or "\x00" in path
                or any(part in ("", ".", "..") for part in path.split("/"))):
            raise ValidationError("invalid repository-relative delivery path")
        if path not in files:
            total += len(path.encode("utf-8", errors="replace"))
            files.add(path)
            if total > MAX_PATH_BYTES:
                raise ValidationError("unbound delivery path budget exceeded, split the change or use a task")
    return sorted(files)


def _check(conn, project_id, files, governance, ts, *, operation_id=None, unknown=False, added_paths=None):
    from .path_reservations import _PathReservations, delivery_conflict

    records = _PathReservations(conn, project_id, now=ts, excluding_operation=operation_id)
    if records.policy.mode == "read_only":
        raise ConflictError("read_only project prohibits unbound delivery")
    catalog = (records.config.get("goal_catalog") or {}).get("repo_relpath")
    authorized_catalog = governance is True and catalog and files == [catalog]
    if records.policy.mode == "strict" and not authorized_catalog:
        raise ConflictError("strict project requires task-linked delivery or validated catalog governance")
    if records.policy.mode == "adaptive" and not authorized_catalog:
        # A taskless change has no explicit grants. Treat missing add/delete
        # classification conservatively if the project restricts additions.
        additions = set(files if added_paths is None else added_paths)
        outside = [path for path in files if requires_path_declaration(
            path, records.policy, added=path in additions)]
        if outside:
            raise ConflictError("adaptive delivery: explicit task paths required for " + ", ".join(outside[:16]) + ". Use /land.")
    if unknown:
        if unknown is not True or files or governance or records.policy.mode != "legacy":
            raise ConflictError("uninspectable remote delivery requires a legacy project and no known paths")
        # A remote-only PR without inspectable trees is safe only in an empty
        # repository-wide window, even when the project normally shares files.
        conflict = next(((".", p, *owner) for group in (records.exclusive, records.shared)
                         for p, owner in group.items()), None)
    else:
        conflict = records.conflict(files)
    if conflict:
        path, held, holder, _ = conflict
        detail = delivery_conflict(conflict)
        raise DetailedConflictError(
            f"path lease conflict: '{path}' overlaps '{held}' held by {holder}. {detail['next_action']}",
            detail,
        )
    return records


def check_unbound(db, pid, paths, *, governance=False, unknown=False, added_paths=None, now=None):
    """Read-only preflight. This result never authorizes a later write."""
    files = _files(paths)
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        _check(conn, pid, files, governance, time.time() if now is None else now, unknown=unknown, added_paths=added_paths)


def reserve_unbound(db, op, paths, *, governance=False, unknown=False, added_paths=None, now=None):
    """Check authoritative exact paths and publish the entire reservation before CAS/PUT."""
    files = _files(paths)
    pid, oid = op.project_id, op.operation_id
    if not op.claim_token or op.kind != "deliver":
        raise StaleClaimError("unbound delivery requires a running delivery attempt")
    # Check the stored payload rather than trusting a transformed worker copy.
    # Read large CAS-backed payloads before acquiring SQLite's writer.
    with db.read() as conn:
        raw = conn.execute("SELECT payload_inline,payload_cas_sha256 FROM operations "
                           "WHERE project_id=? AND operation_id=?", (pid, oid)).fetchone()
        payload = db.unpack_json(*raw) if raw else None
    if not isinstance(payload, dict) or payload.get("task_id") or payload.get("claim_token"):
        raise ConflictError("task-linked writes require the task delivery fence")
    attested = payload.get("catalog_governance")
    if governance and (not isinstance(attested, dict) or not attested.get("reason")
                       or attested.get("authorized") is not True or attested.get("project_id") != pid
                       or attested.get("commit_sha") != payload.get("commit_sha")
                       or attested.get("repo_relpath") not in files):
        raise ConflictError("missing catalog governance attestation")
    with db.write() as conn:
        ts = time.time() if now is None else now
        row = conn.execute(
            "SELECT attempts,payload_inline,payload_cas_sha256 FROM operations WHERE project_id=? AND operation_id=? "
            "AND kind='deliver' AND state='running' AND claim_token=? AND version=? AND attempts=? "
            "AND lease_until>? AND cancel_requested=0",
            (pid, oid, op.claim_token, op.version, op.attempts, ts),
        ).fetchone()
        if not row or tuple(row)[1:] != tuple(raw):
            raise StaleClaimError("unbound delivery attempt expired, changed or was cancelled")
        records = _check(conn, pid, files, governance, ts, operation_id=oid, unknown=unknown, added_paths=added_paths)
        if unknown:
            files = ["."]
        if not files:
            return
        _install(conn)
        previous = [r[0] for r in conn.execute(
            "SELECT path FROM unbound_delivery_paths WHERE project_id=? AND operation_id=? ORDER BY path", (pid, oid),
        )]
        if previous:
            if previous != files:
                raise ConflictError("cannot replace paths on an active unbound delivery")
            return
        conn.executemany(
            "INSERT INTO unbound_delivery_paths(project_id,operation_id,attempt,path,shared) VALUES(?,?,?,?,?)",
            ((pid, oid, op.attempts, path, int(not unknown and records.is_shared(path))) for path in files),
        )
