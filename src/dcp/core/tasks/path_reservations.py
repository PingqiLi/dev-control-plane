"""Claim reservations and atomic delivery-scope edits on the caller's transaction."""

import csv
import io
import shlex
import time
from collections.abc import Iterable
from sqlite3 import Connection
from typing import Any

from ..errors import ConflictError, DetailedConflictError
from ..schema import canonical_text, loads_strict_json
from .fsm import is_claim_holding_task
from .models import (
    TaskRecord, active_delivery_fence, is_shared_non_exclusive_path, paths_overlap, remaining_claim_paths,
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
            self.reserve(paths, owner["task_id"], owner["owner_thread"])

    def is_shared(self, path: str) -> bool:
        return (is_shared_non_exclusive_path(path, shared_patterns=self.patterns)
                and not sensitive_path(path, self.policy))

    def reserve(self, paths: Iterable[str], task_id: str, owner: str) -> None:
        for path in paths:
            occupied = self.shared if self.is_shared(path) else self.exclusive
            occupied[path] = (task_id, owner)

    def conflict(self, paths: Iterable[str]) -> tuple[str, str, str, str] | None:
        for path in paths:
            groups = (self.exclusive,) if self.is_shared(path) else (self.exclusive, self.shared)
            for occupied in groups:
                for held, (task_id, owner) in occupied.items():
                    if paths_overlap(path, held):
                        return path, held, task_id, owner
        return None

    def delivery_conflicts(self, changed, added, owned):
        """Enumerate overlap with every active owner, including exact shared additions."""
        for path in changed:
            groups = (self.exclusive,) if self.is_shared(path) else (self.exclusive, self.shared)
            for occupied in groups:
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
        held = task.reserved_paths
        extra: dict[str, list[str]] = {}
        for path in changed:
            if not is_shared_non_exclusive_path(path, shared_patterns=held):
                key = "shared_paths" if self.is_shared(path) else "exclusive_paths"
                extra.setdefault(key, []).append(path)
        return extra

    def conflict_error(self, conn, project_id, requester, conflict, paths):
        holder = conflict[2]
        blocked = dict.fromkeys(held for path in paths
                                for group in ((self.exclusive,) if self.is_shared(path) else (self.exclusive, self.shared))
                                for held, (tid, _) in group.items() if tid == holder and paths_overlap(path, held))
        return PathConflictError(conn, project_id, requester, conflict, list(blocked))


    def write_leases(self, conn: Connection, project_id: str, task_id: str, owner: str,
                     paths: Iterable[str], ts: float) -> None:
        conn.executemany(
            "INSERT INTO path_leases(project_id, path_prefix, task_id, owner_thread, acquired_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ((project_id, path, task_id, owner, ts) for path in paths if not self.is_shared(path)),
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
    active = remaining_claim_paths(paths, task.context) if holding else ()
    current = {row[0] for row in conn.execute(
        "SELECT path_prefix FROM path_leases WHERE project_id = ? AND task_id = ?", key,
    )}
    exclusive: set[str] = set()
    if holding or check_unclaimed_conflicts:
        reservations = _PathReservations(conn, task.project_id, excluding=task.task_id, now=ts)
        conflict = reservations.conflict(active if holding else paths)
        if conflict:
            raise reservations.conflict_error(conn, *key, conflict, active if holding else paths)
        exclusive = {p for p in active if not reservations.is_shared(p)}
        reservations.write_leases(conn, *key, task.owner_thread or "unknown", sorted(exclusive - current), ts)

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
        remaining_releases = [p for p in paths if p in released] if holding else []
        if remaining_releases:
            ctx["released_claim_paths"] = remaining_releases
        else:
            ctx.pop("released_claim_paths")
    if holding and set(task.reserved_paths) - set(active):
        from ..coordination import CoordinationStore

        CoordinationStore.notify_released(conn, *key, ts)
