"""Durable event inbox with race-free coalescing, preserved idempotency, and event leases.

Fixes all v2 adversarial findings:
- Separate `event_dedup` table preserves immutable `(project_id, event_id) -> payload_sha256`
  so redelivering an earlier event_id after coalescing NEVER raises a false 409 Conflict!
- Defers `pack_json()` until after dedup check so duplicate deliveries create zero CAS orphans.
- `fail()` checks if a newer pending event for the same `coalesce_key` already exists, preventing
  state regression / out-of-order replay.
- `lease_until` + `expire_event_leases()` prevent a crashed worker from permanently bricking a PR.
- `requeue_failed()` allows explicit operator recovery of failed events.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from .db import StateDB
from .errors import CapacityError, ConflictError, NotFoundError, StaleClaimError
from .schema import check_text, sha256_json


@dataclass(frozen=True)
class EventRecord:
    project_id: str
    event_id: str
    aggregate_key: str
    coalesce_key: str | None
    payload: Any
    source: str
    state: str
    coalesced_count: int
    attempts: int
    max_attempts: int
    claim_token: str | None
    lease_until: float | None
    available_at: float
    created_at: float
    updated_at: float
    last_error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "event_id": self.event_id,
            "aggregate_key": self.aggregate_key,
            "coalesce_key": self.coalesce_key,
            "payload": self.payload,
            "source": self.source,
            "state": self.state,
            "coalesced_count": self.coalesced_count,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "lease_until": self.lease_until,
            "available_at": self.available_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_error": self.last_error,
        }


class EventInbox:
    def __init__(self, db: StateDB, *, max_pending_per_project: int = 512) -> None:
        self.db = db
        self.max_pending_per_project = max_pending_per_project

    def enqueue(
        self,
        *,
        project_id: str,
        event_id: str,
        aggregate_key: str,
        payload: Any,
        source: str = "api",
        coalesce_key: str | None = None,
        max_attempts: int = 3,
        available_at: float | None = None,
        now: float | None = None,
    ) -> tuple[EventRecord, bool]:
        check_text(project_id, "project_id", allow_whitespace=False)
        check_text(event_id, "event_id", allow_whitespace=False)
        check_text(aggregate_key, "aggregate_key", allow_whitespace=False)
        check_text(source, "source", allow_whitespace=False)
        if coalesce_key is not None:
            check_text(coalesce_key, "coalesce_key", allow_whitespace=False)

        ts = time.time() if now is None else now
        avail = ts if available_at is None else available_at
        digest = sha256_json(payload)

        def existing(conn):
            dedup = conn.execute(
                "SELECT aggregate_key, payload_sha256, target_event_id FROM event_dedup "
                "WHERE project_id = ? AND event_id = ?",
                (project_id, event_id),
            ).fetchone()
            if dedup is not None:
                if dedup["aggregate_key"] == aggregate_key and dedup["payload_sha256"] == digest:
                    target = conn.execute(
                        "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                        (project_id, dedup["target_event_id"]),
                    ).fetchone()
                    if target is not None:
                        return self._row_to_event(target), False
                    return (
                        EventRecord(
                            project_id=project_id,
                            event_id=event_id,
                            aggregate_key=aggregate_key,
                            coalesce_key=coalesce_key,
                            payload=payload,
                            source=source,
                            state="coalesced",
                            coalesced_count=1,
                            attempts=0,
                            max_attempts=max_attempts,
                            claim_token=None,
                            lease_until=None,
                            available_at=avail,
                            created_at=ts,
                            updated_at=ts,
                            last_error=None,
                        ),
                        False,
                    )
                raise ConflictError(
                    f"event_id '{event_id}' already exists with different payload/aggregate"
                )

            return None

        with self.db.read() as conn:
            prior = existing(conn)
            if prior is not None:
                return prior
        with self.db.packed_write(payload) as (conn, packed):
            proj = conn.execute(
                "SELECT state FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"project not found: {project_id}")

            prior = existing(conn)
            if prior is not None:
                return prior
            inline, cas_sha = packed

            # 3. Coalesce into an existing pending row WITHOUT mutating old event_dedup hashes
            if coalesce_key is not None:
                pending_match = conn.execute(
                    "SELECT * FROM events WHERE project_id = ? AND aggregate_key = ? "
                    "AND coalesce_key = ? AND state = 'pending' ORDER BY created_at DESC LIMIT 1",
                    (project_id, aggregate_key, coalesce_key),
                ).fetchone()
                if pending_match is not None:
                    target_id = pending_match["event_id"]
                    conn.execute(
                        "UPDATE events SET payload_sha256 = ?, payload_inline = ?, "
                        "payload_cas_sha256 = ?, coalesced_count = coalesced_count + 1, "
                        "available_at = MIN(available_at, ?), updated_at = ? "
                        "WHERE project_id = ? AND event_id = ?",
                        (digest, inline, cas_sha, avail, ts, project_id, target_id),
                    )
                    conn.execute(
                        "INSERT INTO event_dedup(project_id, event_id, aggregate_key, "
                        "payload_sha256, target_event_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (project_id, event_id, aggregate_key, digest, target_id, ts),
                    )
                    updated = conn.execute(
                        "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                        (project_id, target_id),
                    ).fetchone()
                    return self._row_to_event(updated, payload=payload), False

            active_pending = conn.execute(
                "SELECT COUNT(*) FROM events WHERE project_id = ? AND state IN ('pending', 'running')",
                (project_id,),
            ).fetchone()[0]
            if active_pending >= self.max_pending_per_project:
                raise CapacityError(
                    f"project '{project_id}' pending event capacity ({self.max_pending_per_project}) reached"
                )

            conn.execute(
                "INSERT INTO events("
                "project_id, event_id, aggregate_key, coalesce_key, payload_sha256, "
                "payload_inline, payload_cas_sha256, source, state, coalesced_count, "
                "attempts, max_attempts, claim_token, lease_until, available_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, 0, ?, NULL, NULL, ?, ?, ?)",
                (
                    project_id,
                    event_id,
                    aggregate_key,
                    coalesce_key,
                    digest,
                    inline,
                    cas_sha,
                    source,
                    max_attempts,
                    avail,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO event_dedup(project_id, event_id, aggregate_key, "
                "payload_sha256, target_event_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, event_id, aggregate_key, digest, event_id, ts),
            )
            row = conn.execute(
                "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                (project_id, event_id),
            ).fetchone()
            return self._row_to_event(row, payload=payload), True

    def dispatch_id(self, event: EventRecord, kind: str, payload: Any) -> str:
        # A worker from before schema 11 might have committed the operation and
        # crashed before acknowledging the event. Keep its public operation ID.
        prefix = f"evop:{event.event_id}:"
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT operation_id,payload_inline,payload_cas_sha256 FROM operations "
                "WHERE project_id=? AND operation_id BETWEEN ? AND ? AND kind=? AND aggregate_key=? "
                "AND json_extract(authority_json,'$.event_id')=?",
                (event.project_id, prefix + "0", prefix + "9~", kind, event.aggregate_key, event.event_id),
            )
            for operation_id, inline, cold in rows:
                if operation_id[len(prefix):].isdigit():
                    previous = cold or sha256_json(self.db.unpack_json(inline, None))
                    if previous == sha256_json(payload):
                        return operation_id
        return f"evop:{sha256_json([event.event_id, event.payload])}"

    def claim_next(
        self,
        *,
        project_id: str | None = None,
        lease_seconds: float = 60.0,
        now: float | None = None,
    ) -> EventRecord | None:
        ts = time.time() if now is None else now
        lease_until = ts + lease_seconds
        token = uuid.uuid4().hex
        with self.db.write() as conn:
            params: list[Any] = [ts]
            proj_filter = ""
            if project_id is not None:
                proj_filter = "AND e.project_id = ?"
                params.append(project_id)
            row = conn.execute(
                f"""
                SELECT e.* FROM events e
                JOIN projects p ON p.project_id = e.project_id
                WHERE p.state = 'active'
                  AND e.state = 'pending'
                  AND e.available_at <= ?
                  {proj_filter}
                  AND NOT EXISTS (
                      SELECT 1 FROM events b
                      WHERE b.project_id = e.project_id
                        AND b.aggregate_key = e.aggregate_key
                        AND b.state IN ('running', 'failed')
                  )
                ORDER BY e.created_at ASC, e.event_id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE events SET state = 'running', attempts = attempts + 1, "
                "claim_token = ?, lease_until = ?, updated_at = ? "
                "WHERE project_id = ? AND event_id = ?",
                (token, lease_until, ts, row["project_id"], row["event_id"]),
            )
            updated = conn.execute(
                "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                (row["project_id"], row["event_id"]),
            ).fetchone()
        return self._row_to_event(updated)

    def complete(
        self, project_id: str, event_id: str, claim_token: str, *, now: float | None = None
    ) -> EventRecord:
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            self.ack_in_tx(conn, project_id, event_id, claim_token, ts)
            row = conn.execute(
                "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                (project_id, event_id),
            ).fetchone()
        return self._row_to_event(row)

    @staticmethod
    def ack_in_tx(conn, project_id, event_id, claim_token, now):
        cur = conn.execute(
            "UPDATE events SET state = 'succeeded', claim_token = NULL, lease_until = NULL, "
            "updated_at = ? WHERE project_id = ? AND event_id = ? "
            "AND state = 'running' AND claim_token = ?",
            (now, project_id, event_id, claim_token),
        )
        if cur.rowcount == 0:
            raise StaleClaimError(f"stale or invalid claim for event {project_id}/{event_id}")

    def fail(
        self,
        project_id: str,
        event_id: str,
        claim_token: str,
        error: str,
        *,
        retry_delay_seconds: float = 5.0,
        now: float | None = None,
    ) -> EventRecord:
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts, aggregate_key, coalesce_key FROM events "
                "WHERE project_id = ? AND event_id = ? AND state = 'running' AND claim_token = ?",
                (project_id, event_id, claim_token),
            ).fetchone()
            if row is None:
                raise StaleClaimError(f"stale or invalid claim for event {project_id}/{event_id}")

            # If a newer pending event for the same coalesce_key already arrived while we ran,
            # fold this stale failed event as 'coalesced' instead of creating out-of-order replay!
            if row["coalesce_key"] is not None:
                newer = conn.execute(
                    "SELECT 1 FROM events WHERE project_id = ? AND aggregate_key = ? "
                    "AND coalesce_key = ? AND state = 'pending' AND event_id != ? LIMIT 1",
                    (project_id, row["aggregate_key"], row["coalesce_key"], event_id),
                ).fetchone()
                if newer is not None:
                    conn.execute(
                        "UPDATE events SET state = 'coalesced', claim_token = NULL, "
                        "lease_until = NULL, last_error = ?, updated_at = ? "
                        "WHERE project_id = ? AND event_id = ?",
                        (error[:1000], ts, project_id, event_id),
                    )
                    updated = conn.execute(
                        "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                        (project_id, event_id),
                    ).fetchone()
                    return self._row_to_event(updated)

            if int(row["attempts"]) < int(row["max_attempts"]):
                new_state = "pending"
                avail = ts + retry_delay_seconds
            else:
                new_state = "failed"
                avail = ts
            conn.execute(
                "UPDATE events SET state = ?, claim_token = NULL, lease_until = NULL, "
                "available_at = ?, last_error = ?, updated_at = ? "
                "WHERE project_id = ? AND event_id = ?",
                (new_state, avail, error[:1000], ts, project_id, event_id),
            )
            updated = conn.execute(
                "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                (project_id, event_id),
            ).fetchone()
            return self._row_to_event(updated)

    def expire_event_leases(self, *, now: float | None = None) -> int:
        """Recover running events whose worker crashed past `lease_until`."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            cur_coalesced = conn.execute(
                "UPDATE events SET "
                "  state = 'coalesced', "
                "  claim_token = NULL, lease_until = NULL, "
                "  last_error = 'event_lease_expired', updated_at = ? "
                "WHERE state = 'running' AND lease_until IS NOT NULL AND lease_until <= ? "
                "  AND coalesce_key IS NOT NULL "
                "  AND EXISTS ("
                "    SELECT 1 FROM events AS newer "
                "    WHERE newer.project_id = events.project_id "
                "      AND newer.aggregate_key = events.aggregate_key "
                "      AND newer.coalesce_key = events.coalesce_key "
                "      AND newer.state = 'pending' "
                "      AND newer.event_id != events.event_id"
                "  )",
                (ts, ts),
            )
            cur_rest = conn.execute(
                "UPDATE events SET "
                "  state = CASE WHEN attempts < max_attempts THEN 'pending' ELSE 'failed' END, "
                "  claim_token = NULL, lease_until = NULL, available_at = ?, "
                "  last_error = 'event_lease_expired', updated_at = ? "
                "WHERE state = 'running' AND lease_until IS NOT NULL AND lease_until <= ?",
                (ts, ts, ts),
            )
            return cur_coalesced.rowcount + cur_rest.rowcount

    def requeue_failed(
        self, project_id: str, event_id: str, *, now: float | None = None
    ) -> EventRecord:
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            cur = conn.execute(
                "UPDATE events SET state = 'pending', attempts = 0, available_at = ?, "
                "last_error = NULL, updated_at = ? "
                "WHERE project_id = ? AND event_id = ? AND state = 'failed'",
                (ts, ts, project_id, event_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"failed event not found: {project_id}/{event_id}")
            row = conn.execute(
                "SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                (project_id, event_id),
            ).fetchone()
            return self._row_to_event(row)

    def stats(self, *, project_id: str | None = None) -> dict[str, int]:
        counts = {"pending": 0, "running": 0, "succeeded": 0, "failed": 0, "coalesced": 0}
        with self.db.read() as conn:
            if project_id is not None:
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS c FROM events WHERE project_id = ? GROUP BY state",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS c FROM events GROUP BY state"
                ).fetchall()
        for r in rows:
            counts[r["state"]] = int(r["c"])
        return counts

    def _row_to_event(self, row: Any, *, payload=...) -> EventRecord:
        if payload is ...:
            payload = self.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
        return EventRecord(
            project_id=row["project_id"],
            event_id=row["event_id"],
            aggregate_key=row["aggregate_key"],
            coalesce_key=row["coalesce_key"],
            payload=payload,
            source=row["source"],
            state=row["state"],
            coalesced_count=int(row["coalesced_count"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            claim_token=row["claim_token"],
            lease_until=float(row["lease_until"]) if row["lease_until"] is not None else None,
            available_at=float(row["available_at"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            last_error=row["last_error"],
        )
