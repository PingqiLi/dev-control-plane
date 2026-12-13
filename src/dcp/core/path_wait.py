"""Bounded wait-graph calculations. Only the operation engine changes queue state."""
from __future__ import annotations

from collections import deque

from .errors import ConflictError, StaleClaimError
from .schema import canonical_text, check_git_sha, loads_strict_json
from .tasks.models import TaskRecord, get_claim_spec_rev, get_task_spec_rev, has_active_delivery_fence
from .tasks.path_reservations import _PathReservations, delivery_conflict
from .tasks.path_scope import find_paths_outside_owned

WAIT_SECONDS = 600
MAX_RETRIES = 12
MAX_EDGES = 8
MAX_WAITERS = 256


def queued_waits(conn, pid, *, tid=None):
    """Read only queued path waits. Terminal receipts and other projects do not participate."""
    clause = " AND json_extract(result_inline, '$.task_id')=?" if tid else ""
    rows = conn.execute(
        "SELECT operation_id,version,aggregate_key,result_inline,created_at FROM operations "
        "WHERE project_id=? AND state='queued' AND kind='deliver' AND result_inline IS NOT NULL "
        "AND json_extract(result_inline,'$.path_wait.version')=1 "
        "AND json_extract(authority_json,'$.mode')='declarative_land'" + clause +
        " ORDER BY created_at,operation_id LIMIT ?",
        (pid, *((tid,) if tid else ()), MAX_WAITERS),
    )
    for row in rows:
        yield row, loads_strict_json(row["result_inline"])


def task_at(conn, pid, tid):
    row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id=?", (pid, tid)).fetchone()
    return TaskRecord.from_row(row) if row else None


def generation(task):
    return int(task.context.get("owner_gen") or 0) if task else None


def matches_claim(task, payload, ts):
    return bool(task and task.state in ("claimed", "verifying", "ready")
                and task.state == payload.get("expected_task_state")
                and generation(task) == payload.get("expected_owner_gen")
                and (not payload.get("claim_token") or task.claim_token == payload["claim_token"])
                and (task.claim_lease_until is None or task.claim_lease_until > ts))


def superseded_before_wait(db, conn, op, task, ts):
    """A fresh request can arrive while the previous worker is still entering a wait."""
    rows = conn.execute(
        "SELECT payload_inline,payload_cas_sha256 FROM operations WHERE project_id=? "
        "AND kind='deliver' AND state='queued' AND json_extract(authority_json,'$.mode')='declarative_land' "
        "AND rowid>(SELECT rowid FROM operations WHERE project_id=? AND operation_id=?) "
        "AND (json_extract(payload_inline, '$.task_id')=? OR payload_cas_sha256 IS NOT NULL) LIMIT ?",
        (op.project_id, op.project_id, op.operation_id, task.task_id, MAX_WAITERS),
    )
    for row in rows:
        request = db.unpack_json(*row)
        if (request.get("task_id") == task.task_id and matches_claim(task, request, ts)
                and request.get("claim_token") == task.claim_token
                and request.get("commit_sha") != op.payload["commit_sha"]):
            return True
    return False


def validate_wait(conn, op, paths, added_paths, ts):
    """Re-read the current claimant and the complete trusted path set before suspending or resuming."""
    payload = op.payload
    if (op.kind != "deliver" or op.authority.get("mode") != "declarative_land"
            or not isinstance(payload, dict) or not payload.get("task_id")):
        raise ConflictError("only a task-linked declarative delivery can wait for paths")
    check_git_sha(payload.get("commit_sha"), "commit_sha")
    tid = payload["task_id"]
    task = task_at(conn, op.project_id, tid)
    if not matches_claim(task, payload, ts):
        raise StaleClaimError("claim changed while waiting for paths")
    if has_active_delivery_fence(task.context, now=ts) or conn.execute(
        "SELECT 1 FROM merge_intents WHERE project_id=? AND intent_id=? AND state!='failed'",
        (op.project_id, f"mi:{op.operation_id}"),
    ).fetchone():
        raise ConflictError("cannot suspend a fenced or potentially applied delivery")
    prior = (op.result or {}).get("path_wait", {})
    rev = get_task_spec_rev(task.context)
    if (prior and (prior["spec_rev"] != rev or prior["owner_gen"] != generation(task)
                   or prior["commit_sha"] != payload["commit_sha"])):
        raise StaleClaimError("candidate, claim or task revision changed while waiting for paths")
    if ((payload.get("ack_spec_rev") is not None and payload["ack_spec_rev"] != rev)
            or (payload.get("ack_spec_rev") is None and get_claim_spec_rev(task.context) != rev)):
        raise StaleClaimError("task revision needs acknowledgement before waiting")
    reservations = _PathReservations(conn, op.project_id, excluding=tid, now=ts)
    if reservations.policy.mode != "adaptive":
        raise ConflictError("automatic path waits require adaptive coordination")
    outside = find_paths_outside_owned(paths, task.planned_paths, added_paths=added_paths, policy=reservations.policy)
    if outside:
        raise ConflictError("paths outside owned_paths: " + ", ".join(outside))
    blockers = []
    seen = set()
    for path, held, holder, _ in reservations.delivery_conflicts(paths, added_paths, task.planned_paths):
        if (holder, held) in seen:
            continue
        seen.add((holder, held))
        owner = task_at(conn, op.project_id, holder)
        blocker = {"path": path, "held_path": held, "holder_task_id": holder,
                   "holder_owner_gen": generation(owner)}
        if owner and held in (owner.context.get("claim_exclusive_paths") or ()) and (
            held not in (owner.context.get("released_claim_paths") or ())
        ):
            blocker["explicit"] = True
        blockers.append(blocker)
        if len(blockers) == MAX_EDGES:
            break
    return task, blockers


def wait_result(op, task, blockers, ts):
    previous = (op.result or {}).get("path_wait", {})
    started = previous.get("started_at", ts)
    retries = previous.get("retries", 0) + 1
    deadline = started + WAIT_SECONDS
    timed_out = ts >= deadline or retries > MAX_RETRIES
    status = "timed_out" if timed_out else "waiting" if blockers else "ready"
    wait = {"version": 1, "status": status, "started_at": started, "deadline": deadline, "retries": retries,
            "commit_sha": op.payload["commit_sha"], "owner_gen": generation(task),
            "spec_rev": get_task_spec_rev(task.context), "blockers": blockers,
            "can_yield": bool(op.payload.get("claim_token") and task.state == "claimed"
                              and "claim_exclusive_paths" not in task.context)}
    if previous.get("yielded_paths"):
        wait["yielded_paths"] = previous["yielded_paths"]
    result = {"delivered": False, "task_id": task.task_id, "path_wait": wait}
    if blockers:
        first = blockers[0]
        conflict = delivery_conflict((first["path"], first["held_path"], first["holder_task_id"], ""))
        result["path_conflict"] = {**conflict, **first, "next_action": "DCP will retry after release."}
    if timed_out:
        result["error_code"] = "path_wait_timeout"
        result["next_action"] = "Check active path holders, coordinate release, then submit a new land attempt."
        if blockers:
            result["path_conflict"]["next_action"] = result["next_action"]
    limit_receipt(result)
    return result, min(deadline, ts + min(60, 5 * 2 ** min(retries - 1, 4))) if blockers else ts


def limit_receipt(result):
    """Only exact, unabridged edges can trigger an automatic surrender."""
    wait = result["path_wait"]
    blockers = wait["blockers"]
    while len(blockers) > 1 and len(canonical_text(result)) > 1900:
        blockers.pop()
    if len(canonical_text(result)) <= 2048:
        return
    wait["truncated"] = True
    wait.pop("yielded_paths", None)
    for edge in [*blockers, result.get("path_conflict", {})]:
        for name in ("path", "held_path", "holder_path"):
            if name in edge:
                edge[name] = edge[name][:12] + "…"


def detect_cycle(graph, start):
    """Find a shortest cycle containing this new wait, bounded by the active waiter count."""
    queue = deque([(start, ())])
    seen = {start}
    while queue:
        source, trail = queue.popleft()
        for blocker in graph[source][1]["path_wait"]["blockers"]:
            target = blocker["holder_task_id"]
            if target not in graph:
                continue
            if graph[target][1]["path_wait"]["owner_gen"] != blocker["holder_owner_gen"]:
                continue
            edge = (source, target, blocker["held_path"])
            if target == start:
                return (*trail, edge)
            if target not in seen:
                queue.append((target, (*trail, edge)))
                seen.add(target)
    return ()


def yield_candidate(conn, pid, tid, ts):
    """Only a paused, immutable delivery with a still-valid author may yield an exact prefix."""
    graph = {result["task_id"]: (row, result) for row, result in queued_waits(conn, pid)
             if result["path_wait"]["status"] == "waiting" and result["path_wait"]["deadline"] > ts}
    if tid not in graph:
        return None
    candidates = []
    for source, holder, held in detect_cycle(graph, tid):
        row, result = graph[holder]
        wait = result["path_wait"]
        task = task_at(conn, pid, holder)
        if (wait.get("truncated") or graph[source][1]["path_wait"].get("truncated")
                or not task or task.state != "claimed" or not task.claim_token
                or generation(task) != wait["owner_gen"] or get_task_spec_rev(task.context) != wait["spec_rev"]
                or (task.claim_lease_until is not None and task.claim_lease_until <= ts)
                or held not in task.reserved_paths or has_active_delivery_fence(task.context, now=ts)):
            return None
        if conn.execute(
            "SELECT 1 FROM operations WHERE project_id=? AND state IN ('running','cancel_requested','uncertain') "
            "AND kind='deliver' AND (aggregate_key=? OR aggregate_key=? OR payload_cas_sha256 IS NOT NULL "
            "OR json_extract(payload_inline,'$.task_id')=?) LIMIT 1",
            (pid, row["aggregate_key"], "task:" + holder, holder),
        ).fetchone():
            return None
        # An explicit acquisition is never automatically surrendered. A
        # pre-cutover automatic reservation in a mixed cycle may still yield.
        if "claim_exclusive_paths" in task.context:
            continue
        if not wait["can_yield"]:
            return None
        # Age credits a waiting author one priority point every 15 seconds.
        rank = (task.priority - int((ts - wait["started_at"]) // 15), wait["started_at"], holder)
        candidates.append((rank, task, held, row, result))
    return max(candidates, key=lambda entry: entry[0], default=None)
