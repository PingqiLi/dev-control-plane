"""Bounded task and session mailboxes with token-fenced pull delivery."""

from __future__ import annotations

import hmac
import logging
import math
import re
import shlex
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .coordination_schema import DEPENDENCY_SENDER, LIVE_TASK_TARGET, coordination_v2_ready, ensure_coordination_v2_schema
from .db import StateDB
from . import continuation_recovery, dependency_notifications, merge_recovery
from .tasks.models import TaskRecord, normalize_owned_paths, paths_overlap
from .errors import CapacityError, ConflictError, NotFoundError, StaleClaimError, ValidationError
from .harness_policy import SESSION_ADDRESS, canonical_name
from .schema import (
    canonical_text, check_exact_keys, check_finite_number, check_text, loads_strict_json,
    require, sha256_json,
)

MAX_MESSAGE_BODY_BYTES = 16384
MAX_MESSAGE_SUBJECT_CHARS = 240
MIN_TTL_SECONDS = 60
DEFAULT_TTL_SECONDS = 3600
MAX_TTL_SECONDS = 7 * 86400
MAX_ACTIVE_MESSAGES_PER_PROJECT = 500
MAX_DELIVERY_ERROR_CHARS = 512
MAX_DELIVERY_ATTEMPTS = 3

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_UUID_HARNESSES = frozenset({"antigravity", "codex"})

_KINDS = ("note", "request", "review_request", "reply", "commitment", "reject")
_OUTCOMES = ("wake_enqueued", "turn_started", "start_unconfirmed", "uncertain", "failed", "hook_only", "suppressed")
_ACTIVE = "('pending','delivered')"
_CLOSE_DELIVERY = (
    "delivery_state = CASE WHEN delivery_state = 'delivering' THEN 'uncertain' "
    "WHEN delivery_state = 'unclaimed' THEN 'suppressed' ELSE delivery_state END"
)
_CLEAR_CLAIM = "delivery_claim_token = NULL, delivery_claimed_by = NULL, delivery_lease_until = NULL"
_EXPIRE_DELIVERY_LEASES = (
    f"UPDATE task_messages SET delivery_state = 'uncertain', {_CLEAR_CLAIM}, updated_at = ? "
    "WHERE delivery_state = 'delivering' AND delivery_lease_until <= ?"
)
# Explicit projections keep task credentials, message content and relay tokens out of references.
_REFERENCE = "project_id, message_id, target_task_id, target_owner_thread, target_owner_gen, target_harness, from_model, target_model, target_host_id"
_SUMMARY = (
    _REFERENCE + ", sender_attested, seq, kind, from_task_id, from_owner_gen, from_principal, from_harness, from_thread, "
    "in_reply_to, subject, state, delivery_state, expires_at, created_at, updated_at"
)


def _clock(now: float | None) -> float:
    return time.time() if now is None else check_finite_number(now, "now")


def _timestamp(value: Any, name: str, zone: tzinfo) -> datetime:
    try:
        if isinstance(value, str):
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=zone)).astimezone(timezone.utc)
        return datetime.fromtimestamp(check_finite_number(value, name), tz=timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValidationError(f"invalid {name} timestamp") from exc


def _commitment(raw: Any) -> dict[str, Any]:
    obj = check_exact_keys(raw, {"scope", "not_before", "not_after"}, "commitment", optional={"timezone", "verify_cmd"})
    zone_name = check_text(obj.get("timezone", "UTC"), "timezone", max_len=128)
    try:
        zone = timezone.utc if zone_name == "UTC" else ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationError("invalid commitment timezone") from exc
    out: dict[str, Any] = {"scope": check_text(obj["scope"], "scope", max_len=1024)}
    for field in ("not_before", "not_after"):
        dt = _timestamp(obj[field], field, zone)
        out[field] = dt.isoformat()
        out[field + "_ts"] = dt.timestamp()
    require(out["not_after_ts"] > out["not_before_ts"], "not_after must follow not_before")
    if "timezone" in obj:
        out["timezone"] = zone_name
    if "verify_cmd" in obj:
        out["verify_cmd"] = check_text(obj["verify_cmd"], "verify_cmd", max_len=2048)
    return out


def _expire(conn: sqlite3.Connection, ts: float, *, target: tuple[str, str] | None = None) -> None:
    # A single-message reconciliation must expire its target even behind a full cleanup batch.
    scope = "AND project_id = ? AND message_id = ? " if target else ""
    conn.execute(
        f"UPDATE task_messages SET state = 'expired', {_CLOSE_DELIVERY}, {_CLEAR_CLAIM}, updated_at = expires_at "
        f"WHERE seq IN (SELECT seq FROM task_messages WHERE expires_at <= ? AND state IN {_ACTIVE} "
        f"{scope}ORDER BY expires_at, seq LIMIT ?)", (ts, *(target or ()), MAX_ACTIVE_MESSAGES_PER_PROJECT),
    )


def _get(conn: sqlite3.Connection, project_id: str, message_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM task_messages WHERE project_id = ? AND message_id = ?", (project_id, message_id),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"message not found: {project_id}/{message_id}")
    return row


def _validate_harness_name(value: Any) -> str:
    clean = check_text(value, "target_harness", max_len=64)
    require(clean == clean.strip() and not any(ch.isspace() for ch in clean),
            "target_harness must not contain whitespace")
    return canonical_name(clean)


def _normalize_target_thread(value: Any, harness: str) -> str:
    clean = check_text(value, "target_thread", max_len=128)
    if harness in _UUID_HARNESSES:
        require(bool(_UUID_RE.fullmatch(clean)),
                f"target_thread must be a valid UUID for harness '{harness}'")
        return clean.lower()
    require(bool(SESSION_ADDRESS.fullmatch(clean)),
            "target_thread must be a safe session ID or tmux target")
    return clean


def _can_reply(data: Mapping[str, Any]) -> bool:
    if data.get("from_task_id"):
        return True
    harness = data.get("from_harness")
    thread = data.get("from_thread")
    if not isinstance(harness, str) or not isinstance(thread, str) or not harness.strip() or not thread.strip():
        return False
    if any(ch.isspace() for ch in harness) or len(harness) > 64 or len(thread) > 128:
        return False
    if harness in _UUID_HARNESSES:
        return bool(_UUID_RE.fullmatch(thread))
    return bool(SESSION_ADDRESS.fullmatch(thread))


def _sender_claim(conn, project_id, task_id, harness, thread, ts, token, strict):
    row = None
    if task_id:
        row = conn.execute(
            "SELECT claim_token, claim_lease_until, owner_thread, "
            "json_extract(context_json, '$.last_owner_harness') AS harness, "
            "json_extract(context_json, '$.author_model') AS model, "
            "coalesce(json_extract(context_json, '$.owner_gen'), 0) AS owner_gen "
            "FROM tasks WHERE project_id=? AND task_id=?", (project_id, task_id)).fetchone()
    active = row and row["claim_token"] and (row["claim_lease_until"] is None or row["claim_lease_until"] > ts)
    attested = bool(active and thread and harness and (thread, harness) == (row["owner_thread"], row["harness"]))
    if token is not None:
        require(isinstance(token, str) and active and hmac.compare_digest(token.encode(), row["claim_token"].encode()),
                "sender claim token does not match active claim")
        attested = True
    require(type(strict) is bool and (not strict or attested), "sender is not attested")
    return (row["owner_gen"] if row else None, row["model"] if active else None, attested)


def _payload_digest(payload):
    # Preserve pre-v2 request hashes, including replays using the original spelling after a task rekey.
    optional = ("from_model", "target_model", "target_host_id")
    return sha256_json({k: v for k, v in payload.items() if k not in optional or v is not None})


def _replay(existing, payload, digest, ts):
    if existing["payload_sha256"] != digest:
        # Rekey and harness normalization update addresses in place. Compare
        # the effective envelope too, retaining the original digest for retries
        # that were already in flight under the old spelling.
        saved = dict(existing)
        saved["target_thread"] = saved["target_owner_thread"]
        saved["commitment"] = loads_strict_json(saved["commitment_json"]) if saved["commitment_json"] else None
        duration = saved["expires_at"] - saved["created_at"]
        same = all(saved[key] == value for key, value in payload.items() if key != "ttl_seconds")
        if not same or not math.isclose(duration, payload["ttl_seconds"], rel_tol=0, abs_tol=1e-6):
            raise ConflictError("message_id already used for a different request")
    return dict(_public(existing, ts), idempotent_replay=True)


def _public(row: sqlite3.Row, ts: float) -> dict[str, Any]:
    data = dict(row)
    if data.get("state") == "acknowledged":
        data["state"] = "acked"
    if "sender_attested" in data:
        data["sender_attested"] = bool(data["sender_attested"])
    if data["expires_at"] <= ts and data["state"] in ("pending", "delivered"):
        data.update(state="expired", updated_at=data["expires_at"], delivery_claimed_by=None, delivery_lease_until=None)
        if data["delivery_state"] == "delivering":
            data["delivery_state"] = "uncertain"
        elif data["delivery_state"] == "unclaimed":
            data["delivery_state"] = "suppressed"
    data.pop("consumer_token", None)
    data.pop("consumer_until", None)
    data.pop("delivery_claim_token", None)
    paths_json = data.pop("requested_paths_json", None)
    data.pop("release_notified", None)
    if paths_json:
        data["metadata"] = dict(kind=data["kind"], requested_paths=loads_strict_json(paths_json))
        if data["kind"] == "path_release_request":
            data["metadata"].update(requester_task_id=data["from_task_id"], requester_owner=data["from_thread"],
                                    requester_harness=data["from_harness"])
    if "commitment_json" in data:
        raw = data.pop("commitment_json")
        data["commitment"] = loads_strict_json(raw) if raw else None
    args = ["--project", data["project_id"], "--id", data["message_id"]]
    data["read_cmd"] = shlex.join(["dcp", "msg", "read", *args])
    data["reply_cmd"] = (
        shlex.join(["dcp", "msg", "reply", *args, "--body", "…"])
        if _can_reply(data)
        else None
    )
    data["ttl_remaining_seconds"] = max(0, int(data["expires_at"] - ts))
    return data


_OMITTED = object()
_RUNTIME_MAX_AGE = 120
_CLOCK_SKEW = 30
_RUNTIME_STATES = ("unknown", "idle", "working", "waiting_permission", "subagent_active")


def runtime_is_fresh(endpoint, now):
    if not endpoint or endpoint.get("expires_at", math.inf) <= now:
        return False
    observed = endpoint.get("state_updated_at")
    if observed is None:
        observed = endpoint.get("updated_at")
    return type(observed) in (float, int) and -_CLOCK_SKEW <= now - observed < _RUNTIME_MAX_AGE


def _endpoint_runtime(conn, project_id, harness, session_id, ts, host_id=None):
    row = conn.execute(
        "SELECT runtime_state, active_subagents, state_updated_at, waiting_reason, updated_at, expires_at "
        "FROM coord_endpoints WHERE project_id=? AND harness=? AND session_id=? AND expires_at>? "
        "AND (? IS NULL OR host_id=?)", (project_id, harness, session_id, ts, host_id, host_id),
    ).fetchone()
    return dict(row) if row else None


class CoordinationStore:
    def __init__(self, db: StateDB) -> None:
        self.db = db
        with db.read() as conn:
            if coordination_v2_ready(conn):
                return
        with db.write() as conn:
            ensure_coordination_v2_schema(conn)

    def send_message(
        self, project_id: str, *, target_task_id: str | None = None,
        target_thread: str | None = None, target_harness: str | None = None,
        body: str, kind: str = "note",
        from_principal: str = "operator", from_task_id: str | None = None, from_harness: str | None = None,
        from_thread: str | None = None, subject: str | None = None, in_reply_to: str | None = None,
        message_id: str | None = None, ttl_seconds: float = DEFAULT_TTL_SECONDS,
        commitment: dict[str, Any] | None = None, now: float | None = None,
        from_model: str | None = None, target_model: str | None = None, target_host_id: str | None = None,
        claim_token: str | None = None, strict_sender: bool = False,
    ) -> dict[str, Any]:
        with self.db.write() as conn:
            return self._send_in_tx(
                conn, project_id, target_task_id=target_task_id, target_thread=target_thread,
                target_harness=target_harness, body=body, kind=kind,
                from_principal=from_principal, from_task_id=from_task_id, from_harness=from_harness,
                from_thread=from_thread, subject=subject, in_reply_to=in_reply_to, message_id=message_id,
                ttl_seconds=ttl_seconds, commitment=commitment, now=now, claim_token=claim_token,
                strict_sender=strict_sender, from_model=from_model, target_model=target_model, target_host_id=target_host_id,
            )

    def request_release(self, project_id, *, target_task_id, requested_paths, from_principal="operator",
                        from_task_id=None, from_thread=None, from_harness=None, now=None):
        paths = normalize_owned_paths(requested_paths)
        require(bool(paths), "request at least one path")
        ts = _clock(now)
        with self.db.write() as conn:
            supplied_address = (from_thread, from_harness)
            sender = None
            if from_task_id:
                sender = self.db.task_owner(conn, project_id, from_task_id)
                if sender is None:
                    raise NotFoundError(f"requester task not found: {from_task_id}")
                if sender["owner_thread"]:
                    require(from_thread in (None, sender["owner_thread"]), "requester session conflicts with task owner")
                    from_thread, from_harness = sender["owner_thread"], sender["harness"]

            require(from_task_id or (from_thread and from_harness), "provide a requester task or session")
            if not (sender and sender["owner_thread"]) and (from_thread is not None or from_harness is not None):
                from_harness = _validate_harness_name(from_harness)
                from_thread = _normalize_target_thread(from_thread, from_harness)
            msg = self._send_in_tx(conn, project_id, target_task_id=target_task_id, target_thread=None,
                                   target_harness=None, from_thread=from_thread, from_task_id=from_task_id,
                                   from_harness=from_harness, from_principal=from_principal,
                                   kind="path_release_request", requested_paths=paths,
                                   body="Please release these paths when finished: " + ", ".join(paths),
                                   subject=None, in_reply_to=None, message_id=None,
                                   ttl_seconds=DEFAULT_TTL_SECONDS, commitment=None, now=ts)
            if msg["sender_attested"] and supplied_address != (from_thread, from_harness):
                conn.execute("UPDATE task_messages SET sender_attested=0 WHERE seq=?", (msg["seq"],))
            # Close the race between observing a conflict and registering the waiter.
            self.notify_released(conn, project_id, target_task_id, ts)
            return _public(_get(conn, project_id, msg["message_id"]), ts)

    @classmethod
    def notify_released(cls, conn, project_id, holder, ts):
        from .engine import OperationEngine

        OperationEngine.notify_path_release(conn, project_id, holder, ts)
        requests = conn.execute(
            "SELECT * FROM task_messages WHERE project_id = ? AND target_task_id = ? "
            "AND kind = 'path_release_request' AND release_notified = 0 AND expires_at > ?",
            (project_id, holder, ts)).fetchall()
        if not requests:
            return
        ensure_coordination_v2_schema(conn)
        row = conn.execute("SELECT * FROM tasks WHERE project_id = ? AND task_id = ?", (project_id, holder)).fetchone()
        held = TaskRecord.from_row(row).reserved_paths if row and row["claim_token"] else ()
        for req in requests:
            paths = loads_strict_json(req["requested_paths_json"])
            if any(paths_overlap(path, h) for path in paths for h in held):
                continue
            # Retain the request as a durable reply anchor, and retire any outstanding wake.
            if req["state"] == "pending":
                conn.execute(f"UPDATE task_messages SET state = 'suppressed', delivery_state = 'suppressed', "
                             f"{_CLEAR_CLAIM}, updated_at = ? WHERE seq = ?", (ts, req["seq"]))
            conn.execute("UPDATE task_messages SET release_notified = 1 WHERE seq = ?", (req["seq"],))
            task = req["from_task_id"]
            msg = cls._send_in_tx(conn, project_id, target_task_id=task, target_harness=None if task else req["from_harness"],
                                   target_thread=None if task else req["from_thread"], from_principal="dcp",
                                   from_task_id=holder, from_harness=None, from_thread=None,
                                   kind="paths_released", requested_paths=paths,
                                   body="Paths released: " + ", ".join(paths), subject=None,
                                   in_reply_to=req["message_id"], message_id=None, ttl_seconds=DEFAULT_TTL_SECONDS,
                                   commitment=None, now=ts)
            # A claimant negotiating before it owns the task still has a return session.
            if task and not msg["target_owner_thread"] and msg["target_owner_gen"] == req["from_owner_gen"]:
                conn.execute("UPDATE task_messages SET target_owner_thread = ?, target_harness = ? WHERE message_id = ?",
                             (req["from_thread"], req["from_harness"], msg["message_id"]))

    def merge_notice_callback(self, op, recovery, previous=None):
        return merge_recovery.notice_callback(self.db, self._send_in_tx, op, recovery, previous)

    def continuation_notice_callback(self, op, recovery, previous=None):
        return continuation_recovery.notice_callback(self.db, self._send_in_tx, op, recovery, previous)

    @classmethod
    def notify_acceptance_unblocked(cls, conn, pid, now):
        conn.execute("SAVEPOINT acceptance_unblock_notice")
        try:
            return continuation_recovery.notify_acceptance_unblocked(conn, cls._send_in_tx, pid, now)
        except Exception as exc:
            conn.execute("ROLLBACK TO acceptance_unblock_notice")
            logging.getLogger(__name__).warning("Acceptance unblock notice unavailable for %s (%s)", pid, type(exc).__name__)
            return []
        finally:
            conn.execute("RELEASE acceptance_unblock_notice")

    def notify_project_resumed(self, conn, pid, *, now=None):
        conn.execute("SAVEPOINT project_resume_notice")
        try:
            return continuation_recovery.notify_project_resumed(conn, self.db, self._send_in_tx, pid, now=now)
        except Exception as exc:
            conn.execute("ROLLBACK TO project_resume_notice")
            logging.getLogger(__name__).warning("Project resume notice unavailable for %s (%s)", pid, type(exc).__name__)
            return []
        finally:
            conn.execute("RELEASE project_resume_notice")

    def notify_operation_cancelled_in_tx(self, conn, op, *, now=None):
        ts = _clock(now)
        conn.execute("SAVEPOINT op_cancel_notice")
        try:
            continuation_recovery.mark_user_stopped_delivery(conn, self.db, op, now=ts)
            if op.state == "cancelled":
                rec = continuation_recovery.recovery_for_operation(op, "cancelled", op.result, op.error)
                if rec is not None:
                    continuation_recovery.queue_operation_recovery_in_tx(conn, self.db, self._send_in_tx, op, rec, ts)
        except Exception as exc:
            conn.execute("ROLLBACK TO op_cancel_notice")
            logging.getLogger(__name__).warning("Operation cancel notice unavailable for %s/%s (%s)", op.project_id, op.operation_id, type(exc).__name__)
        finally:
            conn.execute("RELEASE op_cancel_notice")

    def sweep_idle_owned_tasks(self, *, project_id=None, cooldown_seconds=continuation_recovery.IDLE_WAKE_COOLDOWN_SECONDS, now=None):
        return continuation_recovery.sweep_idle_owned_tasks(
            self.db, self._send_in_tx, project_id=project_id, cooldown_seconds=cooldown_seconds, now=now
        )

    @classmethod
    def notify_ready(cls, board, conn, pid, tid, now, prior_gen):
        dependency_notifications.notify_ready(board, conn, pid, tid, now, prior_gen, cls._enqueue_resume)

    @classmethod
    def _enqueue_resume(cls, conn, pid, tid, *, address, message_id, linked_message_id, now, body):
        """Address an unclaimed ready task at its explicitly registered session for this generation."""
        ensure_coordination_v2_schema(conn)
        harness = _validate_harness_name(address["harness"])
        thread = _normalize_target_thread(address["thread"], harness)
        # A handoff may outlive retention of the original correspondence.
        parent = conn.execute(
            "SELECT message_id FROM task_messages WHERE project_id=? AND message_id=?",
            (pid, linked_message_id),
        ).fetchone() if linked_message_id else None
        msg = cls._send_in_tx(
            conn, pid, target_task_id=tid, target_thread=None, target_harness=None,
            body=body, kind="note", from_principal=DEPENDENCY_SENDER,
            from_task_id=None, from_harness=None, from_thread=None, subject=f"Prerequisites complete for {tid}",
            in_reply_to=parent[0] if parent else None, message_id=message_id, ttl_seconds=DEFAULT_TTL_SECONDS,
            commitment=None, now=now,
        )
        conn.execute("UPDATE task_messages SET target_owner_thread=?, target_harness=? WHERE seq=?",
                     (thread, harness, msg["seq"]))

    @staticmethod
    def _reply_matches_recipient(
        original: sqlite3.Row,
        *,
        from_task_id: str | None,
        from_harness: str | None,
        from_thread: str | None,
    ) -> bool:
        """Auto-ack only when the reply sender does not conflict with the original recipient."""
        norm_harness = canonical_name(from_harness) if isinstance(from_harness, str) and from_harness.strip() else None
        if original["target_task_id"] is not None:
            if from_task_id is not None and from_task_id != original["target_task_id"]:
                return False
        if norm_harness is not None and original["target_harness"] is not None:
            if norm_harness != original["target_harness"]:
                return False
        if from_thread is not None and original["target_owner_thread"] is not None:
            cmp_thread = from_thread.lower() if _UUID_RE.fullmatch(from_thread) else from_thread
            if cmp_thread != original["target_owner_thread"]:
                return False
        return True

    def reply_message(
        self, project_id: str, orig_message_id: str, *, body: str, kind: str = "reply",
        from_principal: str = "operator", from_task_id: str | None = None, from_harness: str | None = None,
        from_thread: str | None = None, ttl_seconds: float = DEFAULT_TTL_SECONDS,
        commitment: dict[str, Any] | None = None, message_id: str | None = None, now: float | None = None,
        from_model: str | None = None, target_model: str | None = None, target_host_id: str | None = None,
        claim_token: str | None = None, strict_sender: bool = False, consumer_token: str | None = None,
        ack_original: bool = False, _ack_out: list[bool] | None = None,
    ) -> dict[str, Any]:
        require(type(ack_original) is bool, "ack_original must be a boolean")
        with self.db.write() as conn:
            original = _get(conn, project_id, orig_message_id)
            if not _can_reply(dict(original)):
                raise ValidationError("original message has no return address (missing sender task or session)")
            ts = _clock(now)
            original_acked = False
            if consumer_token is not None:
                message_id = uuid.uuid5(uuid.NAMESPACE_URL, "dcp:consumer:" + orig_message_id).hex
                if not consumer_token or consumer_token != original["consumer_token"]:
                    raise StaleClaimError("consumer claim expired or replaced")
                replay = original["state"] == "acked" and conn.execute(
                    "SELECT 1 FROM task_messages WHERE project_id=? AND message_id=? AND in_reply_to=?",
                    (project_id, message_id, orig_message_id)).fetchone()
                if not replay and (original["consumer_until"] is None
                        or original["consumer_until"] <= ts or original["expires_at"] <= ts
                        or original["state"] not in ("pending", "delivered")):
                    raise StaleClaimError("consumer claim expired or replaced")
                live = conn.execute(f"SELECT target_task_id IS NULL OR {LIVE_TASK_TARGET} FROM task_messages "
                                    "WHERE seq=?", (original["seq"],)).fetchone()[0]
                if not replay:
                    if not live:
                        raise StaleClaimError("consumer target changed")
                    self._ack_in_tx(conn, project_id, orig_message_id, from_principal, ts)
                    original_acked = True
            task = original["from_task_id"]
            reply = self._send_in_tx(
                conn, project_id, target_task_id=task, target_thread=None if task else original["from_thread"],
                target_harness=None if task else original["from_harness"], body=body, kind=kind,
                from_principal=from_principal, from_task_id=from_task_id, from_harness=from_harness,
                from_thread=from_thread, subject=None, in_reply_to=orig_message_id, message_id=message_id,
                ttl_seconds=ttl_seconds, commitment=commitment, now=now, claim_token=claim_token,
                strict_sender=strict_sender, from_model=from_model, target_model=target_model or original["from_model"],
                target_host_id=target_host_id,
            )
            if (
                consumer_token is None
                and ack_original
                and self._reply_matches_recipient(
                    original, from_task_id=from_task_id, from_harness=from_harness, from_thread=from_thread,
                )
            ):
                if original["state"] in ("pending", "delivered") and original["expires_at"] > ts:
                    self._ack_in_tx(conn, project_id, orig_message_id, from_principal, ts)
                    original_acked = True
                elif original["state"] in ("acked", "acknowledged"):
                    original_acked = True
            if _ack_out is not None:
                _ack_out.append(original_acked)
            return reply

    @staticmethod
    def _send_in_tx(
        conn: sqlite3.Connection, project_id: str, *, target_task_id: str | None,
        target_thread: str | None, target_harness: str | None, body: str, kind: str,
        from_principal: str, from_task_id: str | None, from_harness: str | None, from_thread: str | None,
        subject: str | None, in_reply_to: str | None, message_id: str | None, ttl_seconds: float,
        commitment: dict[str, Any] | None, now: float | None, requested_paths=None,
        from_model=None, target_model=None, target_host_id=None, claim_token=None, strict_sender=False,
    ) -> dict[str, Any]:
        if isinstance(from_harness, str):
            from_harness = canonical_name(from_harness)
        has_task = target_task_id is not None
        has_thread = target_thread is not None
        require(has_task != has_thread, "specify exactly one of target_task_id or target_thread")
        if has_task:
            require(target_harness is None, "target_harness cannot be used with target_task_id")
        require(isinstance(body, str) and 0 < len(body) <= MAX_MESSAGE_BODY_BYTES, "body length out of range")
        require(bool(body.strip()), "body must contain text")
        try:
            body_bytes = len(body.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValidationError("body must be valid UTF-8 text") from exc
        require(body_bytes <= MAX_MESSAGE_BODY_BYTES, "body exceeds 16 KiB")
        subject = check_text("" if subject is None else subject, "subject", min_len=0, max_len=MAX_MESSAGE_SUBJECT_CHARS)
        require(kind in _KINDS or (requested_paths and kind in ("path_release_request", "paths_released")), "invalid message kind")
        ttl = check_finite_number(ttl_seconds, "ttl_seconds")
        require(MIN_TTL_SECONDS <= ttl <= MAX_TTL_SECONDS, "ttl_seconds out of range")
        require(kind == "commitment" or commitment is None, "commitment requires kind=commitment")
        window = _commitment(commitment) if kind == "commitment" else None
        mid = uuid.uuid4().hex if message_id is None else check_text(message_id, "message_id")
        ts = _clock(now)
        owner_gen, author_model, attested = _sender_claim(
            conn, project_id, from_task_id, from_harness, from_thread, ts, claim_token, strict_sender)
        common_fields = dict(
            from_principal=from_principal, from_task_id=from_task_id,
            from_harness=from_harness, from_thread=from_thread, in_reply_to=in_reply_to,
        )
        for key, value in (("from_model", from_model), ("target_model", target_model), ("target_host_id", target_host_id)):
            if value is not None:
                check_text(value, key, max_len=128)
            common_fields[key] = value
        for name, value in common_fields.items():
            if value is not None or name == "from_principal":
                check_text(value, name)
        _expire(conn, ts)
        existing = conn.execute("SELECT * FROM task_messages WHERE message_id = ?", (mid,)).fetchone()
        if existing is not None and existing["project_id"] != project_id:
            raise ConflictError("message_id already used for a different request")

        if has_task:
            check_text(target_task_id, "target_task_id")
            # _replay also compares the effective envelope for pre-v2 hashes.
            fields: dict[str, Any] = dict(target_task_id=target_task_id, **common_fields)
            payload = dict(fields, kind=kind, body=body, subject=subject, commitment=window, ttl_seconds=ttl)
            digest = _payload_digest(payload)
            if existing is not None:
                return _replay(existing, payload, digest, ts)
            target = StateDB.task_owner(conn, project_id, target_task_id)
            if target is None:
                raise NotFoundError(f"target task not found: {project_id}/{target_task_id}")
            resolved_thread = target["owner_thread"]
            resolved_owner_gen = target["owner_gen"]
            resolved_harness = target["harness"]
        else:
            raw_thread = check_text(target_thread, "target_thread", max_len=128)
            lookup_thread = raw_thread.lower() if _UUID_RE.fullmatch(raw_thread) else raw_thread
            proj = conn.execute("SELECT 1 FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if proj is None:
                raise NotFoundError(f"project not found: {project_id}")
            if target_harness is not None:
                resolved_harness = _validate_harness_name(target_harness)
            else:
                candidates = StateDB.thread_harnesses(conn, project_id, lookup_thread)
                if len(candidates) == 1:
                    resolved_harness = candidates[0]
                elif len(candidates) > 1:
                    raise ValidationError(
                        f"ambiguous target_harness for thread '{lookup_thread}' ({', '.join(candidates)}); "
                        "specify target_harness"
                    )
                else:
                    raise ValidationError(
                        "target_harness is required for an unknown target_thread in this project "
                        "(e.g. antigravity or codex)"
                    )
            resolved_thread = _normalize_target_thread(raw_thread, resolved_harness)
            resolved_owner_gen = 0
            fields = dict(
                target_task_id=None, target_thread=resolved_thread, target_harness=resolved_harness,
                **common_fields,
            )
            payload = dict(fields, kind=kind, body=body, subject=subject, commitment=window, ttl_seconds=ttl)
            digest = _payload_digest(payload)
            if existing is not None:
                return _replay(existing, payload, digest, ts)

        if in_reply_to is not None:
            _get(conn, project_id, in_reply_to)
        active = conn.execute(
            f"SELECT COALESCE(SUM((state IN {_ACTIVE}) + (kind = 'path_release_request' AND release_notified = 0)), 0) "
            "FROM task_messages WHERE project_id = ? AND expires_at > ?",
            (project_id, ts),
        ).fetchone()[0]
        if active + (2 if kind == "path_release_request" else 1) > MAX_ACTIVE_MESSAGES_PER_PROJECT:
            raise CapacityError("project active message limit reached")
        # Keep at most one further mailbox of terminal history, even under rapid send/ack churn.
        conn.execute(
            f"DELETE FROM task_messages WHERE seq IN (SELECT seq FROM task_messages "
            f"WHERE project_id = ? AND state NOT IN {_ACTIVE} AND (kind != 'path_release_request' OR release_notified = 1 "
            "OR expires_at <= ?) ORDER BY seq DESC LIMIT ? OFFSET ?)",
            (project_id, ts, MAX_ACTIVE_MESSAGES_PER_PROJECT, MAX_ACTIVE_MESSAGES_PER_PROJECT),
        )
        conn.execute(
            "INSERT INTO task_messages(message_id, project_id, target_task_id, target_owner_thread, "
            "target_owner_gen, target_harness, from_task_id, from_owner_gen, from_principal, from_harness, "
            "from_thread, kind, in_reply_to, subject, body, payload_sha256, commitment_json, state, "
            "delivery_state, expires_at, created_at, updated_at, requested_paths_json, from_model, target_model, target_host_id, sender_attested) "
            "VALUES (:message_id, :project_id, :target_task_id, :target_owner_thread, :target_owner_gen, "
            ":target_harness, :from_task_id, :from_owner_gen, :from_principal, :from_harness, :from_thread, "
            ":kind, :in_reply_to, :subject, :body, :payload_sha256, :commitment_json, 'pending', 'unclaimed', "
            ":expires_at, :now, :now, :requested_paths, :from_model, :target_model, :target_host_id, :attested)",
            dict(
                from_model=from_model or author_model,
                target_model=target_model, target_host_id=target_host_id, attested=attested,
                message_id=mid, project_id=project_id, target_task_id=target_task_id,
                target_owner_thread=resolved_thread, target_owner_gen=resolved_owner_gen,
                target_harness=resolved_harness, from_task_id=from_task_id,
                from_owner_gen=owner_gen,
                from_principal=from_principal, from_harness=from_harness, from_thread=from_thread,
                kind=kind, in_reply_to=in_reply_to, subject=subject, body=body,
                payload_sha256=digest, commitment_json=canonical_text(window) if window else None,
                expires_at=ts + ttl, now=ts, requested_paths=canonical_text(requested_paths) if requested_paths else None,
            ),
        )
        return _public(_get(conn, project_id, mid), ts)

    def list_inbox(
        self, project_id: str, *, task_id: str | None = None, target_harness: str | None = None,
        target_owner_thread: str | None = None, include_read: bool = False, limit: int = 50, now: float | None = None,
    ) -> list[dict[str, Any]]:
        filters = ["project_id = ?", "expires_at > ?", "state NOT IN ('expired','suppressed')"]
        if target_harness is not None:
            target_harness = _validate_harness_name(target_harness)
        # A hook can poll before the relay's next claim/suppression pass.
        # Never expose an old generation as a wake notice during that interval.
        filters.append(f"(target_task_id IS NULL OR state IN ('acked','acknowledged') OR {LIVE_TASK_TARGET})")
        with self.db.read() as conn:
            ts = _clock(now)
            params: list[Any] = [project_id, ts, ts, ts]
            filters.append(merge_recovery.LIVE_NOTICE)
            filters.append(continuation_recovery.LIVE_NOTICE)
            if not include_read:
                filters.append("state NOT IN ('acked','acknowledged')")
            for col, value in (("target_task_id", task_id), ("target_harness", target_harness),
                               ("target_owner_thread", target_owner_thread)):
                if value is not None:
                    filters.append(f"{col} = ?")
                    params.append(value)
            rows = conn.execute(
                f"SELECT {_SUMMARY} FROM task_messages WHERE {' AND '.join(filters)} ORDER BY seq LIMIT ?",
                (*params, max(0, min(limit, MAX_ACTIVE_MESSAGES_PER_PROJECT))),
            )
            return [_public(row, ts) for row in rows]

    def recent_task_messages(self, project_id: str, task_id: str) -> list[dict[str, Any]]:
        """Recent correspondence in either direction, including closed mailbox entries."""
        with self.db.read() as conn:
            ts = _clock(None)
            rows = conn.execute(
                f"SELECT {_SUMMARY}, delivery_attempts, last_delivery_error, delivery_lease_until, "
                "acknowledged_by, acknowledged_at FROM task_messages "
                "WHERE project_id = ? AND (target_task_id = ? OR from_task_id = ?) ORDER BY seq DESC LIMIT 8",
                (project_id, task_id, task_id),
            )
            messages = []
            for row in rows:
                message = _public(row, ts)
                lease_until = row["delivery_lease_until"]
                if message["delivery_state"] == "delivering" and lease_until is not None and lease_until <= ts:
                    message["delivery_state"] = "uncertain"
                messages.append(message)
        # Both a relay enqueue and a human confirmation are stored as wake_enqueued.
        # After acknowledgment or expiry the mailbox state no longer distinguishes them.
        for message in messages:
            if message["delivery_state"] == "wake_enqueued" and message["state"] not in ("pending", "delivered"):
                audit = self.db.list_audit(project_id, entity_type="task_message", entity_id=message["message_id"],
                                           action="message.reconciled", limit=1)
                if audit and audit[0]["created_at"] >= message["created_at"]:
                    message["delivery_confirmed"] = (audit[0].get("diff") or {}).get("outcome") == "delivered"
        return messages

    def read_message(self, project_id: str, message_id: str, *, mark_read: bool = False,
                     now: float | None = None) -> dict[str, Any]:
        with self.db.read() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            ts = _clock(now)
            message = self._read_in_tx(conn, project_id, message_id, ts)
        if mark_read and message["state"] in ("pending", "delivered"):
            return self.ack_message(project_id, message_id, now=now)
        return message

    def ack_message(self, project_id: str, message_id: str, *, actor: str | None = None,
                    now: float | None = None) -> dict[str, Any]:
        if actor is not None:
            check_text(actor, "actor")
        with self.db.write() as conn:
            ts = _clock(now)
            _expire(conn, ts)
            self._ack_in_tx(conn, project_id, message_id, actor, ts)
            return self._read_in_tx(conn, project_id, message_id, ts)

    @staticmethod
    def _read_in_tx(conn, project_id, message_id, ts):
        message = _public(_get(conn, project_id, message_id), ts)
        if message["from_principal"] == DEPENDENCY_SENDER:
            message["metadata"] = dependency_notifications.resume_metadata(conn, message, ts)
        if message["from_principal"] == merge_recovery.SENDER:
            message["metadata"] = merge_recovery.metadata(conn, message, ts)
        if message["from_principal"] == continuation_recovery.SENDER:
            message["metadata"] = continuation_recovery.metadata(conn, message, ts)
        return message

    def _ack_in_tx(self, conn, project_id, message_id, actor, ts):
        changed = conn.execute(
            "UPDATE task_messages SET state = 'acked', updated_at = ?, acknowledged_at = ?, acknowledged_by = ? "
            f"WHERE project_id = ? AND message_id = ? AND expires_at > ? AND state IN {_ACTIVE}",
            (ts, ts, actor or "operator", project_id, message_id, ts),
        ).rowcount
        if actor is not None and changed:
            self.db.append_audit(project_id=project_id, entity_type="task_message", entity_id=message_id,
                                 action="message.acknowledged", actor=actor, now=ts, conn=conn)

    def check_commitment_window(
        self, project_id: str, message_id: str, *, min_minutes: float = 1.0, now: float | None = None,
    ) -> dict[str, Any]:
        minimum = check_finite_number(min_minutes, "min_minutes")
        require(minimum >= 0, "min_minutes must be nonnegative")
        with self.db.read() as conn:
            conn.execute("BEGIN")  # Read the commitment and issuer from a single snapshot.
            ts = _clock(now)
            row = _get(conn, project_id, message_id)
            window = loads_strict_json(row["commitment_json"]) if row["commitment_json"] else None
            owner_valid = True
            if row["from_task_id"] is not None:
                owner = self.db.task_owner(conn, project_id, row["from_task_id"])
                owner_valid = owner is not None and owner["owner_gen"] == row["from_owner_gen"]
        remaining = (window["not_after_ts"] - ts) / 60 if window else 0
        starts_in = max(0.0, (window["not_before_ts"] - ts) / 60) if window else 0
        reason = "ok"
        if row["kind"] != "commitment" or window is None:
            reason = "not_commitment"
        elif row["state"] == "suppressed":
            reason = "suppressed"
        elif row["expires_at"] <= ts or row["state"] == "expired":
            reason = "expired"
        elif not owner_valid:
            reason = "sender_owner_changed"
        elif starts_in:
            reason = "window_not_started"
        elif remaining <= 0 or remaining < minimum:
            reason = "insufficient_remaining_time"
        return dict(ok=reason == "ok", reason=reason, remaining_minutes=max(0.0, remaining),
                    starts_in_minutes=starts_in, owner_gen_valid=owner_valid, commitment=window)

    def claim_consumer_message(self, project_id, *, harness, model=None, kinds, max_hops=3, host_id=None, now=None):
        harness = _validate_harness_name(harness)
        require(isinstance(kinds, (tuple, list)) and 0 < len(kinds) <= 16 and
                all(k in _KINDS for k in kinds), "invalid consumer kinds")
        require(type(max_hops) is int and max_hops >= 0, "max_hops must be nonnegative")
        if model is not None:
            check_text(model, "model", max_len=128)
        if host_id is not None:
            check_text(host_id, "host_id", max_len=128)
        ts = _clock(now)
        with self.db.write() as conn:
            rows = conn.execute(
                f"SELECT * FROM task_messages WHERE project_id=? AND state IN {_ACTIVE} AND expires_at>? "
                f"AND (target_task_id IS NULL OR {LIVE_TASK_TARGET}) "
                "AND target_harness=? AND (target_model IS NULL OR target_model=?) "
                "AND COALESCE(target_host_id, (SELECT host_id FROM coord_endpoints e WHERE e.project_id=task_messages.project_id "
                "AND e.harness=target_harness AND e.session_id=target_owner_thread AND e.expires_at>?), ?) IS ? "
                "AND kind IN (SELECT value FROM json_each(?)) AND (consumer_until IS NULL OR consumer_until <= ?) "
                "ORDER BY seq", (project_id, ts, harness, model, ts, host_id, host_id, canonical_text(kinds), ts))
            for row in rows:
                if not _can_reply(dict(row)) or not self._within_hop_limit(conn, project_id, row, max_hops):
                    continue
                token = uuid.uuid4().hex
                conn.execute("UPDATE task_messages SET consumer_token=?,consumer_until=? WHERE seq=?",
                             (token, min(ts+120, row["expires_at"]), row["seq"]))
                return {"message": _public(row, ts), "consumer_token": token}
        return {"message": None}

    @staticmethod
    def _within_hop_limit(conn, project_id, row, max_hops):
        # Count the proposed answer as a hop. A pruned ancestor has unknown depth.
        seen = set()
        for _ in range(max_hops):
            if row["in_reply_to"] in seen:
                return False
            seen.add(row["in_reply_to"])
            if row["in_reply_to"] is None:
                return True
            row = conn.execute("SELECT in_reply_to FROM task_messages WHERE project_id=? AND message_id=?",
                               (project_id, row["in_reply_to"])).fetchone()
            if row is None:
                break
        return False

    def register_endpoint(self, project_id, *, host_id, harness, session_id, model=_OMITTED, family=_OMITTED,
                          capabilities=_OMITTED, ttl_seconds=120, now=None, runtime_state="unknown",
                          active_subagents=0, state_updated_at=None, waiting_reason=None):
        ts = _clock(now)
        host_id = check_text(host_id, "host_id", max_len=128)
        harness = _validate_harness_name(harness)
        session_id = _normalize_target_thread(session_id, harness)
        require(runtime_state in _RUNTIME_STATES, "invalid runtime_state")
        require(type(active_subagents) is int and 0 <= active_subagents < 2**63, "invalid active_subagents")
        require(waiting_reason is None or (runtime_state == "waiting_permission" and
                waiting_reason in ("permission_prompt", "permission_request", "permission")), "invalid waiting_reason")
        if state_updated_at is not None:
            require(type(state_updated_at) in (float, int) and 0 <= state_updated_at <= ts + _CLOCK_SKEW,
                    "state_updated_at out of range")
            state_updated_at = float(state_updated_at)
        elif runtime_state != "unknown" or active_subagents:
            state_updated_at = ts
        ttl = check_finite_number(ttl_seconds, "ttl_seconds")
        require(0 < ttl <= MAX_TTL_SECONDS, "endpoint ttl_seconds out of range")
        with self.db.write() as conn:
            conn.execute("DELETE FROM coord_endpoints WHERE expires_at <= ?", (ts,))
            previous = conn.execute(
                "SELECT * FROM coord_endpoints WHERE project_id=? AND harness=? AND session_id=?",
                (project_id, harness, session_id),
            ).fetchone()
            if previous and previous["host_id"] != host_id:
                raise ConflictError("session already registered on another host")
            # A hook heartbeat only knows session activity. Keep independently declared capabilities.
            if model is _OMITTED:
                model = (previous["model"] or "") if previous else ""
            if family is _OMITTED:
                family = (previous["family"] or "") if previous else ""
            if capabilities is _OMITTED:
                capabilities = loads_strict_json(previous["capabilities_json"]) if previous else ()
            for key, value in (("model", model), ("family", family)):
                check_text(value, key, min_len=0, max_len=128)
            require(isinstance(capabilities, (list, tuple)) and len(capabilities) <= 32, "invalid capabilities")
            caps = [check_text(value, "capability", max_len=64) for value in capabilities]
            # Concurrent hooks can arrive out of order. Legacy renewals carry no observation.
            if previous and previous["state_updated_at"] is not None and (
                state_updated_at is None or state_updated_at < previous["state_updated_at"]
            ):
                runtime_state, active_subagents, state_updated_at, waiting_reason = (
                    previous[k] for k in ("runtime_state", "active_subagents", "state_updated_at", "waiting_reason")
                )
            conn.execute(
                "INSERT INTO coord_endpoints(project_id,host_id,harness,session_id,model,family,capabilities_json,"
                "expires_at,updated_at,runtime_state,active_subagents,state_updated_at,waiting_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,harness,session_id) "
                "DO UPDATE SET model=excluded.model, family=excluded.family, capabilities_json=excluded.capabilities_json, "
                "expires_at=excluded.expires_at, updated_at=excluded.updated_at, runtime_state=excluded.runtime_state, "
                "active_subagents=excluded.active_subagents, state_updated_at=excluded.state_updated_at, "
                "waiting_reason=excluded.waiting_reason",
                (project_id, host_id, harness, session_id, model, family, canonical_text(caps), ts+ttl, ts,
                 runtime_state, active_subagents, state_updated_at, waiting_reason))
        return dict(project_id=project_id, host_id=host_id, harness=harness, session_id=session_id,
                    model=model, family=family, capabilities=caps, expires_at=ts+ttl, updated_at=ts,
                    runtime_state=runtime_state, active_subagents=active_subagents,
                    state_updated_at=state_updated_at, waiting_reason=waiting_reason)

    def owner_runtime(self, project_id, harness, session_id, *, now=None):
        if not harness or not session_id:
            return None
        with self.db.read() as conn:
            return _endpoint_runtime(conn, project_id, harness, session_id, _clock(now))

    def list_endpoints(self, project_ids, *, host_id=None, now=None):
        ts = _clock(now)
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM coord_endpoints WHERE project_id IN (SELECT value FROM json_each(?)) "
                                "AND expires_at > ? AND (? IS NULL OR host_id=?) ORDER BY project_id,harness,session_id",
                                (canonical_text(project_ids), ts, host_id, host_id))
            result = []
            for row in rows:
                item = dict(row)
                item["capabilities"] = loads_strict_json(item.pop("capabilities_json"))
                result.append(item)
            return result

    def discovery_candidates(self, project_ids, project_harnesses=None, now=None):
        ts = _clock(now)
        with self.db.read() as conn:
            names = canonical_text(project_harnesses) if project_harnesses is not None else None
            rows = conn.execute(
                "SELECT DISTINCT project_id,target_harness,target_owner_thread FROM task_messages "
                "WHERE project_id IN (SELECT value FROM json_each(?)) AND state='pending' AND expires_at>? "
                "AND (delivery_state='unclaimed' OR (delivery_state='failed' AND delivery_lease_until <= ?)) "
                "AND target_host_id IS NULL AND target_owner_thread IS NOT NULL AND target_harness IS NOT NULL "
                "AND (? IS NULL OR (project_id, target_harness) IN (SELECT key, value FROM json_each(?))) "
                "AND NOT EXISTS (SELECT 1 FROM coord_endpoints e "
                "WHERE e.project_id=task_messages.project_id AND e.harness=target_harness "
                "AND e.session_id=target_owner_thread AND e.expires_at>?)",
                (canonical_text(project_ids), ts, ts, names, names, ts))
            return [tuple(row) for row in rows]

    def reconcile(self, project_id, message_id, *, outcome, detail, actor, now=None):
        states = {"delivered": "wake_enqueued", "failed": "failed", "retry": "unclaimed"}
        require(isinstance(outcome, str) and outcome in states, "invalid reconciliation outcome")
        check_text(detail, "detail", max_len=512)
        with self.db.write() as conn:
            ts = _clock(now)
            _expire(conn, ts, target=(project_id, message_id))
            conn.execute(_EXPIRE_DELIVERY_LEASES + " AND project_id = ? AND message_id = ?",
                         (ts, ts, project_id, message_id))
            row = _get(conn, project_id, message_id)
            if row["delivery_state"] != "uncertain":
                raise ConflictError("delivery is not uncertain")
            if outcome == "retry":
                live = conn.execute(f"SELECT target_task_id IS NULL OR {LIVE_TASK_TARGET} FROM task_messages "
                                    "WHERE seq=?", (row["seq"],)).fetchone()[0]
                if row["state"] != "pending" or row["expires_at"] <= ts or not live:
                    raise ConflictError("message is no longer eligible for delivery")
            state = "delivered" if outcome == "delivered" and row["state"] == "pending" else row["state"]
            conn.execute(f"UPDATE task_messages SET state=?, delivery_state=?, {_CLEAR_CLAIM}, last_delivery_error=?, "
                         "updated_at=? WHERE seq=?", (state, states[outcome], detail if outcome == "failed" else None, ts, row["seq"]))
            self.db.append_audit(project_id=project_id, entity_type="task_message", entity_id=message_id,
                                 action="message.reconciled", actor=actor, reason=detail, now=ts, conn=conn,
                                 diff={"previous": "uncertain", "outcome": outcome, "delivery_attempts": row["delivery_attempts"],
                                       "last_delivery_error": row["last_delivery_error"], "external_ref": row["external_ref"]})
            return _public(_get(conn, project_id, message_id), ts)

    def claim_deliveries(
        self, *, project_ids: Sequence[str] | None = None, harness: str | None = None,
        owner_threads: Sequence[str] | None = None, limit: int = 20, lease_seconds: float = 60.0,
        relay_id: str = "local-relay", now: float | None = None,
        host_id: str | None = None, local_sessions: Sequence[Sequence[str]] = (),
        project_harnesses: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        check_text(relay_id, "relay_id")
        lease = check_finite_number(lease_seconds, "lease_seconds")
        require(lease > 0, "lease_seconds must be positive")
        with self.db.write() as conn:
            ts = _clock(now)
            _expire(conn, ts)
            # A lost settlement can follow a successful external wake. Require inspection before any replay.
            conn.execute(_EXPIRE_DELIVERY_LEASES, (ts, ts))
            conn.execute(
                f"UPDATE task_messages SET state = 'suppressed', delivery_state = 'suppressed', {_CLEAR_CLAIM}, "
                "updated_at = ? WHERE state = 'pending' AND expires_at > ? AND target_task_id IS NOT NULL "
                f"AND NOT ({LIVE_TASK_TARGET} AND {merge_recovery.LIVE_NOTICE} AND {continuation_recovery.LIVE_NOTICE})",
                (ts, ts, ts, ts),
            )
            filters = ["target_owner_thread IS NOT NULL", "target_harness IS NOT NULL",
                       "state = 'pending'", "expires_at > ?", "(delivery_state = 'unclaimed' OR "
                       "(delivery_state = 'failed' AND delivery_lease_until <= ?))"]
            params: list[Any] = [ts, ts]
            if host_id is not None:
                check_text(host_id, "host_id", max_len=128)
            # A live registration takes precedence over filesystem discovery.
            endpoint = ("SELECT host_id FROM coord_endpoints e WHERE e.project_id = task_messages.project_id "
                        "AND e.harness = target_harness AND e.session_id = target_owner_thread AND e.expires_at > ?")
            # Exact endpoint tuples avoid collisions between harnesses and projects.
            discovered = ("(project_id, target_harness, target_owner_thread) IN "
                          "(SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]'), "
                          "json_extract(value,'$[2]') FROM json_each(?))")
            filters.append(f"COALESCE(target_host_id, ({endpoint}), CASE WHEN {discovered} THEN ? END) IS ?")
            params.extend((ts, canonical_text(local_sessions), host_id, host_id))
            for col, values in (("project_id", project_ids), ("target_owner_thread", owner_threads)):
                if values is not None:
                    choices = [values] if isinstance(values, str) else list(values)
                    if not choices:
                        return []
                    filters.append(f"{col} IN (SELECT value FROM json_each(?))")
                    params.append(canonical_text(choices))
            if project_harnesses is not None:
                filters.append("(project_id, target_harness) IN (SELECT key, value FROM json_each(?))")
                params.append(canonical_text(project_harnesses))
            if harness is not None:
                filters.append("target_harness = ?")
                params.append(_validate_harness_name(harness))
            rows = conn.execute(
                f"SELECT {_REFERENCE}, kind, from_task_id, from_harness, seq, expires_at, "
                f"from_principal='{merge_recovery.SENDER}' AS conflict_notice FROM task_messages WHERE {' AND '.join(filters)} "
                "ORDER BY seq LIMIT ?", (*params, max(0, min(limit, MAX_ACTIVE_MESSAGES_PER_PROJECT))),
            ).fetchall()
            claimed = []
            for row in rows:
                token = uuid.uuid4().hex
                conn.execute(
                    "UPDATE task_messages SET delivery_state = 'delivering', delivery_claim_token = ?, "
                    "delivery_claimed_by = ?, delivery_lease_until = ?, delivery_attempts = delivery_attempts + 1, "
                    "updated_at = ? WHERE seq = ?", (token, relay_id, min(row["expires_at"], ts + lease), ts, row["seq"]),
                )
                delivery = dict(row, delivery_claim_token=token)
                runtime = _endpoint_runtime(conn, row["project_id"], row["target_harness"],
                                            row["target_owner_thread"], ts, host_id)
                if runtime:
                    delivery["endpoint"] = runtime
                if delivery.pop("conflict_notice"):
                    delivery["conflict_notice"] = True
                claimed.append(delivery)
            return claimed

    def settle_delivery(
        self, project_id: str, message_id: str, *, claim_token: str, outcome: str,
        detail: str | None = None, external_ref: str | None = None, retryable: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        require(outcome in _OUTCOMES, "invalid delivery outcome")
        require(type(retryable) is bool, "retryable must be a boolean")
        if external_ref is not None:
            check_text(external_ref, "external_ref", max_len=512)
        require(detail is None or isinstance(detail, str), "detail must be text")
        with self.db.write() as conn:
            ts = _clock(now)
            _expire(conn, ts)
            row = _get(conn, project_id, message_id)
            if (row["state"] not in ("pending", "acked") or row["delivery_state"] != "delivering" or not claim_token
                    or row["delivery_claim_token"] != claim_token or row["delivery_lease_until"] <= ts):
                raise StaleClaimError("delivery claim expired or replaced")
            if row["target_task_id"] is not None:
                target = self.db.task_owner(conn, project_id, row["target_task_id"])
                if (target is None or target["owner_gen"] != row["target_owner_gen"]
                        or target["state"] in ("done", "cancelled")):
                    outcome = "suppressed"
            state = "pending"
            retry_at = None
            if outcome == "turn_started":
                state = "delivered"
            elif outcome == "suppressed":
                state = "suppressed"
            elif outcome == "failed" and retryable and row["delivery_attempts"] < MAX_DELIVERY_ATTEMPTS:
                retry_at = ts + 5 * 2 ** (row["delivery_attempts"] - 1)
            if row["state"] == "acked":
                state = "acked"
            conn.execute(
                "UPDATE task_messages SET state = ?, delivery_state = ?, delivery_claim_token = NULL, "
                "delivery_claimed_by = NULL, delivery_lease_until = ?, external_ref = ?, last_delivery_error = ?, "
                "updated_at = ? WHERE seq = ?",
                (state, outcome, retry_at, external_ref, detail[:MAX_DELIVERY_ERROR_CHARS] if detail else None,
                 ts, row["seq"]),
            )
            receipt = conn.execute(
                f"SELECT {_REFERENCE}, state, delivery_state, delivery_attempts, delivery_lease_until, "
                "external_ref, last_delivery_error, updated_at FROM task_messages WHERE seq = ?", (row["seq"],),
            ).fetchone()
            return dict(receipt)
