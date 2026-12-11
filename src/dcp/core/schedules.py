"""Durable periodic schedule store (e.g. 300s GitHub discovery fallback & maintenance).

No missed-cycle storms: recovering after downtime runs at most ONE due cycle
and advances `next_run_at` to `now + interval_seconds`.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .db import StateDB
from .errors import ConflictError, NotFoundError, StaleClaimError, ValidationError
from .schema import canonical_text, check_finite_number, check_text, loads_strict_json, require, sha256_json


_LOG = logging.getLogger(__name__)


SUPPORTED_SCHEDULE_KINDS = frozenset({"verify", "patrol", "observe_pr", "flush_wakes", "git_backup"})


def validate_schedule_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind not in SUPPORTED_SCHEDULE_KINDS:
        raise ValidationError(f"unsupported schedule kind: {kind} (expected {', '.join(sorted(SUPPORTED_SCHEDULE_KINDS))})")
    return kind


def _dispatch_id(schedule_id, due_at):
    return f"sched:{sha256_json([schedule_id, due_at])}"


def is_in_window(ts: float, window_hours: list[Any] | tuple[Any, ...], tz_offset_hours: float = 0.0) -> bool:
    """Return True if wall-clock timestamp `ts` falls in `[start_hour, end_hour)` at UTC+offset."""
    if len(window_hours) != 2:
        return True
    start = float(window_hours[0]) % 24.0
    end = float(window_hours[1]) % 24.0
    if start == end:
        return True
    local_hour = ((ts + tz_offset_hours * 3600.0) % 86400.0) / 3600.0
    if start < end:
        return start <= local_hour < end
    return local_hour >= start or local_hour < end


def next_window_start(ts: float, window_hours: list[Any] | tuple[Any, ...], tz_offset_hours: float = 0.0) -> float:
    """Return the earliest UTC timestamp strictly after `ts` when `window_hours` opens."""
    if len(window_hours) != 2:
        return ts
    start = float(window_hours[0]) % 24.0
    offset_sec = tz_offset_hours * 3600.0
    day_start_utc = (math.floor((ts + offset_sec) / 86400.0) * 86400.0) - offset_sec
    cand = day_start_utc + start * 3600.0
    if cand <= ts:
        cand += 86400.0
    return cand


@dataclass(frozen=True)
class ScheduleRecord:
    project_id: str
    schedule_id: str
    kind: str
    interval_seconds: float
    payload: dict[str, Any]
    enabled: bool
    next_run_at: float
    last_run_at: float | None
    cursor: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "schedule_id": self.schedule_id,
            "kind": self.kind,
            "interval_seconds": self.interval_seconds,
            "payload": self.payload,
            "enabled": self.enabled,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "cursor": self.cursor,
        }


def _validate_schedule_timing_payload(pl: dict[str, Any]) -> None:
    """Strictly validate common scheduling window/idle payload fields on write."""
    if "window_hours" in pl and pl["window_hours"] is not None:
        wh = pl["window_hours"]
        require(
            isinstance(wh, (list, tuple)) and len(wh) == 2,
            "schedule payload.window_hours must be a 2-element [start, end] list",
        )
        for idx, h in enumerate(wh):
            val = check_finite_number(h, f"schedule payload.window_hours[{idx}]")
            require(0.0 <= val <= 24.0, f"schedule payload.window_hours[{idx}] must be in [0, 24]")
    if "timezone_offset_hours" in pl and pl["timezone_offset_hours"] is not None:
        tz = check_finite_number(pl["timezone_offset_hours"], "schedule payload.timezone_offset_hours")
        require(-14.0 <= tz <= 14.0, "schedule payload.timezone_offset_hours must be in [-14, 14]")
    for bkey in ("idle_only", "check_global_idle"):
        if bkey in pl and pl[bkey] is not None:
            require(type(pl[bkey]) is bool, f"schedule payload.{bkey} must be a boolean")
    if "min_idle_seconds" in pl and pl["min_idle_seconds"] is not None:
        val = check_finite_number(pl["min_idle_seconds"], "schedule payload.min_idle_seconds")
        require(val >= 0.0, "schedule payload.min_idle_seconds must be >= 0")


class ScheduleStore:
    def __init__(self, db: StateDB) -> None:
        self.db = db

    def upsert(
        self,
        *,
        project_id: str,
        schedule_id: str,
        kind: str,
        interval_seconds: float,
        payload: dict[str, Any] | None = None,
        enabled: bool = True,
        next_run_at: float | None = None,
        now: float | None = None,
    ) -> ScheduleRecord:
        check_text(project_id, "project_id", allow_whitespace=False)
        check_text(schedule_id, "schedule_id", allow_whitespace=False)
        validate_schedule_kind(kind)
        iv = check_finite_number(interval_seconds, "interval_seconds")
        require(iv >= 5.0, "interval_seconds must be >= 5.0")
        ts = time.time() if now is None else now
        pl = dict(payload or {})
        _validate_schedule_timing_payload(pl)
        if next_run_at is not None:
            initial_next = check_finite_number(next_run_at, "next_run_at")
        elif isinstance(pl.get("window_hours"), (list, tuple)) and len(pl["window_hours"]) == 2:
            tz_off = float(pl.get("timezone_offset_hours", 0.0))
            initial_next = (
                ts + iv
                if is_in_window(ts, pl["window_hours"], tz_off)
                else next_window_start(ts, pl["window_hours"], tz_off)
            )
        else:
            initial_next = ts + iv
        with self.db.write() as conn:
            if not conn.execute("SELECT 1 FROM projects WHERE project_id = ?", (project_id,)).fetchone():
                raise NotFoundError(f"project not found: {project_id}")
            if next_run_at is not None:
                conn.execute(
                    "INSERT INTO schedules(project_id, schedule_id, kind, interval_seconds, "
                    "payload_json, enabled, next_run_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(project_id, schedule_id) DO UPDATE SET "
                    "kind = excluded.kind, interval_seconds = excluded.interval_seconds, "
                    "payload_json = excluded.payload_json, enabled = excluded.enabled, "
                    "next_run_at = excluded.next_run_at",
                    (
                        project_id,
                        schedule_id,
                        kind,
                        iv,
                        canonical_text(pl),
                        1 if enabled else 0,
                        initial_next,
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO schedules(project_id, schedule_id, kind, interval_seconds, "
                    "payload_json, enabled, next_run_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(project_id, schedule_id) DO UPDATE SET "
                    "kind = excluded.kind, interval_seconds = excluded.interval_seconds, "
                    "payload_json = excluded.payload_json, enabled = excluded.enabled",
                    (
                        project_id,
                        schedule_id,
                        kind,
                        iv,
                        canonical_text(pl),
                        1 if enabled else 0,
                        initial_next,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM schedules WHERE project_id = ? AND schedule_id = ?",
                (project_id, schedule_id),
            ).fetchone()
            return self._row_to_rec(row)

    def get(self, project_id: str, schedule_id: str) -> ScheduleRecord:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM schedules WHERE project_id = ? AND schedule_id = ?",
                (project_id, schedule_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"schedule not found: {project_id}/{schedule_id}")
            return self._row_to_rec(row)

    def delete(self, project_id: str, schedule_id: str) -> bool:
        with self.db.write() as conn:
            cur = conn.execute(
                "DELETE FROM schedules WHERE project_id = ? AND schedule_id = ?",
                (project_id, schedule_id),
            )
            return cur.rowcount > 0

    def claim_due(
        self,
        *,
        now: float | None = None,
        is_idle: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> list[ScheduleRecord]:
        """Atomically advance due schedules respecting optional off-peak `window_hours` and `idle_only`."""
        ts = time.time() if now is None else now
        due: list[ScheduleRecord] = []
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT s.* FROM schedules s "
                "JOIN projects p ON p.project_id = s.project_id "
                "WHERE p.state = 'active' AND s.enabled = 1 AND s.next_run_at <= ? "
                "ORDER BY s.next_run_at ASC",
                (ts,),
            ).fetchall()
            for r in rows:
                pl = loads_strict_json(r["payload_json"])
                if not isinstance(pl, dict):
                    pl = {}
                wh = pl.get("window_hours")
                try:
                    raw_tz = pl.get("timezone_offset_hours", 0.0)
                    tz_off = float(raw_tz) if raw_tz is not None else 0.0
                    if not math.isfinite(tz_off):
                        tz_off = 0.0
                except (TypeError, ValueError):
                    tz_off = 0.0
                if isinstance(wh, (list, tuple)) and len(wh) == 2:
                    try:
                        in_win = is_in_window(ts, wh, tz_off)
                        if not in_win:
                            nxt_win = next_window_start(ts, wh, tz_off)
                            conn.execute(
                                "UPDATE schedules SET next_run_at = ? WHERE project_id = ? AND schedule_id = ?",
                                (nxt_win, r["project_id"], r["schedule_id"]),
                            )
                            continue
                    except (TypeError, ValueError):
                        pass
                if bool(pl.get("idle_only", False)) and is_idle is not None:
                    if not is_idle(str(r["project_id"]), pl):
                        try:
                            defer_sec = max(30.0, float(pl.get("defer_seconds", 300.0)))
                        except (TypeError, ValueError):
                            defer_sec = 300.0
                        conn.execute(
                            "UPDATE schedules SET next_run_at = ? WHERE project_id = ? AND schedule_id = ?",
                            (ts + defer_sec, r["project_id"], r["schedule_id"]),
                        )
                        continue
                conn.execute(
                    "INSERT OR IGNORE INTO schedule_dispatch(project_id,schedule_id,due_at,kind,payload_json) "
                    "SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM operations WHERE project_id=? "
                    "AND operation_id=? AND json_extract(authority_json,'$.source')='schedule')",
                    (r["project_id"], r["schedule_id"], r["next_run_at"], r["kind"], r["payload_json"],
                     r["project_id"], _dispatch_id(r["schedule_id"], r["next_run_at"])),
                )
                nxt = ts + float(r["interval_seconds"])
                conn.execute(
                    "UPDATE schedules SET last_run_at = ?, next_run_at = ? "
                    "WHERE project_id = ? AND schedule_id = ?",
                    (ts, nxt, r["project_id"], r["schedule_id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM schedules WHERE project_id = ? AND schedule_id = ?",
                    (r["project_id"], r["schedule_id"]),
                ).fetchone()
                due.append(self._row_to_rec(updated))
        return due

    def dispatch_pending(self, ops, *, patrol_enabled):
        """Submit due work and consume its frozen outbox record in one transaction."""
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM schedule_dispatch ORDER BY rowid LIMIT 100").fetchall()
        for row in rows:
            pid, sid, due = row["project_id"], row["schedule_id"], row["due_at"]

            def consume(conn):
                return conn.execute(
                    "DELETE FROM schedule_dispatch WHERE project_id IS ? AND schedule_id IS ? AND due_at IS ?", (pid, sid, due),
                )

            def acknowledge(conn):
                if not consume(conn).rowcount:
                    raise StaleClaimError("schedule dispatch already consumed")

            try:
                if row["kind"] == "patrol" and not patrol_enabled(pid):
                    _LOG.info("Skipping disabled patrol dispatch %s/%s at %s", pid, sid, due)
                    with self.db.write() as conn:
                        acknowledge(conn)
                    continue
                aggregate = f"schedule:{sid}"
                if len(aggregate) > 256:
                    aggregate = f"schedule:{sha256_json(sid)}"
                payload = loads_strict_json(row["payload_json"])
                require(isinstance(payload, dict), "schedule dispatch payload must be an object")
                ops.submit(project_id=pid, operation_id=_dispatch_id(sid, due),
                           aggregate_key=aggregate, kind=row["kind"], payload=payload,
                           on_submit=acknowledge, authority={"source": "schedule", "schedule_id": sid, "due_at": due})
            except StaleClaimError:
                # Another coordinator won the claim. Refresh the batch next tick.
                break
            except (NotFoundError, ValidationError, ConflictError, ValueError, KeyError) as exc:
                _LOG.warning("Discarding invalid schedule dispatch %s/%s at %s: %s", pid, sid, due, exc)
                with self.db.write() as conn:
                    consume(conn)
            except Exception:
                _LOG.exception("Schedule dispatch %s/%s at %s failed, will retry next tick", pid, sid, due)

    def reset_timer(
        self, project_id: str, schedule_id: str, *, now: float | None = None
    ) -> bool:
        """Advance an enabled schedule's `next_run_at` to a full interval after `now` (e.g. after manual trigger)."""
        ts = time.time() if now is None else float(now)
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT interval_seconds, payload_json, enabled FROM schedules "
                "WHERE project_id = ? AND schedule_id = ?",
                (project_id, schedule_id),
            ).fetchone()
            if row is None or not bool(row["enabled"]):
                return False
            iv = float(row["interval_seconds"])
            pl = loads_strict_json(row["payload_json"])
            nxt = ts + iv
            if isinstance(pl, dict) and isinstance(pl.get("window_hours"), (list, tuple)) and len(pl["window_hours"]) == 2:
                try:
                    raw_tz = pl.get("timezone_offset_hours", 0.0)
                    tz_off = float(raw_tz) if raw_tz is not None else 0.0
                    if not is_in_window(nxt, pl["window_hours"], tz_off):
                        nxt = next_window_start(nxt, pl["window_hours"], tz_off)
                except (TypeError, ValueError):
                    pass
            conn.execute(
                "UPDATE schedules SET last_run_at = ?, next_run_at = ? "
                "WHERE project_id = ? AND schedule_id = ?",
                (ts, nxt, project_id, schedule_id),
            )
            return True

    def update_cursor(
        self, project_id: str, schedule_id: str, cursor: dict[str, Any] | None
    ) -> None:
        with self.db.write() as conn:
            self.update_cursor_in_tx(conn, project_id, schedule_id, cursor)

    @staticmethod
    def update_cursor_in_tx(conn, project_id, schedule_id, cursor):
        conn.execute(
            "UPDATE schedules SET cursor_json = ? WHERE project_id = ? AND schedule_id = ?",
            (canonical_text(cursor) if cursor is not None else None, project_id, schedule_id),
        )

    def list_schedules(self, project_id: str | None = None) -> list[ScheduleRecord]:
        with self.db.read() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM schedules WHERE project_id = ? ORDER BY schedule_id",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM schedules ORDER BY project_id, schedule_id").fetchall()
            return [self._row_to_rec(r) for r in rows]

    @staticmethod
    def _row_to_rec(row: Any) -> ScheduleRecord:
        return ScheduleRecord(
            project_id=row["project_id"],
            schedule_id=row["schedule_id"],
            kind=row["kind"],
            interval_seconds=float(row["interval_seconds"]),
            payload=loads_strict_json(row["payload_json"]),
            enabled=bool(row["enabled"]),
            next_run_at=float(row["next_run_at"]),
            last_run_at=float(row["last_run_at"]) if row["last_run_at"] is not None else None,
            cursor=loads_strict_json(row["cursor_json"]) if row["cursor_json"] else None,
        )
