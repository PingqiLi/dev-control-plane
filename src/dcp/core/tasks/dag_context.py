"""Compact DAG upstream/downstream contract context and project global conventions.

Exposes cross-layer global conventions (`tasks.global_conventions`) and bounded
upstream/downstream task contracts (acceptance criteria + delivery summary) in
`build_task_context` without injecting fragmented file guesses or language-specific
static analysis into DCP Core.
"""

from __future__ import annotations

from collections.abc import Mapping
from sqlite3 import Connection
from typing import Any

from ..schema import canonical_text, loads_strict_json
from .typed_dependencies import effective_dependency_edges, evaluate_condition_predicate

MAX_GLOBAL_CONVENTIONS = 16
MAX_GLOBAL_CONVENTION_CHARS = 320
_MAX_DOWNSTREAM = 6
_MAX_ACS = 4
_MAX_AC_CHARS = 200
_MAX_DOWNSTREAM_BYTES = 3072


def _clip(text: str, limit: int) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _compact_acs(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(_clip(item, _MAX_AC_CHARS))
            if len(out) >= _MAX_ACS:
                break
    return out


def resolve_global_conventions(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return configured cross-layer global conventions from `tasks.global_conventions`."""
    if not isinstance(config, Mapping):
        return ()
    tasks = config.get("tasks")
    if not isinstance(tasks, Mapping):
        return ()
    raw = tasks.get("global_conventions")
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(_clip(item, MAX_GLOBAL_CONVENTION_CHARS))
            if len(out) >= MAX_GLOBAL_CONVENTIONS:
                break
    return tuple(out)


def _hard_links_to_target(row_node: Mapping[str, Any], target_id: str) -> str | None:
    """Return the strongest active hard link kind from `row_node` to `target_id`, or None."""
    best: str | None = None
    order = {"start": 0, "acceptance": 1, "conditional": 2}
    for edge in effective_dependency_edges(row_node):
        if not edge.get("hard") or edge.get("task_id") != target_id:
            continue
        kind = str(edge.get("kind") or "start")
        if kind == "conditional":
            cond = edge.get("condition")
            phase = str(edge.get("gate_phase") or "acceptance")
            if isinstance(cond, Mapping):
                active, _ = evaluate_condition_predicate(cond, row_node, phase=phase)
                if not active:
                    continue
        if best is None or order.get(kind, 9) < order.get(best, 9):
            best = kind
    return best


def build_dag_contracts(
    conn: Connection,
    project_id: str,
    task: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return `(upstream_dependencies, downstream_dependents)` with concise task contracts."""
    upstream: dict[str, Any] = {}
    upstream_edges: list[tuple[str, str]] = []
    seen_up: set[str] = set()
    for edge in effective_dependency_edges(task):
        if not edge.get("hard"):
            continue
        dep_id = str(edge.get("task_id") or "").strip()
        if not dep_id or dep_id in seen_up:
            continue
        kind = str(edge.get("kind") or "start")
        if kind == "conditional":
            cond = edge.get("condition")
            phase = str(edge.get("gate_phase") or "acceptance")
            if isinstance(cond, Mapping):
                active, _ = evaluate_condition_predicate(cond, task, phase=phase)
                if not active:
                    continue
        seen_up.add(dep_id)
        upstream_edges.append((dep_id, kind))

    for dep_id, link_kind in upstream_edges:
        drow = conn.execute(
            "SELECT state, title, acceptance_json, context_json FROM tasks WHERE project_id = ? AND task_id = ?",
            (project_id, dep_id),
        ).fetchone()
        if drow is None:
            continue
        dctx = loads_strict_json(drow["context_json"])
        dacs = _compact_acs(loads_strict_json(drow["acceptance_json"]))
        entry: dict[str, Any] = {
            "title": str(drow["title"] or ""),
            "state": str(drow["state"] or ""),
            "summary": dctx.get("completion_summary") if drow["state"] == "done" else None,
        }
        if dacs:
            entry["acceptance_criteria"] = dacs
        if link_kind != "start":
            entry["link_kind"] = link_kind
        upstream[dep_id] = entry

    rows = conn.execute(
        "SELECT task_id, title, state, priority, depends_on_json, acceptance_json, context_json "
        "FROM tasks WHERE project_id = ? AND task_id != ? AND state NOT IN ('done', 'cancelled') "
        "ORDER BY priority ASC, task_id ASC",
        (project_id, task.task_id),
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        ctx = loads_strict_json(row["context_json"])
        deps = loads_strict_json(row["depends_on_json"])
        node = {
            "task_id": str(row["task_id"]),
            "state": str(row["state"]),
            "priority": int(row["priority"]),
            "depends_on": tuple(deps),
            "context": ctx,
        }
        link_kind = _hard_links_to_target(node, task.task_id)
        if link_kind is None:
            continue
        dacs = _compact_acs(loads_strict_json(row["acceptance_json"]))
        entry: dict[str, Any] = {
            "task_id": str(row["task_id"]),
            "title": _clip(str(row["title"] or ""), 160),
            "state": str(row["state"] or ""),
            "priority": int(row["priority"]),
        }
        if link_kind != "start":
            entry["link_kind"] = link_kind
        if dacs:
            entry["acceptance_criteria"] = dacs
        candidates.append(entry)

    downstream: list[dict[str, Any]] = []
    for item in candidates[:_MAX_DOWNSTREAM]:
        trial = [*downstream, item]
        if len(canonical_text(trial).encode("utf-8")) > _MAX_DOWNSTREAM_BYTES and downstream:
            break
        downstream.append(item)
    return upstream, downstream


__all__ = [
    "MAX_GLOBAL_CONVENTIONS",
    "MAX_GLOBAL_CONVENTION_CHARS",
    "build_dag_contracts",
    "resolve_global_conventions",
]
