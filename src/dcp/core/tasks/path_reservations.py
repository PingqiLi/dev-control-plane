"""Claim reservations and atomic delivery-scope edits on the caller's transaction."""

import csv
import io
import shlex
import time
from collections.abc import Iterable
from contextlib import closing
from sqlite3 import Connection
from typing import Any

from ..errors import ConflictError, DetailedConflictError, StaleClaimError
from ..policy import check_exclusive_path
from ..schema import canonical_text, loads_strict_json, require
from .fsm import is_claim_holding_task
from .models import (
    TaskRecord, active_delivery_fence, get_task_spec_rev, is_shared_non_exclusive_path, paths_overlap, remaining_claim_paths,
    resolve_shared_non_exclusive_paths,
)
from .path_scope import find_paths_outside_owned, resolve_path_scope_policy, sensitive_path
from .unbound_delivery import OPERATION_PREFIX, active_unbound


def load_project_config(conn: Connection, project_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (project_id,)).fetchone()
    if row is None or not (row["config_json"] or "").strip():
        return {}
    stored = loads_strict_json(row["config_json"])
    if not isinstance(stored, dict):
        return {}
    config = stored.get("config", stored)
    return config if isinstance(config, dict) else {}


def delivery_conflict(conflict):
    path, held, holder, _ = conflict
    detail = {"path": path, "held_path": held, "holder_path": held, "holder_task_id": holder,
              "reason": "path_lease_conflict", "next_action": "Wait for release and retry land."}
    if holder.startswith(OPERATION_PREFIX):
        oid = holder.removeprefix(OPERATION_PREFIX)
        detail.update(holder_operation_id=oid, next_action=shlex.join(["dcp", "status", "--operation", oid]))
    return detail


class PathConflictError(DetailedConflictError):
    def __init__(self, conn, project_id, requester, conflict, paths):
        path, held, holder, owner = conflict
        if holder.startswith(OPERATION_PREFIX):
            detail = delivery_conflict(conflict)
            super().__init__(f"path lease conflict: '{path}' overlaps '{held}' held by {holder}. "
                             f"{detail['next_action']}", detail)
            return
        row = conn.execute("SELECT json_extract(context_json, '$.last_owner_harness') FROM tasks "
                           "WHERE project_id = ? AND task_id = ?", (project_id, holder)).fetchone()
        harness = row[0] if row else None
        csv_paths = io.StringIO()
        csv.writer(csv_paths, lineterminator="").writerow(paths)
        cmd = shlex.join(["dcp", "msg", "request-release", "--project", project_id, "--to-task", holder,
                          "--paths", csv_paths.getvalue(), "--from-task", requester])
        detail = dict(holder_task_id=holder, holder_owner=owner, holder_harness=harness,
                           paths=paths, suggested_msg_cmd=cmd)
        super().__init__(f"path lease conflict: '{path}' overlaps '{held}' held by task {holder} "
                         f"({owner}, {harness}). {cmd}", detail)


class _PathReservations:
    """One transaction's active paths, including shared ownership without lease rows."""

    def __init__(self, conn: Connection, project_id: str, *, excluding: str | None = None,
                 now: float | None = None, excluding_operation: str | None = None):
        ts = time.time() if now is None else now
        self.config = load_project_config(conn, project_id)
        self.patterns, self.protected = resolve_shared_non_exclusive_paths(self.config)
        self.policy = resolve_path_scope_policy(self.config)
        self.exclusive: dict[str, tuple[str, str]] = {}
        self.shared: dict[str, tuple[str, str]] = {}
        for held in conn.execute(
            "SELECT path_prefix, task_id, owner_thread FROM path_leases WHERE project_id = ?", (project_id,),
        ):
            if held["task_id"] != excluding:
                self.exclusive[held["path_prefix"]] = (held["task_id"], held["owner_thread"])
        for oid, path, shared in active_unbound(conn, project_id):
            if oid != excluding_operation:
                occupied = self.shared if shared and self.is_shared(path) else self.exclusive
                occupied[path] = (OPERATION_PREFIX + oid, "delivery")
        # A later exclusive claim (including a parent directory) must see earlier
        # shared owners. Their declarations also survive changes to the sharing policy.
        for owner in conn.execute(
            "SELECT task_id, owner_thread, claim_token, state, context_json, owned_paths_json FROM tasks "
            "WHERE project_id = ? AND (state IN ('claimed', 'verifying') "
            "OR (state = 'escalated' AND claim_token IS NOT NULL) "
            "OR (state = 'ready' AND json_extract(context_json, '$.delivery_fence') IS NOT NULL))", (project_id,),
        ):
            if owner["task_id"] == excluding:
                continue
            ctx = loads_strict_json(owner["context_json"])
            # Commit-time reservations are part of the fence, not the task spec.
            # Include tokenless ready deliveries, and never release an applied,
            # unsettled merge just because the original fence deadline passed.
            fence = ctx.get("delivery_fence") if ctx.get("merged_pending_settlement") else active_delivery_fence(ctx, ts)
            if fence:
                for path in fence.get("exclusive_paths", ()):
                    self.exclusive[path] = (owner["task_id"], owner["owner_thread"] or "delivery")
                self.reserve(fence.get("shared_paths", ()), owner["task_id"], owner["owner_thread"] or "delivery")
            if not is_claim_holding_task(
                owner["state"], ctx, owner_thread=owner["owner_thread"], claim_token=owner["claim_token"],
            ):
                continue
            paths = remaining_claim_paths(loads_strict_json(owner["owned_paths_json"]), ctx)
            self.reserve(paths, owner["task_id"], owner["owner_thread"], exclusive="claim_exclusive_paths" in ctx)

    def is_shared(self, path: str) -> bool:
        return (is_shared_non_exclusive_path(path, shared_patterns=self.patterns)
                and not sensitive_path(path, self.policy))

    def claim_paths(self, task: TaskRecord, requested) -> tuple[str, ...]:
        """A parallel claim receives only the explicit, literal prefixes it requested."""
        require(isinstance(requested, (list, tuple)), "exclusive_paths must be a list of relative paths")
        if not self.policy.parallel_paths:
            require(not requested, "This project does not accept exclusive_paths without tasks.parallel_paths. "
                                   "For ordinary work, use the normal claim from dcp guide.")
            return task.planned_paths
        paths = tuple(dict.fromkeys(check_exclusive_path(p, "exclusive_paths") for p in requested))
        for path in paths:
            require(
                any(path == prefix or path.startswith(prefix + "/") for prefix in self.policy.exclusive_path_prefixes),
                f"Project policy does not permit exclusive_paths for {path!r}. "
                "For ordinary work, claim without a reservation. Land checks overlapping changes.",
            )
        return paths

    def reserve(self, paths: Iterable[str], task_id: str, owner: str, *, exclusive: bool = False) -> None:
        for path in paths:
            occupied = self.shared if not exclusive and self.is_shared(path) else self.exclusive
            occupied[path] = (task_id, owner)

    def _groups(self, path: str, exclusive: bool):
        return (self.exclusive,) if not exclusive and self.is_shared(path) else (self.exclusive, self.shared)

    def conflict(self, paths: Iterable[str], *, exclusive: bool = False) -> tuple[str, str, str, str] | None:
        for path in paths:
            for occupied in self._groups(path, exclusive):
                for held, (task_id, owner) in occupied.items():
                    if paths_overlap(path, held):
                        return path, held, task_id, owner
        return None

    def delivery_conflicts(self, changed, added, owned):
        """Enumerate overlap with every active owner, including exact shared additions."""
        for path in changed:
            for occupied in self._groups(path, False):
                for held, (holder, owner) in occupied.items():
                    if paths_overlap(path, held):
                        yield path, held, holder, owner
            if (path in added and path in self.shared and self.is_shared(path)
                    and not is_shared_non_exclusive_path(path, shared_patterns=owned)):
                yield path, path, *self.shared[path]

    def validate_delivery(self, task: TaskRecord, changed: tuple[str, ...], added: tuple[str, ...]) -> dict:
        """Check permission and live occupancy separately, then return the extra fence reservations."""
        owned = task.delivery_scope or ()
        policy = self.policy
        outside = find_paths_outside_owned(
            changed, owned, added_paths=added, policy=policy,
            other_exclusive_paths=self.exclusive, other_shared_paths=self.shared,
        )
        label = f"{task.project_id}/{task.task_id}"
        conflict = self.conflict(changed)
        # A shared declaration allows intentional co-editing. An implicit split
        # may not appropriate another shared author's exact reservation.
        if not conflict:
            conflict = next(((p, p, *self.shared[p]) for p in outside if p in self.shared), None)
        if conflict:
            path, held, holder, _ = conflict
            prefix = f"paths outside owned_paths for {label}: {path}. " if path in outside else ""
            raise DetailedConflictError(
                f"{prefix}path lease conflict: '{path}' overlaps '{held}' held by task {holder}. "
                "Wait for release and retry land.",
                delivery_conflict(conflict),
            )
        if outside:
            if policy.mode == "read_only":
                raise ConflictError(f"read_only project prohibits task delivery for {label}")
            if policy.mode in ("strict", "adaptive"):
                raise ConflictError(f"paths outside owned_paths for {label}: {', '.join(outside)}. "
                                    "Review project policy and update the task scope before landing.")
            if not owned:
                raise ConflictError(f"protected paths require explicit owned_paths for {label}: "
                                    f"{', '.join(outside)}. Update the task scope before landing.")
            raise ConflictError(f"paths outside owned_paths for {label}: {', '.join(outside)}")
        # A renewed attempt must retain its exact supplementary holds.
        held = remaining_claim_paths(task.planned_paths, task.context) if task._holds_claim else ()
        extra: dict[str, list[str]] = {}
        for path in changed:
            if not is_shared_non_exclusive_path(path, shared_patterns=held):
                key = "shared_paths" if self.is_shared(path) else "exclusive_paths"
                extra.setdefault(key, []).append(path)
        return extra

    def conflict_error(self, conn, project_id, requester, conflict, paths, *, exclusive=False):
        holder = conflict[2]
        blocked = dict.fromkeys(held for path in paths
                                for group in self._groups(path, exclusive)
                                for held, (tid, _) in group.items() if tid == holder and paths_overlap(path, held))
        return PathConflictError(conn, project_id, requester, conflict, list(blocked))


    def write_leases(self, conn: Connection, project_id: str, task_id: str, owner: str,
                     paths: Iterable[str], ts: float, *, exclusive: bool = False) -> None:
        conn.executemany(
            "INSERT INTO path_leases(project_id, path_prefix, task_id, owner_thread, acquired_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ((project_id, path, task_id, owner, ts) for path in paths if exclusive or not self.is_shared(path)),
        )


def replace_task_paths(
    conn: Connection, task: TaskRecord, paths: tuple[str, ...], ctx: dict[str, Any], ts: float,
    *, check_unclaimed_conflicts: bool = False,
) -> None:
    """Replace the approved scope and reconcile exclusive rows, retaining earlier releases.

    A conflict is detected before any mutation so Issue import can keep the old scope
    and still apply independent metadata in the same transaction.
    """
    holding = is_claim_holding_task(
        task.state, task.context, owner_thread=task.owner_thread, claim_token=task.claim_token,
    )
    key = (task.project_id, task.task_id)
    explicit = "claim_exclusive_paths" in task.context
    active = remaining_claim_paths(paths, task.context) if holding else ()
    current = {row[0] for row in conn.execute(
        "SELECT path_prefix FROM path_leases WHERE project_id = ? AND task_id = ?", key,
    )}
    exclusive: set[str] = set()
    if holding or check_unclaimed_conflicts:
        reservations = _PathReservations(conn, task.project_id, excluding=task.task_id, now=ts)
        requested = active if holding or reservations.policy.parallel_paths else paths
        conflict = reservations.conflict(requested, exclusive=explicit)
        if conflict:
            raise reservations.conflict_error(conn, *key, conflict, requested, exclusive=explicit)
        exclusive = {p for p in active if explicit or not reservations.is_shared(p)}
        reservations.write_leases(conn, *key, task.owner_thread or "unknown", sorted(exclusive - current), ts,
                                   exclusive=explicit)

    conn.executemany(
        "DELETE FROM path_leases WHERE project_id = ? AND task_id = ? AND path_prefix = ?",
        ((*key, p) for p in current - exclusive),
    )

    if paths != task.owned_paths:
        from .path_observations import invalidate_observations

        invalidate_observations(conn, *key, ts)
        conn.execute("UPDATE tasks SET owned_paths_json = ? WHERE project_id = ? AND task_id = ?",
                     (canonical_text(paths), *key))
    if "released_claim_paths" in ctx:
        released = set(task.context.get("released_claim_paths") or ())
        original = task.context.get("claim_exclusive_paths", paths)
        remaining_releases = [p for p in original if p in released] if holding else []
        if remaining_releases:
            ctx["released_claim_paths"] = remaining_releases
        else:
            ctx.pop("released_claim_paths")
    if holding and set(task.reserved_paths) - set(active):
        from ..coordination import CoordinationStore

        CoordinationStore.notify_released(conn, *key, ts)


def operation_snapshot(db, project_id, operation_id):
    """Load immutable payload outside the writer; verify the stored identity again on publication."""
    with db.read() as conn:
        row = conn.execute("SELECT kind,payload_inline,payload_cas_sha256,attempts FROM operations "
                           "WHERE project_id=? AND operation_id=?", (project_id, operation_id)).fetchone()
        if not row:
            return None
        return tuple(row), db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])


def _matches_attempt(task, payload, commit):
    return (isinstance(payload, dict) and payload.get("task_id") == task.task_id
            and payload.get("commit_sha") == commit and payload.get("expected_task_state") == task.state
            and payload.get("expected_owner_gen") == task.context.get("owner_gen", 0)
            and (not payload.get("claim_token") or payload["claim_token"] == task.claim_token))


def bind_delivery_attempt(conn, task, snapshot, operation_id, commit, ts, *, worker_token, authenticated):
    """A real queue attempt owns its fence until a definitive outcome, even across lease expiry."""
    row = conn.execute("SELECT kind,payload_inline,payload_cas_sha256,attempts,state,lease_until,claim_token "
                       "FROM operations WHERE project_id=? AND operation_id=?", (task.project_id, operation_id)).fetchone()
    if row is None and snapshot is None and worker_token is None:
        # Standalone TaskBoard callers have no durable operation. Keep their finite lease.
        return {}
    if (not row or not snapshot or tuple(row)[:4] != snapshot[0] or row["kind"] != "deliver"
            or row["state"] != "running" or (row["lease_until"] or 0) <= ts
            or (worker_token is not None and worker_token != row["claim_token"])
            or not _matches_attempt(task, snapshot[1], commit)):
        raise StaleClaimError("delivery does not match the current operation attempt")
    expected = snapshot[1].get("expected_path_spec_rev")
    if expected is not None and (type(expected) is not int or expected != get_task_spec_rev(task.context)):
        raise StaleClaimError("task revision changed after this delivery was submitted")
    if authenticated and snapshot[1].get("claim_token") != task.claim_token:
        raise StaleClaimError("delivery operation missing the original claim token")
    return {"delivery_attempt": row["attempts"]}


def reconcile_path_hold(conn, op, ts):
    """Called in the transaction resolving the operation. Never release a different generation."""
    if op.kind != "deliver" or not isinstance(op.payload, dict) or not (tid := op.payload.get("task_id")):
        return
    key = op.project_id, tid
    row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", key).fetchone()
    if not row:
        return
    task = TaskRecord.from_row(row)
    fence = task.context.get("delivery_fence")
    if (not fence or fence.get("operation_id") != op.operation_id
            or fence.get("delivery_attempt", op.attempts) != op.attempts
            or task.claim_token != fence.get("claim_token")
            or not _matches_attempt(task, op.payload, fence.get("commit_sha"))):
        return
    if op.state in ("running", "cancel_requested", "uncertain"):
        if not fence.get("delivery_attempt") and op.attempts:
            fence["delivery_attempt"] = op.attempts
            conn.execute("UPDATE tasks SET context_json=? WHERE project_id=? AND task_id=?",
                         (canonical_text(task.context), *key))
        return
    intent = conn.execute(
        "SELECT state FROM merge_intents WHERE project_id=? AND intent_id=? AND source_commit=? AND aggregate_key=?",
        (op.project_id, f"mi:{op.operation_id}", fence["commit_sha"], op.aggregate_key),
    ).fetchone()
    if task.context.get("merged_pending_settlement") or (intent and intent["state"] != "failed"):
        if op.state == "queued":
            # Internal recovery can requeue the *settlement* of an applied
            # merge. Hold the original fence until the verified receipt wins.
            return
        raise ConflictError("cannot discard a delivery fence with an applied or unresolved merge")
    task.context.pop("delivery_fence")
    conn.execute("UPDATE tasks SET context_json=?,updated_at=? WHERE project_id=? AND task_id=?",
                 (canonical_text(task.context), ts, *key))
    from ..coordination import CoordinationStore

    CoordinationStore.notify_released(conn, op.project_id, tid, ts)


def hydrate_operation_fences(db):
    """Upgrade only live, matching pre-upgrade fences. Normal opens remain read-only."""
    from ..engine import OperationEngine

    # Startup must not populate the caller's thread-local connection cache.
    with closing(db._connect()) as conn:
        candidates = conn.execute(
            "SELECT t.project_id,json_extract(t.context_json,'$.delivery_fence.operation_id') "
            "FROM tasks t WHERE t.state IN ('ready','claimed','verifying') "
            "AND json_type(t.context_json,'$.delivery_fence')='object' "
            "AND json_type(t.context_json,'$.delivery_fence.delivery_attempt') IS NULL"
        ).fetchall()
        for pid, oid in candidates:
            row = conn.execute("SELECT * FROM operations WHERE project_id=? AND operation_id=? AND kind='deliver' "
                               "AND state IN ('running','cancel_requested','uncertain')", (pid, oid)).fetchone()
            if not row:
                continue
            op = OperationEngine(db).row_to_op(row)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT version,attempts FROM operations WHERE project_id=? AND operation_id=?",
                                       (pid, oid)).fetchone()
                if current and tuple(current) == (op.version, op.attempts):
                    reconcile_path_hold(conn, op, time.time())
