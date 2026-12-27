"""Transactional Operation / ExecutionAttempt / Lease / LockKey / Uncertain state machine.

Hardened against all adversarial findings:
- Enforces BOTH `aggregate_key` fencing AND optional `lock_key` (e.g. `branch:main` or
  `resource-lock:main`) mutual exclusion at the SQLite claim transaction level.
- Indexed runnable candidates and exact-snapshot admission preserve project fairness and lock exclusivity.
- Supports live cancellation checks for heartbeat threads and resets `cancel_requested`
  when an operator requeues an `uncertain` operation.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .correlation import request_id
from .db import StateDB
from .errors import ConflictError, NotFoundError, StaleClaimError, ValidationError
from .schema import canonical_text, check_text, loads_strict_json, sha256_json

TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
OPERATION_STATES = ("queued", "running", "cancel_requested", "succeeded", "failed", "cancelled", "uncertain")


@dataclass(frozen=True)
class OperationRecord:
    project_id: str
    operation_id: str
    aggregate_key: str
    lock_key: str | None
    kind: str
    payload: Any
    authority: dict[str, Any]
    state: str
    version: int
    attempts: int
    claim_token: str | None
    worker_id: str | None
    lease_until: float | None
    result: Any
    error: str | None
    cancel_requested: bool
    available_at: float
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "operation_id": self.operation_id,
            "aggregate_key": self.aggregate_key,
            "lock_key": self.lock_key,
            "kind": self.kind,
            "payload": self.payload,
            "authority": self.authority,
            "state": self.state,
            "version": self.version,
            "attempts": self.attempts,
            "worker_id": self.worker_id,
            "lease_until": self.lease_until,
            "result": self.result,
            "error": self.error,
            "cancel_requested": self.cancel_requested,
            "available_at": self.available_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class OperationEngine:
    def __init__(self, db: StateDB) -> None:
        self.db = db
        self._last_claimed_project: dict[str, float] = {}
        self._last_claimed_project_light: dict[str, float] = {}

    def submit(
        self,
        *,
        project_id: str,
        operation_id: str,
        aggregate_key: str,
        kind: str,
        payload: Any,
        authority: dict[str, Any],
        lock_key: str | None = None,
        on_submit: Callable[[sqlite3.Connection], None] | None = None,
        post_idempotency_hook: Callable[[sqlite3.Connection, Any], None] | None = None,
        available_at: float | None = None,
        now: float | None = None,
    ) -> tuple[OperationRecord, bool]:
        check_text(project_id, "project_id", allow_whitespace=False)
        check_text(operation_id, "operation_id", allow_whitespace=False)
        check_text(aggregate_key, "aggregate_key", allow_whitespace=False)
        check_text(kind, "kind", allow_whitespace=False)
        if lock_key is not None:
            check_text(lock_key, "lock_key", allow_whitespace=False)

        ts = time.time() if now is None else now
        avail = ts if available_at is None else available_at
        new_sig = sha256_json(
            {"aggregate_key": aggregate_key, "lock_key": lock_key, "kind": kind, "payload": payload}
        )

        with self.db.packed_write(payload) as (conn, packed):
            if on_submit is not None:
                on_submit(conn)

            proj = conn.execute(
                "SELECT state FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise NotFoundError(f"project not found: {project_id}")

            existing = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                (project_id, operation_id),
            ).fetchone()
            if existing is not None:
                old_payload = self.db.unpack_json(
                    existing["payload_inline"], existing["payload_cas_sha256"]
                )
                old_sig = sha256_json(
                    {
                        "aggregate_key": existing["aggregate_key"],
                        "lock_key": existing["lock_key"],
                        "kind": existing["kind"],
                        "payload": old_payload,
                    }
                )
                if old_sig == new_sig:
                    return self.row_to_op(existing), False
                raise ConflictError(
                    f"operation '{operation_id}' already exists with different specification"
                )

            if post_idempotency_hook is not None:
                post_idempotency_hook(conn, payload)

            if kind == "deliver" and authority.get("mode") == "declarative_land" and isinstance(payload, dict):
                self._supersede_path_wait(conn, project_id, payload, ts)

            if kind == "patrol":
                active_patrol = conn.execute(
                    "SELECT * FROM operations WHERE project_id = ? AND aggregate_key = ? AND kind = 'patrol' "
                    "AND state IN ('queued', 'running', 'cancel_requested', 'uncertain') "
                    "ORDER BY created_at DESC, operation_id LIMIT 1",
                    (project_id, aggregate_key),
                ).fetchone()
                if active_patrol is not None:
                    return self.row_to_op(active_patrol), False

            # Freeze attribution at enqueue, independently of later task reassignment.
            # The existing-operation return above preserves the original snapshot on retry.
            recorded_authority = dict(authority)
            if rid := request_id.get():
                recorded_authority["request_id"] = rid
            recorded_authority.pop("task_session_at_submit", None)
            if kind in ("verify", "deliver"):
                tid = payload.get("task_id") if isinstance(payload, dict) else None
                if not tid and aggregate_key.startswith("task:"):
                    tid = aggregate_key[5:]
                if isinstance(tid, str) and tid:
                    task = conn.execute(
                        "SELECT owner_thread, context_json FROM tasks WHERE project_id=? AND task_id=?",
                        (project_id, tid),
                    ).fetchone()
                    if task:
                        ctx = json.loads(task["context_json"])
                        thread = task["owner_thread"] or ctx.get("last_owner_thread")
                        recorded_authority["task_session_at_submit"] = {
                            "thread": thread,
                            "harness": ctx.get("last_owner_harness") if thread == ctx.get("last_owner_thread") else None,
                            "current": bool(task["owner_thread"]),
                        }
            if kind == "deliver" and isinstance(payload, dict):
                att = payload.get("skip_ci_attestation")
                if (
                    isinstance(att, dict)
                    and att.get("authorized") is True
                    and isinstance(att.get("commit_sha"), str)
                    and att.get("commit_sha") == payload.get("commit_sha")
                    and isinstance(att.get("reason"), str)
                    and bool(att["reason"].strip())
                ):
                    recorded_authority["fast_lane"] = True
            auth_json = canonical_text(recorded_authority)
            inline, cas_sha = packed
            conn.execute(
                "INSERT INTO operations("
                "project_id, operation_id, aggregate_key, lock_key, kind, payload_inline, "
                "payload_cas_sha256, authority_json, state, version, attempts, available_at, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 1, 0, ?, ?, ?)",
                (
                    project_id,
                    operation_id,
                    aggregate_key,
                    lock_key,
                    kind,
                    inline,
                    cas_sha,
                    auth_json,
                    avail,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                (project_id, operation_id),
            ).fetchone()
        return self.row_to_op(row), True

    @staticmethod
    def _change_queued_wait(conn, pid, row, result, status, ts):
        """Versioned wake or retirement. A duplicate signal cannot change a claimed attempt."""
        queued = status == "ready"
        result["path_wait"]["status"] = status
        result.pop("path_conflict", None)
        result["path_wait"]["blockers"] = []
        if not queued:
            result["error_code"] = f"path_wait_{status}"
        changed = conn.execute(
            "UPDATE operations SET state=?, available_at=?, version=version+1, result_inline=?, "
            "cancel_requested=?, error=?, updated_at=? "
            "WHERE project_id=? AND operation_id=? AND state='queued' AND version=?",
            ("queued" if queued else "cancelled", ts, canonical_text(result), int(not queued), result.get("error_code"),
             ts, pid, row["operation_id"], row["version"]),
        )
        return changed.rowcount == 1

    @classmethod
    def notify_path_release(cls, conn, pid, holder, ts):
        """Called in the transaction releasing leases, before any new writer can take them."""
        from .path_wait import generation, queued_waits, task_at
        from .tasks.path_reservations import _PathReservations

        for row, result in list(queued_waits(conn, pid)):
            wait, tid = result["path_wait"], result["task_id"]
            if tid == holder:
                task = task_at(conn, pid, tid)
                if not task or generation(task) != wait["owner_gen"] or not task.claim_token:
                    cls._change_queued_wait(conn, pid, row, result, "cancelled", ts)
                continue
            if (wait["status"] != "waiting" or wait["deadline"] <= ts
                    or not any(b["holder_task_id"] == holder for b in wait["blockers"])):
                continue
            reservations = _PathReservations(conn, pid, excluding=tid, now=ts)
            if any(reservations.conflict([b["path"]]) or b["path"] in reservations.shared
                   for b in wait["blockers"]):
                continue
            cls._change_queued_wait(conn, pid, row, result, "ready", ts)

    def _supersede_path_wait(self, conn, pid, payload, ts):
        from .path_wait import matches_claim, queued_waits, task_at

        tid = payload.get("task_id")
        if not tid:
            return
        for row, result in list(queued_waits(conn, pid, tid=tid)):
            task = task_at(conn, pid, tid)
            if not matches_claim(task, payload, ts) or task.claim_token != payload.get("claim_token"):
                raise StaleClaimError("current claim required to replace a waiting delivery")
            wait = result["path_wait"]
            if (wait["commit_sha"] == payload.get("commit_sha")
                    and wait["owner_gen"] == payload["expected_owner_gen"]):
                raise ConflictError(f"delivery already waiting for paths: {row['operation_id']}")
            self._change_queued_wait(conn, pid, row, result, "superseded", ts)

    def defer_for_paths(self, op, *, paths, added_paths=(), now=None):
        """Suspend this attempt without holding a worker, an aggregate or a merge lock."""
        return self._path_wait(op, tuple(paths), tuple(added_paths), now, defer=True)

    def recheck_path_wait(self, op, *, paths, added_paths=(), now=None):
        """A result means already transitioned. None means continue normal delivery checks."""
        return self._path_wait(op, tuple(paths), tuple(added_paths), now, defer=False)

    def _path_wait(self, op, paths, added, now, *, defer):
        from .path_wait import limit_receipt, superseded_before_wait, validate_wait, wait_result, yield_candidate
        from .tasks import TaskBoard

        pid, oid = op.project_id, op.operation_id
        with self.db.write() as conn:
            ts = time.time() if now is None else float(now)
            lookup = "SELECT * FROM operations WHERE project_id=? AND operation_id=?"
            row = conn.execute(lookup, (pid, oid)).fetchone()
            if (not row or not op.claim_token or row["claim_token"] != op.claim_token
                    or row["state"] not in ("running", "cancel_requested") or row["lease_until"] <= ts):
                raise StaleClaimError("path wait requires a live operation claim")
            if row["cancel_requested"]:
                return self.finish_in_tx(conn, pid, oid, op.claim_token, outcome="cancelled",
                                         packed_result=(None, None), error="cancelled_by_request", now=ts)
            if row["version"] != op.version:
                raise StaleClaimError("path wait operation version changed")
            op = self.row_to_op(row)
            try:
                task, blockers = validate_wait(conn, op, paths, added, ts)
            except StaleClaimError as exc:
                result = {"delivered": False, "error_code": "path_wait_stale", "ownership_lost": True}
                return self.finish_in_tx(conn, pid, oid, op.claim_token, outcome="failed",
                                         packed_result=(canonical_text(result), None), error=str(exc), now=ts)
            if superseded_before_wait(self.db, conn, op, task, ts):
                result = {"delivered": False, "task_id": task.task_id, "error_code": "path_wait_superseded"}
                return self.finish_in_tx(conn, pid, oid, op.claim_token, outcome="cancelled", now=ts,
                                         packed_result=(canonical_text(result), None), error="path_wait_superseded")
            prior = (op.result or {}).get("path_wait")
            if not blockers and not defer and (not prior or prior["deadline"] > ts):
                return None
            result, available = wait_result(op, task, blockers, ts)
            wait = result["path_wait"]
            if wait["status"] == "timed_out":
                return self.finish_in_tx(conn, pid, oid, op.claim_token, outcome="failed", now=ts,
                                         packed_result=(canonical_text(result), None), error="path_wait_timeout")
            conn.execute(
                "UPDATE operations SET state='queued',version=version+1,claim_token=NULL,worker_id=NULL,"
                "lease_until=NULL,available_at=?,result_inline=?,result_cas_sha256=NULL,error=NULL,updated_at=? "
                "WHERE project_id=? AND operation_id=? AND version=? AND claim_token=?",
                (available, canonical_text(result), ts, pid, oid, op.version, op.claim_token),
            )
            conn.execute("UPDATE execution_attempts SET state='cancelled',ended_at=?,error='deferred_for_paths' "
                         "WHERE claim_token=? AND state='running'", (ts, op.claim_token))
            self.db.append_audit(project_id=pid, entity_type="task", entity_id=task.task_id, action="task.path_wait",
                                 actor="dcp", reason=wait["status"], now=ts, conn=conn,
                                 diff={"operation_id": oid, "commit_sha": wait["commit_sha"],
                                       "holders": [b["holder_task_id"] for b in blockers], "retry": wait["retries"]})
            candidate = yield_candidate(conn, pid, task.task_id, ts) if blockers else None
            if candidate:
                _, loser, prefix, loser_row, receipt = candidate
                TaskBoard(self.db).release_task_paths(
                    pid, loser.task_id, claim_token=loser.claim_token, paths=[prefix], conn=conn, now=ts,
                    reason=f"Break delivery wait cycle for {loser_row['operation_id']}", actor="dcp",
                )
                receipt["path_wait"]["yielded_paths"] = [prefix]
                limit_receipt(receipt)
                conn.execute("UPDATE operations SET result_inline=?,version=version+1,updated_at=? WHERE project_id=? "
                             "AND operation_id=? AND state='queued' AND version=?",
                             (canonical_text(receipt), ts, pid, loser_row["operation_id"], loser_row["version"]))
            return self.row_to_op(conn.execute(lookup, (pid, oid)).fetchone())

    def get(self, project_id: str, operation_id: str) -> OperationRecord:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                (project_id, operation_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"operation not found: {project_id}/{operation_id}")
            return self.row_to_op(row)

    def is_cancel_requested(self, project_id: str, operation_id: str) -> bool:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT cancel_requested, state FROM operations "
                "WHERE project_id = ? AND operation_id = ?",
                (project_id, operation_id),
            ).fetchone()
            if row is None:
                return True
            return bool(row["cancel_requested"]) or row["state"] == "cancel_requested"

    def list(
        self, *, project_id: str | None = None, state: str | None = None, kind: str | None = None, limit: int = 50
    ) -> list[OperationRecord]:
        clauses = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if state is not None:
            if state not in OPERATION_STATES:
                raise ValidationError(f"invalid operation state {state!r}; choose from {', '.join(OPERATION_STATES)}")
            clauses.append("state = ?")
            params.append(state)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM operations {where} ORDER BY created_at DESC LIMIT ?", params
            ).fetchall()
            return [self.row_to_op(r) for r in rows]

    def delivery_board(self, project_id: str) -> list[dict[str, Any]]:
        """Read live operations, recent outcomes, and the latest holder per serialized resource lock."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                WITH recent AS (
                    SELECT operation_id FROM operations WHERE project_id = :pid
                      AND state IN ('succeeded', 'failed', 'cancelled')
                      AND (kind != 'patrol' OR state = 'failed')
                    ORDER BY updated_at DESC, operation_id LIMIT 12
                ), serialized_locks AS (
                    SELECT o.operation_id, ROW_NUMBER() OVER (
                        PARTITION BY o.lock_key ORDER BY a.started_at DESC, o.operation_id
                    ) AS position
                    FROM operations o JOIN execution_attempts a
                      ON a.project_id=o.project_id AND a.operation_id=o.operation_id AND a.attempt_no=o.attempts
                    WHERE o.project_id=:pid
                      AND o.kind != 'patrol'
                      AND o.lock_key IS NOT NULL AND o.lock_key != ''
                      AND o.lock_key NOT LIKE 'branch:%'
                      AND o.state IN ('succeeded', 'failed', 'cancelled')
                ), selected AS (
                    SELECT operation_id FROM operations WHERE project_id=:pid
                      AND state IN ('queued','running','cancel_requested','uncertain')
                      AND (kind != 'patrol' OR state = 'uncertain')
                    UNION SELECT operation_id FROM recent
                    UNION SELECT operation_id FROM serialized_locks WHERE position=1
                )
                SELECT o.*, a.worker_id AS attempt_worker, a.started_at AS attempt_started
                FROM selected s JOIN operations o ON o.project_id=:pid AND o.operation_id=s.operation_id
                LEFT JOIN execution_attempts a ON a.project_id=o.project_id AND a.operation_id=o.operation_id
                     AND a.attempt_no=o.attempts
                ORDER BY o.updated_at DESC, o.operation_id
                """, {"pid": project_id},
            ).fetchall()
            return [
                {**self.row_to_op(r).to_dict(), "attempt_worker": r["attempt_worker"],
                 "attempt_started": r["attempt_started"]}
                for r in rows
            ]

    def list_by_states(
        self, *, project_id: str, states: tuple[str, ...]
    ) -> list[OperationRecord]:
        """Return ALL operations for `project_id` matching `states` without truncation (e.g. uncertain/active ops)."""
        if not states:
            return []
        placeholders = ",".join("?" for _ in states)
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM operations WHERE project_id = ? AND state IN ({placeholders}) "
                "ORDER BY created_at DESC",
                [project_id, *states],
            ).fetchall()
            return [self.row_to_op(r) for r in rows]

    # Treat available_at as a residual filter so the queue index supplies FIFO order.
    _RUNNABLE = """
        o.state = 'queued' AND +o.available_at <= ?
        AND NOT EXISTS (SELECT 1 FROM operations b WHERE b.project_id = o.project_id
            AND b.aggregate_key = o.aggregate_key AND b.state IN ('running','cancel_requested','uncertain'))
        AND (o.lock_key IS NULL OR NOT EXISTS (SELECT 1 FROM operations b WHERE b.project_id = o.project_id
            AND b.lock_key = o.lock_key AND b.state IN ('running','cancel_requested','uncertain')))
    """

    def project_claim_priority(self, project_id: str, *, lightweight_only: bool = False) -> float:
        table = self._last_claimed_project_light if lightweight_only else self._last_claimed_project
        return table.get(project_id, 0.0)

    def runner_candidates(self, project_id: str, *, now: float, batch_size: int = 32):
        """Keyset pagination releases the read transaction before each plan preview."""
        cursor = None
        while True:
            after = " AND (o.created_at, o.operation_id) > (?, ?)" if cursor else ""
            with self.db.read() as conn:
                rows = conn.execute(
                    f"SELECT o.* FROM operations o WHERE {self._RUNNABLE} "
                    f"AND o.project_id = ? AND o.kind = 'verify'{after} "
                    "ORDER BY o.created_at, o.operation_id LIMIT ?",
                    (now, project_id, *(cursor or ()), batch_size),
                ).fetchall()
            for row in rows:
                yield self.row_to_op(row)
            if len(rows) < batch_size:
                return
            cursor = rows[-1]["created_at"], rows[-1]["operation_id"]

    _LIGHTWEIGHT_FILTER = (
        " AND (o.kind NOT IN ('verify', 'deliver')"
        " OR (o.kind = 'deliver' AND ("
        "json_extract(o.authority_json, '$.fast_lane') = 1"
        " OR (json_extract(o.authority_json, '$.fast_lane') IS NULL"
        " AND json_extract(o.payload_inline, '$.skip_ci_attestation.authorized') = 1)"
        ")))"
    )

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: float = 120.0,
        kinds: set[str] | frozenset[str] | None = None,
        project_id: str | None = None,
        project_ids: set[str] | frozenset[str] | None = None,
        operation_id: str | None = None,
        attempt_snapshots: dict[tuple[str, str, int, float], str] | None = None,
        lightweight_only: bool = False,
        now: float | None = None,
    ) -> OperationRecord | None:
        """Starvation-free cross-project claim respecting aggregate, lock_key & project-set fencing."""
        if kinds is not None and not kinds:
            return None
        if project_ids is not None:
            if not project_ids:
                return None
            if project_id is not None and project_id not in project_ids:
                return None

        ts = time.time() if now is None else now
        lease_until = ts + lease_seconds
        token = uuid.uuid4().hex
        with self.db.write() as conn:
            def snapshot_key(row):
                return row["project_id"], row["operation_id"], row["version"], row["project_updated_at"]

            candidates = []
            if project_id is not None:
                allowed = {project_id}
            else:
                allowed = project_ids
            kind_filter = ""
            if kinds:
                kind_filter = " AND o.kind IN (" + ",".join("?" for _ in kinds) + ")"
            op_filter = " AND o.operation_id=?" if operation_id is not None else ""
            op_args = (operation_id,) if operation_id is not None else ()
            lightweight_filter = self._LIGHTWEIGHT_FILTER if lightweight_only else ""
            # Keep operations as the outer scan. A project-first join can force SQLite
            # to collect and sort every runnable row even when the query needs only one.
            query = (
                "SELECT o.*, p.updated_at AS project_updated_at FROM operations o "
                "CROSS JOIN projects p ON o.project_id=p.project_id "
                f"WHERE p.state='active' AND {self._RUNNABLE} AND o.project_id=?"
                f"{kind_filter}{op_filter}{lightweight_filter}"
            )
            if attempt_snapshots is not None:
                # Recheck precisely the rows previewed outside this transaction, including locks.
                for key in attempt_snapshots:
                    pid, op_id, version, project_version = key
                    if allowed is not None and pid not in allowed:
                        continue
                    if operation_id is not None and op_id != operation_id:
                        continue
                    row = conn.execute(
                        query + " AND o.operation_id=? AND o.version=? AND p.updated_at=?",
                        (ts, pid, *(kinds or ()), *op_args, op_id, version, project_version),
                    ).fetchone()
                    if row:
                        candidates.append(row)
            else:
                projects = allowed if allowed is not None else (
                    row[0] for row in conn.execute("SELECT project_id FROM projects WHERE state='active'")
                )
                for pid in projects:
                    row = conn.execute(query + " ORDER BY o.created_at, o.operation_id LIMIT 1",
                                       (ts, pid, *(kinds or ()), *op_args)).fetchone()
                    if row:
                        candidates.append(row)
            if not candidates:
                return None

            chosen = min(
                candidates,
                key=lambda r: (
                    self.project_claim_priority(r["project_id"], lightweight_only=lightweight_only),
                    float(r["created_at"]),
                ),
            )
            attempt_no = int(chosen["attempts"]) + 1
            conn.execute(
                "UPDATE operations SET state = 'running', version = version + 1, "
                "attempts = ?, claim_token = ?, worker_id = ?, lease_until = ?, updated_at = ? "
                "WHERE project_id = ? AND operation_id = ? AND state = 'queued'",
                (
                    attempt_no,
                    token,
                    worker_id,
                    lease_until,
                    ts,
                    chosen["project_id"],
                    chosen["operation_id"],
                ),
            )
            conn.execute(
                "INSERT INTO execution_attempts("
                "project_id, operation_id, attempt_no, claim_token, worker_id, state, "
                "started_at, lease_until"
                ") VALUES (?, ?, ?, ?, ?, 'running', ?, ?)",
                (
                    chosen["project_id"],
                    chosen["operation_id"],
                    attempt_no,
                    token,
                    worker_id,
                    ts,
                    lease_until,
                ),
            )
            if attempt_snapshots is not None:
                digest = attempt_snapshots[snapshot_key(chosen)]
                # Give the immutable snapshot the same lifetime as its execution_attempt,
                # including lease expiry, requeue and terminal history pruning.
                self.db.pin_cas(conn, "attempt_snapshot", token, [digest], now=ts)
            priority_map = self._last_claimed_project_light if lightweight_only else self._last_claimed_project
            priority_map[chosen["project_id"]] = ts
            updated = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                (chosen["project_id"], chosen["operation_id"]),
            ).fetchone()
            return self.row_to_op(updated)

    def demote_fast_lane(
        self,
        project_id: str,
        operation_id: str,
        claim_token: str,
        *,
        now: float | None = None,
    ) -> OperationRecord:
        """Clear fast-lane hint and return a claimed operation cleanly to the normal queue."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ? "
                "AND claim_token = ? AND state IN ('running', 'cancel_requested')",
                (project_id, operation_id, claim_token),
            ).fetchone()
            if row is None:
                raise StaleClaimError(f"stale claim for operation {project_id}/{operation_id}")
            if row["cancel_requested"] or row["state"] == "cancel_requested":
                return self.finish_in_tx(
                    conn, project_id, operation_id, claim_token,
                    outcome="cancelled", packed_result=(None, None), error="cancelled_by_request", now=ts,
                )
            conn.execute(
                "UPDATE operations SET state='queued', version=version+1, claim_token=NULL, worker_id=NULL, "
                "lease_until=NULL, authority_json=json_set(authority_json, '$.fast_lane', json('false')), "
                "updated_at=? WHERE project_id=? AND operation_id=? AND claim_token=? AND state='running'",
                (ts, project_id, operation_id, claim_token),
            )
            conn.execute(
                "UPDATE execution_attempts SET state='cancelled', ended_at=?, error='demoted_from_fast_lane' "
                "WHERE claim_token=? AND state='running'",
                (ts, claim_token),
            )
            updated = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                (project_id, operation_id),
            ).fetchone()
            return self.row_to_op(updated)

    def attempt_snapshot(self, claim_token: str) -> Any:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT sha256 FROM cas_pins WHERE owner_type='attempt_snapshot' AND owner_id=?",
                (claim_token,),
            ).fetchone()
        return self.db.cas.get_json(row["sha256"]) if row else None

    def renew_lease(
        self,
        project_id: str,
        operation_id: str,
        claim_token: str,
        *,
        lease_seconds: float = 120.0,
        now: float | None = None,
    ) -> tuple[float, bool]:
        """Renew lease and return `(new_lease_until, cancel_requested)`."""
        ts = time.time() if now is None else now
        new_until = ts + lease_seconds
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT state, cancel_requested FROM operations "
                "WHERE project_id = ? AND operation_id = ? AND claim_token = ? "
                "AND state IN ('running', 'cancel_requested')",
                (project_id, operation_id, claim_token),
            ).fetchone()
            if row is None:
                raise StaleClaimError("cannot renew lease: claim expired or superseded")
            conn.execute(
                "UPDATE operations SET lease_until = ?, updated_at = ? "
                "WHERE project_id = ? AND operation_id = ? AND claim_token = ?",
                (new_until, ts, project_id, operation_id, claim_token),
            )
            conn.execute(
                "UPDATE execution_attempts SET lease_until = ? WHERE claim_token = ?",
                (new_until, claim_token),
            )
            cancelled = bool(row["cancel_requested"]) or row["state"] == "cancel_requested"
            return new_until, cancelled

    def _reconcile_operation(self, conn, row, *, loaded_content=None):
        operation = self.row_to_op(row, loaded_content=loaded_content)
        if operation.kind == "deliver":
            from .tasks.path_reservations import reconcile_path_hold

            reconcile_path_hold(conn, operation, operation.updated_at)
        return operation

    def requeue_for_maintenance(
        self, project_id: str, operation_id: str, claim_token: str, *, now: float | None = None,
    ) -> OperationRecord | None:
        """Release a running claim only while no merge or cancellation has been recorded."""
        ts = time.time() if now is None else now
        with self.db.write() as conn:
            if conn.execute(
                "SELECT 1 FROM merge_intents WHERE project_id=? AND intent_id=?",
                (project_id, f"mi:{operation_id}"),
            ).fetchone():
                return None
            cur = conn.execute(
                "UPDATE operations SET state='queued', version=version+1, "
                "claim_token=NULL, worker_id=NULL, lease_until=NULL, error=NULL, updated_at=? "
                "WHERE project_id=? AND operation_id=? AND claim_token=? "
                "AND state='running' AND cancel_requested=0",
                (ts, project_id, operation_id, claim_token),
            )
            if not cur.rowcount:
                return None
            conn.execute(
                "UPDATE execution_attempts SET state='cancelled', ended_at=?, error='requeued_for_maintenance' "
                "WHERE claim_token=?", (ts, claim_token),
            )
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id=? AND operation_id=?", (project_id, operation_id),
            ).fetchone()
            return self._reconcile_operation(conn, row)

    def finish(
        self,
        project_id: str,
        operation_id: str,
        claim_token: str,
        *,
        outcome: str,
        result: Any = None,
        error: str | None = None,
        on_finish: Callable[[sqlite3.Connection], None] | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        with self.db.packed_write(result) as (conn, packed):
            return self.finish_in_tx(conn, project_id, operation_id, claim_token, outcome=outcome,
                                     packed_result=packed, error=error, on_finish=on_finish, now=now)

    def finish_in_tx(
        self, conn: sqlite3.Connection, project_id: str, operation_id: str, claim_token: str, *,
        outcome: str, packed_result: tuple[str | None, str | None], error: str | None = None,
        on_finish: Callable[[sqlite3.Connection], None] | None = None, now: float | None = None,
        loaded_content: tuple[Any, Any] | None = None,
    ) -> OperationRecord:
        if outcome not in ("succeeded", "failed", "cancelled", "uncertain"):
            raise ValidationError(f"invalid execution outcome: {outcome}")
        ts = time.time() if now is None else now
        res_inline, res_cas = packed_result
        cur = conn.execute(
            "UPDATE operations SET state = ?, version = version + 1, "
            "claim_token = NULL, worker_id = NULL, lease_until = NULL, "
            "result_inline = ?, result_cas_sha256 = ?, error = ?, updated_at = ? "
            "WHERE project_id = ? AND operation_id = ? AND claim_token = ? "
            "AND state IN ('running', 'cancel_requested')",
            (
                outcome,
                res_inline,
                res_cas,
                error[:1000] if error else None,
                ts,
                project_id,
                operation_id,
                claim_token,
            ),
        )
        if cur.rowcount == 0:
            raise StaleClaimError(
                f"stale claim for operation {project_id}/{operation_id}; late write rejected"
            )
        conn.execute(
            "UPDATE execution_attempts SET state = ?, ended_at = ?, "
            "result_cas_sha256 = ?, error = ? WHERE claim_token = ?",
            (outcome, ts, res_cas, error[:1000] if error else None, claim_token),
        )
        if on_finish is not None:
            on_finish(conn)
        row = conn.execute(
            "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
            (project_id, operation_id),
        ).fetchone()
        return self._reconcile_operation(conn, row, loaded_content=loaded_content)

    def expire_leases(self, *, now: float | None = None) -> list[OperationRecord]:
        ts = time.time() if now is None else now
        expired: list[OperationRecord] = []
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT * FROM operations WHERE state IN ('running', 'cancel_requested') "
                "AND lease_until IS NOT NULL AND lease_until <= ?",
                (ts,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE operations SET state = 'uncertain', version = version + 1, "
                    "claim_token = NULL, worker_id = NULL, lease_until = NULL, "
                    "error = 'lease_expired_unverified', updated_at = ? "
                    "WHERE project_id = ? AND operation_id = ?",
                    (ts, row["project_id"], row["operation_id"]),
                )
                conn.execute(
                    "UPDATE execution_attempts SET state = 'uncertain', ended_at = ?, "
                    "error = 'lease_expired_unverified' WHERE claim_token = ?",
                    (ts, row["claim_token"]),
                )
                updated = conn.execute(
                    "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
                    (row["project_id"], row["operation_id"]),
                ).fetchone()
                expired.append(self._reconcile_operation(conn, updated))
        return expired

    def request_cancel(
        self,
        project_id: str,
        operation_id: str,
        *,
        cancel_source: str | None = None,
        cancel_reason: str | None = None,
        on_cancelled: Callable[[sqlite3.Connection, OperationRecord], None] | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        from .continuation_recovery import normalize_cancel_provenance

        norm_source, norm_reason = normalize_cancel_provenance(cancel_source, cancel_reason)
        with self.db.write() as conn:
            return self.request_cancel_in_tx(
                conn, project_id, operation_id, cancel_source=norm_source, cancel_reason=norm_reason,
                on_cancelled=on_cancelled, now=now,
            )

    def request_cancel_in_tx(
        self, conn: sqlite3.Connection, project_id: str, operation_id: str, *,
        cancel_source: str, cancel_reason: str | None = None, superseded_by: str | None = None,
        on_cancelled: Callable[[sqlite3.Connection, OperationRecord], None] | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        """Apply trusted cancellation provenance under the caller's write lock."""
        ts = time.time() if now is None else now
        row = conn.execute(
            "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
            (project_id, operation_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"operation not found: {project_id}/{operation_id}")
        state = row["state"]
        auth = loads_strict_json(row["authority_json"]) if row["authority_json"] else {}
        if not isinstance(auth, dict):
            auth = {}
        if superseded_by:
            auth["superseded_by"] = superseded_by
        if state in ("queued", "running"):
            auth = {
                **auth,
                "cancel_source": cancel_source,
                "cancelled_at": ts,
                **({"cancel_reason": cancel_reason} if cancel_reason else {}),
            }
        result = loads_strict_json(row["result_inline"]) if row["result_inline"] and state == "queued" else None
        if (state == "queued" and isinstance(result, dict) and isinstance(result.get("path_wait"), dict)
                and result["path_wait"].get("version") == 1):
            status = "superseded" if superseded_by else "cancelled"
            self._change_queued_wait(conn, project_id, row, result, status, ts)
            conn.execute(
                "UPDATE operations SET authority_json = ? WHERE project_id = ? AND operation_id = ?",
                (canonical_text(auth), project_id, operation_id),
            )
        elif state == "queued":
            error = "superseded_by_newer_commit" if superseded_by else row["error"]
            conn.execute(
                "UPDATE operations SET state = 'cancelled', cancel_requested = 1, "
                "error = ?, authority_json = ?, version = version + 1, updated_at = ? "
                "WHERE project_id = ? AND operation_id = ?",
                (error, canonical_text(auth), ts, project_id, operation_id),
            )
        elif state == "running":
            conn.execute(
                "UPDATE operations SET state = 'cancel_requested', cancel_requested = 1, "
                "authority_json = ?, version = version + 1, updated_at = ? "
                "WHERE project_id = ? AND operation_id = ?",
                (canonical_text(auth), ts, project_id, operation_id),
            )
        elif superseded_by:
            # A previous cancellation retains its provenance, even after it finishes.
            conn.execute(
                "UPDATE operations SET authority_json=?, version=version+1, updated_at=? "
                "WHERE project_id=? AND operation_id=?",
                (canonical_text(auth), ts, project_id, operation_id),
            )
        if state in ("running", "queued") and row["kind"] in ("verify", "deliver"):
            # The checkpoint transaction may have committed just before the
            # cancel request. Veto only this operation's interrupted evidence.
            conn.execute(
                "UPDATE verification_runs SET summary_json=json_set(summary_json,'$.lane_reuse_blocked',1) "
                "WHERE project_id=? AND aggregate_key=? AND status='failed' "
                "AND json_valid(summary_json) AND json_extract(summary_json,'$.maintenance_operation_id')=?",
                (project_id, row["aggregate_key"], operation_id),
            )
        updated = conn.execute(
            "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?",
            (project_id, operation_id),
        ).fetchone()
        rec = self.row_to_op(updated)
        if superseded_by and state in ("running", "cancel_requested"):
            # An in-flight run has no maintenance_operation_id until it settles.
            # Fence the old candidate before its worker can relinquish the claim.
            conn.execute(
                "UPDATE verification_runs SET summary_json=json_set(summary_json,'$.lane_reuse_blocked',1) "
                "WHERE project_id=? AND aggregate_key=? AND commit_sha=? AND status='running'",
                (project_id, rec.aggregate_key, rec.payload["commit_sha"]),
            )
        if state in ("queued", "running") and on_cancelled is not None:
            on_cancelled(conn, rec)
        return rec

    def resolve_uncertain(
        self,
        project_id: str,
        operation_id: str,
        *,
        expected_version: int,
        outcome: str,
        evidence: dict[str, Any],
        now: float | None = None,
    ) -> OperationRecord:
        with self.db.packed_write(evidence) as (conn, packed):
            return self.resolve_uncertain_in_tx(
                conn, project_id, operation_id, expected_version=expected_version,
                outcome=outcome, packed_result=packed, now=now,
            )

    def resolve_uncertain_in_tx(
        self, conn: sqlite3.Connection, project_id: str, operation_id: str, *,
        expected_version: int, outcome: str, packed_result: tuple[str | None, str | None],
        now: float | None = None,
        loaded_content: tuple[Any, Any] | None = None,
    ) -> OperationRecord:
        if outcome not in ("succeeded", "failed", "cancelled", "queued"):
            raise ValidationError(f"invalid resolution outcome: {outcome}")
        if outcome == "queued" and conn.execute(
            "SELECT 1 FROM operations WHERE project_id=? AND operation_id=? "
            "AND json_extract(authority_json, '$.superseded_by') IS NOT NULL",
            (project_id, operation_id),
        ).fetchone():
            raise ConflictError(f"cannot requeue superseded operation {project_id}/{operation_id}")
        row = conn.execute(
            "UPDATE operations SET state = ?, version = version + 1, error = NULL, updated_at = ?, "
            "result_inline = ?, result_cas_sha256 = ?, "
            "cancel_requested = CASE WHEN ? = 'queued' THEN 0 ELSE cancel_requested END "
            "WHERE project_id = ? AND operation_id = ? AND state = 'uncertain' AND version = ? RETURNING *",
            (outcome, time.time() if now is None else now, *packed_result, outcome,
             project_id, operation_id, expected_version),
        ).fetchone()
        if row is None:
            raise ConflictError(f"cannot resolve {project_id}/{operation_id}: not uncertain or version mismatch")
        return self._reconcile_operation(conn, row, loaded_content=loaded_content)

    def oldest_queue_age(self, project_id: str):
        with self.db.read() as conn:
            row = conn.execute("SELECT min(created_at) FROM operations WHERE project_id=? AND state='queued'",
                               (project_id,)).fetchone()
        return max(0.0, time.time() - row[0]) if row[0] is not None else None

    def stats(self, *, project_id: str | None = None) -> dict[str, int]:
        counts = {
            "queued": 0,
            "running": 0,
            "cancel_requested": 0,
            "uncertain": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
        }
        with self.db.read() as conn:
            if project_id is not None:
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS c FROM operations WHERE project_id = ? GROUP BY state",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS c FROM operations GROUP BY state"
                ).fetchall()
        for r in rows:
            counts[r["state"]] = int(r["c"])
        return counts

    def has_active_work(self, project_id: str | None = None, *, exclude_schedule: bool = False) -> bool:
        """Return True if any queued/running/cancel_requested operation exists."""
        sql = "SELECT 1 FROM operations WHERE state IN ('queued', 'running', 'cancel_requested')"
        params: list[Any] = []
        if project_id is not None:
            sql += " AND project_id = ?"
            params.append(project_id)
        if exclude_schedule:
            sql += " AND aggregate_key NOT LIKE 'schedule:%'"
        sql += " LIMIT 1"
        with self.db.read() as conn:
            return conn.execute(sql, tuple(params)).fetchone() is not None

    def last_activity_at(self, project_id: str | None = None, *, exclude_schedule: bool = True) -> float | None:
        """Return the latest operation update timestamp (for idle-window scheduling)."""
        sql = "SELECT MAX(updated_at) AS ts FROM operations WHERE 1=1"
        params: list[Any] = []
        if project_id is not None:
            sql += " AND project_id = ?"
            params.append(project_id)
        if exclude_schedule:
            sql += " AND aggregate_key NOT LIKE 'schedule:%'"
        with self.db.read() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
            if row is None or row["ts"] is None:
                return None
            return float(row["ts"])

    def row_to_op(self, row: Any, *, loaded_content: tuple[Any, Any] | None = None) -> OperationRecord:
        if loaded_content is None:
            loaded_content = (self.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"]),
                              self.db.unpack_json(row["result_inline"], row["result_cas_sha256"]))
        return OperationRecord(
            project_id=row["project_id"],
            operation_id=row["operation_id"],
            aggregate_key=row["aggregate_key"],
            lock_key=row["lock_key"],
            kind=row["kind"],
            payload=loaded_content[0],
            authority=loads_strict_json(row["authority_json"]),
            state=row["state"],
            version=int(row["version"]),
            attempts=int(row["attempts"]),
            claim_token=row["claim_token"],
            worker_id=row["worker_id"],
            lease_until=float(row["lease_until"]) if row["lease_until"] is not None else None,
            result=loaded_content[1],
            error=row["error"],
            cancel_requested=bool(row["cancel_requested"]),
            available_at=float(row["available_at"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )
