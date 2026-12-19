"""Read-only impact of completing one task, shared by the three existing queue selectors."""
from collections.abc import Mapping
from sqlite3 import Connection
from typing import Any

from ..schema import canonical_text

AGING_SECONDS = 3600


def enabled(config: dict) -> bool:
    tasks = config.get("tasks")
    return isinstance(tasks, dict) and tasks.get("impact_scheduling") is True


def impacts(
    conn: Connection,
    pid: str,
    since: Mapping[str, float],
    now: float,
    *,
    dag_priorities: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict]:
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
        dag = dag_priorities.get(tid) if dag_priorities else None
        eff_prio = int(dag["effective_priority"]) if dag and "effective_priority" in dag else priority
        inherited_from = dag.get("priority_inherited_from") if dag else None
        blocks_gate = bool(dag.get("blocks_gate")) if dag else False
        trans_gate_unlocks = int(dag.get("transitive_gate_unlocks") or 0) if dag else 0
        is_gate = bool(dag.get("is_gate")) if dag else False
        result[tid] = dict(
            priority=priority,
            effective_priority=eff_prio,
            priority_inherited_from=inherited_from,
            goal=goal or is_gate,
            blocks_gate=blocks_gate,
            transitive_gate_unlocks=trans_gate_unlocks,
            direct_unlocks=0,
            goal_unlocks=0,
            queued_at=queued,
            age_seconds=max(0, int(now - queued)),
        )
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
            "gate_upstream" if fact["blocks_gate"] else
            "last_prerequisite" if fact["direct_unlocks"] else "ordinary"
        )
    return result


def order_key(fact: dict, fallback: tuple) -> tuple:
    """An aged lane gets FIFO service. Equal impact falls back to the stage's own tie-breaks."""
    if fact["age_seconds"] >= AGING_SECONDS:
        return (0, fact["queued_at"], fallback)
    eff = fact.get("effective_priority", fact["priority"])
    blocks_gate = bool(fact.get("blocks_gate"))
    trans_gates = int(fact.get("transitive_gate_unlocks") or 0)
    return (
        1,
        -fact["goal_unlocks"],
        not fact["goal"],
        not blocks_gate,
        -fact["direct_unlocks"],
        eff,
        -trans_gates,
        fact["priority"],
        fallback,
    )
