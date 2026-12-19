"""Small, generation-bound author notices for known Git content conflicts."""
from __future__ import annotations

import logging
import re
import time

from .conflict_context import compact_recovery_tasks
from .schema import canonical_text, sha256_json
from .tasks.models import TaskRecord, get_task_spec_rev, has_active_delivery_fence

SENDER = "dcp:merge-conflict"
MAX_NOTICES = 3
_WINDOW = 3600
_INSTRUCTIONS = (
    "Recheck the current claim and candidate in the original worktree. Preserve uncommitted changes. "
    "Read both your task contract and the attached intervening task contracts, reconcile compatible behavior "
    "from both sides against the latest target, rerun affected tests, then stage a new commit and land it "
    "under the current claim. Escalate via `dcp task escalate` with both contracts if requirements contradict."
)
# Bound both the task generation and the particular author. Use the caller's
# transaction clock, including when the lease has expired before maintenance.
LIVE_NOTICE = (
    f"(from_principal != '{SENDER}' OR EXISTS (SELECT 1 FROM tasks t "
    "WHERE t.project_id=task_messages.project_id AND t.task_id=task_messages.target_task_id "
    "AND t.state='claimed' AND t.claim_token IS NOT NULL AND t.owner_thread=target_owner_thread "
    "AND json_extract(t.context_json,'$.last_owner_harness')=target_harness "
    "AND json_extract(t.context_json,'$.owner_gen')=target_owner_gen "
    "AND (t.claim_lease_until IS NULL OR t.claim_lease_until>?)))"
)


def recovery_for(op, outcome, result):
    """Do not infer a conflict from arbitrary log text, a path wait or an unknown write."""
    if (op.kind != "deliver" or outcome != "failed" or not isinstance(result, dict)
            or result.get("delivered") is not False or result.get("error_code") != "merge_conflict"
            or op.authority.get("mode") != "declarative_land" or not isinstance(op.payload, dict)):
        return None
    tid = op.payload.get("task_id")
    base, head = result.get("base_sha"), result.get("commit_sha")
    if (not tid or tid != result.get("task_id") or head != op.payload.get("commit_sha")
            or not all(isinstance(x, str) and re.fullmatch("[0-9a-f]{40}", x) for x in (base, head))):
        return None
    # The full, separately bounded path list stays in the authoritative receipt.
    # Filenames are JSON data. No path or free-form error text enters a wake command.
    paths = result.get("conflict_paths") or []
    if not isinstance(paths, (list, tuple)):
        return None
    selected = []
    for path in paths[:16]:
        if (not isinstance(path, str) or len(canonical_text([*selected, path])) > 4096
                or op.payload.get("claim_token") and op.payload["claim_token"] in path):
            break
        selected.append(path)
    recovery = {"kind": "resolve_merge_conflict", "task_id": tid, "base_sha": base, "commit_sha": head,
                "owner_gen": op.payload.get("expected_owner_gen"), "target_branch": op.payload.get("target_branch"),
                "conflict_paths": selected,
                "conflict_paths_complete": result.get("conflict_paths_complete") is True and len(selected) == len(paths),
                "next_action": _INSTRUCTIONS}
    tasks, commits = compact_recovery_tasks(result.get("conflict_context"), secret_tokens=(op.payload.get("claim_token"),))
    if tasks:
        recovery["intervening_tasks"] = tasks
    if commits:
        recovery["intervening_commits"] = commits
    return recovery


def _key(pid, recovery):
    return "merge-conflict-" + sha256_json([pid, recovery["task_id"], recovery["owner_gen"],
                                            recovery["base_sha"], recovery["commit_sha"]])


def _queue(conn, db, enqueue, op, recovery, now):
    pid, tid, generation = op.project_id, recovery["task_id"], recovery["owner_gen"]
    raw_task = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
    if not raw_task:
        return
    task = TaskRecord.from_row(raw_task)
    origin = op.authority.get("task_session_at_submit") or {}
    if (task.state != "claimed" or not task.claim_token or task.claim_token != op.payload.get("claim_token")
            or task.context.get("owner_gen") != generation or not task.owner_thread
            or task.owner_thread != origin.get("thread") or origin.get("current") is not True
            or not origin.get("harness") or origin["harness"] != task.context.get("last_owner_harness")
            or (task.claim_lease_until is not None and task.claim_lease_until <= now)
            or has_active_delivery_fence(task.context, now=now) or task.context.get("merged_pending_settlement")
            or op.payload.get("expected_path_spec_rev", get_task_spec_rev(task.context)) != get_task_spec_rev(task.context)):
        return
    row = conn.execute("SELECT rowid, cancel_requested FROM operations WHERE project_id=? AND operation_id=?",
                       (pid, op.operation_id)).fetchone()
    if not row or row[1]:
        return
    # Do not wake an author to resolve a superseded candidate. The operation's
    # aggregate may be a PR and need not have the task ID in its name.
    newer = conn.execute(
        "SELECT payload_inline,payload_cas_sha256 FROM operations WHERE project_id=? AND rowid>? "
        "AND kind='deliver' AND json_extract(authority_json,'$.mode')='declarative_land' "
        "AND (json_extract(payload_inline,'$.task_id')=? OR payload_cas_sha256 IS NOT NULL) LIMIT 33",
        (pid, row[0], tid)).fetchall()
    if len(newer) > 32:
        return
    for data in newer:
        payload = db.unpack_json(*data)
        if (payload.get("task_id") == tid and payload.get("expected_owner_gen") == generation
                and payload.get("commit_sha") != recovery["commit_sha"]):
            return
    mid = _key(pid, recovery)
    if conn.execute("SELECT 1 FROM task_messages WHERE message_id=?", (mid,)).fetchone():
        return
    count = conn.execute(
        "SELECT count(*) FROM task_messages WHERE project_id=? AND target_task_id=? AND target_owner_gen=? "
        "AND from_principal=? AND created_at>?", (pid, tid, generation, SENDER, now - _WINDOW)).fetchone()[0]
    if count >= MAX_NOTICES:
        return
    body = canonical_text({**recovery, "operation_id": op.operation_id})
    if task.claim_token in body:
        return
    enqueue(
        conn, pid, target_task_id=tid, target_thread=None, target_harness=None,
        body=body, kind="note", from_principal=SENDER, from_task_id=None, from_harness=None, from_thread=None,
        subject="Resolve merge conflict", in_reply_to=None, message_id=mid, ttl_seconds=_WINDOW,
        commitment=None, now=now,
    )


def notice_callback(db, enqueue, op, recovery, previous=None):
    """An optional wake failure cannot undo the authoritative failed receipt."""
    def finish(conn):
        if previous:
            previous(conn)
        conn.execute("SAVEPOINT merge_conflict_notice")
        try:
            _queue(conn, db, enqueue, op, recovery, time.time())
        except Exception as exc:
            conn.execute("ROLLBACK TO merge_conflict_notice")
            logging.getLogger(__name__).warning("Merge notice unavailable for %s/%s (%s)",
                                                op.project_id, op.operation_id, type(exc).__name__)
        finally:
            conn.execute("RELEASE merge_conflict_notice")
    return finish


def retire_older(pid, task, token, head, base):
    """Stop unconsumed notices for a different candidate in this claim on admission."""
    if not task or not token or token != task.claim_token:
        return None

    def retire(conn):
        from . import continuation_recovery

        now = time.time()
        conn.execute(
            "UPDATE task_messages SET state='suppressed', delivery_state=CASE WHEN delivery_state='delivering' "
            "THEN 'uncertain' WHEN delivery_state IN ('unclaimed','failed') THEN 'suppressed' ELSE delivery_state END, "
            "delivery_claim_token=NULL, delivery_claimed_by=NULL, delivery_lease_until=NULL, updated_at=? "
            "WHERE project_id=? AND target_task_id=? AND target_owner_gen=? "
            "AND from_principal=? AND state IN ('pending','delivered') "
            "AND json_valid(body) AND (json_extract(body, '$.commit_sha') != ? OR json_extract(body, '$.base_sha') != ?)",
            (now, pid, task.task_id, task.context.get("owner_gen"), SENDER, head, base))
        continuation_recovery.retire_older_in_tx(conn, pid, task, now=now)
    return retire


def metadata(conn, message, now):
    status = "stale"
    if message["expires_at"] <= now:
        status = "expired"
    elif message["state"] != "suppressed" and conn.execute(
        f"SELECT 1 FROM task_messages WHERE project_id=? AND message_id=? AND {LIVE_NOTICE}",
        (message["project_id"], message["message_id"], now),
    ).fetchone():
        status = "recheck"
    return {"kind": "merge_conflict", "status": status}
