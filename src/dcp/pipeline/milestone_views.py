"""Declarative project-level milestone projections (DAG anchor closure) & acceptance rules.

Implements DCP's two-layer model (**Task + AC** as the single source of truth) paired with
declarative, read-only project projections (`milestone_views`) and rule-based acceptance routing
(`review.signoff`).

- Pure, project-agnostic, side-effect free.
- Works identically on `TaskRecord` instances and serialized `task.to_dict()` dicts.
- 100% cycle-safe BFS traversal along `depends_on` edges with shortest distance from anchors.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from ..core.review_policy import review_signoff_cfg
from ..core import ProjectSpec, TaskRecord, ValidationError
from ..core.tasks.models import paths_overlap
from ..core.tasks.typed_dependencies import diagnose_goal_graph, effective_dependency_edges
from .review_paths import signoff_scope

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_ALLOWED_VIEW_KEYS = frozenset(
    {
        "id",
        "name",
        "anchor_tasks",
        "include_labels",
        "exclude_labels",
        "include_cancelled",
        "default",
        "description",
    }
)


@dataclass(frozen=True)
class MilestoneViewSpec:
    """Declarative specification for a project milestone projection view."""

    id: str
    name: str
    anchor_tasks: tuple[str, ...] = ()
    include_labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()
    include_cancelled: bool = False
    default: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "default": self.default,
            "anchor_tasks": list(self.anchor_tasks),
            "include_labels": list(self.include_labels),
            "exclude_labels": list(self.exclude_labels),
            "include_cancelled": self.include_cancelled,
        }


@dataclass(frozen=True)
class AcceptanceRulesSpec:
    """Declarative project-level rules determining independent acceptance & human signoff."""

    default_requires_acceptance: bool = False
    require_acceptance_max_priority: int | None = None
    require_acceptance_labels: tuple[str, ...] = ()
    exempt_labels: tuple[str, ...] = ()
    human_signoff_paths: tuple[str, ...] = ()
    human_signoff_labels: tuple[str, ...] = ()
    human_signoff_anchors: bool = False
    auto_accept_when_goal_awarded: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_requires_acceptance": self.default_requires_acceptance,
            "require_acceptance_max_priority": self.require_acceptance_max_priority,
            "require_acceptance_labels": list(self.require_acceptance_labels),
            "exempt_labels": list(self.exempt_labels),
            "human_signoff_paths": list(self.human_signoff_paths),
            "human_signoff_labels": list(self.human_signoff_labels),
            "human_signoff_anchors": self.human_signoff_anchors,
            "auto_accept_when_goal_awarded": self.auto_accept_when_goal_awarded,
        }


@dataclass(frozen=True)
class _TaskNode:
    task_id: str
    state: str
    priority: int
    depends_on: tuple[str, ...]
    labels_cf: frozenset[str]


def _slugify(text: str, fallback: str) -> str:
    raw = str(text or "").strip().lower()
    cleaned = _SLUG_CLEAN_RE.sub("-", raw).strip("-_")
    return cleaned or fallback


def _dedup_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def _dedup_labels_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen_cf: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if not s:
            continue
        cf = s.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            out.append(s)
    return tuple(out)


def _extract_task_node(task: TaskRecord | dict[str, Any]) -> _TaskNode | None:
    if isinstance(task, TaskRecord):
        tid = str(task.task_id or "").strip()
        if not tid:
            return None
        ctx = task.context if isinstance(task.context, dict) else {}
        raw_labels: list[Any] = list(ctx.get("labels") or ())
        env_tag = ctx.get("env_tag")
        if isinstance(env_tag, str) and env_tag.strip():
            raw_labels.append(f"env:{env_tag.strip()}")
        deps = _dedup_str_tuple(task.depends_on)
        return _TaskNode(
            task_id=tid,
            state=str(task.state or "").strip().lower(),
            priority=int(task.priority),
            depends_on=deps,
            labels_cf=frozenset(
                str(lbl).strip().casefold()
                for lbl in raw_labels
                if isinstance(lbl, str) and str(lbl).strip()
            ),
        )
    if isinstance(task, dict):
        tid = str(task.get("task_id") or "").strip()
        if not tid:
            return None
        ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
        raw_labels = []
        if isinstance(task.get("labels"), (list, tuple)):
            raw_labels.extend(task["labels"])
        if isinstance(ctx.get("labels"), (list, tuple)):
            raw_labels.extend(ctx["labels"])
        env_tag = ctx.get("env_tag")
        if isinstance(env_tag, str) and env_tag.strip():
            raw_labels.append(f"env:{env_tag.strip()}")
        raw_prio = task.get("priority", 100)
        try:
            prio = int(raw_prio) if not isinstance(raw_prio, bool) else 100
        except (TypeError, ValueError):
            prio = 100
        return _TaskNode(
            task_id=tid,
            state=str(task.get("state") or "").strip().lower(),
            priority=prio,
            depends_on=_dedup_str_tuple(task.get("depends_on")),
            labels_cf=frozenset(
                str(lbl).strip().casefold()
                for lbl in raw_labels
                if isinstance(lbl, str) and str(lbl).strip()
            ),
        )
    return None


def _config_from_spec(spec: ProjectSpec | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(spec, ProjectSpec):
        return spec.config if isinstance(spec.config, dict) else {}
    if isinstance(spec, dict):
        return spec
    return {}


def parse_milestone_views(config: dict[str, Any] | None) -> list[MilestoneViewSpec]:
    """Parse optional `config['milestone_views']` into normalized `MilestoneViewSpec` objects."""
    if not isinstance(config, dict):
        return []
    raw_views = config.get("milestone_views")
    if not isinstance(raw_views, (list, tuple)):
        return []

    parsed: list[MilestoneViewSpec] = []
    used_ids: set[str] = set()
    for idx, entry in enumerate(raw_views, start=1):
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name") or "").strip()
        raw_id = str(entry.get("id") or "").strip()
        base_id = _slugify(raw_id or raw_name, f"view-{idx}")
        vid = base_id
        suffix = 2
        while vid in used_ids:
            vid = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(vid)
        display_name = raw_name or raw_id or vid
        parsed.append(
            MilestoneViewSpec(
                id=vid,
                name=display_name,
                anchor_tasks=_dedup_str_tuple(entry.get("anchor_tasks")),
                include_labels=_dedup_labels_tuple(entry.get("include_labels")),
                exclude_labels=_dedup_labels_tuple(entry.get("exclude_labels")),
                include_cancelled=bool(entry.get("include_cancelled", False)),
                default=bool(entry.get("default", False)),
                description=str(entry.get("description") or "").strip(),
            )
        )

    if not parsed:
        return []

    default_idx = next((i for i, v in enumerate(parsed) if v.default), 0)
    return [
        MilestoneViewSpec(
            id=v.id,
            name=v.name,
            anchor_tasks=v.anchor_tasks,
            include_labels=v.include_labels,
            exclude_labels=v.exclude_labels,
            include_cancelled=v.include_cancelled,
            default=(i == default_idx),
            description=v.description,
        )
        for i, v in enumerate(parsed)
    ]


def validate_milestone_views_config(raw: Any) -> list[dict[str, Any]]:
    """Strictly validate user-supplied `milestone_views` JSON configuration and return normalized dicts."""
    if not isinstance(raw, list):
        raise ValidationError("milestone_views must be a JSON array of view objects")

    seen_ids: set[str] = set()
    normalized_raw: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValidationError(f"milestone_views[{idx}] must be a JSON object")
        unknown = sorted(set(entry.keys()) - _ALLOWED_VIEW_KEYS)
        if unknown:
            raise ValidationError(f"milestone_views[{idx}] contains unsupported keys: {unknown}")

        raw_id = entry.get("id")
        raw_name = entry.get("name")
        if raw_id is not None and not isinstance(raw_id, str):
            raise ValidationError(f"milestone_views[{idx}].id must be a string")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValidationError(f"milestone_views[{idx}].name must be a string")
        cleaned_id = (raw_id or "").strip()
        cleaned_name = (raw_name or "").strip()
        if not cleaned_id and not cleaned_name:
            raise ValidationError(f"milestone_views[{idx}] requires a non-empty 'id' or 'name'")

        resolved_id = _slugify(cleaned_id or cleaned_name, f"view-{idx + 1}")
        if resolved_id in seen_ids:
            raise ValidationError(f"duplicate milestone view id: '{resolved_id}'")
        seen_ids.add(resolved_id)

        for list_key in ("anchor_tasks", "include_labels", "exclude_labels"):
            val = entry.get(list_key)
            if val is not None:
                if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
                    raise ValidationError(
                        f"milestone_views[{idx}].{list_key} must be a list of non-empty strings"
                    )

        for bool_key in ("include_cancelled", "default"):
            val = entry.get(bool_key)
            if val is not None and not isinstance(val, bool):
                raise ValidationError(f"milestone_views[{idx}].{bool_key} must be a boolean")

        desc = entry.get("description")
        if desc is not None and not isinstance(desc, str):
            raise ValidationError(f"milestone_views[{idx}].description must be a string")

        normalized_raw.append(entry)

    return [v.to_dict() for v in parse_milestone_views({"milestone_views": normalized_raw})]


def build_dependency_graph(tasks: Sequence[TaskRecord | dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """Build board-internal `depends_on` and reverse `blocks` adjacency maps.

    Works on any project even when no `milestone_views` are configured. Missing/external
    dependency IDs and self-loops are cleanly ignored.
    """
    nodes: dict[str, _TaskNode] = {}
    for raw in tasks:
        node = _extract_task_node(raw)
        if node is not None:
            nodes[node.task_id] = node

    depends_on_map: dict[str, list[str]] = {}
    blocks_sets: dict[str, set[str]] = {tid: set() for tid in nodes}

    for tid, node in nodes.items():
        valid_deps: list[str] = []
        for dep in node.depends_on:
            if dep != tid and dep in nodes and dep not in valid_deps:
                valid_deps.append(dep)
                blocks_sets[dep].add(tid)
        depends_on_map[tid] = valid_deps

    blocks_map: dict[str, list[str]] = {
        tid: sorted(dependents, key=lambda x: (nodes[x].priority, x))
        for tid, dependents in blocks_sets.items()
    }
    typed_links_map: dict[str, list[dict[str, Any]]] = {}
    for raw in tasks:
        node = _extract_task_node(raw)
        if node is None:
            continue
        non_start = [
            edge for edge in effective_dependency_edges(raw)
            if edge["kind"] != "start" and edge["task_id"] != node.task_id and edge["task_id"] in nodes
        ]
        if non_start:
            typed_links_map[node.task_id] = non_start
    return {
        "depends_on": depends_on_map,
        "blocks": blocks_map,
        **({"typed_links": typed_links_map} if typed_links_map else {}),
    }


def compute_milestone_views(
    spec: ProjectSpec | dict[str, Any],
    tasks: Sequence[TaskRecord | dict[str, Any]],
) -> dict[str, Any]:
    """Compute real-time milestone projections via upstream DAG closure + optional label union."""
    cfg = _config_from_spec(spec)
    views_spec = parse_milestone_views(cfg)

    nodes: dict[str, _TaskNode] = {}
    for raw in tasks:
        node = _extract_task_node(raw)
        if node is not None:
            nodes[node.task_id] = node

    dep_graph = build_dependency_graph(tasks)
    depends_on_map = dep_graph["depends_on"]

    def _sort_by_priority(ids: set[str] | list[str]) -> list[str]:
        return sorted(ids, key=lambda tid: (nodes[tid].priority, tid))

    views_out: list[dict[str, Any]] = []
    default_view_id: str | None = None
    default_view: dict[str, Any] | None = None

    for view in views_spec:
        diag = diagnose_goal_graph(
            tasks,
            anchor_ids=view.anchor_tasks,
            include_labels=view.include_labels,
            exclude_labels=view.exclude_labels,
        )
        closure = diag["closure"]
        missing_anchor_ids = closure["missing_anchor_ids"]
        raw_depth = closure["hard_depth_by_task_id"]
        raw_dag_ids = set(closure["hard_task_ids"])
        raw_legacy_ids = set(closure["legacy_depends_on_ids"])
        raw_optional_ids = set(closure["optional_task_ids"])
        raw_label_ids = set(closure["label_only_task_ids"])

        if view.include_cancelled:
            dag_in_scope = set(raw_dag_ids)
            legacy_in_scope = set(raw_legacy_ids)
            optional_in_scope = set(raw_optional_ids)
            label_in_scope = set(raw_label_ids)
        else:
            dag_in_scope = {tid for tid in raw_dag_ids if nodes[tid].state != "cancelled"}
            legacy_in_scope = {tid for tid in raw_legacy_ids if nodes[tid].state != "cancelled"}
            optional_in_scope = {tid for tid in raw_optional_ids if nodes[tid].state != "cancelled"}
            label_in_scope = {tid for tid in raw_label_ids if nodes[tid].state != "cancelled"}

        in_scope_ids = dag_in_scope | label_in_scope
        tracked_in_scope_ids = in_scope_ids | optional_in_scope
        depth_by_task_id = {tid: raw_depth[tid] for tid in sorted(dag_in_scope, key=lambda t: (raw_depth[t], nodes[t].priority, t))}

        dag_task_ids = sorted(dag_in_scope, key=lambda tid: (raw_depth[tid], nodes[tid].priority, tid))
        label_only_task_ids = _sort_by_priority(label_in_scope - dag_in_scope)
        task_ids = sorted(
            in_scope_ids,
            key=lambda tid: (raw_depth.get(tid, 10**9), nodes[tid].priority, tid),
        )
        optional_task_ids = _sort_by_priority(optional_in_scope - in_scope_ids)
        tracked_task_ids = sorted(
            tracked_in_scope_ids,
            key=lambda tid: (closure["tracked_depth_by_task_id"].get(tid, 10**9), nodes[tid].priority, tid),
        )
        legacy_depends_on_task_ids = sorted(
            legacy_in_scope,
            key=lambda tid: (closure["legacy_depth_by_task_id"].get(tid, 10**9), nodes[tid].priority, tid),
        )

        # Counts across hard in_scope_ids (optional/affiliated links never become hard gates)
        total = len(in_scope_ids)
        done = 0
        awaiting_acceptance = 0
        in_progress = 0
        verifying = 0
        ready = 0
        pending = 0
        blocked = 0
        escalated = 0
        ready_frontier_set: set[str] = set()
        blocked_set: set[str] = set()
        awaiting_set: set[str] = set()

        for tid in in_scope_ids:
            st = nodes[tid].state
            if st == "done":
                done += 1
            elif st == "awaiting_acceptance":
                awaiting_acceptance += 1
                awaiting_set.add(tid)
            elif st == "claimed":
                in_progress += 1
                ready_frontier_set.add(tid)
            elif st == "verifying":
                verifying += 1
            elif st == "ready":
                ready += 1
                ready_frontier_set.add(tid)
            elif st == "pending":
                pending += 1
            elif st == "blocked":
                blocked += 1
                blocked_set.add(tid)
            elif st == "escalated":
                escalated += 1
                blocked_set.add(tid)

        completion_pct = round((done / total) * 100.0, 1) if total > 0 else 0.0
        landed_pct = round(((done + awaiting_acceptance) / total) * 100.0, 1) if total > 0 else 0.0

        outside_ids = _sort_by_priority(
            [tid for tid, node in nodes.items() if tid not in tracked_in_scope_ids and node.state != "cancelled"]
        )
        outside_done = sum(1 for tid in outside_ids if nodes[tid].state == "done")
        outside_total = len(outside_ids)
        outside_active = outside_total - outside_done

        view_payload: dict[str, Any] = {
            "id": view.id,
            "name": view.name,
            "description": view.description,
            "default": view.default,
            "anchor_tasks": list(view.anchor_tasks),
            "missing_anchor_ids": missing_anchor_ids,
            "include_labels": list(view.include_labels),
            "exclude_labels": list(view.exclude_labels),
            "include_cancelled": view.include_cancelled,
            "total": total,
            "done": done,
            "awaiting_acceptance": awaiting_acceptance,
            "in_progress": in_progress,
            "verifying": verifying,
            "ready": ready,
            "pending": pending,
            "blocked": blocked,
            "escalated": escalated,
            "completion_pct": completion_pct,
            "landed_pct": landed_pct,
            "task_ids": task_ids,
            "hard_task_ids": task_ids,
            "optional_task_ids": optional_task_ids,
            "tracked_task_ids": tracked_task_ids,
            "legacy_depends_on_task_ids": legacy_depends_on_task_ids,
            "dag_task_ids": dag_task_ids,
            "label_only_task_ids": label_only_task_ids,
            "depth_by_task_id": depth_by_task_id,
            "ready_frontier_ids": _sort_by_priority(ready_frontier_set),
            "blocked_ids": _sort_by_priority(blocked_set),
            "awaiting_ids": _sort_by_priority(awaiting_set),
            "diagnostics": {
                "missing_links": diag["missing_links"],
                "omitted_tasks": diag["omitted_tasks"],
                "justified_standalone_tasks": diag["justified_standalone_tasks"],
                "cycles": diag["cycles"],
                "broken_dependencies": diag["broken_dependencies"],
                "conditional_evaluations": diag["conditional_evaluations"],
                "summary": diag["summary"],
            },
            "outside": {
                "total": outside_total,
                "done": outside_done,
                "active": outside_active,
                "task_ids": outside_ids,
            },
        }
        views_out.append(view_payload)
        if view.default:
            default_view_id = view.id
            default_view = view_payload

    return {
        "default_view_id": default_view_id,
        "views": views_out,
        "default_view": default_view,
        "dependency_graph": dep_graph,
    }


def selection_scope(
    spec: ProjectSpec, tasks: Sequence[TaskRecord], *, milestone: str | None = None,
    anchors: tuple[str, ...] = (), include_labels: tuple[str, ...] = (), exclude_labels: tuple[str, ...] = (),
) -> frozenset[str]:
    """Resolve a configured view or an ad hoc projection with the same semantics as progress."""
    if milestone is not None:
        if anchors or include_labels or exclude_labels:
            raise ValidationError("milestone cannot be combined with an ad hoc goal scope")
        if not milestone:
            return frozenset()
        view = next((v for v in parse_milestone_views(spec.config) if v.id == milestone), None)
        if view is None:
            raise ValidationError(f"unknown milestone: {milestone}")
    else:
        if exclude_labels and not include_labels:
            raise ValidationError("scope_exclude_label requires scope_label")
        view = MilestoneViewSpec("goal", "Goal", anchors, include_labels, exclude_labels)
    projection = compute_milestone_views({"milestone_views": [view.to_dict()]}, tasks)["views"][0]
    if milestone is None and projection["missing_anchor_ids"]:
        raise ValidationError("unknown anchor: " + ", ".join(projection["missing_anchor_ids"]))
    return frozenset(projection["task_ids"])


def has_acceptance_rules(config: dict[str, Any] | None) -> bool:
    return bool(review_signoff_cfg(config))


def parse_acceptance_rules(config: dict[str, Any] | None) -> AcceptanceRulesSpec:
    raw = review_signoff_cfg(config)
    max_prio_raw = raw.get("require_acceptance_max_priority")
    max_prio: int | None = None
    if isinstance(max_prio_raw, int) and not isinstance(max_prio_raw, bool):
        max_prio = max_prio_raw

    return AcceptanceRulesSpec(
        default_requires_acceptance=bool(raw.get("default_requires_acceptance", False)),
        require_acceptance_max_priority=max_prio,
        require_acceptance_labels=_dedup_labels_tuple(raw.get("require_acceptance_labels")),
        exempt_labels=_dedup_labels_tuple(raw.get("exempt_labels")),
        human_signoff_paths=_dedup_str_tuple(raw.get("human_signoff_paths")),
        human_signoff_labels=_dedup_labels_tuple(raw.get("human_signoff_labels")),
        human_signoff_anchors=bool(raw.get("human_signoff_anchors", False)),
        auto_accept_when_goal_awarded=raw.get("auto_accept_when_goal_awarded", True),
    )


def evaluate_task_acceptance_rule(
    spec: ProjectSpec | dict[str, Any],
    task: TaskRecord | dict[str, Any],
) -> dict[str, Any]:
    """Evaluate declarative project `review.signoff` against a single task.

    Returns:
        `{"requires_acceptance": bool, "requires_human_signoff": bool, "reasons": list[str]}`
    """
    cfg = _config_from_spec(spec)
    node = _extract_task_node(task)
    if node is None:
        return {
            "requires_acceptance": False,
            "requires_human_signoff": False,
            "reasons": [],
        }

    rules = parse_acceptance_rules(cfg)
    anchor_ids: set[str] = set()
    if rules.human_signoff_anchors:
        for view in parse_milestone_views(cfg):
            anchor_ids.update(view.anchor_tasks)

    reasons: list[str] = []
    requires_human_signoff = False

    owned_paths, incomplete = signoff_scope(task)
    if incomplete and rules.human_signoff_paths:
        requires_human_signoff = True
        reasons.append("unverified_delivery_paths")
    for prefix in rules.human_signoff_paths:
        if any(paths_overlap(prefix, path) or fnmatchcase(path, prefix) for path in owned_paths):
            requires_human_signoff = True
            reasons.append(f"human_signoff_path:{prefix}")
    for lbl in rules.human_signoff_labels:
        if lbl.casefold() in node.labels_cf:
            requires_human_signoff = True
            reasons.append(f"human_signoff_label:{lbl}")
    if rules.human_signoff_anchors and node.task_id in anchor_ids:
        requires_human_signoff = True
        reasons.append("milestone_anchor")

    if requires_human_signoff:
        return {
            "requires_acceptance": True,
            "requires_human_signoff": True,
            "reasons": reasons,
        }

    exempt_hits = [lbl for lbl in rules.exempt_labels if lbl.casefold() in node.labels_cf]
    if exempt_hits:
        return {
            "requires_acceptance": False,
            "requires_human_signoff": False,
            "reasons": [f"exempt_label:{lbl}" for lbl in exempt_hits],
        }

    requires_acceptance = False
    if rules.default_requires_acceptance:
        requires_acceptance = True
        reasons.append("default_requires_acceptance")
    if (
        rules.require_acceptance_max_priority is not None
        and node.priority <= rules.require_acceptance_max_priority
    ):
        requires_acceptance = True
        reasons.append(f"priority<={rules.require_acceptance_max_priority}")
    for lbl in rules.require_acceptance_labels:
        if lbl.casefold() in node.labels_cf:
            requires_acceptance = True
            reasons.append(f"label:{lbl}")

    return {
        "requires_acceptance": requires_acceptance,
        "requires_human_signoff": False,
        "reasons": reasons,
    }


__all__ = [
    "AcceptanceRulesSpec",
    "MilestoneViewSpec",
    "build_dependency_graph",
    "compute_milestone_views",
    "evaluate_task_acceptance_rule",
    "has_acceptance_rules",
    "parse_acceptance_rules",
    "parse_milestone_views",
    "validate_milestone_views_config",
]
