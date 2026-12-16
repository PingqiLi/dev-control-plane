"""Durable human operator notification outbox for pull relays."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time
import uuid
from typing import Any

from ..core.db import StateDB
from ..core.errors import ConflictError, NotFoundError, StaleClaimError
from ..core.projects import ProjectSpec, resolve_operator_notify_config
from ..core.schema import check_text, require
from ..core.tasks import format_escalation_source_text

NOTIFY_STATES = frozenset({"pending", "delivering", "submitted", "uncertain", "failed", "suppressed"})
NOTIFY_EVENT_LABELS: dict[str, str] = {
    "task_escalated": "需你决策",
    "goal_critical_path_blocked": "主线受阻",
    "uncertain_operation": "交付待核实",
    "manual_acceptance": "待人工验收",
    "test": "测试通知",
}
_IDEM_SAFE_RE = re.compile(r"[^a-zA-Z0-9_.:/-]+")
_BACKOFF_SCHEDULE_SECONDS: tuple[float, ...] = (60.0, 180.0, 600.0, 1800.0, 3600.0)


def sanitize_notification_idempotency_key(raw: str) -> str:
    """Format a notification idempotency key (8..128 safe ASCII chars)."""
    cleaned = _IDEM_SAFE_RE.sub("-", str(raw or "").strip())[:110]
    key = cleaned if cleaned.startswith("dcp-notify:") else f"dcp-notify:{cleaned}"
    if len(key) < 8:
        key = key.ljust(8, "0")
    return key[:128]


def _next_outside_quiet_hours(now_ts: float, quiet_hours: list[int] | None, tz_offset_hours: int) -> float:
    """If `now_ts` falls inside `[start_hour, end_hour)` in the configured offset timezone, return end epoch."""
    if not quiet_hours or len(quiet_hours) != 2:
        return now_ts
    start_h, end_h = int(quiet_hours[0]), int(quiet_hours[1])
    if start_h == end_h:
        return now_ts
    tz = timezone(timedelta(hours=int(tz_offset_hours)))
    dt = datetime.fromtimestamp(now_ts, tz=tz)
    cur_h = dt.hour
    if start_h < end_h:
        in_quiet = start_h <= cur_h < end_h
        if not in_quiet:
            return now_ts
        target = dt.replace(hour=end_h, minute=0, second=0, microsecond=0)
    else:
        in_quiet = cur_h >= start_h or cur_h < end_h
        if not in_quiet:
            return now_ts
        if cur_h >= start_h:
            target = (dt + timedelta(days=1)).replace(hour=end_h, minute=0, second=0, microsecond=0)
        else:
            target = dt.replace(hour=end_h, minute=0, second=0, microsecond=0)
    return max(now_ts, target.timestamp())


def format_operator_notification_email(
    *,
    project_id: str,
    event_kind: str,
    headline: str,
    payload: Mapping[str, Any],
    taskboard_base_url: str | None = None,
    notification_id: str = "",
    idempotency_key: str = "",
) -> tuple[str, str]:
    """Render concise, high-signal Chinese subject & plain-text notification body."""
    category = NOTIFY_EVENT_LABELS.get(event_kind, "状态提醒")
    clean_head = re.sub(r"\s+", " ", str(headline or "有待处理事项")).strip()
    prefix = f"[DCP · {category}][{project_id}] "
    budget = max(8, 96 - len(prefix))
    if len(clean_head) > budget:
        clean_head = clean_head[: budget - 1].rstrip() + "…"
    subject = f"{prefix}{clean_head}"

    task_id = str(payload.get("task_id") or "").strip()
    task_title = str(payload.get("title") or "").strip()
    reason = str(payload.get("reason") or payload.get("summary") or "").strip()
    escalation_kind = str(payload.get("escalation_kind") or "").strip()
    lines: list[str] = [
        f"事件：{category}（{event_kind}）",
        f"项目：{project_id}",
    ]
    if task_id:
        lines.append(f"任务：{task_id}" + (f" — {task_title}" if task_title else ""))
    if escalation_kind:
        lines.append(f"类型：{escalation_kind}")
    esc_source_txt = format_escalation_source_text(payload.get("escalation_source"))
    if esc_source_txt:
        lines.append(f"来源：{esc_source_txt}")
    if reason:
        lines.append(f"原因：{reason}")

    heads = payload.get("blocked_heads")
    if isinstance(heads, list) and heads:
        lines.extend(["", "阻塞链头汇总："])
        for idx, h in enumerate(heads[:8], 1):
            if not isinstance(h, Mapping):
                continue
            htid = str(h.get("task_id") or "").strip()
            htitle = str(h.get("title") or "").strip()
            hreason = str(h.get("blocked_reason") or "").strip()
            down = int(h.get("downstream_count") or 0)
            goals = [str(g) for g in (h.get("affected_goal_task_ids") or ()) if str(g).strip()]
            impact = f"影响下游 {down} 项" + (f"（含 {', '.join(goals[:3])}）" if goals else "")
            lines.append(f"{idx}. {htid} — {htitle} [{impact}]")
            if hreason:
                lines.append(f"   阻塞说明：{hreason[:200]}")

    questions = payload.get("decision_questions")
    if isinstance(questions, list) and questions:
        lines.extend(["", "待决选项："])
        for q in questions[:4]:
            if not isinstance(q, Mapping):
                continue
            q_txt = str(q.get("question") or "").strip()
            if q_txt:
                lines.append(f"- {q_txt}")
            for o_idx, opt in enumerate(q.get("options") or (), 1):
                if isinstance(opt, str):
                    lines.append(f"  {o_idx}) {opt}")
                elif isinstance(opt, Mapping):
                    lbl = str(opt.get("label") or opt.get("id") or "").strip()
                    rec_tag = " [推荐]" if opt.get("recommended") else ""
                    detail = str(opt.get("detail") or "").strip()
                    lines.append(f"  {o_idx}) {lbl}{rec_tag}" + (f"：{detail[:160]}" if detail else ""))

    if taskboard_base_url:
        base = taskboard_base_url.rstrip("/")
        url = f"{base}/ui/projects/{project_id}" + (f"?task={task_id}" if task_id else "")
        lines.extend(["", f"直达看板：{url}"])

    trace_bits = [
        f"{k}={v}"
        for k, v in (
            ("notification_id", notification_id),
            ("idempotency_key", idempotency_key),
            ("decision_id", str(payload.get("decision_id") or "").strip()),
            ("operation_id", str(payload.get("operation_id") or "").strip()),
        )
        if v
    ]
    if trace_bits:
        lines.extend(["", "追溯：" + " | ".join(trace_bits)])

    return subject, "\n".join(lines)


class OperatorNotificationOutbox:
    """Durable, quota-aware, race-free operator notification outbox."""

    def __init__(self, db: StateDB) -> None:
        self.db = db

    def enqueue(
        self,
        spec: ProjectSpec,
        *,
        event_kind: str,
        dedupe_key: str,
        headline: str,
        payload: dict[str, Any],
        task_id: str | None = None,
        available_at: float | None = None,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        with self.db.write() as conn:
            return self.enqueue_in_tx(
                conn, spec, event_kind=event_kind, dedupe_key=dedupe_key, headline=headline,
                payload=payload, task_id=task_id, available_at=available_at, now=now, force=force,
            )

    def enqueue_in_tx(
        self,
        conn: sqlite3.Connection,
        spec: ProjectSpec,
        *,
        event_kind: str,
        dedupe_key: str,
        headline: str,
        payload: dict[str, Any],
        task_id: str | None = None,
        available_at: float | None = None,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically enqueue an operator notification if enabled, subscribed, and within cooldown/quota."""
        ts = time.time() if now is None else float(now)
        cfg = resolve_operator_notify_config(spec.config)
        if not force:
            if not cfg["enabled"]:
                return {"queued": False, "reason": "disabled"}
            if event_kind not in cfg["events"]:
                return {"queued": False, "reason": "event_not_subscribed"}

        clean_dedupe = check_text(dedupe_key, "dedupe_key", max_len=200, allow_whitespace=False)
        clean_kind = check_text(event_kind, "event_kind", max_len=64, allow_whitespace=False)
        clean_tid = str(task_id).strip() if task_id else None
        notif_id = f"ntf-{uuid.uuid4().hex[:14]}"
        idem_key = sanitize_notification_idempotency_key(f"{spec.project_id}:{notif_id}")

        subject, text_body = format_operator_notification_email(
            project_id=spec.project_id,
            event_kind=clean_kind,
            headline=headline,
            payload=payload,
            taskboard_base_url=cfg["taskboard_base_url"],
            notification_id=notif_id,
            idempotency_key=idem_key,
        )
        full_payload = {
            **payload,
            "event_kind": clean_kind,
            "project_id": spec.project_id,
            "task_id": clean_tid,
            "transport": cfg["transport"],
            "email_subject": subject,
            "email_text": text_body,
        }

        if available_at is not None:
            eff_avail = float(available_at)
        elif force:
            eff_avail = ts
        else:
            eff_avail = _next_outside_quiet_hours(ts, cfg["quiet_hours"], cfg["timezone_offset_hours"])

        if not force:
            # 1. Deduplicate active in-flight or within cooldown window
            cooldown_cutoff = ts - float(cfg["cooldown_seconds"])
            dup = conn.execute(
                "SELECT notification_id, state, created_at FROM operator_notifications "
                "WHERE project_id = ? AND dedupe_key = ? "
                "AND (state IN ('pending', 'delivering', 'uncertain') "
                "     OR (state = 'submitted' AND created_at > ?)) "
                "ORDER BY seq DESC LIMIT 1",
                (spec.project_id, clean_dedupe, cooldown_cutoff),
            ).fetchone()
            if dup is not None:
                return {
                    "queued": False,
                    "reason": "deduplicated",
                    "existing_notification_id": str(dup["notification_id"]),
                    "existing_state": str(dup["state"]),
                }

            # 2. Enforce rolling 24h per-project quota
            win_24h = ts - 86400.0
            used_24h = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications "
                    "WHERE project_id = ? AND created_at > ? "
                    "AND state IN ('pending', 'delivering', 'submitted', 'uncertain')",
                    (spec.project_id, win_24h),
                ).fetchone()[0]
            )
            if used_24h >= int(cfg["max_per_24h"]):
                return {
                    "queued": False,
                    "reason": "quota_24h_exceeded",
                    "used_24h": used_24h,
                    "max_per_24h": int(cfg["max_per_24h"]),
                }

        inline, cas_sha = self.db.pack_json(full_payload)
        conn.execute(
            "INSERT INTO operator_notifications("
            "notification_id, project_id, task_id, event_kind, dedupe_key, idempotency_key, "
            "channel, subject, payload_inline, payload_cas_sha256, state, available_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, 'operator_relay', ?, ?, ?, 'pending', ?, ?, ?)",
            (
                notif_id,
                spec.project_id,
                clean_tid,
                clean_kind,
                clean_dedupe,
                idem_key,
                subject[:240],
                inline,
                cas_sha,
                eff_avail,
                ts,
                ts,
            ),
        )
        row = conn.execute(
            "SELECT * FROM operator_notifications WHERE notification_id = ?",
            (notif_id,),
        ).fetchone()
        return {"queued": True, "notification": self._row_to_dict(row)}

    def suppress_pending_for_task(
        self,
        project_id: str,
        task_id: str,
        *,
        reason: str = "task_resolved",
        now: float | None = None,
    ) -> int:
        """Cancel unsent `pending` notifications for a task once resolved/decided/unblocked."""
        with self.db.write() as conn:
            return self.suppress_in_tx(conn, project_id, task_id=task_id, reason=reason, now=now)

    def suppress_in_tx(
        self, conn: sqlite3.Connection, project_id: str, *, reason: str,
        task_id: str | None = None, event_kind: str | None = None, now: float | None = None,
    ) -> int:
        """Suppress pending notifications within exactly one task or event scope."""
        if (task_id is None) == (event_kind is None):
            raise ValueError("specify exactly one of task_id and event_kind")
        scope = "task_id" if task_id is not None else "event_kind"
        ts = time.time() if now is None else float(now)
        return conn.execute(
            "UPDATE operator_notifications SET state = 'suppressed', last_error = ?, updated_at = ? "
            f"WHERE project_id = ? AND {scope} = ? AND state = 'pending'",
            (str(reason)[:200], ts, project_id, task_id if task_id is not None else event_kind),
        ).rowcount

    def recover_expired_leases(self, *, project_id: str | None = None, now: float | None = None) -> dict[str, int]:
        """Reclaim expired `delivering` rows safely: rows with external_id -> `uncertain`, else `pending`/`failed`."""
        ts = time.time() if now is None else float(now)
        moved_uncertain = 0
        requeued = 0
        failed = 0
        with self.db.write() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT seq, external_id, attempts, max_attempts FROM operator_notifications "
                    "WHERE project_id = ? AND state = 'delivering' AND lease_until IS NOT NULL AND lease_until <= ?",
                    (project_id, ts),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT seq, external_id, attempts, max_attempts FROM operator_notifications "
                    "WHERE state = 'delivering' AND lease_until IS NOT NULL AND lease_until <= ?",
                    (ts,),
                ).fetchall()
            for r in rows:
                seq = int(r["seq"])
                if r["external_id"]:
                    conn.execute(
                        "UPDATE operator_notifications SET state = 'uncertain', claim_token = NULL, "
                        "lease_until = NULL, last_error = 'delivery_lease_expired_with_external_id', updated_at = ? "
                        "WHERE seq = ? AND state = 'delivering'",
                        (ts, seq),
                    )
                    moved_uncertain += 1
                elif int(r["attempts"]) >= int(r["max_attempts"]):
                    conn.execute(
                        "UPDATE operator_notifications SET state = 'failed', claim_token = NULL, "
                        "lease_until = NULL, last_error = 'delivery_lease_expired_max_attempts', updated_at = ? "
                        "WHERE seq = ? AND state = 'delivering'",
                        (ts, seq),
                    )
                    failed += 1
                else:
                    conn.execute(
                        "UPDATE operator_notifications SET state = 'pending', claim_token = NULL, "
                        "lease_until = NULL, last_error = 'delivery_lease_expired_requeued', updated_at = ? "
                        "WHERE seq = ? AND state = 'delivering'",
                        (ts, seq),
                    )
                    requeued += 1
        return {"moved_uncertain": moved_uncertain, "requeued": requeued, "failed": failed}

    def claim_batch(
        self,
        *,
        claimed_by: str,
        project_ids: set[str] | frozenset[str] | None = None,
        transport: str | None = None,
        limit: int = 10,
        lease_seconds: float = 60.0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically claim due `pending` notifications into `delivering` with fencing tokens."""
        ts = time.time() if now is None else float(now)
        clean_claimer = check_text(claimed_by, "claimed_by", max_len=128)
        eff_limit = max(1, min(int(limit), 50))
        eff_lease = max(10.0, min(float(lease_seconds), 600.0))

        self.recover_expired_leases(now=ts)
        claimed: list[dict[str, Any]] = []
        with self.db.write() as conn:
            clauses = ["state = 'pending'", "available_at <= ?", "seq > ?"]
            base_params: list[Any] = [ts]
            if project_ids is not None:
                allowed = sorted(project_ids)
                if not allowed:
                    return []
                placeholders = ",".join("?" for _ in allowed)
                clauses.append(f"project_id IN ({placeholders})")
                base_params.extend(allowed)
            if transport:
                clauses.append(
                    "(payload_cas_sha256 IS NOT NULL OR COALESCE(json_extract(payload_inline, '$.transport'), 'pull_relay') = ?)"
                )
                base_params.append(transport)
            where_sql = " AND ".join(clauses)
            page_size = max(eff_limit * 2, 50)
            last_seq = 0
            while len(claimed) < eff_limit:
                rows = conn.execute(
                    f"SELECT * FROM operator_notifications WHERE {where_sql} ORDER BY seq ASC LIMIT ?",
                    (base_params[0], last_seq, *base_params[1:], page_size),
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    last_seq = int(r["seq"])
                    if len(claimed) >= eff_limit:
                        break
                    payload = self.db.unpack_json(r["payload_inline"], r["payload_cas_sha256"])
                    row_transport = str((payload or {}).get("transport") or "pull_relay")
                    if transport and row_transport != transport:
                        continue
                    token = f"ntk-{uuid.uuid4().hex[:16]}"
                    res = conn.execute(
                        "UPDATE operator_notifications SET state = 'delivering', claim_token = ?, claimed_by = ?, "
                        "lease_until = ?, attempts = attempts + 1, updated_at = ? "
                        "WHERE seq = ? AND state = 'pending'",
                        (token, clean_claimer, ts + eff_lease, ts, int(r["seq"])),
                    )
                    if res.rowcount > 0:
                        updated = conn.execute(
                            "SELECT * FROM operator_notifications WHERE seq = ?",
                            (int(r["seq"]),),
                        ).fetchone()
                        claimed.append(self._row_to_dict(updated, include_claim_token=True))
                if len(rows) < page_size:
                    break
        return claimed

    def list_uncertain_with_external_id(
        self,
        *,
        project_ids: set[str] | frozenset[str] | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        query = (
            "SELECT * FROM operator_notifications WHERE state = 'uncertain' AND external_id != '' "
            "AND COALESCE(next_reconcile_at, 0) <= ?"
        )
        params: list[Any] = [ts]
        if project_ids is not None:
            if not project_ids:
                return []
            placeholders = ",".join("?" for _ in project_ids)
            query += f" AND project_id IN ({placeholders})"
            params.extend(sorted(project_ids))
        query += " ORDER BY COALESCE(next_reconcile_at, 0), seq LIMIT ?"
        params.append(max(1, min(int(limit), 50)))
        with self.db.read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _get_row(conn: sqlite3.Connection, notification_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM operator_notifications WHERE notification_id = ?", (notification_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"operator notification not found: {notification_id}")
        return row

    def get(self, notification_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            return self._row_to_dict(self._get_row(conn, notification_id))

    @staticmethod
    def _provider_id(outcome: str, provider_id: str | None) -> str | None:
        require(provider_id is None or isinstance(provider_id, str), "provider_id must be a string")
        clean = provider_id.strip()[:128] if provider_id else None
        if outcome == "submitted":
            require(bool(clean), "provider_id is required for a submitted receipt")
        return clean

    def settle(
        self,
        notification_id: str,
        *,
        outcome: str,
        claim_token: str | None = None,
        external_id: str | None = None,
        provider_id: str | None = None,
        http_status: int | None = None,
        error: str | None = None,
        retry_after_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Settle delivery only while the caller still holds the live lease."""
        require(isinstance(claim_token, str) and bool(claim_token.strip()), "claim_token is required")
        clean_outcome = str(outcome or "").strip().lower()
        require(
            clean_outcome in ("submitted", "retry", "uncertain", "failed"),
            f"invalid notification outcome: {outcome!r}",
        )
        clean_ext = (
            check_text(external_id, "external_id", max_len=128, allow_whitespace=False) if external_id else None
        )
        clean_prov = self._provider_id(clean_outcome, provider_id)
        clean_err = str(error).strip()[:400] if error else None

        with self.db.write() as conn:
            ts = time.time() if now is None else float(now)
            row = self._get_row(conn, notification_id)
            if row["state"] != "delivering":
                raise ConflictError(f"cannot settle notification {notification_id} in state '{row['state']}'")
            if row["claim_token"] != claim_token:
                raise StaleClaimError(f"stale claim_token on notification settle: {notification_id}")
            if row["lease_until"] is None or not row["lease_until"] > ts:
                raise StaleClaimError(f"delivery lease expired: {notification_id}")

            eff_ext = clean_ext or row["external_id"]
            if clean_outcome == "retry" and eff_ext:
                raise ConflictError("cannot retry an accepted notification with an external_id")
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            next_avail = float(row["available_at"])
            if clean_outcome == "submitted":
                next_state = "submitted"
                clean_err = None
            elif clean_outcome == "uncertain":
                next_state = "uncertain"
            elif clean_outcome == "failed":
                next_state = "failed"
            else:
                # retry
                if attempts >= max_attempts:
                    next_state = "failed"
                    clean_err = clean_err or "max_attempts_exhausted"
                else:
                    next_state = "pending"
                    backoff = (
                        max(5.0, float(retry_after_seconds))
                        if retry_after_seconds is not None
                        else _BACKOFF_SCHEDULE_SECONDS[min(max(0, attempts - 1), len(_BACKOFF_SCHEDULE_SECONDS) - 1)]
                    )
                    next_avail = ts + backoff

            updated = conn.execute(
                "UPDATE operator_notifications SET state = ?, claim_token = NULL, lease_until = NULL, "
                "available_at = ?, external_id = ?, provider_id = COALESCE(?, provider_id), "
                "last_http_status = COALESCE(?, last_http_status), last_error = ?, updated_at = ? "
                "WHERE notification_id = ? RETURNING *",
                (
                    next_state,
                    next_avail,
                    eff_ext,
                    clean_prov,
                    int(http_status) if http_status is not None else None,
                    clean_err,
                    ts,
                    notification_id,
                ),
            ).fetchone()
        return self._row_to_dict(updated)

    def reconcile(
        self,
        notification_id: str,
        *,
        outcome: str,
        external_id: str | None = None,
        provider_id: str | None = None,
        http_status: int | None = None,
        error: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a receipt lookup for the same accepted message, including the next lookup if needed."""
        require(outcome in ("submitted", "failed", "uncertain"), f"invalid reconcile outcome: {outcome!r}")
        require(isinstance(external_id, str) and bool(external_id.strip()), "external_id is required")
        provider_id = self._provider_id(outcome, provider_id)
        with self.db.write() as conn:
            ts = time.time() if now is None else float(now)
            row = self._get_row(conn, notification_id)
            if row["state"] != "uncertain":
                raise ConflictError(f"cannot reconcile notification {notification_id} in state '{row['state']}'")
            if external_id != row["external_id"]:
                raise ConflictError(f"external_id mismatch on notification reconcile: {notification_id}")

            next_check = None
            if outcome == "uncertain":
                index = min(row["reconcile_attempts"], len(_BACKOFF_SCHEDULE_SECONDS) - 1)
                next_check = ts + _BACKOFF_SCHEDULE_SECONDS[index]
            updated = conn.execute(
                "UPDATE operator_notifications SET state = ?, next_reconcile_at = ?, "
                "reconcile_attempts = reconcile_attempts + 1, provider_id = COALESCE(?, provider_id), "
                "last_http_status = COALESCE(?, last_http_status), last_error = ?, updated_at = ? "
                "WHERE notification_id = ? RETURNING *",
                (
                    outcome, next_check, provider_id, http_status,
                    str(error)[:400] if error and outcome != "submitted" else None,
                    ts, notification_id,
                ),
            ).fetchone()
        return self._row_to_dict(updated)


    def list_notifications(
        self,
        *,
        project_ids: set[str] | frozenset[str] | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 200))
        clauses: list[str] = ["1=1"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        elif project_ids is not None:
            allowed = sorted(project_ids)
            if not allowed:
                return []
            placeholders = ",".join("?" for _ in allowed)
            clauses.append(f"project_id IN ({placeholders})")
            params.extend(allowed)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if state:
            require(state in NOTIFY_STATES, f"invalid notification state: {state!r}")
            clauses.append("state = ?")
            params.append(state)
        params.append(eff_limit)
        where = " AND ".join(clauses)
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM operator_notifications WHERE {where} ORDER BY seq DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def record_relay_heartbeat(
        self,
        *,
        relay_id: str,
        project_ids: list[str],
        relay_ok: bool,
        sending_enabled: bool | None = None,
        last_error: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        snap = {
            "relay_id": str(relay_id)[:128],
            "last_seen_at": ts,
            "relay_ok": bool(relay_ok),
            "sending_enabled": sending_enabled,
            "last_error": str(last_error)[:240] if last_error else None,
        }
        for pid in project_ids:
            with self.db.write() as conn:
                cur = self.db.kv_get_in_tx(conn, pid, "operator_notify", "relay_health")
                exp_ver = cur[0] if cur is not None else None
                self.db.kv_cas_put_in_tx(
                    conn, pid, "operator_notify", "relay_health", snap, expected_version=exp_ver, now=ts
                )

    def status_summary(
        self,
        project_id: str,
        project_config: dict[str, Any] | None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        cfg = resolve_operator_notify_config(project_config)
        win_24h = ts - 86400.0
        with self.db.read() as conn:
            pending_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications WHERE project_id = ? AND state = 'pending'",
                    (project_id,),
                ).fetchone()[0]
            )
            delivering_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications WHERE project_id = ? AND state = 'delivering'",
                    (project_id,),
                ).fetchone()[0]
            )
            uncertain_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications WHERE project_id = ? AND state = 'uncertain'",
                    (project_id,),
                ).fetchone()[0]
            )
            failed_24h = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications "
                    "WHERE project_id = ? AND state = 'failed' AND updated_at > ?",
                    (project_id, win_24h),
                ).fetchone()[0]
            )
            submitted_24h = int(
                conn.execute(
                    "SELECT COUNT(*) FROM operator_notifications "
                    "WHERE project_id = ? AND state = 'submitted' AND updated_at > ?",
                    (project_id, win_24h),
                ).fetchone()[0]
            )
            last_sub = conn.execute(
                "SELECT updated_at, provider_id FROM operator_notifications "
                "WHERE project_id = ? AND state = 'submitted' ORDER BY seq DESC LIMIT 1",
                (project_id,),
            ).fetchone()
            last_err_row = conn.execute(
                "SELECT last_error, last_http_status, updated_at FROM operator_notifications "
                "WHERE project_id = ? AND last_error IS NOT NULL AND state IN ('pending', 'uncertain', 'failed') "
                "ORDER BY seq DESC LIMIT 1",
                (project_id,),
            ).fetchone()

        relay_entry = self.db.kv_get(project_id, "operator_notify", "relay_health")
        relay = relay_entry[1] if relay_entry is not None else None
        relay_seen = float(relay["last_seen_at"]) if isinstance(relay, dict) and relay.get("last_seen_at") else None
        relay_stale = bool(
            cfg["enabled"]
            and cfg["transport"] == "pull_relay"
            and (relay_seen is None or (ts - relay_seen) > float(cfg["relay_stale_seconds"]))
        )
        sending_enabled = (
            relay.get("sending_enabled")
            if isinstance(relay, dict)
            else None
        )
        relay_ok = relay.get("relay_ok") if isinstance(relay, dict) else None
        last_error = (
            str(last_err_row["last_error"])
            if last_err_row is not None and last_err_row["last_error"]
            else (str(relay.get("last_error")) if isinstance(relay, dict) and relay.get("last_error") else None)
        )

        if not cfg["enabled"]:
            status = "disabled"
        elif sending_enabled is False:
            status = "paused"
        elif uncertain_cnt > 0 or failed_24h > 0:
            status = "attention"
        elif relay_stale or relay_ok is False:
            status = "degraded"
        else:
            status = "ok"

        return {
            "project_id": project_id,
            "enabled": cfg["enabled"],
            "transport": cfg["transport"],
            "status": status,
            "pending_count": pending_cnt,
            "delivering_count": delivering_cnt,
            "uncertain_count": uncertain_cnt,
            "failed_24h_count": failed_24h,
            "submitted_24h_count": submitted_24h,
            "max_per_24h": cfg["max_per_24h"],
            "relay_last_seen_at": relay_seen,
            "relay_stale": relay_stale,
            "relay_ok": relay_ok,
            "sending_enabled": sending_enabled,
            "last_submitted_at": float(last_sub["updated_at"]) if last_sub is not None else None,
            "last_provider_id": str(last_sub["provider_id"]) if last_sub is not None and last_sub["provider_id"] else None,
            "last_error": last_error,
        }

    def _row_to_dict(self, row: Any, *, include_claim_token: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "notification_id": str(row["notification_id"]),
            "project_id": str(row["project_id"]),
            "task_id": row["task_id"],
            "event_kind": str(row["event_kind"]),
            "dedupe_key": str(row["dedupe_key"]),
            "idempotency_key": str(row["idempotency_key"]),
            "channel": str(row["channel"]),
            "subject": str(row["subject"]),
            "payload": self.db.unpack_json(row["payload_inline"], row["payload_cas_sha256"]),
            "state": str(row["state"]),
            "claimed_by": row["claimed_by"],
            "lease_until": row["lease_until"],
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "available_at": float(row["available_at"]),
            "external_id": row["external_id"],
            "next_reconcile_at": row["next_reconcile_at"],
            "reconcile_attempts": int(row["reconcile_attempts"]),
            "provider_id": row["provider_id"],
            "last_http_status": row["last_http_status"],
            "last_error": row["last_error"],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if include_claim_token:
            out["claim_token"] = row["claim_token"]
        return out
