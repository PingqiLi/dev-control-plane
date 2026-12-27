"""Lightweight host CPU/RAM/disk capacity admission gate with hot/cold directory separation.

Designed for shared runner hosts (e.g., 62 GiB RAM / 0 swap / tight SSD scratch partition):
- Enforces atomic SQLite-backed CPU & memory budget leases across concurrent processes.
- Checks live free disk space on `scratch_dir` (hot) and optional `archive_dir` (cold) before admission.
- Records explicit `cleanup_verified` receipts on release so container/worktree leaks remain auditable.
"""

from __future__ import annotations

import inspect
import math
import re
import shutil
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.contracts import CheckCommand
from ..core.errors import ConflictError, UnavailableError, ValidationError


_MEM_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgKMG]?)[bB]?\s*$")
_CPU_EPSILON = 1e-9


def effective_lane_priority(
    base_priority: int, cmd: CheckCommand, *, req_cpus: float, req_mem_mb: int
) -> int:
    """Favor short, lightweight checks and runs that have already cleared earlier stages."""
    prio = int(base_priority)
    if cmd.timeout_seconds <= 60.0 and req_cpus <= 1.0 and req_mem_mb <= 1024 and not cmd.effective_services():
        prio += 20
    if cmd.stage > 0:
        prio += min(int(cmd.stage) * 5, 15)
    return prio


def acquire_capacity(gate, lease_id, *, capacity_priority: int = 0, **kwargs):
    """Keep older gates compatible without retrying a possibly successful acquisition."""
    acquire = gate.acquire_blocking
    if capacity_priority:
        try:
            inspect.signature(acquire).bind_partial(priority=capacity_priority)
        except (TypeError, ValueError):
            pass
        else:
            kwargs["priority"] = capacity_priority
    return acquire(lease_id, **kwargs)


def parse_memory_mb(raw: str) -> int:
    """Parse Docker memory/tmpfs size strings (e.g. '4g', '512m', '1024m') into integer MiB."""
    m = _MEM_SIZE_RE.fullmatch(str(raw or ""))
    if not m:
        raise ValidationError(f"invalid memory size specification: {raw!r}")
    val = float(m.group(1))
    unit = m.group(2).lower()
    if val <= 0:
        raise ValidationError(f"memory size must be positive: {raw!r}")
    if unit == "g":
        return max(1, int(round(val * 1024.0)))
    if unit == "m":
        return max(1, int(round(val)))
    if unit == "k":
        return max(1, int(round(val / 1024.0)))
    return max(1, int(round(val / (1024.0 * 1024.0))))


def parse_cpus(raw: str) -> float:
    """Parse Docker `--cpus` string into positive finite float cores."""
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid cpus specification: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValidationError(f"cpus must be finite and positive: {raw!r}")
    return val


@dataclass(frozen=True)
class HostBudget:
    host_id: str
    max_cpu_cores: float
    max_memory_mb: int
    min_free_scratch_mb: int = 2048
    scratch_dir: Path | None = None
    archive_dir: Path | None = None
    backfill_aging_seconds: float = 60.0
    max_backfill_passes: int = 4


@dataclass(eq=False)
class _Waiter:
    cpu_cores: float
    memory_mb: int
    enqueued_at: float
    priority: int = 0
    backfill_passes: int = 0
    reserved_seq: int | None = None


@dataclass
class _BackfillLease:
    cpu_cores: float
    memory_mb: int
    admitted_seq: int
    lease_until: float


@dataclass(frozen=True)
class HostLease:
    lease_id: str
    host_id: str
    owner: str
    cpu_cores: float
    memory_mb: int
    acquired_at: float
    lease_until: float
    released_at: float | None = None
    cleanup_verified: bool = False


class CapacityRejected(ValidationError):
    """A lane can never fit the host's configured capacity."""


class CapacityUnavailable(UnavailableError):
    """The execution host lacks free scratch space for admission."""


class HostCapacityGate:
    """Process-safe SQLite host resource admission & hot/cold disk headroom guard."""

    def __init__(self, db_path: Path, budget: HostBudget) -> None:
        if (
            not math.isfinite(budget.max_cpu_cores)
            or budget.max_cpu_cores <= 0
            or budget.max_memory_mb <= 0
        ):
            raise ValidationError("host budget max_cpu_cores must be finite > 0 and max_memory_mb > 0")
        if not math.isfinite(budget.backfill_aging_seconds) or budget.backfill_aging_seconds < 0:
            raise ValidationError("host budget backfill_aging_seconds must be finite >= 0")
        if budget.max_backfill_passes < 0:
            raise ValidationError("host budget max_backfill_passes must be >= 0")
        self.db_path = db_path
        self.budget = budget
        self._wait_cond = threading.Condition()
        self._waiters: deque[_Waiter] = deque()
        self._backfill_leases: dict[str, _BackfillLease] = {}
        self._notify_gen: int = 0
        self._seq: int = 0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS host_leases (
                    lease_id TEXT PRIMARY KEY,
                    host_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    cpu_cores REAL NOT NULL,
                    memory_mb INTEGER NOT NULL,
                    acquired_at REAL NOT NULL,
                    lease_until REAL NOT NULL,
                    released_at REAL,
                    cleanup_verified INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_host_leases_active
                    ON host_leases(host_id, released_at, lease_until);
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.row_factory = sqlite3.Row
            yield conn

    def _check_disk_headroom(self) -> dict[str, int]:
        free_map: dict[str, int] = {}
        if self.budget.scratch_dir is not None:
            self.budget.scratch_dir.mkdir(parents=True, exist_ok=True)
            free_mb = shutil.disk_usage(self.budget.scratch_dir).free // (1024 * 1024)
            free_map["scratch_free_mb"] = free_mb
            if free_mb < self.budget.min_free_scratch_mb:
                raise CapacityUnavailable(
                    f"host {self.budget.host_id} scratch disk headroom too low: "
                    f"{free_mb} MiB free < required {self.budget.min_free_scratch_mb} MiB"
                )
        if self.budget.archive_dir is not None:
            self.budget.archive_dir.mkdir(parents=True, exist_ok=True)
            free_map["archive_free_mb"] = shutil.disk_usage(self.budget.archive_dir).free // (1024 * 1024)
        return free_map

    def acquire(
        self,
        lease_id: str,
        *,
        owner: str,
        cpu_cores: float,
        memory_mb: int,
        lease_seconds: float = 900.0,
        now: float | None = None,
    ) -> HostLease:
        if not math.isfinite(cpu_cores) or cpu_cores <= 0 or memory_mb <= 0:
            raise ValidationError("requested cpu_cores must be finite > 0 and memory_mb > 0")
        self._check_disk_headroom()
        ts = time.time() if now is None else now
        until = ts + max(10.0, lease_seconds)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Reap expired leases automatically (cleanup_verified remains 0 for expired ones)
                conn.execute(
                    "UPDATE host_leases SET released_at = ? "
                    "WHERE host_id = ? AND released_at IS NULL AND lease_until <= ?",
                    (ts, self.budget.host_id, ts),
                )
                row = conn.execute(
                    "SELECT COALESCE(SUM(cpu_cores), 0.0) AS used_cpu, "
                    "COALESCE(SUM(memory_mb), 0) AS used_mem "
                    "FROM host_leases WHERE host_id = ? AND released_at IS NULL",
                    (self.budget.host_id,),
                ).fetchone()
                used_cpu = float(row["used_cpu"])
                used_mem = int(row["used_mem"])
                if used_cpu + cpu_cores > self.budget.max_cpu_cores + _CPU_EPSILON:
                    raise ConflictError(
                        f"host {self.budget.host_id} CPU capacity exceeded: "
                        f"{used_cpu + cpu_cores:.1f}/{self.budget.max_cpu_cores:.1f} cores"
                    )
                if used_mem + memory_mb > self.budget.max_memory_mb:
                    raise ConflictError(
                        f"host {self.budget.host_id} memory capacity exceeded: "
                        f"{used_mem + memory_mb}/{self.budget.max_memory_mb} MiB"
                    )
                conn.execute(
                    "INSERT INTO host_leases("
                    "lease_id, host_id, owner, cpu_cores, memory_mb, acquired_at, lease_until"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (lease_id, self.budget.host_id, owner, float(cpu_cores), int(memory_mb), ts, until),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return HostLease(
            lease_id=lease_id,
            host_id=self.budget.host_id,
            owner=owner,
            cpu_cores=float(cpu_cores),
            memory_mb=int(memory_mb),
            acquired_at=ts,
            lease_until=until,
        )

    def release(
        self,
        lease_id: str,
        *,
        cleanup_verified: bool,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE host_leases SET released_at = COALESCE(released_at, ?), "
                    "cleanup_verified = ? WHERE lease_id = ?",
                    (ts, 1 if cleanup_verified else 0, lease_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        with self._wait_cond:
            self._backfill_leases.pop(lease_id, None)
            self._notify_waiters_locked()

    def renew(
        self,
        lease_id: str,
        *,
        lease_seconds: float = 300.0,
        now: float | None = None,
    ) -> bool:
        """Extend an active unreleased lease so long-running lanes stay accounted without oversized static TTLs."""
        ts = time.time() if now is None else now
        new_until = ts + max(30.0, float(lease_seconds))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                res = conn.execute(
                    "UPDATE host_leases SET lease_until = ? "
                    "WHERE lease_id = ? AND released_at IS NULL",
                    (new_until, lease_id),
                )
                conn.execute("COMMIT")
                updated = res.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if updated:
            with self._wait_cond:
                rec = self._backfill_leases.get(lease_id)
                if rec is not None:
                    rec.lease_until = new_until
        return updated

    def _active_usage(self, *, now: float | None = None) -> tuple[float, int]:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cpu_cores), 0.0) AS used_cpu, "
                "COALESCE(SUM(memory_mb), 0) AS used_mem "
                "FROM host_leases WHERE host_id = ? AND released_at IS NULL AND lease_until > ?",
                (self.budget.host_id, ts),
            ).fetchone()
        return float(row["used_cpu"]), int(row["used_mem"])

    def _prune_backfill_leases(self, now_wall: float) -> None:
        expired = [lid for lid, rec in self._backfill_leases.items() if rec.lease_until <= now_wall]
        for lid in expired:
            self._backfill_leases.pop(lid, None)

    def _eligible_waiter(
        self,
        used_cpu: float,
        used_mem: int,
        now_mono: float,
        now_wall: float,
    ) -> tuple[int, _Waiter] | None:
        """Select by priority, breaking ties and accounting for bypasses in arrival order."""
        self._prune_backfill_leases(now_wall)
        max_cpu = float(self.budget.max_cpu_cores) + _CPU_EPSILON
        max_mem = int(self.budget.max_memory_mb)
        aging = float(self.budget.backfill_aging_seconds)
        max_passes = int(self.budget.max_backfill_passes)

        def reserve_if_due(waiter: _Waiter) -> int | None:
            if waiter.reserved_seq is None and (
                now_mono - waiter.enqueued_at >= aging or waiter.backfill_passes >= max_passes
            ):
                waiter.reserved_seq = self._seq
            return waiter.reserved_seq

        waiters = list(self._waiters)
        highest = max((w.priority for w in waiters), default=0)
        candidates: list[tuple[int, _Waiter]] = []
        for idx, waiter in enumerate(waiters):
            if used_cpu + waiter.cpu_cores > max_cpu or used_mem + waiter.memory_mb > max_mem:
                continue
            allowed = True
            for earlier in waiters[:idx]:
                reserved_seq = reserve_if_due(earlier)
                if reserved_seq is not None:
                    bf_cpu = 0.0
                    bf_mem = 0
                    for rec in self._backfill_leases.values():
                        if rec.admitted_seq > reserved_seq:
                            bf_cpu += rec.cpu_cores
                            bf_mem += rec.memory_mb
                    if (
                        bf_cpu + waiter.cpu_cores + earlier.cpu_cores > max_cpu
                        or bf_mem + waiter.memory_mb + earlier.memory_mb > max_mem
                    ):
                        allowed = False
                        break
            if allowed:
                candidates.append((idx, waiter))
                # A runnable reservation stops priority jumps. Blocked reservations
                # still allow later requests that fit alongside them.
                if waiter.priority == highest or reserve_if_due(waiter) is not None:
                    break
        return min(candidates, key=lambda item: (-item[1].priority, item[0]), default=None)

    def _record_backfill(self, idx: int, lease: HostLease) -> None:
        self._seq += 1
        admitted_seq = self._seq
        self._backfill_leases[lease.lease_id] = _BackfillLease(
            cpu_cores=lease.cpu_cores,
            memory_mb=lease.memory_mb,
            admitted_seq=admitted_seq,
            lease_until=lease.lease_until,
        )
        max_passes = int(self.budget.max_backfill_passes)
        for earlier in list(self._waiters)[:idx]:
            earlier.backfill_passes += 1
            if earlier.reserved_seq is None and earlier.backfill_passes >= max_passes:
                earlier.reserved_seq = admitted_seq

    def _notify_waiters_locked(self) -> None:
        self._notify_gen += 1
        self._wait_cond.notify_all()

    def wake_waiters(self) -> None:
        with self._wait_cond:
            self._notify_waiters_locked()

    def acquire_blocking(
        self,
        lease_id: str,
        *,
        owner: str,
        cpu_cores: float,
        memory_mb: int,
        lease_seconds: float = 300.0,
        cancel_event: threading.Event | None = None,
        poll_interval: float = 2.0,
        priority: int = 0,
    ) -> tuple[HostLease | None, float]:
        """Bounded-backfill atomic admission wait with anti-starvation head reservation.

        Higher priorities go first within this gate, subject to earlier waiters' reservations.
        Rejects requests exceeding the host's total budget instead of silently granting an under-booked lease.
        """
        req_cpu = float(cpu_cores)
        req_mem = int(memory_mb)
        if not math.isfinite(req_cpu) or req_cpu <= 0 or req_mem <= 0:
            raise ValidationError("requested cpu_cores must be finite > 0 and memory_mb > 0")
        if cancel_event is not None and cancel_event.is_set():
            return None, 0.0
        if req_cpu > float(self.budget.max_cpu_cores) + _CPU_EPSILON:
            raise CapacityRejected(
                f"requested cpu_cores ({req_cpu:.1f}) exceeds host budget ({self.budget.max_cpu_cores:.1f})"
            )
        if req_mem > int(self.budget.max_memory_mb):
            raise CapacityRejected(
                f"requested memory_mb ({req_mem}) exceeds host budget ({self.budget.max_memory_mb})"
            )
        t0 = time.monotonic()
        waiter = _Waiter(cpu_cores=req_cpu, memory_mb=req_mem, enqueued_at=t0, priority=priority)
        poll_wait = max(0.05, poll_interval)
        with self._wait_cond:
            self._waiters.append(waiter)
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return None, time.monotonic() - t0
                    now_mono = time.monotonic()
                    now_wall = time.time()
                    used_cpu, used_mem = self._active_usage(now=now_wall)
                    eligible = self._eligible_waiter(used_cpu, used_mem, now_mono, now_wall)
                    if eligible is not None and eligible[1] is waiter:
                        idx = eligible[0]
                        try:
                            lease = self.acquire(
                                lease_id,
                                owner=owner,
                                cpu_cores=req_cpu,
                                memory_mb=req_mem,
                                lease_seconds=lease_seconds,
                            )
                        except ConflictError:
                            pass
                        else:
                            if idx > 0:
                                self._record_backfill(idx, lease)
                            return lease, time.monotonic() - t0
                    if cancel_event is None:
                        self._wait_cond.wait(timeout=poll_wait)
                    else:
                        gen = self._notify_gen
                        poll_deadline = time.monotonic() + poll_wait
                        while self._notify_gen == gen:
                            if cancel_event.is_set():
                                return None, time.monotonic() - t0
                            remaining = poll_deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            self._wait_cond.wait(timeout=min(remaining, 0.2))
            finally:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
                self._notify_waiters_locked()

    def clear_stale_leases(
        self,
        *,
        owner_prefix: str | None = None,
        exclude_prefix: str | None = None,
        active_owners: set[str] | None = None,
        now: float | None = None,
    ) -> int:
        """Release unreleased leases belonging to crashed prior boots scoped by `owner_prefix`."""
        ts = time.time() if now is None else now
        keep = set(active_owners or ())
        removed = 0
        removed_ids: list[str] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT lease_id, owner FROM host_leases WHERE host_id = ? AND released_at IS NULL",
                    (self.budget.host_id,),
                ).fetchall()
                for row in rows:
                    owner = str(row["owner"])
                    if owner in keep:
                        continue
                    if owner_prefix is not None and not owner.startswith(owner_prefix):
                        continue
                    if exclude_prefix is not None and owner.startswith(exclude_prefix):
                        continue
                    conn.execute(
                        "UPDATE host_leases SET released_at = ?, cleanup_verified = 0 WHERE lease_id = ?",
                        (ts, row["lease_id"]),
                    )
                    removed_ids.append(str(row["lease_id"]))
                    removed += 1
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if removed:
            with self._wait_cond:
                for lid in removed_ids:
                    self._backfill_leases.pop(lid, None)
                self._notify_waiters_locked()
        return removed

    def prune_released_leases(self, retention_seconds: float = 30 * 86400, *,
                              now: float | None = None, batch_size: int = 500) -> int:
        cutoff = (time.time() if now is None else now) - max(0, retention_seconds)
        with self._connect() as conn:
            return conn.execute(
                "DELETE FROM host_leases WHERE rowid IN (SELECT rowid FROM host_leases "
                "WHERE host_id=? AND released_at<? AND cleanup_verified=1 ORDER BY released_at LIMIT ?)",
                (self.budget.host_id, cutoff, max(1, min(batch_size, 5000))),
            ).rowcount

    def summary(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM host_leases WHERE host_id = ? AND released_at IS NULL AND lease_until > ?",
                (self.budget.host_id, ts),
            ).fetchall()
            unclean = conn.execute(
                "SELECT COUNT(*) FROM host_leases WHERE host_id = ? AND released_at IS NOT NULL AND cleanup_verified = 0",
                (self.budget.host_id,),
            ).fetchone()[0]
        used_cpu = sum(float(r["cpu_cores"]) for r in rows)
        used_mem = sum(int(r["memory_mb"]) for r in rows)
        disk: dict[str, int] = {}
        if self.budget.scratch_dir and self.budget.scratch_dir.exists():
            disk["scratch_free_mb"] = shutil.disk_usage(self.budget.scratch_dir).free // (1024 * 1024)
        if self.budget.archive_dir and self.budget.archive_dir.exists():
            disk["archive_free_mb"] = shutil.disk_usage(self.budget.archive_dir).free // (1024 * 1024)
        return {
            "host_id": self.budget.host_id,
            "active_leases": len(rows),
            "used_cpu_cores": used_cpu,
            "max_cpu_cores": self.budget.max_cpu_cores,
            "used_memory_mb": used_mem,
            "max_memory_mb": self.budget.max_memory_mb,
            "unclean_releases": int(unclean),
            "disk": disk,
        }
