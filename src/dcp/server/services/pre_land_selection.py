"""Select from the indexed review queue, then publish a version-fenced claim."""
import secrets

from ...core.db import PRE_LAND_QUEUE, PRE_LAND_REPORT
from ...core.errors import ConflictError
from ...core.review_policy import _ROUTING_FIELDS
from ...core.tasks import scheduling
from .acceptance_service import (
    REVIEWER_COOLDOWNS_NS, _delete_pre_land_refs, _stale_pending_reason, _worker_project_config,
    active_reviewer_cooldowns, expire_pre_land_leases, pre_land_job_deadline,
)

_WINDOW = 32


def _pick(conn, pid, excluded_author, enabled, now):
    """Read a bounded window in gated/FIFO order. Never hydrate other candidates' CAS objects."""
    rows = conn.execute(
        "SELECT key,version,task_id,gated,created_at,value_inline,value_cas_sha256 FROM pre_land_records "
        "WHERE project_id=? AND namespace=? AND status='pending' AND "
        "(? IS NULL OR NOT EXISTS (SELECT 1 FROM json_each(authors_json) WHERE value=?)) "
        "ORDER BY gated DESC, created_at, key LIMIT ?",
        (pid, PRE_LAND_QUEUE, excluded_author, excluded_author, _WINDOW if enabled else 1),
    ).fetchall()
    if not rows or not enabled:
        return (rows[0] if rows else None), None
    lane = [r for r in rows if r["gated"] == rows[0]["gated"]]
    ages = {r["task_id"]: r["created_at"] for r in lane}
    facts = scheduling.impacts(conn, pid, ages, now)
    def rank(row):
        return scheduling.order_key(facts[row["task_id"]], (row["created_at"], row["key"]))
    winner = min(lane, key=rank)
    return winner, facts[winner["task_id"]]


def _disposition(conn, pid, job, cfg, created, attempts, now):
    """Check deadlines, cache, supersession and cooldown version using only hot metadata."""
    if pre_land_job_deadline(job, cfg) <= now:
        return "failed", "queue_timeout"
    cached = conn.execute(
        "SELECT status FROM pre_land_records WHERE project_id=? AND namespace=? AND key=? "
        "AND status IN ('pass','reject') AND expires_at>?",
        (pid, PRE_LAND_REPORT, job["fingerprint"], now),
    ).fetchone()
    if cached:
        return "completed", cached[0]
    reason = _stale_pending_reason(conn, pid, job, created)
    if job.get("attempts", 0) - job.get("prior_attempts", 0) >= attempts:
        reason = "lease_expired"
    if reason:
        return "failed", reason
    version = conn.execute("SELECT version FROM kv_state WHERE project_id=? AND namespace=? AND key='profiles'",
                           (pid, REVIEWER_COOLDOWNS_NS)).fetchone()
    return "claimed", version[0] if version else None


def _claim(job, cfg, owner, principal, active, attempts, lease, now):
    attempt_id = job.get("attempt_id") or secrets.token_hex(16)
    deadline = min(now + cfg.get("timeout_seconds", 300), job.get("exec_deadline", float("inf")))
    return dict(job, status="claimed", claimed_by=owner, claimed_principal=principal, attempt_id=attempt_id,
                claim_token=f"plr-{attempt_id}-{secrets.token_hex(16)}", cooldown_profiles=sorted(active),
                claimed_at=now, exec_deadline=deadline, lease_until=min(now + lease, deadline),
                claim_generation=int(job.get("claim_generation") or 0) + 1,
                max_claim_attempts=min(job.get("max_claim_attempts", cfg.get("max_claim_attempts", 2)), attempts),
                attempts=int(job.get("attempts") or 0) + 1, updated_at=now)


def claim_review(db, spec, cfg, *, owner, principal, authenticated, attempts, lease, clock):
    """Prepare cold data outside the writer and repeat all selection checks before committing."""
    pid = spec.project_id
    selection = (pid, principal if authenticated else None, scheduling.enabled(spec.config))
    with db.write() as conn:
        expire_pre_land_leases(db, conn, spec, cfg, clock())
    while True:
        with db.read() as conn:
            conn.execute("BEGIN")
            now = clock()
            row, _ = _pick(conn, *selection, now)
            if row is None:
                return {"claimed": False, "job": None}
            job = db.unpack_json(row["value_inline"], row["value_cas_sha256"])
            decision = _disposition(conn, pid, job, cfg, row["created_at"], attempts, now)
            state, detail = decision
            if state == "claimed":
                active = active_reviewer_cooldowns(db, pid, conn=conn, now=now)
                packet = db.cas.get_json(job["task_packet_cas_sha256"])
                worker_cfg = cfg
                if "routing_policy" in job:
                    worker_cfg = {**{k: v for k, v in cfg.items() if k not in _ROUTING_FIELDS}, **job["routing_policy"]}
                config = _worker_project_config(spec, worker_cfg, cooldown_profiles=tuple(active),
                                                review_profile=job.get("review_profile"))
                staged = _claim(job, cfg, owner, principal, active, attempts, lease, clock())
            else:
                staged = dict(job, status=state, completed_at=now, updated_at=now)
                staged["verdict" if state == "completed" else "error"] = detail
        with db.packed_write(staged) as (conn, packed):
            now = clock()
            current, impact = _pick(conn, *selection, now)
            if current != row or _disposition(conn, pid, job, cfg, row["created_at"], attempts, now) != decision:
                continue
            if state == "claimed" and staged["lease_until"] <= now:
                raise ConflictError("review lease elapsed during preparation; retry with a longer lease")
            if state == "claimed" and any(float(v["until"]) <= now for v in active.values()):
                continue
            db.kv_cas_put_in_tx(conn, pid, PRE_LAND_QUEUE, row["key"], staged,
                                expected_version=row["version"], packed=packed)
            if state != "claimed":
                db.after_commit(lambda: _delete_pre_land_refs(spec, staged))
                continue
        result = {"claimed": True, "job": staged, "task_packet": packet, "project_config": config,
                  "remaining_exec_seconds": max(0.0, staged["exec_deadline"] - clock())}
        if impact is not None:
            result["scheduling"] = impact
        return result
