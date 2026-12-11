"""Declarative, cross-project leases keyed by physical resource identity."""

from __future__ import annotations

import hmac
import secrets
import shlex
import sqlite3
import time
from typing import Any, Protocol

from .db import StateDB
from .errors import CapacityError, ConflictError, NotFoundError, StaleClaimError
from .schema import check_exact_keys, check_finite_number, check_text, loads_strict_json, require

MAX_RESOURCES_PER_PROJECT = 64
MAX_ACTIVE_LEASES_PER_PROJECT = 200
MAX_RESOURCE_EPOCHS = 16384
EPOCH_RETENTION_SECONDS = 30 * 86400
_MODES = ("shared", "exclusive")
_LEASE_KEY = "physical_resource_id = ? AND project_id = ? AND resource_key = ? AND holder_task_id = ?"


class ResourceProject(Protocol):
    """Identity used to resolve authoritative resource configuration from storage."""

    @property
    def project_id(self) -> str: ...


class ResourceConflictError(ConflictError):
    def __init__(self, message: str, details: dict[str, Any]) -> None:
        super().__init__(message)
        self.details = details


def _ttl(value: Any) -> float:
    ttl = check_finite_number(value, "ttl_seconds")
    require(60 <= ttl <= 86400, "resource TTL must be between 60 and 86400 seconds")
    return ttl


def validate_resources_config(raw: Any) -> dict[str, dict[str, Any]]:
    require(isinstance(raw, dict), "resources must be a mapping")
    require(len(raw) <= MAX_RESOURCES_PER_PROJECT, "too many configured resources")
    resources = {}
    for key, value in raw.items():
        check_text(key, "resource key", max_len=128)
        item = check_exact_keys(value, {"physical_id", "guarantee", "default_mode", "default_ttl_seconds"},
                                "resource", optional={"description", "verify_hint"})
        check_text(item["physical_id"], "physical_id", allow_whitespace=False)
        require(item["guarantee"] in ("advisory", "fenced"), "unknown resource guarantee")
        require(item["default_mode"] in _MODES, "unknown default_mode")
        _ttl(item["default_ttl_seconds"])
        for field in ("description", "verify_hint"):
            if field in item:
                check_text(item[field], field, max_len=1024)
        resources[key] = dict(item)
    return resources


def _registered(conn: sqlite3.Connection, spec: ResourceProject) -> dict[str, dict[str, Any]]:
    row = conn.execute("SELECT config_json FROM projects WHERE project_id = ?", (spec.project_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"project not found: {spec.project_id}")
    config = loads_strict_json(row["config_json"])["config"]
    return validate_resources_config(config.get("resources", {}))


def _resource(conn: sqlite3.Connection, spec: ResourceProject, key: str) -> dict[str, Any]:
    resources = _registered(conn, spec)
    if key not in resources:
        raise NotFoundError(f"resource not registered: {spec.project_id}/{key}")
    return resources[key]


def _clock(now: float | None) -> float:
    return time.time() if now is None else check_finite_number(now, "now")


def _cleanup(conn: sqlite3.Connection, project_id: str, ts: float) -> None:
    # A project's grants are bounded at acquisition. Other projects' expired rows
    # are invisible to conflict checks and can be pruned by their writers.
    conn.execute("DELETE FROM resource_leases WHERE project_id = ? AND expires_at <= ?", (project_id, ts))
    StateDB.prune_resource_epochs(conn, ts - EPOCH_RETENTION_SECONDS, ts)


def _active_owner(owner: sqlite3.Row | None, ts: float) -> bool:
    return owner is not None and owner["state"] in ("claimed", "verifying") and (
        owner["claim_lease_until"] is None or owner["claim_lease_until"] > ts
    )


def _holders(conn: sqlite3.Connection, physical_id: str, ts: float) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        "SELECT project_id, holder_task_id AS task_id, resource_key, harness, owner_thread, owner_gen, mode, "
        "reason, expires_at, guarantee, fence_epoch FROM resource_leases WHERE physical_resource_id = ? "
        "AND expires_at > ? ORDER BY project_id, holder_task_id, resource_key", (physical_id, ts),
    )]


def _lease_result(conn: sqlite3.Connection, key: tuple[str, ...]) -> dict[str, Any]:
    lease = dict(conn.execute(f"SELECT * FROM resource_leases WHERE {_LEASE_KEY}", key).fetchone())
    lease["caveat"] = (
        "Pass fence_epoch to the consumer and verify it before use."
        if lease["guarantee"] == "fenced" else "Advisory lease. Verify the physical resource on site before use."
    )
    return lease


def _verify_grant_token(lease: sqlite3.Row, token: str) -> None:
    # compare_digest only accepts ASCII strings. All issued tokens are ASCII.
    if not token.isascii() or not hmac.compare_digest(lease["grant_token"], token):
        raise StaleClaimError("stale or mismatched resource grant_token")


def _current_epoch(conn: sqlite3.Connection, physical: str) -> int:
    row = conn.execute("SELECT epoch FROM resource_epochs WHERE physical_resource_id = ?", (physical,)).fetchone()
    return row["epoch"] if row else 0


def _advance_epoch(conn: sqlite3.Connection, physical: str, project: str, task: str, gen: int, ts: float) -> int:
    current = _current_epoch(conn, physical)
    # One permanent high-water mark prevents recycling a fence after pruning its physical ID.
    high = conn.execute("SELECT value FROM meta WHERE key = 'resource_epoch_high_water'").fetchone()
    if not current:
        if conn.execute("SELECT count(*) FROM resource_epochs").fetchone()[0] >= MAX_RESOURCE_EPOCHS:
            raise CapacityError("resource epoch limit reached")
        epoch = (int(high[0]) if high else 0) + 1
    else:
        epoch = current + 1
    if high is None or int(high[0]) < epoch:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('resource_epoch_high_water', ?)", (str(epoch),))
    conn.execute(
        "INSERT INTO resource_epochs(physical_resource_id, epoch, holder_project_id, holder_task_id, "
        "holder_owner_gen, updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(physical_resource_id) DO UPDATE SET "
        "epoch=excluded.epoch, holder_project_id=excluded.holder_project_id, holder_task_id=excluded.holder_task_id, "
        "holder_owner_gen=excluded.holder_owner_gen, updated_at=excluded.updated_at",
        (physical, epoch, project, task, gen, ts),
    )
    return epoch


class ResourceCoordinator:
    def __init__(self, db: StateDB) -> None:
        self.db = db

    def list_resources(self, spec: ResourceProject, *, now: float | None = None) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            conn.execute("BEGIN")
            ts = _clock(now)
            result = []
            for key, resource in sorted(_registered(conn, spec).items()):
                physical = resource["physical_id"]
                result.append(dict(resource, resource_key=key, holders=_holders(conn, physical, ts),
                                   fence_epoch=_current_epoch(conn, physical)))
            return result

    def acquire(
        self, spec: ResourceProject, resource_key: str, *, task_id: str, mode: str | None = None,
        ttl_seconds: float | None = None, reason: str = "", now: float | None = None,
    ) -> dict[str, Any]:
        check_text(reason, "reason", min_len=0, max_len=1024)
        with self.db.write() as conn:
            ts = _clock(now)
            _cleanup(conn, spec.project_id, ts)
            resource = _resource(conn, spec, resource_key)
            physical = resource["physical_id"]
            guarantee = resource["guarantee"]
            mode = resource["default_mode"] if mode is None else mode
            require(mode in _MODES, "invalid lease mode")
            ttl = _ttl(resource["default_ttl_seconds"] if ttl_seconds is None else ttl_seconds)
            project = spec.project_id
            owner = self.db.task_owner(conn, project, task_id)
            if owner is None:
                raise NotFoundError(f"task not found: {project}/{task_id}")
            if not _active_owner(owner, ts):
                raise ConflictError("resource acquisition requires an active task claim")

            conflicts = [h for h in _holders(conn, physical, ts)
                         if (h["project_id"], h["task_id"]) != (project, task_id)
                         and (mode == "exclusive" or h["mode"] == "exclusive")]
            if conflicts:
                holder = conflicts[0]
                cmd = shlex.join(["dcp", "msg", "send", "--project", holder["project_id"], "--to-task",
                                  holder["task_id"], "--kind", "request", "--body",
                                  f"When can {project}/{task_id} use {physical}?"])
                raise ResourceConflictError(f"resource in use: {physical}",
                                            {"conflicts": conflicts, "suggested_msg_cmd": cmd})
            key = (physical, project, resource_key, task_id)
            existing = conn.execute(f"SELECT * FROM resource_leases WHERE {_LEASE_KEY}", key).fetchone()
            if existing is None:
                count = conn.execute("SELECT COUNT(*) FROM resource_leases WHERE project_id = ?", (project,)).fetchone()[0]
                if count >= MAX_ACTIVE_LEASES_PER_PROJECT:
                    raise CapacityError("project active resource lease limit reached")
            same_grant = (
                existing is not None
                and bool(existing["grant_token"])
                and existing["mode"] == mode
                and existing["guarantee"] == guarantee
                and existing["owner_gen"] == owner["owner_gen"]
            )
            grant_token = existing["grant_token"] if same_grant else f"rgt-{secrets.token_hex(12)}"
            # Renewal may adopt the latest epoch after another compatible shared grant.
            epoch = _current_epoch(conn, physical) if same_grant and existing["fence_epoch"] else 0
            if not same_grant and (mode == "exclusive" or guarantee == "fenced"):
                epoch = _advance_epoch(conn, physical, project, task_id, owner["owner_gen"], ts)
            conn.execute(
                "INSERT INTO resource_leases(physical_resource_id, project_id, resource_key, holder_task_id, "
                "mode, guarantee, fence_epoch, owner_thread, owner_gen, harness, reason, expires_at, created_at, "
                "updated_at, grant_token) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(physical_resource_id, project_id, resource_key, holder_task_id) DO UPDATE SET "
                "mode=excluded.mode, guarantee=excluded.guarantee, fence_epoch=excluded.fence_epoch, "
                "owner_thread=excluded.owner_thread, owner_gen=excluded.owner_gen, harness=excluded.harness, "
                "reason=excluded.reason, expires_at=excluded.expires_at, updated_at=excluded.updated_at, "
                "grant_token=excluded.grant_token",
                (*key, mode, guarantee, epoch, owner["owner_thread"], owner["owner_gen"], owner["harness"],
                 reason, ts + ttl, ts, ts, grant_token),
            )
            return _lease_result(conn, key)

    def renew(self, spec: ResourceProject, resource_key: str, *, task_id: str, grant_token: str | None = None,
              ttl_seconds: float | None = None, now: float | None = None) -> dict[str, Any]:
        clean_token = check_text(grant_token, "grant_token")
        with self.db.write() as conn:
            ts = _clock(now)
            _cleanup(conn, spec.project_id, ts)
            resource = _resource(conn, spec, resource_key)
            ttl = _ttl(resource["default_ttl_seconds"] if ttl_seconds is None else ttl_seconds)
            key = (resource["physical_id"], spec.project_id, resource_key, task_id)
            owner = self.db.task_owner(conn, spec.project_id, task_id)
            if not _active_owner(owner, ts):
                raise StaleClaimError("task claim is no longer active")
            lease = conn.execute(f"SELECT * FROM resource_leases WHERE {_LEASE_KEY}", key).fetchone()
            if lease is None:
                raise NotFoundError("no active resource lease to renew")
            if lease["owner_gen"] != owner["owner_gen"]:
                raise StaleClaimError("resource lease belongs to a previous owner")
            _verify_grant_token(lease, clean_token)
            if lease["guarantee"] != resource["guarantee"]:
                raise ConflictError("resource guarantee changed, acquire a new grant")
            epoch = _current_epoch(conn, resource["physical_id"]) if lease["fence_epoch"] else 0
            count = conn.execute(
                f"UPDATE resource_leases SET expires_at = ?, fence_epoch = ?, updated_at = ? WHERE {_LEASE_KEY} "
                "AND grant_token = ? AND owner_gen = ?",
                (ts + ttl, epoch, ts, *key, clean_token, owner["owner_gen"]),
            ).rowcount
            if count != 1:
                raise StaleClaimError("resource grant changed during renewal")
            return _lease_result(conn, key)

    def release(self, spec: ResourceProject, resource_key: str, *, task_id: str, grant_token: str | None = None,
                force: bool = False, now: float | None = None) -> dict[str, Any]:
        require(type(force) is bool, "force must be a boolean")
        if not force:
            clean_token = check_text(grant_token, "grant_token")
        with self.db.write() as conn:
            ts = _clock(now)
            _cleanup(conn, spec.project_id, ts)
            resource = _resource(conn, spec, resource_key)
            key = (resource["physical_id"], spec.project_id, resource_key, task_id)
            if force:
                count = conn.execute(f"DELETE FROM resource_leases WHERE {_LEASE_KEY}", key).rowcount
                return dict(released=bool(count), resource_key=resource_key, task_id=task_id, forced=True)
            lease = conn.execute(
                f"SELECT grant_token, owner_gen FROM resource_leases WHERE {_LEASE_KEY}", key,
            ).fetchone()
            if lease is None:
                return dict(released=False, resource_key=resource_key, task_id=task_id)
            _verify_grant_token(lease, clean_token)
            owner = self.db.task_owner(conn, spec.project_id, task_id)
            if owner is not None and owner["owner_gen"] != lease["owner_gen"]:
                # Requeue invalidates renewal and wake delivery immediately. The
                # previous holder can still surrender its exact grant before a new claim.
                released_claim = (owner["state"] in ("ready", "pending") and not owner["owner_thread"]
                                  and owner["owner_gen"] == lease["owner_gen"] + 1)
                if not released_claim:
                    raise StaleClaimError("resource lease belongs to a previous owner")
            count = conn.execute(
                f"DELETE FROM resource_leases WHERE {_LEASE_KEY} AND grant_token = ? AND owner_gen = ?",
                (*key, clean_token, lease["owner_gen"]),
            ).rowcount
            if count != 1:
                raise StaleClaimError("resource grant changed during release")
            return dict(released=True, resource_key=resource_key, task_id=task_id)

    def verify_fence(self, spec: ResourceProject, resource_key: str, *, epoch: int,
                     task_id: str | None = None, now: float | None = None) -> dict[str, Any]:
        with self.db.read() as conn:
            conn.execute("BEGIN")
            ts = _clock(now)
            resource = _resource(conn, spec, resource_key)
            physical = resource["physical_id"]
            current = _current_epoch(conn, physical)
            reason = "no_active_lease"
            if type(epoch) is not int or epoch <= 0 or epoch != current:
                reason = "epoch_mismatch"
            else:
                leases = conn.execute(
                    "SELECT holder_task_id, owner_gen, fence_epoch, guarantee FROM resource_leases "
                    "WHERE physical_resource_id = ? AND project_id = ? AND resource_key = ? "
                    "AND expires_at > ? AND (? IS NULL OR holder_task_id = ?)",
                    (physical, spec.project_id, resource_key, ts, task_id, task_id),
                )
                for lease in leases:
                    if resource["guarantee"] != "fenced" or lease["guarantee"] != "fenced":
                        reason = "advisory_resource"
                    elif lease["fence_epoch"] != epoch:
                        reason = "epoch_mismatch"
                    else:
                        owner = self.db.task_owner(conn, spec.project_id, lease["holder_task_id"])
                        if not _active_owner(owner, ts):
                            reason = "task_claim_inactive"
                        elif owner["owner_gen"] != lease["owner_gen"]:
                            reason = "owner_gen_mismatch"
                        else:
                            return dict(valid=True, reason="ok", fence_epoch=current)
            return dict(valid=False, reason=reason, fence_epoch=current)
