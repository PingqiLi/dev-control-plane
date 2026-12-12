"""Resumption hints tied to the handoff that released a particular task generation."""
import logging
import shlex

from .coordination_schema import DEPENDENCY_SENDER
from .schema import canonical_text, loads_strict_json, sha256_json
from .tasks.interface_contracts import declarations
from .tasks.models import TaskRecord, acceptance_contract_sha256


def _message_id(pid, tid, point):
    return "resume-" + sha256_json([pid, tid, point["owner_gen"], point["spec_rev"], point["recorded_at"]])


def contract_snapshot(conn, pid, ids):
    """Only the waiting task and the named prerequisites, without bodies or owner credentials."""
    rows = conn.execute(
        "SELECT task_id, COALESCE(json_extract(context_json,'$.spec_rev'),1), acceptance_json, "
        "json_extract(context_json,'$.exploratory_acceptance'), json_extract(context_json,'$.labels') "
        "FROM tasks WHERE project_id=? AND task_id IN (SELECT value FROM json_each(?))",
        (pid, canonical_text(list(ids))),
    )
    snapshot = {}
    for tid, rev, hard, exploratory, labels in rows:
        interfaces = declarations(loads_strict_json(labels or "[]"))
        criteria = acceptance_contract_sha256(loads_strict_json(hard), loads_strict_json(exploratory or "[]"))
        snapshot[tid] = (rev, sha256_json([interfaces, criteria]))
    return snapshot


def _changes(conn, task, point):
    revisions = {**point["prerequisites"], task.task_id: point["spec_rev"]}
    actual = contract_snapshot(conn, task.project_id, revisions)
    # A checkpoint from an earlier server cannot prove unchanged interface versions.
    fingerprints = point.get("contract_hashes") or {}
    return sorted(tid for tid, rev in revisions.items() if actual.get(tid) != (rev, fingerprints.get(tid)))


def _queue(board, conn, pid, tid, now, prior_gen, enqueue):
    task = board.get(pid, tid, conn=conn)
    point = task.context.get("dependency_resume") or {}
    address = point.get("notify")
    # The transition can advance owner_gen. Validate the opt-in against the pending
    # generation and let the mailbox fence the wake to the new ready generation.
    if not address or task.state != "ready" or point["owner_gen"] != prior_gen:
        return
    if not set(point["prerequisites"]).issubset(task.depends_on):
        return  # The registered wait has since been replaced by a different contract.
    mid = _message_id(pid, tid, point)
    if conn.execute("SELECT 1 FROM task_messages WHERE project_id=? AND message_id=?", (pid, mid)).fetchone():
        return
    command = shlex.join(["dcp", "task", "context", "--project", pid, "--id", tid])
    body = (f"All prerequisites for {tid} completed. Read {command} and review current contracts, "
            "evidence and reservations. Obtain a new claim before making changes.")
    if _changes(conn, task, point):
        body += " A contract changed since handoff. Recheck the affected interfaces and tests."
    enqueue(conn, pid, tid, address=address, message_id=mid, now=now,
            body=body, linked_message_id=point.get("message_id"))


def notify_ready(board, conn, pid, tid, now, prior_gen, enqueue):
    """Commit the mailbox entry with the ready transition. The relay sees only committed rows."""
    conn.execute("SAVEPOINT dependency_notice")
    try:
        _queue(board, conn, pid, tid, now, prior_gen, enqueue)
    except Exception as exc:
        # An optional wake must never undo upstream completion or leak exception payloads.
        conn.execute("ROLLBACK TO dependency_notice")
        logging.getLogger(__name__).warning("Dependency notice unavailable for %s/%s: %s", pid, tid, type(exc).__name__)
        board.db.append_audit(project_id=pid, entity_type="task", entity_id=tid, actor=DEPENDENCY_SENDER,
                              action="task.dependency_wake_failed", diff={"error": type(exc).__name__},
                              now=now, conn=conn)
    finally:
        conn.execute("RELEASE dependency_notice")


def resume_metadata(conn, message, now):
    """Re-evaluate a notice at read time. A message alone never establishes a valid claim."""
    pid, tid = message["project_id"], message["target_task_id"]
    info = {"kind": "dependency_ready", "status": "stale", "changed_contract_ids": []}
    if message["expires_at"] <= now:
        return {**info, "status": "expired"}
    row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
    if row is None:
        return info
    task = TaskRecord.from_row(row)
    point = task.context.get("dependency_resume")
    if (not point or task.state != "ready" or task.context.get("owner_gen") != message["target_owner_gen"]
            or _message_id(pid, tid, point) != message["message_id"]):
        return info
    changed = _changes(conn, task, point)
    return {**info, "status": "contract_changed" if changed else "recheck",
            "changed_contract_ids": changed, "linked_message_id": point.get("message_id")}
