"""One revisioned, advisory worktree snapshot per live task. Never used to authorize a write."""

from __future__ import annotations

import time
from contextlib import nullcontext
from typing import Any

from ..db import PATH_OBSERVATIONS
from ..errors import ConflictError, StaleClaimError
from ..policy import resolve_path_mode
from ..schema import canonical_bytes, check_safe_relpath, check_text, require, sha256_json
from .models import TaskRecord, has_active_delivery_fence, is_shared_non_exclusive_path
from .path_reservations import _PathReservations, delivery_conflict, load_project_config
from .path_scope import requires_path_declaration

MAX_OBSERVED_PATHS = 256
MAX_OBSERVATION_BYTES = 32 * 1024
MAX_CONFLICTS = 16


def discard_observations(conn, project_id, task_id):
    conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                 (project_id, PATH_OBSERVATIONS, task_id))


def invalidate_observations(conn, project_id, task_id, ts):
    """Keep a monotonically increasing revision within a claim, even after release."""
    conn.execute("UPDATE kv_state SET version=version+1, value_inline='{}', value_cas_sha256=NULL, updated_at=? "
                 "WHERE project_id=? AND namespace=? AND key=?",
                 (ts, project_id, PATH_OBSERVATIONS, task_id))


def _normalized(paths):
    require(isinstance(paths, (list, tuple)) and len(paths) <= MAX_OBSERVED_PATHS,
            f"report at most {MAX_OBSERVED_PATHS} repository files")
    normalized = set()
    for raw in paths:
        path = check_safe_relpath(raw, "observed path")
        require(path != "." and not raw.endswith("/") and "\\" not in raw
                and ".git" not in path.split("/") and not path.startswith("-"),
                "expected a concrete repository file")
        normalized.add(path)
    return sorted(normalized)


def _live(task: TaskRecord, ts: float) -> bool:
    return bool(task.claim_token and task._holds_claim
                and (task.claim_lease_until is None or task.claim_lease_until > ts))


def _owner(task: TaskRecord) -> str:
    return sha256_json([task.claim_token, task.context.get("owner_gen", 0)])


def _empty(revision=0):
    return {"revision": revision, "paths": [], "added_paths": []}


def _snapshot(board, conn, task):
    raw = board.db.kv_get_in_tx(conn, task.project_id, PATH_OBSERVATIONS, task.task_id)
    if not raw:
        return _empty()
    revision, record = raw
    if record.get("owner") != _owner(task):
        return _empty(revision)
    return {"revision": revision, "paths": record["paths"], "added_paths": record["added_paths"]}


def _authorize_observer(task, token, generation, ts):
    if (task.state != "claimed" or not _live(task, ts) or task.claim_token != token
            or generation is not None and task.context.get("owner_gen", 0) != generation):
        raise StaleClaimError("path report requires the current unexpired claim")
    if has_active_delivery_fence(task.context, now=ts):
        raise ConflictError("cannot replace a worktree report during delivery")


def _overlap_warnings(board, project_id, task_id, paths, added, ts):
    """Soft overlap is informational. Read peer payloads outside the SQLite writer."""
    if not paths:
        return []
    warnings = []
    with board.db.read() as conn:
        conn.execute("BEGIN")
        for row in conn.execute(
            "SELECT t.*, k.value_inline, k.value_cas_sha256 FROM kv_state k JOIN tasks t "
            "ON t.project_id=k.project_id AND t.task_id=k.key "
            "WHERE k.project_id=? AND k.namespace=? AND k.key!=? AND t.claim_token IS NOT NULL ORDER BY k.key",
            (project_id, PATH_OBSERVATIONS, task_id),
        ):
            peer = TaskRecord.from_row(row)
            if not _live(peer, ts):
                continue
            snapshot = board.db.unpack_json(row["value_inline"], row["value_cas_sha256"])
            if snapshot.get("owner") != _owner(peer):
                continue
            for path in sorted(set(paths).intersection(snapshot["paths"])):
                same_new = path in added and path in snapshot["added_paths"]
                warnings.append({"path": path, "holder_task_id": peer.task_id,
                                 "reason": "same_new_file" if same_new else "concurrent_edit",
                                 "next_action": "Coordinate with the peer or continue to the merge check."})
                if len(warnings) == MAX_CONFLICTS:
                    return warnings
    return warnings


class PathObservationMixin:
    db: Any

    def path_observations(self, project_id, task_id, *, conn=None, now=None):
        """Return diagnostics only for the active generation, including a preserved escalation."""
        ts = time.time() if now is None else now
        with (self.db.read() if conn is None else nullcontext(conn)) as snapshot:
            if not snapshot.in_transaction:
                snapshot.execute("BEGIN")
            task = self.get(project_id, task_id, conn=snapshot)
            if not _live(task, ts) or resolve_path_mode(load_project_config(snapshot, project_id)) != "adaptive":
                return _empty()
            return _snapshot(self, snapshot, task)

    def observe_paths(self, project_id, task_id, *, claim_token, paths, added_paths=(), expected_owner_gen=None,
                      expected_revision=None, complete=True, now=None):
        """Replace a complete worktree report, never another task's lock or the saved plan."""
        check_text(claim_token, "claim_token", allow_whitespace=False)
        require(complete is True, "partial observation cannot replace the current report")
        for name, value in (("expected_revision", expected_revision), ("expected_owner_gen", expected_owner_gen)):
            require(value is None or type(value) is int and value >= 0, f"invalid {name}")
        files, added = _normalized(paths), _normalized(added_paths)
        require(set(added) <= set(files), "added_paths must be a subset of paths")
        require(not any(claim_token in p for p in files), "observations cannot contain a claim token")
        with self.db.read() as snapshot:
            snapshot.execute("BEGIN")
            initial = self.get(project_id, task_id, conn=snapshot)
            _authorize_observer(initial, claim_token, expected_owner_gen, time.time() if now is None else now)
            current = _snapshot(self, snapshot, initial)
        report = {"owner": _owner(initial), "paths": files, "added_paths": added}
        require(len(canonical_bytes(report)) <= MAX_OBSERVATION_BYTES, "path report exceeds 32 KiB")
        # Stage large payloads before taking the writer. Recheck all mutable
        # inputs before publishing the revision to the next reader.
        with self.db.packed_write(report) as (conn, packed):
            ts = time.time() if now is None else now
            task = self.get(project_id, task_id, conn=conn)
            _authorize_observer(task, claim_token, expected_owner_gen, ts)
            if _owner(task) != report["owner"]:
                raise StaleClaimError("claim generation changed while recording paths")
            reservations = _PathReservations(conn, project_id, excluding=task_id, now=ts)
            policy = reservations.policy
            if policy.mode != "adaptive":
                raise ConflictError("worktree observations require tasks.path_mode=adaptive")
            row = conn.execute("SELECT version FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                               (project_id, PATH_OBSERVATIONS, task_id)).fetchone()
            revision = row[0] if row else 0
            if revision != current["revision"]:
                raise ConflictError(f"concurrent path report, refresh revision {revision}")
            changed = files != current["paths"] or added != current["added_paths"]
            if changed and expected_revision is not None and revision != expected_revision:
                raise ConflictError(f"stale path report, refresh revision {revision}")
            conflicts = []
            for path in files:
                if (not is_shared_non_exclusive_path(path, shared_patterns=task.planned_paths)
                        and requires_path_declaration(path, policy, added=path in added)):
                    conflicts.append({"path": path, "reason": "explicit_scope_required",
                                      "next_action": "Review task scope and use task update for authorized changes."})
                elif held := reservations.conflict([path]):
                    conflicts.append(delivery_conflict(held))
                elif (path in added and path in reservations.shared
                      and not is_shared_non_exclusive_path(path, shared_patterns=task.planned_paths)):
                    conflicts.append(delivery_conflict((path, path, *reservations.shared[path])))
                if len(conflicts) == MAX_CONFLICTS:
                    break
            if conflicts:
                return {**current, "changed": False, "conflicts": conflicts, "accepted": False}
            if changed:
                revision = self.db.kv_cas_put_in_tx(conn, project_id, PATH_OBSERVATIONS, task_id, report,
                                                    packed=packed, expected_version=revision, now=ts)
        warnings = _overlap_warnings(self, project_id, task_id, files, added, ts)
        return {"revision": revision, "paths": files, "added_paths": added,
                "accepted": True, "changed": changed, "conflicts": warnings}
