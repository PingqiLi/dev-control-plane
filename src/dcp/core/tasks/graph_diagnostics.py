"""Read-only goal graph indexing, multi-milestone scope resolution, and reference classification.

Pure, side-effect-free diagnostics shared across `progress`, `orchestrate --shadow-compare`,
and board/patrol health summaries. Reuses a single graph index and view closures across all
configured milestone views without inferring new edges or mutating tasks.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .typed_dependencies import (
    HARD_LINK_KINDS,
    _CHAINED_REF_RE,
    _GH_SHORTHAND_RE,
    _NON_GOAL_TRACK_LABELS,
    _TERMINAL_STATES,
    _find_cycles_in_adj,
    _task_context,
    _task_field,
    _task_labels_cf,
    compute_typed_closure,
    effective_dependency_edges,
    evaluate_conditional_link,
    get_standalone_reason,
)

_OPTIONAL_TASK_LABELS: frozenset[str] = frozenset({"optional", "track:optional", "scope:optional"})
_SOURCE_KIND_PRIORITY: dict[str, int] = {
    "acceptance": 0,
    "description": 1,
    "exploratory_acceptance": 2,
}
_SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2, "info": 3}


def _source_kind_from_field(field_name: str) -> str:
    if field_name.startswith("acceptance["):
        return "acceptance"
    if field_name.startswith("exploratory_acceptance["):
        return "exploratory_acceptance"
    return "description"


def _view_attr(view: Any, key: str, default: Any = None) -> Any:
    if isinstance(view, Mapping):
        return view.get(key, default)
    return getattr(view, key, default)


def _extract_refs_with_regex(
    task_or_dict: Any,
    known_task_ids: set[str],
    exact_re: re.Pattern[str] | None,
    *,
    full_text_by_task: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    self_id = str(_task_field(task_or_dict, "task_id", "") or "").strip()
    if not known_task_ids or exact_re is None:
        return []
    ctx = _task_context(task_or_dict)
    sources: list[tuple[str, str]] = []
    for idx, item in enumerate(_task_field(task_or_dict, "acceptance", ()) or ()):
        if isinstance(item, str) and item.strip():
            sources.append((f"acceptance[{idx}]", item))
    for idx, item in enumerate(ctx.get("exploratory_acceptance") or ()):
        if isinstance(item, str) and item.strip():
            sources.append((f"exploratory_acceptance[{idx}]", item))
    full_desc = (full_text_by_task or {}).get(self_id)
    if isinstance(full_desc, str) and full_desc.strip():
        sources.append(("description", full_desc))
    else:
        raw_desc = _task_field(task_or_dict, "description", None) or ctx.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            sources.append(("description", raw_desc))
        else:
            excerpt = ctx.get("description_excerpt")
            if isinstance(excerpt, str) and excerpt.strip():
                sources.append(("description_excerpt", excerpt))
    if not sources:
        return []

    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(ref_id: str, field_name: str) -> None:
        if ref_id == self_id or ref_id not in known_task_ids:
            return
        key = (ref_id, field_name)
        if key not in seen:
            seen.add(key)
            refs.append({"referenced_task_id": ref_id, "source_field": field_name})

    for field_name, text in sources:
        for match in exact_re.finditer(text):
            _add(match.group(1), field_name)
        for match in _CHAINED_REF_RE.finditer(text):
            prefix, first_num, tail = match.group(1), match.group(2), match.group(3)
            _add(f"{prefix}-{first_num}", field_name)
            for num in re.findall(r"\d+", tail):
                _add(f"{prefix}-{num}", field_name)
        for match in _GH_SHORTHAND_RE.finditer(text):
            _add(f"gh-{match.group(1)}", field_name)
    return refs


def build_goal_graph_index(
    tasks: Iterable[Any],
    *,
    full_text_by_task: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a reusable read-only graph, cycle, broken-edge, and reference index once per snapshot."""
    tasks_by_id: dict[str, Any] = {}
    for task in tasks:
        tid = str(_task_field(task, "task_id", "") or "").strip()
        if tid:
            tasks_by_id[tid] = task
    known_ids = set(tasks_by_id)
    sorted_ids = sorted(known_ids)

    edges_by_task: dict[str, list[dict[str, Any]]] = {}
    labels_cf_by_task: dict[str, set[str]] = {}
    hard_adj: dict[str, list[str]] = defaultdict(list)
    all_adj: dict[str, list[str]] = defaultdict(list)
    reverse_aff: dict[str, list[str]] = defaultdict(list)
    reverse_dep_adj: dict[str, list[str]] = defaultdict(list)
    reverse_optional_adj: dict[str, set[str]] = defaultdict(set)
    broken_deps: list[dict[str, Any]] = []
    cond_evals: list[dict[str, Any]] = []
    justified_standalone: list[dict[str, Any]] = []

    for tid in sorted_ids:
        task = tasks_by_id[tid]
        task_state = str(_task_field(task, "state", ""))
        ctx = _task_context(task)
        labels_cf_by_task[tid] = _task_labels_cf(task)
        standalone_reason = get_standalone_reason(ctx)
        if standalone_reason:
            justified_standalone.append({
                "task_id": tid,
                "state": task_state,
                "standalone_reason": standalone_reason,
            })

        edges = effective_dependency_edges(task)
        edges_by_task[tid] = edges
        for edge in edges:
            target = edge["task_id"]
            kind = edge["kind"]
            gate_phase = edge["gate_phase"]
            if target in tasks_by_id:
                all_adj[tid].append(target)
                if kind in HARD_LINK_KINDS:
                    hard_adj[tid].append(target)
                if kind == "affiliation":
                    reverse_aff[target].append(tid)
                if kind == "optional":
                    reverse_optional_adj[target].add(tid)
                else:
                    reverse_dep_adj[target].append(tid)

            target_task = tasks_by_id.get(target)
            target_state = str(_task_field(target_task, "state", "")) if target_task is not None else None
            if kind == "conditional":
                ev = evaluate_conditional_link(edge, task, target_state, phase="any")
                cond_evals.append({"source_task_id": tid, "source_state": task_state, **ev})
            if task_state in _TERMINAL_STATES:
                continue
            if target_task is None:
                broken_deps.append({
                    "task_id": tid,
                    "target_task_id": target,
                    "kind": kind,
                    "gate_phase": gate_phase,
                    "issue": "missing_target",
                    "severity": "high" if kind in HARD_LINK_KINDS else "low",
                })
            elif target_state == "cancelled":
                is_hard_active = kind in ("start", "acceptance")
                if kind == "conditional":
                    ev = evaluate_conditional_link(edge, task, target_state, phase="any")
                    is_hard_active = bool(ev["blocking"])
                broken_deps.append({
                    "task_id": tid,
                    "target_task_id": target,
                    "kind": kind,
                    "gate_phase": gate_phase,
                    "issue": "cancelled_target",
                    "severity": "high" if is_hard_active else "low",
                })

    exact_ref_re: re.Pattern[str] | None = None
    if sorted_ids:
        exact_ref_re = re.compile(
            r"(?<![A-Za-z0-9_.-])("
            + "|".join(re.escape(tid) for tid in sorted(sorted_ids, key=len, reverse=True))
            + r")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
        )

    hard_cycles = _find_cycles_in_adj(known_ids, hard_adj)
    all_cycles = _find_cycles_in_adj(known_ids, all_adj)
    return {
        "tasks_by_id": tasks_by_id,
        "known_ids": known_ids,
        "sorted_ids": sorted_ids,
        "edges_by_task": edges_by_task,
        "labels_cf_by_task": labels_cf_by_task,
        "hard_adj": hard_adj,
        "all_adj": all_adj,
        "reverse_aff": reverse_aff,
        "reverse_dep_adj": reverse_dep_adj,
        "reverse_optional_adj": reverse_optional_adj,
        "broken_dependencies": broken_deps,
        "conditional_evaluations": cond_evals,
        "justified_standalone_tasks": justified_standalone,
        "cycles": {"hard_cycles": hard_cycles, "all_edge_cycles": all_cycles},
        "exact_ref_re": exact_ref_re,
        "full_text_by_task": full_text_by_task,
        "refs_cache": {},
        "downstream_cache": {},
    }


def _refs_for_task(index: dict[str, Any], task_id: str) -> list[dict[str, str]]:
    cache: dict[str, list[dict[str, str]]] = index["refs_cache"]
    if task_id not in cache:
        cache[task_id] = _extract_refs_with_regex(
            index["tasks_by_id"][task_id],
            index["known_ids"],
            index["exact_ref_re"],
            full_text_by_task=index["full_text_by_task"],
        )
    return cache[task_id]


def _downstream_of_node(index: dict[str, Any], root_id: str) -> set[str]:
    cache: dict[str, set[str]] = index["downstream_cache"]
    cached = cache.get(root_id)
    if cached is not None:
        return cached
    rev = index["reverse_dep_adj"]
    visited: set[str] = set()
    q: deque[str] = deque(rev.get(root_id, ()))
    while q:
        cur = q.popleft()
        if cur == root_id or cur in visited:
            continue
        visited.add(cur)
        for nxt in rev.get(cur, ()):
            if nxt != root_id and nxt not in visited:
                q.append(nxt)
    cache[root_id] = visited
    return visited


def _downstream_of_nodes(index: dict[str, Any], roots: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for root in roots:
        out.update(_downstream_of_node(index, root))
    return out


def _compute_peer_view_relationships(
    closure: Mapping[str, Any],
    peer_closures: Mapping[str, Mapping[str, Any]] | None,
    current_view_id: str | None,
) -> tuple[dict[str, list[str]], set[str]]:
    """Map each task to other configured milestone views and identify strictly downstream views."""
    if not peer_closures:
        return {}, set()
    cur_anchors = set(closure["present_anchor_ids"])
    cur_tracked = set(closure["all_tracked_ids"])
    views_by_task: dict[str, list[str]] = defaultdict(list)
    downstream_view_ids: set[str] = set()

    for other_vid, other_closure in peer_closures.items():
        if current_view_id is not None and other_vid == current_view_id:
            continue
        other_tracked = set(other_closure["all_tracked_ids"])
        other_anchors = set(other_closure["present_anchor_ids"])
        for tid in other_tracked:
            views_by_task[tid].append(other_vid)
        if (
            cur_anchors
            and (cur_anchors & other_tracked)
            and not (other_anchors and other_anchors <= cur_tracked)
        ):
            downstream_view_ids.add(other_vid)

    return dict(views_by_task), downstream_view_ids


def _classify_contract_reference(
    *,
    src_id: str,
    src_state: str,
    src_role: str,
    ref_id: str,
    ref_state: str,
    ref_labels_cf: set[str],
    source_fields: list[str],
    is_downstream_of_source: bool,
    is_downstream_of_anchor: bool,
    has_optional_relation: bool,
    assigned_milestones: list[str],
    downstream_milestones: list[str],
) -> dict[str, Any]:
    ordered_fields = sorted(
        source_fields,
        key=lambda f: (_SOURCE_KIND_PRIORITY.get(_source_kind_from_field(f), 9), f),
    )
    source_field = ordered_fields[0]
    source_kind = _source_kind_from_field(source_field)
    source_gating = src_role != "optional"
    source_terminal = src_state in _TERMINAL_STATES
    ref_terminal = ref_state in _TERMINAL_STATES
    ref_optional_label = bool(ref_labels_cf & _OPTIONAL_TASK_LABELS)
    is_optional = (
        source_kind == "exploratory_acceptance"
        or not source_gating
        or has_optional_relation
        or ref_optional_label
    )

    if is_downstream_of_source:
        direction = "downstream"
        graph_relation = "downstream_of_source"
    elif is_downstream_of_anchor:
        direction = "downstream"
        graph_relation = "downstream_of_anchor"
    elif downstream_milestones:
        direction = "downstream"
        graph_relation = "downstream_milestone"
    elif assigned_milestones:
        direction = "other_milestone"
        graph_relation = "other_milestone"
    elif has_optional_relation:
        direction = "optional"
        graph_relation = "optional_edge"
    elif ref_optional_label or source_kind == "exploratory_acceptance" or not source_gating:
        direction = "optional"
        graph_relation = "optional_label" if ref_optional_label else "optional_scope"
    else:
        direction = "unlinked"
        graph_relation = "none"

    if is_downstream_of_source or is_downstream_of_anchor:
        severity = "info"
        classification = "downstream_reference"
        affects_health = False
        reason = "downstream_edge_to_source" if is_downstream_of_source else "downstream_edge_to_anchor"
    elif is_optional:
        severity = "info"
        classification = "optional_reference"
        affects_health = False
        if source_kind == "exploratory_acceptance":
            reason = "exploratory_acceptance_reference"
        elif not source_gating:
            reason = "source_task_optional"
        elif has_optional_relation:
            reason = "optional_edge_relation"
        else:
            reason = "optional_target_label"
    elif source_terminal:
        severity = "info"
        classification = "terminal_background_reference"
        affects_health = False
        reason = "source_task_terminal"
    elif source_kind == "acceptance":
        if ref_state == "cancelled":
            severity = "high"
            classification = "cancelled_contract_reference"
            affects_health = True
            reason = "active_acceptance_references_cancelled_task"
        elif ref_state == "done":
            severity = "low"
            classification = "terminal_background_reference"
            affects_health = False
            reason = "active_acceptance_references_done_task"
        else:
            severity = "high"
            classification = "missing_prerequisite"
            affects_health = True
            reason = "active_acceptance_references_open_task"
    else:
        if downstream_milestones:
            severity = "info"
            classification = "downstream_reference"
            affects_health = False
            reason = "downstream_milestone_reference"
        elif ref_terminal:
            severity = "info"
            classification = "terminal_background_reference"
            affects_health = False
            reason = (
                "description_references_cancelled_task"
                if ref_state == "cancelled"
                else "description_references_done_task"
            )
        elif assigned_milestones:
            severity = "low"
            classification = "cross_milestone_reference"
            affects_health = False
            reason = "description_references_other_milestone_task"
        else:
            severity = "medium"
            classification = "ambiguous_prose_reference"
            affects_health = False
            reason = "active_description_references_open_task"

    return {
        "kind": "unreachable_contract_reference",
        "source_task_id": src_id,
        "referenced_task_id": ref_id,
        "source_field": source_field,
        "source_fields": ordered_fields,
        "source_kind": source_kind,
        "source_state": src_state,
        "source_role": src_role,
        "referenced_state": ref_state,
        "direction": direction,
        "graph_relation": graph_relation,
        "assigned_milestones": assigned_milestones,
        "downstream_milestones": downstream_milestones,
        "classification": classification,
        "reason": reason,
        "severity": severity,
        "affects_health": affects_health,
    }


def _build_diagnostics_summary(
    *,
    closure: Mapping[str, Any],
    missing_links: Sequence[Mapping[str, Any]],
    omitted_tasks: Sequence[Mapping[str, Any]],
    assigned_other_milestones: Sequence[Mapping[str, Any]],
    justified_standalone: Sequence[Mapping[str, Any]],
    hard_cycles: Sequence[Sequence[str]],
    broken_deps: Sequence[Mapping[str, Any]],
    cond_evals: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    broken_hard = sum(1 for item in broken_deps if item["severity"] == "high")
    broken_opt = sum(1 for item in broken_deps if item["severity"] != "high")
    cond_blocking = sum(
        1
        for item in cond_evals
        if item.get("blocking") and item.get("source_state") not in _TERMINAL_STATES
    )
    by_sev = {"high": 0, "medium": 0, "low": 0, "info": 0}
    by_class: dict[str, int] = defaultdict(int)
    for item in missing_links:
        sev = str(item.get("severity") or "info")
        by_sev[sev] = by_sev.get(sev, 0) + 1
        cls_name = str(item.get("classification") or "unknown")
        by_class[cls_name] += 1

    high_missing_links = sum(1 for item in missing_links if item.get("affects_health"))
    review_missing_links = by_sev["medium"]
    trace_missing_links = by_sev["low"] + by_sev["info"]
    high_omitted = sum(1 for item in omitted_tasks if item.get("severity") == "high")

    health_blockers: list[str] = []
    if closure["missing_anchor_ids"]:
        health_blockers.append("missing_anchor_tasks")
    if high_missing_links > 0:
        health_blockers.append("unreachable_contract_references")
    if hard_cycles:
        health_blockers.append("hard_dependency_cycles")
    if broken_hard > 0:
        health_blockers.append("broken_hard_dependencies")

    healthy = not health_blockers
    if not healthy:
        health_status = "unhealthy"
    elif review_missing_links > 0 or omitted_tasks:
        health_status = "attention"
    else:
        health_status = "healthy"

    return {
        "missing_anchor_count": len(closure["missing_anchor_ids"]),
        "missing_link_count": len(missing_links),
        "high_missing_link_count": high_missing_links,
        "review_missing_link_count": review_missing_links,
        "trace_missing_link_count": trace_missing_links,
        "missing_links_by_severity": by_sev,
        "missing_links_by_classification": dict(sorted(by_class.items())),
        "omitted_task_count": len(omitted_tasks),
        "high_omitted_task_count": high_omitted,
        "assigned_other_milestone_count": len(assigned_other_milestones),
        "justified_standalone_count": len(justified_standalone),
        "hard_cycle_count": len(hard_cycles),
        "broken_hard_count": broken_hard,
        "broken_optional_count": broken_opt,
        "conditional_blocking_count": cond_blocking,
        "healthy": healthy,
        "health_status": health_status,
        "health_blockers": health_blockers,
    }


def format_goal_diagnostics(diag: Mapping[str, Any]) -> dict[str, Any]:
    """Project a uniform read-only diagnostics payload shared by progress and orchestration views."""
    return {
        "missing_links": list(diag["missing_links"]),
        "omitted_tasks": list(diag["omitted_tasks"]),
        "assigned_other_milestone_tasks": list(diag.get("assigned_other_milestone_tasks", ())),
        "justified_standalone_tasks": list(diag["justified_standalone_tasks"]),
        "cycles": dict(diag["cycles"]),
        "broken_dependencies": list(diag["broken_dependencies"]),
        "conditional_evaluations": list(diag["conditional_evaluations"]),
        "summary": dict(diag["summary"]),
    }


def diagnose_goal_graph(
    tasks: Iterable[Any],
    *,
    anchor_ids: Sequence[str] = (),
    include_labels: Sequence[str] = (),
    exclude_labels: Sequence[str] = (),
    full_text_by_task: Mapping[str, str] | None = None,
    graph_index: dict[str, Any] | None = None,
    closure: dict[str, Any] | None = None,
    peer_closures: Mapping[str, Mapping[str, Any]] | None = None,
    current_view_id: str | None = None,
) -> dict[str, Any]:
    """Run strictly read-only reachability, classified reference, cycle, and broken-edge diagnostics."""
    index = graph_index if graph_index is not None else build_goal_graph_index(
        tasks, full_text_by_task=full_text_by_task
    )
    tasks_by_id = index["tasks_by_id"]
    sorted_ids = index["sorted_ids"]
    edges_by_task = index["edges_by_task"]
    labels_cf_by_task = index["labels_cf_by_task"]

    if closure is None:
        closure = compute_typed_closure(
            tasks_by_id,
            anchor_ids,
            include_labels=include_labels,
            exclude_labels=exclude_labels,
            edges_by_task=edges_by_task,
            reverse_aff=index["reverse_aff"],
        )

    tracked_set = set(closure["all_tracked_ids"])
    hard_set = set(closure["hard_task_ids"])
    optional_set = set(closure["optional_task_ids"])
    label_only_set = set(closure["label_only_task_ids"])
    views_by_task, downstream_view_ids = _compute_peer_view_relationships(
        closure, peer_closures, current_view_id
    )
    anchor_downstream_set = _downstream_of_nodes(index, closure["present_anchor_ids"]) if anchor_ids else set()
    anchor_rev_opt_set = (
        {
            tid
            for aid in closure["present_anchor_ids"]
            for tid in index["reverse_optional_adj"].get(aid, ())
        }
        if anchor_ids
        else set()
    )

    # 1. Classified contract/prose references outside goal closure (or unlinked when no anchors)
    scan_ids = closure["all_tracked_ids"] if anchor_ids else sorted_ids
    missing_links: list[dict[str, Any]] = []
    for src_id in scan_ids:
        src_task = tasks_by_id[src_id]
        src_state = str(_task_field(src_task, "state", ""))
        src_edges = {e["task_id"] for e in edges_by_task.get(src_id, ())}
        if not anchor_ids:
            src_role = "board"
        elif src_id in hard_set:
            src_role = "hard"
        elif src_id in label_only_set:
            src_role = "label_only"
        elif src_id in optional_set:
            src_role = "optional"
        else:
            src_role = "hard"

        fields_by_ref: dict[str, list[str]] = defaultdict(list)
        for ref in _refs_for_task(index, src_id):
            ref_id = ref["referenced_task_id"]
            unreachable = (ref_id not in tracked_set) if anchor_ids else (ref_id not in src_edges)
            if unreachable:
                fields_by_ref[ref_id].append(ref["source_field"])
        if not fields_by_ref:
            continue

        src_downstream_set = _downstream_of_node(index, src_id)
        src_rev_opt = index["reverse_optional_adj"].get(src_id, set())
        for ref_id, field_list in sorted(fields_by_ref.items()):
            ref_task = tasks_by_id[ref_id]
            ref_state = str(_task_field(ref_task, "state", ""))
            assigned = sorted(views_by_task.get(ref_id, ()))
            downstream_mvs = [vid for vid in assigned if vid in downstream_view_ids]
            missing_links.append(
                _classify_contract_reference(
                    src_id=src_id,
                    src_state=src_state,
                    src_role=src_role,
                    ref_id=ref_id,
                    ref_state=ref_state,
                    ref_labels_cf=labels_cf_by_task.get(ref_id, set()),
                    source_fields=field_list,
                    is_downstream_of_source=(ref_id in src_downstream_set),
                    is_downstream_of_anchor=(ref_id in anchor_downstream_set),
                    has_optional_relation=(ref_id in src_rev_opt or ref_id in anchor_rev_opt_set),
                    assigned_milestones=assigned,
                    downstream_milestones=downstream_mvs,
                )
            )

    missing_links.sort(
        key=lambda item: (
            _SEVERITY_RANK.get(item["severity"], 9),
            item["source_task_id"],
            item["referenced_task_id"],
        )
    )

    # 2. Omitted open goal tasks vs tasks already assigned to other/downstream milestone views
    omitted_tasks: list[dict[str, Any]] = []
    assigned_other_milestones: list[dict[str, Any]] = []
    exc_cf = {lbl.strip().casefold() for lbl in exclude_labels if isinstance(lbl, str) and lbl.strip()}
    if anchor_ids:
        for tid in sorted_ids:
            if tid in tracked_set:
                continue
            task = tasks_by_id[tid]
            state = str(_task_field(task, "state", ""))
            if state in _TERMINAL_STATES:
                continue
            ctx = _task_context(task)
            if get_standalone_reason(ctx):
                continue
            tlbls = labels_cf_by_task.get(tid, set())
            if (tlbls & exc_cf) or (tlbls & _NON_GOAL_TRACK_LABELS):
                continue
            assigned = sorted(views_by_task.get(tid, ()))
            if assigned:
                downstream_mvs = [vid for vid in assigned if vid in downstream_view_ids]
                assigned_other_milestones.append({
                    "kind": "assigned_to_other_milestone",
                    "task_id": tid,
                    "state": state,
                    "title": str(_task_field(task, "title", "")),
                    "direction": "downstream" if downstream_mvs else "other_milestone",
                    "assigned_milestones": assigned,
                    "downstream_milestones": downstream_mvs,
                })
                continue
            alignment = ctx.get("goal_alignment")
            is_goal_track = isinstance(alignment, Mapping) and str(alignment.get("track") or "").lower() == "goal"
            has_gate_lbl = any(lbl.startswith("scope:gate") or lbl == "gate" for lbl in tlbls)
            omitted_tasks.append({
                "kind": "omitted_from_anchor_closure",
                "task_id": tid,
                "state": state,
                "title": str(_task_field(task, "title", "")),
                "goal_scoped": bool(is_goal_track or has_gate_lbl),
                "severity": "high" if (is_goal_track or has_gate_lbl) else "medium",
            })

    summary = _build_diagnostics_summary(
        closure=closure,
        missing_links=missing_links,
        omitted_tasks=omitted_tasks,
        assigned_other_milestones=assigned_other_milestones,
        justified_standalone=index["justified_standalone_tasks"],
        hard_cycles=index["cycles"]["hard_cycles"],
        broken_deps=index["broken_dependencies"],
        cond_evals=index["conditional_evaluations"],
    )

    return {
        "closure": closure,
        "missing_links": missing_links,
        "omitted_tasks": omitted_tasks,
        "assigned_other_milestone_tasks": assigned_other_milestones,
        "justified_standalone_tasks": list(index["justified_standalone_tasks"]),
        "cycles": {
            "hard_cycles": [list(c) for c in index["cycles"]["hard_cycles"]],
            "all_edge_cycles": [list(c) for c in index["cycles"]["all_edge_cycles"]],
        },
        "broken_dependencies": list(index["broken_dependencies"]),
        "conditional_evaluations": list(index["conditional_evaluations"]),
        "summary": summary,
    }


def diagnose_milestone_views(
    tasks: Iterable[Any],
    views: Sequence[Any],
    *,
    full_text_by_task: Mapping[str, str] | None = None,
    graph_index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Diagnose all configured milestone views in one pass while sharing closures and graph index."""
    index = graph_index if graph_index is not None else build_goal_graph_index(
        tasks, full_text_by_task=full_text_by_task
    )
    closures_by_view_id: dict[str, dict[str, Any]] = {}
    view_entries: list[tuple[str, Sequence[str], Sequence[str], Sequence[str]]] = []
    for idx, view in enumerate(views):
        vid = str(_view_attr(view, "id", "") or f"view-{idx + 1}")
        anchors = tuple(_view_attr(view, "anchor_tasks", ()) or ())
        inc = tuple(_view_attr(view, "include_labels", ()) or ())
        exc = tuple(_view_attr(view, "exclude_labels", ()) or ())
        view_entries.append((vid, anchors, inc, exc))
        closures_by_view_id[vid] = compute_typed_closure(
            index["tasks_by_id"],
            anchors,
            include_labels=inc,
            exclude_labels=exc,
            edges_by_task=index["edges_by_task"],
            reverse_aff=index["reverse_aff"],
        )

    by_view_id: dict[str, dict[str, Any]] = {}
    for vid, anchors, inc, exc in view_entries:
        by_view_id[vid] = diagnose_goal_graph(
            (),
            anchor_ids=anchors,
            include_labels=inc,
            exclude_labels=exc,
            graph_index=index,
            closure=closures_by_view_id[vid],
            peer_closures=closures_by_view_id,
            current_view_id=vid,
        )
    return {"graph_index": index, "closures_by_view_id": closures_by_view_id, "by_view_id": by_view_id}


__all__ = [
    "build_goal_graph_index",
    "diagnose_goal_graph",
    "diagnose_milestone_views",
    "format_goal_diagnostics",
]
