"""Pure task ordering. Scope membership is supplied by the application."""
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import replace
from typing import Any

from .models import TaskRecord, _matches_label_filters
from .scheduling import order_key


def goal_critical(alignment: Any) -> bool:
    return isinstance(alignment, dict) and (
        alignment.get("track") == "goal" or bool(alignment.get("blocks_goal_tasks"))
    )


def _env(value: str) -> str:
    tag = value.strip()
    return tag if tag.lower().startswith("env:") else f"env:{tag}"


def rank_candidates(
    candidates: Iterable[TaskRecord], dependents: Mapping[str, set[str]], goal_ids: Set[str], *,
    is_rework: Callable[[dict[str, Any]], bool], backpressure: bool, urgent_priority_cutoff: int,
    match_labels: tuple[str, ...], avoid_labels: tuple[str, ...], env_tag: str | None,
    exclude_env_tags: tuple[str, ...], impacts: Mapping[str, dict] | None = None,
    dag_priorities: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[TaskRecord]:
    """Honor the existing rework, goal, ordinary priority layers and backlog exceptions."""
    if env_tag and env_tag.strip():
        match_labels += (_env(env_tag),)
    avoid_labels += tuple(_env(tag) for tag in exclude_env_tags if tag.strip())
    ranked = []
    for task in candidates:
        if not _matches_label_filters(task, match_labels, avoid_labels):
            continue
        waiting: set[str] = set()
        stack = list(dependents.get(task.task_id, ()))
        while stack:
            child = stack.pop()
            if child not in waiting:
                waiting.add(child)
                stack.extend(dependents.get(child, ()))
        alignment = task.context.get("goal_alignment")
        dag = dag_priorities.get(task.task_id) if dag_priorities else None
        eff_priority = int(dag["effective_priority"]) if dag and "effective_priority" in dag else task.priority
        dag_gate = bool(dag and (dag.get("blocks_gate") or dag.get("is_gate")))
        blocks_goal = goal_critical(alignment) or not waiting.isdisjoint(goal_ids) or dag_gate
        rework = is_rework(task.context)
        if backpressure and not (rework or blocks_goal or waiting or eff_priority <= urgent_priority_cutoff):
            continue
        weight = int(alignment.get("remaining_weight", 0)) if isinstance(alignment, dict) else 0
        layer = 0 if rework else (1 if blocks_goal else 2)
        key = (layer, eff_priority > 15, -weight, eff_priority, task.priority, -len(waiting), task.created_at, task.task_id)
        if impacts is not None:
            fact = impacts[task.task_id]
            key = order_key(fact, (not rework, task.created_at, task.task_id))
            task = replace(task, context={**task.context, "scheduling": fact})
        ranked.append((key, task))
    return [task for _, task in sorted(ranked, key=lambda pair: pair[0])]
