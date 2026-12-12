"""Read-only impact of completing one task, shared by the three existing queue selectors."""
from collections.abc import Mapping
from sqlite3 import Connection

from ..schema import canonical_text

AGING_SECONDS = 3600


def enabled(config: dict) -> bool:
    tasks = config.get("tasks")
    return isinstance(tasks, dict) and tasks.get("impact_scheduling") is True


def impacts(conn: Connection, pid: str, since: Mapping[str, float], now: float) -> dict[str, dict]:
    """Project only the candidates and pending dependencies. Missing prerequisites count as open."""
    if not since:
        return {}
    ids = canonical_text(list(since))
    # Indexed point lookups of candidate metadata. No historical task bodies or review payloads.
    facts = {
        row[0]: (row[1], row[2] == "goal")
        for row in conn.execute(
            "SELECT task_id,priority,json_extract(context_json,'$.goal_alignment.track') "
            "FROM tasks WHERE project_id=? AND task_id IN (SELECT value FROM json_each(?))", (pid, ids),
        )
    }
    result = {}
    for tid, start in since.items():
        priority, goal = facts.get(tid, (100, False))
        queued = float(start)
        result[tid] = dict(priority=priority, goal=goal, direct_unlocks=0, goal_unlocks=0,
                           queued_at=queued, age_seconds=max(0, int(now - queued)))
    # Restrict to pending rows before expanding edges. Filtering upstream IDs before the
    # HAVING clause would hide additional blockers outside the current candidate window.
    for tid, goal in conn.execute(
        """SELECT MIN(edge.value), json_extract(child.context_json,'$.goal_alignment.track')
           FROM tasks AS child INDEXED BY idx_tasks_state JOIN json_each(child.depends_on_json) AS edge
           LEFT JOIN tasks AS parent ON parent.project_id=child.project_id AND parent.task_id=edge.value
           WHERE child.project_id=? AND child.state='pending' AND parent.state IS NOT 'done'
             AND json_extract(child.context_json,'$.pending_split_settlement') IS NULL
           GROUP BY child.task_id
           HAVING COUNT(*)=1 AND MIN(edge.value) IN (SELECT value FROM json_each(?))""", (pid, ids),
    ):
        result[tid]["direct_unlocks"] += 1
        result[tid]["goal_unlocks"] += int(goal == "goal")
    for fact in result.values():
        fact["reason"] = (
            "aged" if fact["age_seconds"] >= AGING_SECONDS else
            "last_goal_prerequisite" if fact["goal_unlocks"] else
            "goal" if fact["goal"] else
            "last_prerequisite" if fact["direct_unlocks"] else "ordinary"
        )
    return result


def order_key(fact: dict, fallback: tuple) -> tuple:
    """An aged lane gets FIFO service. Equal impact falls back to the stage's own tie-breaks."""
    if fact["age_seconds"] >= AGING_SECONDS:
        return (0, fact["queued_at"], fallback)
    return (1, -fact["goal_unlocks"], not fact["goal"], -fact["direct_unlocks"], fact["priority"], fallback)
