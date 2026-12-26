"""Lease-fenced, idempotent wake/closeout outbox (no concurrent duplicate deliveries)."""

from __future__ import annotations

import json
import shlex
import time
import uuid
from typing import Any

from ..core.contracts import WakeSignal
from ..core.db import StateDB
from ..core.errors import ConflictError, ValidationError
from ..core.projects import ProjectSpec
from ..core.schema import sha256_json
from ..plugins.protocol import ProjectPlugin


def rework_wake_id(project_id: str, task_id: str, fingerprint: str) -> str:
    return "rework:" + sha256_json([project_id, task_id, fingerprint])


def build_rework_wake_event(
    project_id: str, task_id: str, review: dict[str, Any], *, owner_thread: str | None,
    active_until: float | None = None, now: float | None = None,
) -> WakeSignal:
    """Build an advisory notification from the persisted rejection of this candidate."""
    ts = time.time() if now is None else now
    sha = str(review.get("commit_sha") or "")
    fingerprint = review.get("review_fingerprint") or sha
    if not fingerprint:
        raise ValueError("rework wake requires a review fingerprint or candidate SHA")
    preferred_until = min(active_until, ts + 900) if owner_thread and active_until and active_until > ts else None
    findings = []
    for item in review.get("findings") or []:
        if not isinstance(item, dict) or item.get("status") in ("closed", "resolved"):
            continue
        detail = " ".join(str(item.get("detail") or item.get("summary") or "").split())
        findings.append({
            "summary": detail[:200],
            **({"finding_id": item["finding_id"]} if item.get("finding_id") else {}),
        })
    aggregate = f"task:{task_id}"
    verify = shlex.join(["dcp", "verify", "--project", project_id, "--aggregate", aggregate, "--commit"])
    return WakeSignal(
        project_id=project_id, delivery_id=rework_wake_id(project_id, task_id, fingerprint),
        aggregate_key=aggregate, target=owner_thread or aggregate, reason="requeued_for_rework", head_sha=sha,
        summary={
            "task_id": task_id, "review_fingerprint": fingerprint, "candidate_sha": sha,
            "preferred_owner_thread": owner_thread, "preferred_until": preferred_until,
            "finding_count": len(findings), "findings": findings[:5],
            "context_command": shlex.join(["dcp", "task", "context", "--project", project_id, "--id", task_id]),
            "verify_command": verify + " " + (shlex.quote(sha) if sha else '"$(git rev-parse HEAD)"'),
        },
    )


class WakeOutbox:
    def __init__(self, db: StateDB) -> None:
        self.db = db

    def enqueue(self, signal: WakeSignal, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        inline, cas_sha = self.db.pack_json(signal.to_dict())
        with self.db.write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO wake_outbox("
                "project_id, delivery_id, aggregate_key, target, payload_inline, "
                "payload_cas_sha256, state, attempts, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                (
                    signal.project_id,
                    signal.delivery_id,
                    signal.aggregate_key,
                    signal.target,
                    inline,
                    cas_sha,
                    ts,
                    ts,
                ),
            )
            return cur.rowcount > 0

    def _enqueue_requested_rework(self, project_id: str, now: float) -> None:
        # A flush operation is the existing remote entry point. Read its fenced task
        # on the authoritative host, so a delayed request cannot wake a different round.
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT t.task_id, t.context_json, o.payload_inline, o.payload_cas_sha256 "
                "FROM operations o JOIN tasks t ON t.project_id = o.project_id "
                "AND t.task_id = substr(o.aggregate_key, length('rework:') + 1) "
                "WHERE o.project_id = ? AND o.kind = 'flush_wakes' AND o.state = 'running' "
                "AND o.aggregate_key LIKE 'rework:%' AND t.state IN ('ready', 'pending')", (project_id,),
            ).fetchall()
        for row in rows:
            request = self.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
            ctx = json.loads(row["context_json"])
            review = ctx.get("review_feedback")
            if not isinstance(review, dict) or review.get("verdict") != "reject":
                continue
            fingerprint = review.get("review_fingerprint") or review.get("commit_sha")
            if not fingerprint or not isinstance(request, dict) or request.get("review_fingerprint") != fingerprint:
                continue
            owner = ctx.get("last_owner_thread")
            with self.db.read() as conn:
                # Completed tasks have released their lease. Only a recent, still-live
                # lease of this same session can establish a soft preference.
                active_until = conn.execute(
                    "SELECT MAX(MIN(claim_lease_until, updated_at + 900)) FROM tasks "
                    "WHERE project_id = ? AND owner_thread = ? AND state = 'claimed' "
                    "AND claim_lease_until > ? AND updated_at > ?",
                    (project_id, owner, now, now - 900),
                ).fetchone()[0]
            self.enqueue(build_rework_wake_event(
                project_id, row["task_id"], review, owner_thread=owner, active_until=active_until, now=now,
            ), now=now)

    @staticmethod
    def _verify_outcome(
        spec: ProjectSpec, plugin: ProjectPlugin, delivery_id: str, error: str, attempts: int,
    ) -> tuple[str, str | None]:
        """Only a positive receipt settles delivery. Replay requires a stable idempotency key."""
        idempotent = getattr(plugin.wake, "idempotent_by_delivery_id", False) is True
        verify = getattr(plugin.wake, "verify_delivery", None)
        if callable(verify):
            try:
                found = verify(spec, delivery_id)
            except Exception as exc:
                return "uncertain", f"verify_delivery: {exc}"[:500]
            if found is True:
                return "delivered", None
            if found is not False:
                return "uncertain", error
            if idempotent and attempts >= 5:
                return "failed", error
        if idempotent and attempts < 5:
            return "pending", error
        return "uncertain", error

    def reconcile_uncertain(self, spec: ProjectSpec, plugin: ProjectPlugin, delivery_id: str) -> str:
        """Look up one ambiguous delivery without holding a SQLite lock during external I/O."""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT seq, attempts, last_error FROM wake_outbox "
                "WHERE project_id = ? AND delivery_id = ? AND state = 'uncertain'",
                (spec.project_id, delivery_id),
            ).fetchone()
        if row is None:
            raise ConflictError(f"wake is not uncertain: {delivery_id}")
        state, error = self._verify_outcome(
            spec, plugin, delivery_id, row["last_error"] or "unverified", row["attempts"],
        )
        with self.db.write() as conn:
            if not conn.execute(
                "UPDATE wake_outbox SET state = ?, last_error = ?, updated_at = ? "
                "WHERE seq = ? AND state = 'uncertain' AND attempts = ?",
                (state, error, time.time(), row["seq"], row["attempts"]),
            ).rowcount:
                raise ConflictError(f"wake changed during verification: {delivery_id}")
        return state

    def resolve_uncertain(self, project_id: str, delivery_id: str, *, resolution: str) -> None:
        """Record an independently confirmed terminal outcome for a notifier without a lookup API."""
        if resolution not in {"delivered", "failed"}:
            raise ValidationError("wake resolution must be delivered or failed")
        with self.db.write() as conn:
            if not conn.execute(
                "UPDATE wake_outbox SET state = ?, last_error = ?, updated_at = ? "
                "WHERE project_id = ? AND delivery_id = ? AND state = 'uncertain'",
                (resolution, "confirmed_failed" if resolution == "failed" else None,
                 time.time(), project_id, delivery_id),
            ).rowcount:
                raise ConflictError(f"wake is not uncertain: {delivery_id}")

    def _deliver(
        self, spec: ProjectSpec, plugin: ProjectPlugin, signal: WakeSignal, attempts: int,
    ) -> tuple[str, str | None]:
        try:
            receipt = plugin.wake.deliver(spec, signal)
        except Exception as exc:
            error = str(exc)[:500]
        else:
            if self._unconfigured(receipt) and receipt.get("delivery_id", signal.delivery_id) == signal.delivery_id:
                return "pending", "wake_destination_unconfigured"
            if self._confirmed_receipt(receipt, signal.delivery_id):
                return "delivered", None
            error = "delivery_result_uncertain"
        return self._verify_outcome(spec, plugin, signal.delivery_id, error, attempts)

    @staticmethod
    def _unconfigured(receipt: Any) -> bool:
        # Older file adapters returned a placeholder in place of a destination.
        return isinstance(receipt, dict) and (
            receipt.get("status") == "unconfigured" or receipt.get("delivered_to") == "noop"
            or receipt.get("spool") == "unconfigured"
        )

    @classmethod
    def _confirmed_receipt(cls, receipt: Any, delivery_id: str) -> bool:
        if not isinstance(receipt, dict) or receipt.get("delivery_id", delivery_id) != delivery_id:
            return False
        if cls._unconfigured(receipt) or receipt.get("uncertain") or receipt.get("error") or receipt.get("retryable_before_send"):
            return False
        if receipt.get("ok") is False or receipt.get("delivered") is False:
            return False
        if "status" in receipt:
            return receipt["status"] in ("delivered", "sent", "ok", "success", "succeeded")
        # The original file and spool adapters return a destination instead of a status.
        return bool(receipt.get("delivered_to") or receipt.get("spool")
                    or receipt.get("delivered") is True or receipt.get("ok") is True)

    def flush(
        self,
        spec: ProjectSpec,
        plugin: ProjectPlugin,
        *,
        limit: int = 20,
        lease_seconds: float = 30.0,
        now: float | None = None,
    ) -> dict[str, int]:
        ts = time.time() if now is None else now
        self._enqueue_requested_rework(spec.project_id, ts)
        with self.db.read() as conn:
            candidates = conn.execute(
                "SELECT * FROM wake_outbox WHERE project_id = ? AND (state = 'pending' "
                "OR (state = 'delivering' AND lease_until <= ?)) ORDER BY seq LIMIT ?",
                (spec.project_id, ts, limit),
            ).fetchall()

        counts = {"delivered": 0, "pending": 0, "failed": 0, "uncertain": 0}
        if spec.config.get("wake", {}).get("enabled") is False:
            return {**counts, "disabled": len(candidates)}
        for row in candidates:
            recovering = row["state"] == "delivering"
            token = uuid.uuid4().hex
            claimed_at = time.time() if now is None else now
            with self.db.write() as conn:
                if not conn.execute(
                    "UPDATE wake_outbox SET state = 'delivering', claim_token = ?, lease_until = ?, "
                    "attempts = attempts + ?, updated_at = ? "
                    "WHERE seq = ? AND state = ? AND claim_token IS ? AND lease_until IS ? AND attempts = ?",
                    (token, claimed_at + lease_seconds, int(not recovering), claimed_at, row["seq"], row["state"],
                     row["claim_token"], row["lease_until"], row["attempts"]),
                ).rowcount:
                    continue

            state, error = "pending", None
            if recovering:
                state, error = self._verify_outcome(
                    spec, plugin, row["delivery_id"], "delivering_lease_expired_uncertain", row["attempts"],
                )
                if state == "pending":
                    # Recheck ownership after external verification, before issuing a new send.
                    with self.db.write() as conn:
                        if not conn.execute(
                            "UPDATE wake_outbox SET attempts = attempts + 1 "
                            "WHERE seq = ? AND state = 'delivering' AND claim_token = ?",
                            (row["seq"], token),
                        ).rowcount:
                            continue
            if state == "pending":
                raw = self.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
                signal = WakeSignal(
                    project_id=spec.project_id, delivery_id=row["delivery_id"],
                    aggregate_key=row["aggregate_key"], target=row["target"],
                    reason=raw["reason"], head_sha=raw["head_sha"], summary=raw["summary"],
                )
                state, error = self._deliver(spec, plugin, signal, row["attempts"] + 1)

            with self.db.write() as conn:
                settled = conn.execute(
                    "UPDATE wake_outbox SET state = ?, last_error = ?, claim_token = NULL, "
                    "lease_until = NULL, updated_at = ? WHERE seq = ? AND state = 'delivering' AND claim_token = ?",
                    (state, error, time.time() if now is None else now, row["seq"], token),
                ).rowcount
            if settled:
                counts[state if state in counts else "failed"] += 1
        return counts

    def list_signals(self, project_id: str, *, state: str | None = None) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            if state:
                rows = conn.execute(
                    "SELECT * FROM wake_outbox WHERE project_id = ? AND state = ? ORDER BY seq ASC",
                    (project_id, state),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM wake_outbox WHERE project_id = ? ORDER BY seq ASC",
                    (project_id,),
                ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "delivery_id": r["delivery_id"],
                    "aggregate_key": r["aggregate_key"],
                    "target": r["target"],
                    "state": r["state"],
                    "attempts": int(r["attempts"]),
                    "last_error": r["last_error"],
                    "payload": self.db.unpack_json(r["payload_inline"], r["payload_cas_sha256"]),
                }
            )
        return out
