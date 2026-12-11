"""Scheduled verification shares a successful HEAD cursor across execution hosts."""
import time

from ...core.errors import NotFoundError


def _schedule_id(op):
    if isinstance(op.authority, dict) and op.authority.get("source") == "schedule":
        return op.authority.get("schedule_id")
    return None


def unchanged_head(schedules, op, commit_sha):
    sid = _schedule_id(op)
    if sid and op.payload.get("skip_if_head_unchanged"):
        try:
            cursor = schedules.get(op.project_id, sid).cursor or {}
        except NotFoundError:
            return None
        if isinstance(cursor, dict) and (cursor.get("last_commit_sha"), cursor.get("last_status")) == (commit_sha, "passed"):
            return {"skipped": True, "reason": "head_unchanged", "commit_sha": commit_sha, "schedule_id": sid}
    return None


def advance_cursor(conn, schedules, op, result, mode):
    sid = _schedule_id(op)
    if sid and result.get("status") == "passed":
        schedules.update_cursor_in_tx(conn, op.project_id, sid, {
            "last_commit_sha": result["commit_sha"], "last_run_id": result["run_id"],
            "last_status": "passed", "mode": mode, "finished_at": time.time(),
        })
