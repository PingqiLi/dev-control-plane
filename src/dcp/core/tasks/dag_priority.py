"""Transitive DAG priority and gate-urgency propagation for open tasks.

Propagates downstream priority and gate/anchor urgency upstream along hard
dependency edges (`depends_on`, `acceptance`, and active `conditional` links),
excluding non-gating (`optional`, `affiliation`) edges and terminal/blocked
downstream sinks.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Mapping
from sqlite3 import Connection
from typing import Any

from ..schema import loads_strict_json
from .typed_dependencies import (
    effective_dependency_edges,
    evaluate_condition_predicate,
)

_NON_PROPAGATING_STATES = frozenset({"done", "cancelled", "blocked"})
_TERMINAL_STATES = frozenset({"done", "cancelled"})


def goal_critical_alignment(alignment: Any) -> bool:
    """Return True when a task's goal alignment marks it as a goal/gate blocker."""
    return isinstance(alignment, Mapping) and (
        alignment.get("track") == "goal" or bool(alignment.get("blocks_goal_tasks"))
    )


def project_gate_markers(config: Mapping[str, Any] | None) -> tuple[frozenset[str], frozenset[str]]:
    """Extract declarative `(anchor_task_ids, gate_labels_cf)` from project config."""
    cfg = config if isinstance(config, Mapping) else {}
    anchors: set[str] = set()
    raw_views = cfg.get("milestone_views")
    if isinstance(raw_views, list):
        for view in raw_views:
            if not isinstance(view, Mapping):
                continue
            for raw in view.get("anchor_tasks") or ():
                if isinstance(raw, str) and raw.strip():
                    anchors.add(raw.strip())

    gate_labels: set[str] = set()
    gc = cfg.get("goal_catalog")
    if isinstance(gc, Mapping):
        default_gate = gc.get("gate_track_label")
        if isinstance(default_gate, str) and default_gate.strip():
            gate_labels.add(default_gate.strip().casefold())
        elif gc.get("enabled") or gc.get("repo_relpath"):
            gate_labels.add("scope:gate")
        raw_extra = gc.get("gate_scope_labels")
        if isinstance(raw_extra, (list, tuple, set)):
            for lbl in raw_extra:
                if isinstance(lbl, str) and lbl.strip():
                    gate_labels.add(lbl.strip().casefold())
    return frozenset(anchors), frozenset(gate_labels)


def _node_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _task_labels_cf(item: Any) -> set[str]:
    ctx = _node_field(item, "context", None)
    if not isinstance(ctx, Mapping):
        return set()
    return {
        str(lbl).strip().casefold()
        for lbl in (ctx.get("labels") or ())
        if isinstance(lbl, str) and lbl.strip()
    }


def _is_gate_node(
    item: Any,
    *,
    gate_ids: Collection[str],
    gate_labels_cf: Collection[str],
) -> bool:
    tid = str(_node_field(item, "task_id", "") or "").strip()
    if tid and tid in gate_ids:
        return True
    ctx = _node_field(item, "context", None)
    if isinstance(ctx, Mapping) and goal_critical_alignment(ctx.get("goal_alignment")):
        return True
    if gate_labels_cf and (_task_labels_cf(item) & set(gate_labels_cf)):
        return True
    return False


def _active_hard_prerequisites(item: Any) -> list[str]:
    """Return prerequisite task IDs connected by active hard dependency edges."""
    out: list[str] = []
    seen: set[str] = set()
    for edge in effective_dependency_edges(item):
        if not edge.get("hard"):
            continue
        dep_id = str(edge.get("task_id") or "").strip()
        if not dep_id or dep_id in seen:
            continue
        kind = str(edge.get("kind") or "")
        if kind == "conditional":
            cond = edge.get("condition")
            phase = str(edge.get("gate_phase") or "acceptance")
            if isinstance(cond, Mapping):
                active, _ = evaluate_condition_predicate(cond, item, phase=phase)
                if not active:
                    continue
        seen.add(dep_id)
        out.append(dep_id)
    ctx = _node_field(item, "context", None)
    if isinstance(ctx, Mapping):
        consolidated = ctx.get("consolidated_into")
        if isinstance(consolidated, str) and consolidated.strip() and consolidated.strip() not in seen:
            out.append(consolidated.strip())
    return out


def propagate_dag_priorities(
    tasks: Iterable[Any],
    *,
    gate_task_ids: Collection[str] = (),
    gate_labels: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """Compute effective priority and gate-upstream urgency for every task in `tasks`.

    For each task `u`, walks transitively reachable open, non-blocked downstream
    dependents `v` along active hard dependency edges (`u <- v`). `u` inherits
    `min(u.priority, min(v.priority))` and tracks whether it sits upstream of any
    active gate/goal/anchor task. Cycles are handled deterministically without looping.
    """
    nodes: dict[str, Any] = {}
    for item in tasks:
        tid = str(_node_field(item, "task_id", "") or "").strip()
        if tid:
            nodes[tid] = item

    gate_ids = frozenset(str(x).strip() for x in gate_task_ids if str(x).strip())
    gate_labels_cf = frozenset(str(x).strip().casefold() for x in gate_labels if str(x).strip())

    # Reverse hard adjacency: prerequisite -> open non-blocked dependent(s).
    rev_active: dict[str, list[str]] = defaultdict(list)
    gate_flags: dict[str, bool] = {}
    priorities: dict[str, int] = {}

    for tid, item in nodes.items():
        state = str(_node_field(item, "state", "") or "").strip().lower()
        try:
            prio = int(_node_field(item, "priority", 100))
        except (TypeError, ValueError):
            prio = 100
        priorities[tid] = prio
        is_active = state not in _NON_PROPAGATING_STATES
        gate_flags[tid] = is_active and _is_gate_node(item, gate_ids=gate_ids, gate_labels_cf=gate_labels_cf)
        if not is_active:
            continue
        for dep_id in _active_hard_prerequisites(item):
            if dep_id != tid:
                rev_active[dep_id].append(tid)

    result: dict[str, dict[str, Any]] = {}
    for tid, item in nodes.items():
        own_prio = priorities[tid]
        state = str(_node_field(item, "state", "") or "").strip().lower()
        if state in _TERMINAL_STATES:
            result[tid] = {
                "own_priority": own_prio,
                "effective_priority": own_prio,
                "priority_inherited_from": None,
                "is_gate": False,
                "blocks_gate": False,
                "transitive_gate_unlocks": 0,
                "downstream_count": 0,
                "gate_targets": [],
            }
            continue

        visited: set[str] = set()
        queue: deque[str] = deque(rev_active.get(tid, ()))
        while queue:
            child = queue.popleft()
            if child == tid or child in visited:
                continue
            visited.add(child)
            for nxt in rev_active.get(child, ()):
                if nxt != tid and nxt not in visited:
                    queue.append(nxt)

        gate_targets = sorted(v for v in visited if gate_flags.get(v))
        best_prio = own_prio
        best_source: str | None = None
        best_source_key: tuple[int, int, str] | None = None
        for v in visited:
            vp = priorities[v]
            if vp < own_prio:
                cand_key = (vp, 0 if gate_flags.get(v) else 1, v)
                if best_source_key is None or cand_key < best_source_key:
                    best_source_key = cand_key
                    best_prio = vp
                    best_source = v

        result[tid] = {
            "own_priority": own_prio,
            "effective_priority": best_prio,
            "priority_inherited_from": best_source,
            "is_gate": gate_flags.get(tid, False),
            "blocks_gate": bool(gate_targets),
            "transitive_gate_unlocks": len(gate_targets),
            "downstream_count": len(visited),
            "gate_targets": gate_targets[:8],
        }
    return result


def load_open_dag_state(
    conn: Connection,
    project_id: str,
    config: Mapping[str, Any] | None = None,
) -> tuple[dict[str, set[str]], set[str], dict[str, dict[str, Any]]]:
    """Load open-task reverse hard edges, goal IDs, and propagated DAG priorities in one query."""
    rows = conn.execute(
        "SELECT task_id, state, priority, depends_on_json, context_json FROM tasks "
        "WHERE project_id = ? AND state NOT IN ('done', 'cancelled')",
        (project_id,),
    ).fetchall()
    open_nodes: list[dict[str, Any]] = []
    dependents: dict[str, set[str]] = defaultdict(set)
    goal_ids: set[str] = set()
    anchor_ids, gate_labels = project_gate_markers(config)
    for row in rows:
        tid = str(row["task_id"])
        state = str(row["state"])
        ctx = loads_strict_json(row["context_json"])
        deps = loads_strict_json(row["depends_on_json"])
        node = {
            "task_id": tid,
            "state": state,
            "priority": int(row["priority"]),
            "depends_on": tuple(deps),
            "context": ctx,
        }
        open_nodes.append(node)
        if state in ("pending", "blocked"):
            if goal_critical_alignment(ctx.get("goal_alignment")):
                goal_ids.add(tid)
            for dep in deps:
                dependents[dep].add(tid)
            if isinstance(ctx.get("consolidated_into"), str) and ctx["consolidated_into"].strip():
                dependents[ctx["consolidated_into"].strip()].add(tid)
    dag_priorities = propagate_dag_priorities(
        open_nodes,
        gate_task_ids=anchor_ids,
        gate_labels=gate_labels,
    )
    return dependents, goal_ids, dag_priorities


__all__ = [
    "goal_critical_alignment",
    "load_open_dag_state",
    "project_gate_markers",
    "propagate_dag_priorities",
]
