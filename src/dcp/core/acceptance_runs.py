"""Acceptance queue inputs and stored batch leases."""
from typing import Any

from .db import PRE_LAND_QUEUE


def _task_ids(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [tid.strip() for tid in raw if isinstance(tid, str) and tid.strip()]


def active_acceptance_runs(
    ip_raw: dict[str, Any] | None,
    *,
    ts_now: float | None = None,
    include_expired: bool = False,
) -> dict[str, dict[str, Any]]:
    """Normalize legacy single-run or multi-run `in_progress` KV into `{run_id: run_entry}`."""
    if not isinstance(ip_raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    raw_map = ip_raw.get("active_runs")
    if isinstance(raw_map, dict):
        for rid_k, entry in raw_map.items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("status") or "running").strip().lower() != "running":
                continue
            rid = str(entry.get("run_id") or rid_k).strip()
            if not rid:
                continue
            exp = float(entry.get("expires_at") or 0.0)
            if not include_expired and ts_now is not None and exp and exp <= ts_now:
                continue
            tids = _task_ids(entry.get("task_ids"))
            if not tids:
                continue
            out[rid] = {
                "status": "running",
                "run_id": rid,
                "task_ids": tids,
                "reviewed_snapshots": (
                    dict(entry["reviewed_snapshots"])
                    if isinstance(entry.get("reviewed_snapshots"), dict)
                    else {}
                ),
                "routing": dict(entry["routing"]) if isinstance(entry.get("routing"), dict) else {},
                "runner": str(entry.get("runner") or "").strip(),
                "started_at": float(entry.get("started_at") or 0.0),
                "expires_at": exp,
                "updated_at": float(entry.get("updated_at") or 0.0),
            }
        return out
    if str(ip_raw.get("status") or "").strip().lower() == "running":
        rid = str(ip_raw.get("run_id") or "").strip() or "legacy-run"
        exp = float(ip_raw.get("expires_at") or 0.0)
        if not include_expired and ts_now is not None and exp and exp <= ts_now:
            return {}
        tids = _task_ids(ip_raw.get("task_ids"))
        if tids:
            out[rid] = {
                "status": "running",
                "run_id": rid,
                "task_ids": tids,
                "reviewed_snapshots": (
                    dict(ip_raw["reviewed_snapshots"])
                    if isinstance(ip_raw.get("reviewed_snapshots"), dict)
                    else {}
                ),
                "routing": dict(ip_raw["routing"]) if isinstance(ip_raw.get("routing"), dict) else {},
                "runner": str(ip_raw.get("runner") or "").strip(),
                "started_at": float(ip_raw.get("started_at") or 0.0),
                "expires_at": exp,
                "updated_at": float(ip_raw.get("updated_at") or 0.0),
            }
    return out


def reviewing_task_ids(db, conn, pid, now):
    kv = db.kv_get_in_tx(conn, pid, "acceptance_review", "in_progress")
    runs = active_acceptance_runs(kv[1] if kv else None, ts_now=now)
    tids = {tid for run in runs.values() for tid in run["task_ids"]}
    tids.update(row[0] for row in conn.execute(
        "SELECT task_id FROM pre_land_records WHERE project_id=? AND namespace=? "
        "AND status='claimed' AND lease_until>? AND trim(task_id) != ''", (pid, PRE_LAND_QUEUE, now),
    ))
    for row in conn.execute(
        "SELECT aggregate_key,payload_inline,payload_cas_sha256 FROM operations WHERE project_id=? "
        "AND state IN ('running','cancel_requested') AND kind IN ('acceptance','acceptance_review','pre_land_review')", (pid,),
    ):
        payload = db.unpack_json(row["payload_inline"], row["payload_cas_sha256"]) or {}
        tids.update(_task_ids(payload.get("task_ids")))
        tid = payload.get("task_id")
        if isinstance(tid, str) and tid.strip():
            tids.add(tid.strip())
        aggregate = row["aggregate_key"]
        if aggregate.startswith("task:") and (tid := aggregate.removeprefix("task:").strip()):
            tids.add(tid)
    return tids


def active_child_ids(task, by_id) -> list[str]:
    ids = []
    for entry in task.context.get("consolidated_children") or ():
        tid = entry.get("task_id") if isinstance(entry, dict) else entry
        child = by_id.get(tid) if isinstance(tid, str) else None
        if child and child.state not in ("done", "cancelled") and child.context.get("consolidated_into") == task.task_id:
            ids.append(tid)
    return ids


def completion_alignment(task, by_id, alignments) -> dict[str, Any]:
    """Keep direct binding metadata and collect the evidence required for the whole completion unit."""
    own = alignments.get(task.task_id, task.context.get("goal_alignment")) or {}
    children = active_child_ids(task, by_id)
    if not children:
        return own
    items = {}
    for tid in (task.task_id, *children):
        alignment = alignments.get(tid, by_id[tid].context.get("goal_alignment")) or {}
        for item in alignment.get("unaccepted_items") or ():
            if isinstance(item, dict) and (node_id := item.get("id") or item.get("code")):
                items[node_id] = item
    return {**own, "unaccepted_items": list(items.values())}


def review_queue_packet(packet: dict) -> dict:
    """Let a changed outstanding goal re-enter review even when the task SHA and IDs match."""
    ctx = packet["context"]
    review = ctx.get("last_acceptance_review")
    if not isinstance(review, dict) or review.get("verdict") != "pass":
        return packet
    hashes = review.get("node_target_hashes") or {}
    for item in (ctx.get("goal_alignment") or {}).get("unaccepted_items") or ():
        if isinstance(item, dict) and (expected := item.get("review_target_sha256")):
            if not isinstance(hashes, dict) or hashes.get(item.get("id")) != expected:
                return {**packet, "context": {**ctx, "last_acceptance_review": None}}
    return packet
