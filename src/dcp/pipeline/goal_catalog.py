"""Project-agnostic Goal Scorecard & Mechanical Alignment Engine.

Design principles:
- Single Source of Alignment: a versioned JSON catalog in the project's canonical repository
  defines weighted capability acceptance items (`id`, `group`, `weight`, `earned`, `issues`, `outcome`).
- Zero double-entry: TaskBoard derives each task's `track` (`goal` vs `other`) and linked
  unaccepted goal items strictly from the catalog + DAG dependencies.
- Hard terminal coupling: landing code on a `goal`-track task transitions it to
  `awaiting_acceptance` (releasing path leases without prematurely awarding score or marking `done`).
  Only verified acceptance evidence updating the catalog promotes `awaiting_acceptance -> done`.
- Mechanical Drift Detection: explicitly flags `premature_done` (task marked `done` while bound
  goal items remain unaccepted) and `dangling_unaccepted_item` (all bound issues closed without
  recording acceptance).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from ..core.review_policy import review_post_land_cfg
from .goal_completion import complete_catalog_task
from ..core.errors import ConflictError, ValidationError
from .goal_catalog_nodes import GoalGroup, GoalNode, PostGateGap
from ..core.projects import ProjectRegistry, ProjectSpec, RegisteredProject
from ..core.tasks import (
    CompletionRequirements, TaskBoard, TaskRecord, current_acceptance_pass, evaluate_task_completion,
)
from ..core.tasks.fsm import CompletionDecision, CompletionResolver, completion_review_scope, task_completion_holds
from ..executors.acceptance_reviewer import is_manual_acceptance_task
from ..plugins import default_registry
from ..plugins.protocol import PluginRegistry
from .milestone_views import evaluate_task_acceptance_rule, has_acceptance_rules, parse_acceptance_rules

_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[tuple[str, str, str], GoalCatalog] = {}


_VALID_STAGE_TONES: frozenset[str] = frozenset({"ready", "goal", "neutral"})


def normalize_stage_labels(raw: Any) -> dict[str, dict[str, str]]:
    """Normalize declarative `stage_labels` from catalog JSON or project config.

    Accepts either `"stage_key": "Display Name"` or
    `"stage_key": {"label": "...", "tooltip": "...", "tone": "ready|goal|neutral"}`.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for raw_k, raw_v in raw.items():
        key = str(raw_k or "").strip().lower()
        if not key:
            continue
        if isinstance(raw_v, str):
            lbl = raw_v.strip()
            if lbl:
                out[key] = {"label": lbl}
        elif isinstance(raw_v, dict):
            entry: dict[str, str] = {}
            lbl = str(raw_v.get("label") or "").strip()
            if lbl:
                entry["label"] = lbl
            tip = str(raw_v.get("tooltip") or "").strip()
            if tip:
                entry["tooltip"] = tip
            tone = str(raw_v.get("tone") or "").strip().lower()
            if tone in _VALID_STAGE_TONES:
                entry["tone"] = tone
            if entry:
                out[key] = entry
    return out


def merge_stage_labels(*sources: Any) -> dict[str, dict[str, str]]:
    """Merge multiple `stage_labels` mappings left-to-right (later sources override earlier)."""
    merged: dict[str, dict[str, str]] = {}
    for src in sources:
        for key, entry in normalize_stage_labels(src).items():
            if key in merged and "label" not in entry:
                merged[key] = {**merged[key], **entry}
            else:
                merged[key] = dict(entry)
    return merged


@dataclass(frozen=True)
class GoalCatalog:
    version: str
    updated_at: str | None
    goal_summary: str
    phase_summary: str
    score_rule: str
    groups: tuple[GoalGroup, ...]
    source_commit: str | None = None
    source_path: str | None = None
    gate_label: str = ""
    hard_gate_targets: tuple[str, ...] = ()
    post_gate_label: str = ""
    post_gate_note: str = ""
    post_gate_gaps: tuple[PostGateGap, ...] = ()
    stage_labels: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def total_weight(self) -> int:
        return sum(g.weight for g in self.groups)

    @property
    def earned_weight(self) -> int:
        return sum(g.earned for g in self.groups)

    @property
    def remaining_weight(self) -> int:
        return max(0, self.total_weight - self.earned_weight)

    @property
    def completion_pct(self) -> float:
        w = self.total_weight
        return round((self.earned_weight / w) * 100.0, 1) if w else 0.0

    @property
    def active_items(self) -> int:
        return sum(g.active_items for g in self.groups)

    @property
    def accepted_items(self) -> int:
        return sum(g.accepted_items for g in self.groups)

    @property
    def baseline_weight(self) -> int:
        return sum(n.weight for g in self.groups for n in g.nodes if n.kind == "baseline")

    @property
    def baseline_earned(self) -> int:
        return sum(n.earned for g in self.groups for n in g.nodes if n.kind == "baseline")

    def all_nodes(self) -> list[GoalNode]:
        return [n for g in self.groups for n in g.nodes]

    def unaccepted_nodes(self) -> list[GoalNode]:
        return [n for g in self.groups for n in g.nodes if n.kind != "baseline" and not n.accepted]

    def evaluate_hard_gates(self) -> dict[str, Any]:
        if not self.hard_gate_targets:
            return {"all_passed": True, "items": [], "blocking": []}
        group_map = {g.group_id: g for g in self.groups}
        for g in self.groups:
            if g.code:
                group_map.setdefault(g.code, g)
        node_map = {n.node_id: n for g in self.groups for n in g.nodes}
        for g in self.groups:
            for n in g.nodes:
                if n.code:
                    node_map.setdefault(n.code, n)
        items: list[dict[str, Any]] = []
        blocking: list[dict[str, Any]] = []
        for target in self.hard_gate_targets:
            if target in group_map:
                g = group_map[target]
                passed = g.earned >= g.weight and g.weight > 0
                entry = {
                    "id": g.group_id,
                    "code": g.display_code,
                    "kind": "group",
                    "name": g.name,
                    "earned": g.earned,
                    "weight": g.weight,
                    "passed": passed,
                }
            elif target in node_map:
                n = node_map[target]
                passed = n.accepted
                entry = {
                    "id": n.node_id,
                    "code": n.display_code,
                    "kind": "node",
                    "name": n.display_code,
                    "earned": n.earned,
                    "weight": n.weight,
                    "passed": passed,
                }
            else:
                continue
            items.append(entry)
            if not entry["passed"]:
                blocking.append(entry)
        return {
            "all_passed": len(blocking) == 0,
            "items": items,
            "blocking": blocking,
        }

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "updated_at": self.updated_at,
            "gate_label": self.gate_label,
            "goal_summary": self.goal_summary,
            "phase_summary": self.phase_summary,
            "score_rule": self.score_rule,
            "source_commit": self.source_commit,
            "source_path": self.source_path,
            "earned_weight": self.earned_weight,
            "total_weight": self.total_weight,
            "remaining_weight": self.remaining_weight,
            "completion_pct": self.completion_pct,
            "active_items": self.active_items,
            "accepted_items": self.accepted_items,
            "remaining_items": max(0, self.active_items - self.accepted_items),
            "baseline_weight": self.baseline_weight,
            "baseline_earned": self.baseline_earned,
            "groups": [g.to_dict() for g in self.groups],
            "hard_gates": self.evaluate_hard_gates(),
            "post_gate_label": self.post_gate_label,
            "post_gate_note": self.post_gate_note,
            "post_gate_gaps": [gap.to_dict() for gap in self.post_gate_gaps],
            "stage_labels": {k: dict(v) for k, v in self.stage_labels.items()},
        }


def _parse_task_ids_field(raw_tasks: Any, label: str) -> tuple[str, ...]:
    if raw_tasks is None:
        return ()
    if not isinstance(raw_tasks, list):
        raise ValueError(f"{label}.tasks must be a list of task ID strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_tasks:
        if not isinstance(item, str):
            raise ValueError(f"{label}.tasks entries must be strings")
        tid = item.strip()
        if not tid or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in tid) or len(tid) > 128:
            raise ValueError(f"invalid task_id in {label}.tasks: {item!r}")
        if tid not in seen:
            seen.add(tid)
            out.append(tid)
    return tuple(out)


def parse_goal_catalog(
    raw: dict[str, Any],
    *,
    source_commit: str | None = None,
    source_path: str | None = None,
) -> GoalCatalog:
    if not isinstance(raw, dict):
        raise ValueError("goal catalog must be a JSON object")
    seen_ids: set[str] = set()
    groups: list[GoalGroup] = []
    raw_groups = raw.get("groups", [])
    if not isinstance(raw_groups, list):
        raise ValueError("groups must be a list")
    for gi, g_raw in enumerate(raw_groups):
        if not isinstance(g_raw, dict):
            raise ValueError(f"groups[{gi}] must be an object")
        gid = str(g_raw.get("id") or "").strip()
        gcode = str(g_raw.get("code") or "").strip()
        gname = str(g_raw.get("name") or gid).strip()
        if not gid:
            raise ValueError(f"groups[{gi}].id is required")
        nodes: list[GoalNode] = []
        raw_nodes = g_raw.get("nodes", [])
        if not isinstance(raw_nodes, list):
            raise ValueError(f"groups[{gi}].nodes must be a list")
        for ni, n_raw in enumerate(raw_nodes):
            if not isinstance(n_raw, dict):
                raise ValueError(f"groups[{gi}].nodes[{ni}] must be an object")
            if n_raw.get("retired"):
                continue
            nid = str(n_raw.get("id") or "").strip()
            if not nid or nid in seen_ids:
                raise ValueError(f"invalid or duplicate goal node id: {nid!r}")
            seen_ids.add(nid)
            w = int(n_raw.get("weight", 0))
            e = int(n_raw.get("earned", 0))
            if w <= 0 or e < 0 or e > w:
                raise ValueError(f"invalid weight/earned for goal node {nid}: {e}/{w}")
            kind = str(n_raw.get("kind") or "result").strip()
            issues_clean: list[int] = []
            for num in n_raw.get("issues") or []:
                if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                    if num not in issues_clean:
                        issues_clean.append(num)
                elif isinstance(num, str) and num.lstrip("#").isdigit():
                    inum = int(num.lstrip("#"))
                    if inum > 0 and inum not in issues_clean:
                        issues_clean.append(inum)
            tasks_clean = _parse_task_ids_field(n_raw.get("tasks"), f"goal node {nid}")
            nodes.append(
                GoalNode(
                    node_id=nid,
                    group_id=gid,
                    kind=kind,
                    weight=w,
                    earned=e,
                    issues=tuple(issues_clean),
                    outcome=str(n_raw.get("outcome") or "").strip(),
                    accepted_at=str(n_raw["accepted_at"]) if n_raw.get("accepted_at") else None,
                    evidence=str(n_raw["evidence"]) if n_raw.get("evidence") else None,
                    code=str(n_raw.get("code") or "").strip(),
                    tasks=tasks_clean,
                )
            )
        groups.append(GoalGroup(group_id=gid, name=gname, nodes=tuple(nodes), code=gcode))

    post_gaps: list[PostGateGap] = []
    for gap_raw in raw.get("post_gate_gaps") or []:
        if not isinstance(gap_raw, dict):
            continue
        gap_id = str(gap_raw.get("id") or "").strip()
        gap_title = str(gap_raw.get("title") or "").strip()
        if not gap_id or not gap_title:
            continue
        gap_issues: list[int] = []
        for num in gap_raw.get("issues") or []:
            if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                if num not in gap_issues:
                    gap_issues.append(num)
            elif isinstance(num, str) and num.lstrip("#").isdigit():
                inum = int(num.lstrip("#"))
                if inum > 0 and inum not in gap_issues:
                    gap_issues.append(inum)
        gap_tasks = _parse_task_ids_field(gap_raw.get("tasks"), f"post_gate_gap {gap_id}")
        post_gaps.append(
            PostGateGap(
                gap_id=gap_id,
                title=gap_title,
                stage=str(gap_raw.get("stage") or "post_gate").strip(),
                issues=tuple(gap_issues),
                summary=str(gap_raw.get("summary") or "").strip(),
                code=str(gap_raw.get("code") or "").strip(),
                tasks=gap_tasks,
            )
        )

    hard_targets = tuple(
        str(x).strip()
        for x in (raw.get("hard_gate_targets") or [])
        if str(x).strip()
    )

    return GoalCatalog(
        version=str(raw.get("version") or "v1"),
        updated_at=str(raw["updated_at"]) if raw.get("updated_at") else None,
        goal_summary=str(raw.get("goal_summary") or "").strip(),
        phase_summary=str(raw.get("phase_summary") or "").strip(),
        score_rule=str(raw.get("score_rule") or "").strip(),
        groups=tuple(groups),
        source_commit=source_commit,
        source_path=source_path,
        gate_label=str(raw.get("gate_label") or "").strip(),
        hard_gate_targets=hard_targets,
        post_gate_label=str(raw.get("post_gate_label") or "").strip(),
        post_gate_note=str(raw.get("post_gate_note") or "").strip(),
        post_gate_gaps=tuple(post_gaps),
        stage_labels=normalize_stage_labels(raw.get("stage_labels")),
    )


def invalidate_goal_catalog_cache() -> None:
    """Clear the in-process parsed goal catalog cache."""
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


def validate_catalog_governance_diff(
    old_raw: dict[str, Any] | None,
    new_raw: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    """Mechanically isolate catalog governance edits from score awards (forbids ANY `earned` increase).

    Returns `(error_message_or_None, structured_diff_summary)`.
    """
    try:
        new_cat = parse_goal_catalog(new_raw)
    except Exception as exc:
        return f"invalid goal catalog schema: {exc}", {}

    old_cat: GoalCatalog | None = None
    if old_raw is not None:
        try:
            old_cat = parse_goal_catalog(old_raw)
        except Exception as exc:
            return f"invalid base goal catalog schema: {exc}", {}

    violations: list[str] = []
    old_nodes_by_id: dict[str, GoalNode] = {}
    old_nodes_by_code: dict[str, GoalNode] = {}
    if old_cat is not None:
        for n in old_cat.all_nodes():
            old_nodes_by_id[n.node_id] = n
            if n.code:
                old_nodes_by_code.setdefault(n.code, n)

    new_nodes = new_cat.all_nodes()
    new_ids = {n.node_id for n in new_nodes}
    claimed_old_ids: set[str] = set()
    matched_old_for_new: dict[str, GoalNode | None] = {}

    for n in new_nodes:
        prev: GoalNode | None = None
        if n.node_id in old_nodes_by_id:
            prev = old_nodes_by_id[n.node_id]
        elif (
            n.code
            and n.code in old_nodes_by_code
            and old_nodes_by_code[n.code].node_id not in new_ids
            and old_nodes_by_code[n.code].node_id not in claimed_old_ids
        ):
            prev = old_nodes_by_code[n.code]
        if prev is not None:
            claimed_old_ids.add(prev.node_id)
        matched_old_for_new[n.node_id] = prev

        if prev is not None:
            if n.earned > prev.earned:
                violations.append(f"{n.display_code} ({n.node_id}): earned {prev.earned} -> {n.earned}")
            elif not prev.accepted and n.accepted:
                violations.append(
                    f"{n.display_code} ({n.node_id}): cannot flip unaccepted node to accepted via governance ({n.earned}/{n.weight})"
                )
        else:
            if n.earned > 0:
                violations.append(
                    f"{n.display_code} ({n.node_id}): new node cannot carry earned={n.earned} > 0"
                )

    old_earned_total = old_cat.earned_weight if old_cat is not None else 0
    if new_cat.earned_weight > old_earned_total:
        violations.append(f"total earned_weight increased {old_earned_total} -> {new_cat.earned_weight}")

    # Build structured governance diff & affected GitHub issues / TaskBoard tasks mapping
    added_nodes: list[dict[str, Any]] = []
    removed_nodes: list[dict[str, Any]] = []
    modified_nodes: list[dict[str, Any]] = []
    per_issue_changes: dict[str, list[str]] = {}
    per_task_changes: dict[str, list[str]] = {}

    def _rec_issue(nums: tuple[int, ...] | list[int], note: str) -> None:
        for num in nums:
            if isinstance(num, int) and num > 0:
                bucket = per_issue_changes.setdefault(str(num), [])
                if note not in bucket:
                    bucket.append(note)
                t_bucket = per_task_changes.setdefault(f"gh-{num}", [])
                if note not in t_bucket:
                    t_bucket.append(note)

    def _rec_task(tids: tuple[str, ...] | list[str], note: str) -> None:
        for tid in tids:
            s = str(tid or "").strip()
            if s:
                t_bucket = per_task_changes.setdefault(s, [])
                if note not in t_bucket:
                    t_bucket.append(note)

    for n in new_nodes:
        prev = matched_old_for_new[n.node_id]
        if prev is None:
            added_nodes.append(
                {
                    "id": n.node_id,
                    "code": n.display_code,
                    "group": n.group_id,
                    "weight": n.weight,
                    "issues": list(n.issues),
                    "tasks": list(n.tasks),
                }
            )
            add_note = f"Added catalog node `{n.display_code}` (group `{n.group_id}`, weight {n.weight})"
            _rec_issue(n.issues, add_note)
            _rec_task(n.tasks, add_note)
        else:
            changes: dict[str, dict[str, Any]] = {}
            if prev.node_id != n.node_id:
                changes["id"] = {"before": prev.node_id, "after": n.node_id}
            if prev.display_code != n.display_code:
                changes["code"] = {"before": prev.display_code, "after": n.display_code}
            if prev.group_id != n.group_id:
                changes["group"] = {"before": prev.group_id, "after": n.group_id}
            if prev.kind != n.kind:
                changes["kind"] = {"before": prev.kind, "after": n.kind}
            if prev.weight != n.weight:
                changes["weight"] = {"before": prev.weight, "after": n.weight}
            if prev.earned != n.earned:
                changes["earned"] = {"before": prev.earned, "after": n.earned}
            if prev.issues != n.issues:
                changes["issues"] = {"before": list(prev.issues), "after": list(n.issues)}
            if prev.tasks != n.tasks:
                changes["tasks"] = {"before": list(prev.tasks), "after": list(n.tasks)}
            if prev.outcome != n.outcome:
                changes["outcome"] = {"before": prev.outcome[:160], "after": n.outcome[:160]}
            if changes:
                union_issues = sorted(set(prev.issues) | set(n.issues))
                union_tasks = sorted(set(prev.tasks) | set(n.tasks))
                modified_nodes.append(
                    {
                        "id": n.node_id,
                        "code": n.display_code,
                        "changes": changes,
                        "issues": union_issues,
                        "tasks": union_tasks,
                    }
                )
                chg_keys = ", ".join(sorted(changes.keys()))
                upd_note = f"Updated catalog node `{n.display_code}` ({chg_keys})"
                _rec_issue(union_issues, upd_note)
                _rec_task(union_tasks, upd_note)

    if old_cat is not None:
        for old_n in old_cat.all_nodes():
            if old_n.node_id not in claimed_old_ids:
                removed_nodes.append(
                    {
                        "id": old_n.node_id,
                        "code": old_n.display_code,
                        "group": old_n.group_id,
                        "weight": old_n.weight,
                        "earned": old_n.earned,
                        "issues": list(old_n.issues),
                        "tasks": list(old_n.tasks),
                    }
                )
                rem_note = f"Removed/moved catalog node `{old_n.display_code}` from gate group `{old_n.group_id}`"
                _rec_issue(old_n.issues, rem_note)
                _rec_task(old_n.tasks, rem_note)

    old_gaps_by_id = {g.gap_id: g for g in (old_cat.post_gate_gaps if old_cat else ())}
    new_gaps_by_id = {g.gap_id: g for g in new_cat.post_gate_gaps}
    added_gaps: list[dict[str, Any]] = []
    removed_gaps: list[dict[str, Any]] = []
    modified_gaps: list[dict[str, Any]] = []

    for g in new_cat.post_gate_gaps:
        prev_g = old_gaps_by_id.get(g.gap_id)
        if prev_g is None:
            added_gaps.append(g.to_dict())
            gap_add_note = f"Added post-gate item `{g.display_code}` (stage: `{g.stage}`): {g.title}"
            _rec_issue(g.issues, gap_add_note)
            _rec_task(g.tasks, gap_add_note)
        else:
            g_changes: dict[str, dict[str, Any]] = {}
            if prev_g.display_code != g.display_code:
                g_changes["code"] = {"before": prev_g.display_code, "after": g.display_code}
            if prev_g.title != g.title:
                g_changes["title"] = {"before": prev_g.title, "after": g.title}
            if prev_g.stage != g.stage:
                g_changes["stage"] = {"before": prev_g.stage, "after": g.stage}
            if prev_g.issues != g.issues:
                g_changes["issues"] = {"before": list(prev_g.issues), "after": list(g.issues)}
            if prev_g.tasks != g.tasks:
                g_changes["tasks"] = {"before": list(prev_g.tasks), "after": list(g.tasks)}
            if prev_g.summary != g.summary:
                g_changes["summary"] = {"before": prev_g.summary[:160], "after": g.summary[:160]}
            if g_changes:
                union_g_issues = sorted(set(prev_g.issues) | set(g.issues))
                union_g_tasks = sorted(set(prev_g.tasks) | set(g.tasks))
                modified_gaps.append(
                    {
                        "id": g.gap_id,
                        "code": g.display_code,
                        "changes": g_changes,
                        "issues": union_g_issues,
                        "tasks": union_g_tasks,
                    }
                )
                g_upd_note = f"Updated post-gate item `{g.display_code}` ({', '.join(sorted(g_changes.keys()))}; stage: `{g.stage}`)"
                _rec_issue(union_g_issues, g_upd_note)
                _rec_task(union_g_tasks, g_upd_note)

    for old_g in (old_cat.post_gate_gaps if old_cat else ()):
        if old_g.gap_id not in new_gaps_by_id:
            removed_gaps.append(old_g.to_dict())
            g_rem_note = f"Removed post-gate item `{old_g.display_code}` (was stage: `{old_g.stage}`)"
            _rec_issue(old_g.issues, g_rem_note)
            _rec_task(old_g.tasks, g_rem_note)

    metadata_changes: dict[str, dict[str, Any]] = {}
    meta_fields = (
        "version",
        "gate_label",
        "goal_summary",
        "phase_summary",
        "score_rule",
        "hard_gate_targets",
        "post_gate_label",
        "post_gate_note",
        "stage_labels",
    )
    for mf in meta_fields:
        before_val = getattr(old_cat, mf) if old_cat is not None else None
        after_val = getattr(new_cat, mf)
        if isinstance(before_val, tuple):
            before_val = list(before_val)
        if isinstance(after_val, tuple):
            after_val = list(after_val)
        if before_val != after_val:
            metadata_changes[mf] = {"before": before_val, "after": after_val}

    affected_issues = sorted(int(k) for k in per_issue_changes)
    affected_tasks = sorted(per_task_changes.keys())
    summary: dict[str, Any] = {
        "earned_before": old_earned_total,
        "earned_after": new_cat.earned_weight,
        "total_weight_before": old_cat.total_weight if old_cat is not None else 0,
        "total_weight_after": new_cat.total_weight,
        "added_nodes": added_nodes,
        "removed_nodes": removed_nodes,
        "modified_nodes": modified_nodes,
        "added_post_gate_gaps": added_gaps,
        "removed_post_gate_gaps": removed_gaps,
        "modified_post_gate_gaps": modified_gaps,
        "metadata_changes": metadata_changes,
        "affected_issues": affected_issues,
        "per_issue_changes": per_issue_changes,
        "affected_tasks": affected_tasks,
        "per_task_changes": per_task_changes,
    }
    if violations:
        summary["violations"] = violations
        return (
            "catalog governance blocked: earned score increase is forbidden in governance commits "
            f"({'; '.join(violations[:5])}); use `dcp acceptance award` or independent acceptance review to award scores.",
            summary,
        )
    return None, summary


def validate_land_catalog_guard(
    spec: ProjectSpec,
    changed_files: list[str] | tuple[str, ...],
    *,
    task_id: str | None = None,
    allow_catalog_update: bool = False,
    catalog_governance_reason: str | None = None,
    old_catalog_raw: dict[str, Any] | None = None,
    new_catalog_raw: dict[str, Any] | None = None,
) -> str | None:
    """Mechanically prevent feature workers from self-grading the protected goal catalog.

    Returns an error message if the landing commit violates catalog protection, else None.
    """
    cfg = spec.config.get("goal_catalog")
    if not isinstance(cfg, dict):
        return None
    repo_relpath = str(cfg.get("repo_relpath") or "").strip().lstrip("/")
    if not repo_relpath:
        return None
    normalized = [str(f).strip().lstrip("/") for f in changed_files if str(f).strip()]
    if repo_relpath not in normalized:
        return None

    # Rule 1: Feature task lands (--task <ID>) may NEVER mutate the protected acceptance catalog.
    if task_id:
        return (
            f"self-grading blocked: task land ({task_id}) cannot modify protected goal catalog "
            f"'{repo_relpath}'; land code only so the task enters awaiting_acceptance, then "
            f"record verified acceptance separately."
        )

    # Rule 2: Even without --task, catalog governance/acceptance updates cannot be bundled with code/test changes.
    non_doc_files = [
        f
        for f in normalized
        if f != repo_relpath and not f.startswith("docs/") and not f.endswith(".md")
    ]
    if non_doc_files:
        sample = ", ".join(non_doc_files[:3])
        return (
            f"self-grading blocked: protected goal catalog '{repo_relpath}' cannot be modified in the "
            f"same commit as implementation/test files ({sample}); submit code first and verify acceptance separately."
        )

    # Rule 3: Optional strict operator-only gate for standalone catalog governance updates.
    has_gov_reason = bool(isinstance(catalog_governance_reason, str) and catalog_governance_reason.strip())
    if bool(cfg.get("require_explicit_catalog_accept", False)) and not (has_gov_reason or allow_catalog_update):
        return (
            f"explicit acceptance authority required: '{repo_relpath}' is protected "
            f"(require_explicit_catalog_accept=true); pass --catalog-governance-reason for rule/structure changes "
            f"or use `dcp acceptance award` for verified score awards."
        )

    # Rule 4: Mechanical anti-score-inflation guard whenever candidate catalog JSON is supplied.
    if new_catalog_raw is not None:
        diff_err, _ = validate_catalog_governance_diff(old_catalog_raw, new_catalog_raw)
        if diff_err is not None:
            return diff_err
    return None


def catalog_ref(spec: ProjectSpec, *, for_award: bool = False) -> str:
    """Read the configured catalog ref. Git awards require the canonical merge branch."""
    cfg = spec.config.get("goal_catalog") or {}
    branch = str((spec.config.get("merge") or {}).get("target_branch") or spec.default_branch)
    target = f"refs/heads/{branch}"
    ref = str(cfg.get("ref") or target).strip()
    if ref == branch:
        ref = target
    if for_award:
        if ref != target:
            raise ValidationError(f"goal_catalog.ref {ref!r} conflicts with merge target {target!r}")
        if isinstance(cfg.get("inline"), dict) or cfg.get("file_path"):
            raise ValidationError("Git catalog awards require a Git-backed catalog source")
    return ref


def award_catalog_nodes_commit(
    spec: ProjectSpec,
    *,
    node_ids: list[str],
    evidence: str,
    actor: str = "dcp-acceptance-verifier",
    node_evidence: dict[str, str] | None = None,
    strict_unknown: bool = False,
    reviewed_targets: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Server-only atomic acceptance award: updates `earned=weight` for `node_ids` in canonical bare repo."""
    import shutil
    import tempfile
    from datetime import datetime, timezone
    from .merge import branch_merge_lock

    cfg = spec.config.get("goal_catalog")
    if not isinstance(cfg, dict):
        return {"awarded": False, "reason": "goal_catalog_not_configured"}
    repo_relpath = str(cfg.get("repo_relpath") or "").strip().lstrip("/")
    repo_path_str = str(cfg.get("repo_path") or (spec.config.get("verify") or {}).get("repo_path") or "").strip()
    if not repo_relpath or not repo_path_str or not Path(repo_path_str).exists():
        return {"awarded": False, "reason": "canonical_repo_unavailable"}
    target_branch = catalog_ref(spec, for_award=True).removeprefix("refs/heads/")
    target_set = {str(n).strip() for n in node_ids if str(n).strip()}
    if not target_set:
        return {"awarded": False, "reason": "no_node_ids"}
    ev_map = {str(k).strip(): str(v).strip() for k, v in (node_evidence or {}).items() if str(k).strip() and str(v).strip()}

    with branch_merge_lock(spec.project_id, target_branch, repo_path=repo_path_str):
        tmp = Path(tempfile.mkdtemp(prefix="dcp-award-"))
        try:
            subprocess.run(
                ["git", "clone", "--branch", target_branch, "--single-branch", repo_path_str, str(tmp)],
                check=True,
                capture_output=True,
                text=True,
            )
            base_sha = subprocess.check_output(["git", "-C", str(tmp), "rev-parse", "HEAD"], text=True).strip()
            cat_file = tmp / repo_relpath
            if not cat_file.is_file():
                return {"awarded": False, "reason": f"catalog_missing:{repo_relpath}"}
            raw = json.loads(cat_file.read_text(encoding="utf-8"))
            stale_ids: list[str] = []
            if reviewed_targets is not None:
                live = {n.node_id: n.review_target_sha256 for n in parse_goal_catalog(raw).all_nodes()}
                stale_ids = sorted(nid for nid in target_set if nid not in live or live[nid] != reviewed_targets.get(nid))
                target_set.difference_update(stale_ids)
                if not target_set:
                    return {"awarded": False, "reason": "review_target_changed", "stale_node_ids": stale_ids}
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            matched_targets: set[str] = set()
            pending_nodes: list[tuple[dict[str, Any], str, str]] = []
            already_accepted_ids: list[str] = []
            catalog_ids = {str(node.get("id")) for grp in raw.get("groups") or [] for node in grp.get("nodes") or []}
            code_targets = target_set - catalog_ids
            for grp in raw.get("groups") or []:
                for node in grp.get("nodes") or []:
                    if reviewed_targets is not None and (node.get("retired") or not str(grp.get("id") or "").strip()):
                        continue
                    nid = str(node.get("id") or "").strip()
                    ncode = str(node.get("code") or "")
                    hit_id = nid in target_set
                    hit_code = bool(ncode and ncode in code_targets)
                    if not (hit_id or hit_code):
                        continue
                    if hit_id:
                        matched_targets.add(nid)
                    if hit_code:
                        matched_targets.add(ncode)
                    if int(node.get("earned", 0)) < int(node.get("weight", 0)):
                        pending_nodes.append((node, nid, ncode))
                    else:
                        already_accepted_ids.append(nid)
            unknown_ids = sorted(target_set - matched_targets)
            if strict_unknown and unknown_ids:
                return {
                    "awarded": False,
                    "reason": "unknown_node_ids",
                    "unknown_node_ids": unknown_ids,
                    "stale_node_ids": stale_ids,
                    "already_accepted_ids": already_accepted_ids,
                }
            awarded_ids: list[str] = []
            awarded_codes: list[str] = []
            for node, nid, ncode in pending_nodes:
                per_ev = ev_map.get(nid) or (ev_map.get(ncode) if ncode else None) or evidence
                node["earned"] = int(node["weight"])
                node["accepted_at"] = now_iso
                node["evidence"] = str(per_ev).strip()[:500]
                awarded_ids.append(nid)
                awarded_codes.append(ncode or nid)
            if not awarded_ids:
                return {
                    "awarded": False,
                    "reason": "already_accepted" if already_accepted_ids else "already_accepted_or_not_found",
                    "already_accepted_ids": already_accepted_ids,
                    "unknown_node_ids": unknown_ids,
                    "stale_node_ids": stale_ids,
                }
            raw["updated_at"] = now_iso
            cat_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(tmp), "config", "user.name", actor], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(tmp), "config", "user.email", f"{actor}@dcp.local"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(tmp), "add", repo_relpath], check=True, capture_output=True)
            prefix = "operator signoff and award" if actor == "dcp-operator-signoff" else "verify and award"
            msg = f"docs(acceptance): {prefix} {', '.join(awarded_codes)}"
            subprocess.run(["git", "-C", str(tmp), "commit", "-m", msg], check=True, capture_output=True)
            sha = subprocess.check_output(["git", "-C", str(tmp), "rev-parse", "HEAD"], text=True).strip()
            push_env = {**os.environ, "DCP_INTERNAL_MAIN_PUSH": "1"}
            subprocess.run(
                ["git", "-C", str(tmp), "push", f"--force-with-lease=refs/heads/{target_branch}:{base_sha}", "origin",
                 f"HEAD:refs/heads/{target_branch}"],
                check=True,
                capture_output=True,
                env=push_env,
            )
            with _CATALOG_CACHE_LOCK:
                _CATALOG_CACHE.clear()
            return {
                "awarded": True,
                "node_ids": awarded_ids,
                "node_codes": awarded_codes,
                "already_accepted_ids": already_accepted_ids,
                "unknown_node_ids": unknown_ids,
                "stale_node_ids": stale_ids,
                "commit_sha": sha,
                "actor": actor,
            }
        except subprocess.CalledProcessError as exc:
            err_tail = (exc.stderr or exc.stdout or str(exc))
            if isinstance(err_tail, bytes):
                err_tail = err_tail.decode("utf-8", errors="replace")
            return {
                "awarded": False,
                "reason": f"git_commit_or_push_failed:{str(err_tail).strip()[:240]}",
            }
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def load_project_goal_catalog(spec: ProjectSpec) -> GoalCatalog | None:
    """Load the project's versioned Goal Catalog (inline config, local file, or canonical bare repo)."""
    if "goal_catalog" not in spec.config:
        return None
    cfg = spec.config["goal_catalog"]
    if not isinstance(cfg, dict):
        raise ValidationError("goal_catalog must be a mapping")
    source = "inline" if "inline" in cfg else cfg.get("file_path") or cfg.get("repo_relpath")
    try:
        return _load_configured_catalog(spec, cfg)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        raise ValidationError(f"goal_catalog for {spec.project_id} ({source!r}): {exc}") from exc


def _load_configured_catalog(spec, cfg) -> GoalCatalog:
    cfg_stage_labels = normalize_stage_labels(cfg.get("stage_labels"))

    def _with_cfg_stage_labels(cat: GoalCatalog) -> GoalCatalog:
        if not cfg_stage_labels:
            return cat
        return replace(cat, stage_labels=merge_stage_labels(cat.stage_labels, cfg_stage_labels))

    if "inline" in cfg:
        return _with_cfg_stage_labels(parse_goal_catalog(cfg["inline"], source_path="inline"))

    file_path = cfg.get("file_path")
    if "file_path" in cfg:
        if not isinstance(file_path, str) or not file_path.strip():
            raise ValidationError("goal_catalog.file_path must be a non-empty filename")
        p = Path(file_path).expanduser()
        if not p.is_file():
            raise ValidationError(f"goal_catalog.file_path not found: {p}")
        raw = json.loads(p.read_text(encoding="utf-8"))
        return _with_cfg_stage_labels(parse_goal_catalog(raw, source_path=str(p)))

    repo_relpath = str(cfg.get("repo_relpath") or "").strip().lstrip("/")
    if not repo_relpath:
        raise ValidationError("goal_catalog requires inline, file_path or repo_relpath")
    repo_path_str = str(cfg.get("repo_path") or (spec.config.get("verify") or {}).get("repo_path") or "").strip()
    if not repo_path_str:
        raise ValidationError(f"goal_catalog.repo_path is required for {repo_relpath!r}")
    ref = catalog_ref(spec)

    rev_proc = subprocess.run(
        ["git", "--git-dir", repo_path_str, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if rev_proc.returncode != 0:
        raise ValidationError(f"goal_catalog.ref {ref!r} unavailable in {repo_path_str!r}")
    commit_sha = rev_proc.stdout.strip()
    cache_key = (repo_path_str, commit_sha, repo_relpath)
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return _with_cfg_stage_labels(cached)

    show_proc = subprocess.run(
        ["git", "--git-dir", repo_path_str, "show", f"{commit_sha}:{repo_relpath}"],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if show_proc.returncode != 0:
        raise ValidationError(f"goal_catalog.repo_relpath {repo_relpath!r} unavailable at {ref!r} in {repo_path_str!r}")
    raw = json.loads(show_proc.stdout)
    catalog = parse_goal_catalog(raw, source_commit=commit_sha, source_path=repo_relpath)
    with _CATALOG_CACHE_LOCK:
        if len(_CATALOG_CACHE) > 64:
            _CATALOG_CACHE.clear()
        _CATALOG_CACHE[cache_key] = catalog
    return _with_cfg_stage_labels(catalog)


def _catalog_file_version(spec: ProjectSpec) -> tuple[int, ...] | None:
    cfg = spec.config.get("goal_catalog")
    if not isinstance(cfg, dict) or isinstance(cfg.get("inline"), dict):
        return None
    path = cfg.get("file_path")
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        st = Path(path).expanduser().stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class CatalogChanged(Exception):
    """Unwind a stale attempt, including any uncommitted writes."""


@dataclass(frozen=True)
class CatalogSnapshot:
    project: RegisteredProject
    catalog: GoalCatalog | None
    file_version: tuple[int, ...] | None

    @classmethod
    def load(cls, project: RegisteredProject) -> CatalogSnapshot:
        spec = project.spec
        if "goal_catalog" not in spec.config:
            return cls(project, None, None)
        for _ in range(3):
            version = _catalog_file_version(spec)
            try:
                catalog = load_project_goal_catalog(spec)
            except (ValidationError, FileNotFoundError, json.JSONDecodeError):
                if _catalog_file_version(spec) != version:
                    continue
                raise
            if _catalog_file_version(spec) == version:
                return cls(project, catalog, version)
        raise ConflictError(f"goal catalog changed repeatedly while reading {spec.project_id}")

    def matches(self, project: RegisteredProject) -> bool:
        return self.project == project and self.file_version == _catalog_file_version(project.spec)

    def catalog_loader(self, spec: ProjectSpec) -> GoalCatalog | None:
        if spec != self.project.spec:
            raise CatalogChanged
        return self.catalog

    def resolver(self, plugins: PluginRegistry, *, awarded_ids: tuple[str, ...] = ()) -> CompletionResolver:
        return partial(completion_requirements, plugins=plugins, catalog_loader=self.catalog_loader, awarded_ids=awarded_ids)


def catalog_snapshots(
    projects: ProjectRegistry, pid: str, *, initial: CatalogSnapshot | None = None,
) -> Iterator[CatalogSnapshot]:
    """Continue the loop only after leaving the transaction that saw stale inputs."""
    for _ in range(3):
        snapshot = initial or CatalogSnapshot.load(projects.get(pid))
        initial = None
        yield snapshot
    raise ConflictError(f"project or goal catalog changed repeatedly during settlement for {pid}")


@contextmanager
def catalog_write(
    projects: ProjectRegistry, pid: str, *, initial: CatalogSnapshot | None = None, bypass_catalog: bool = False,
):
    """Open a writer against the preloaded project and local file version."""
    if bypass_catalog:
        with projects.db.write() as conn:
            yield conn, CatalogSnapshot(projects.get(pid, conn=conn), None, None)
        return
    for snapshot in catalog_snapshots(projects, pid, initial=initial):
        with projects.db.write() as conn:
            if snapshot.matches(projects.get(pid, conn=conn)):
                yield conn, snapshot
                return


def build_task_lookup_maps(
    tasks_list: list[Any],
) -> tuple[dict[str, Any], dict[int, list[Any]]]:
    """Single shared lookup index mapping task_id -> task and issue_number -> [tasks]."""
    tasks_by_id: dict[str, Any] = {}
    tasks_by_issue: dict[int, list[Any]] = {}
    for t in tasks_list:
        tid = str(t.task_id if hasattr(t, "task_id") else (t.get("task_id") or "")).strip()
        if not tid:
            continue
        tasks_by_id[tid] = t
        ctx = t.context if hasattr(t, "context") else (t.get("context") or {})
        num = ctx.get("issue_number") if isinstance(ctx, dict) else None
        if isinstance(num, int) and not isinstance(num, bool) and num > 0:
            tasks_by_issue.setdefault(num, []).append(t)
        elif tid.startswith("gh-") and tid[3:].isdigit():
            tasks_by_issue.setdefault(int(tid[3:]), []).append(t)
    return tasks_by_id, tasks_by_issue


def resolve_catalog_item_bindings(
    issues: tuple[int, ...] | list[int],
    task_ids: tuple[str, ...] | list[str],
    tasks_by_id: dict[str, Any],
    tasks_by_issue: dict[int, list[Any]],
) -> list[tuple[str, Any | None]]:
    """Resolve unified `(binding_key, task_or_None)` list across `issues` and `tasks`, deduplicated by real `task_id`.

    Preserves missing bindings (`task is None`) so UI progress and drift detectors never treat
    untracked issues/tasks as landed.
    """
    resolved: list[tuple[str, Any | None]] = []
    seen_keys: set[str] = set()

    for raw_num in issues or ():
        if not isinstance(raw_num, int) or isinstance(raw_num, bool) or raw_num <= 0:
            continue
        matched = tasks_by_issue.get(raw_num) or []
        if matched:
            for t in matched:
                tid = str(t.task_id if hasattr(t, "task_id") else (t.get("task_id") or "")).strip()
                if tid and tid not in seen_keys:
                    seen_keys.add(tid)
                    resolved.append((tid, t))
        else:
            fallback_key = f"gh-{raw_num}"
            if fallback_key not in seen_keys:
                seen_keys.add(fallback_key)
                resolved.append((fallback_key, None))

    for raw_tid in task_ids or ():
        tid = str(raw_tid or "").strip()
        if not tid:
            continue
        t = tasks_by_id.get(tid)
        if t is not None:
            if tid not in seen_keys:
                seen_keys.add(tid)
                resolved.append((tid, t))
        else:
            if tid not in seen_keys:
                seen_keys.add(tid)
                resolved.append((tid, None))

    return resolved


def compute_goal_alignment(
    catalog: GoalCatalog,
    tasks_list: list[TaskRecord],
) -> dict[str, Any]:
    """Mechanically align every TaskBoard task with the Goal Catalog (`issues` + `tasks`) and detect any drift."""
    tasks_by_id, tasks_by_issue = build_task_lookup_maps(tasks_list)

    by_task_unaccepted: dict[str, list[GoalNode]] = {}
    by_task_all: dict[str, list[GoalNode]] = {}
    by_task_gaps: dict[str, list[PostGateGap]] = {}

    for node in catalog.all_nodes():
        if node.kind == "baseline":
            continue
        for tid, task_rec in resolve_catalog_item_bindings(node.issues, node.tasks, tasks_by_id, tasks_by_issue):
            if task_rec is None:
                continue
            bucket_all = by_task_all.setdefault(tid, [])
            if all(existing.node_id != node.node_id for existing in bucket_all):
                bucket_all.append(node)
            if not node.accepted:
                bucket_un = by_task_unaccepted.setdefault(tid, [])
                if all(existing.node_id != node.node_id for existing in bucket_un):
                    bucket_un.append(node)

    for gap in catalog.post_gate_gaps:
        for tid, task_rec in resolve_catalog_item_bindings(gap.issues, gap.tasks, tasks_by_id, tasks_by_issue):
            if task_rec is None:
                continue
            bucket_g = by_task_gaps.setdefault(tid, [])
            if all(existing.gap_id != gap.gap_id for existing in bucket_g):
                bucket_g.append(gap)

    # Direct goal-track tasks
    task_alignment: dict[str, dict[str, Any]] = {}
    direct_goal_ids: set[str] = set()
    for t in tasks_list:
        unacc = by_task_unaccepted.get(t.task_id, [])
        all_bound = by_task_all.get(t.task_id, [])
        bound_gaps = by_task_gaps.get(t.task_id, [])
        if unacc:
            direct_goal_ids.add(t.task_id)
        # Pick the most specific bound node for semantic domain_prefix (exclusive 1-ref nodes
        # take precedence over shared umbrella nodes; unaccepted nodes take precedence over accepted).
        domain_prefix = ""
        if all_bound:
            best = min(all_bound, key=lambda n: (n.bound_ref_count or 999, 1 if n.accepted else 0))
            if best.code:
                domain_prefix = best.domain_prefix
        elif bound_gaps:
            best_gap = min(bound_gaps, key=lambda g: g.bound_ref_count or 999)
            if best_gap.code:
                domain_prefix = best_gap.domain_prefix
        task_alignment[t.task_id] = {
            "track": "goal" if unacc else "other",
            "direct": bool(unacc),
            "blocks_goal_tasks": [],
            "remaining_weight": sum(n.remaining_weight for n in unacc),
            "unaccepted_items": [
                {
                    "id": n.node_id,
                    "code": n.display_code,
                    "group": n.group_id,
                    "weight": n.weight,
                    "remaining_weight": n.remaining_weight,
                    "outcome": n.outcome[:220],
                    "review_target_sha256": n.review_target_sha256,
                }
                for n in unacc
            ],
            "all_bound_ids": [n.node_id for n in all_bound],
            "all_bound_codes": [n.display_code for n in all_bound],
            "all_bound_accepted": bool(all_bound) and not unacc,
            "domain_prefix": domain_prefix,
        }

    # Propagate goal-track status upstream through DAG `depends_on` edges (so blockers of Goal tasks are Goal tasks!)
    queue = list(direct_goal_ids)
    visited = set(direct_goal_ids)
    while queue:
        cur_id = queue.pop(0)
        cur_task = tasks_by_id.get(cur_id)
        if cur_task is None:
            continue
        for dep_id in cur_task.depends_on:
            dep_task = tasks_by_id.get(dep_id)
            if dep_task is None or dep_task.state == "done":
                continue
            al = task_alignment[dep_id]
            al["track"] = "goal"
            if cur_id not in al["blocks_goal_tasks"]:
                al["blocks_goal_tasks"].append(cur_id)
            if dep_id not in visited:
                visited.add(dep_id)
                queue.append(dep_id)

    # Mechanical Drift Detector (zero hidden illusions!)
    drifts: list[dict[str, Any]] = []
    for t in tasks_list:
        al = task_alignment[t.task_id]
        if t.state == "done" and al["unaccepted_items"]:
            ids_str = ", ".join(f"{it.get('code') or it['id']}({it['remaining_weight']}分)" for it in al["unaccepted_items"])
            drifts.append(
                {
                    "kind": "premature_done",
                    "severity": "high",
                    "task_id": t.task_id,
                    "title": t.title,
                    "goal_items": [it.get("code") or it["id"] for it in al["unaccepted_items"]],
                    "message": f"任务 {t.task_id} 已标 done，但绑定的能力验收项 {ids_str} 仍未核销（应为 awaiting_acceptance 或补录验收证据）。",
                }
            )

    for node in catalog.unaccepted_nodes():
        if not node.issues and not node.tasks:
            continue
        bindings = resolve_catalog_item_bindings(node.issues, node.tasks, tasks_by_id, tasks_by_issue)
        linked_open = [tid for tid, t_rec in bindings if t_rec is not None and t_rec.state not in ("done", "cancelled")]
        if not linked_open:
            refs_parts: list[str] = []
            if node.issues:
                refs_parts.append(f"GitHub Issues {['#' + str(i) for i in node.issues]}")
            if node.tasks:
                refs_parts.append(f"本地任务 {list(node.tasks)}")
            refs_desc = " / ".join(refs_parts)
            drifts.append(
                {
                    "kind": "dangling_unaccepted_item",
                    "severity": "medium",
                    "goal_item": node.display_code,
                    "issues": list(node.issues),
                    "tasks": list(node.tasks),
                    "message": (
                        f"能力验收项 {node.display_code}（{node.remaining_weight}分）尚未核销，"
                        f"但关联的 {refs_desc} 均已不在活跃队列。"
                    ),
                }
            )

    goal_task_counts = {"total": 0, "ready": 0, "active": 0, "awaiting_acceptance": 0, "blocked": 0, "pending": 0, "done": 0}
    other_task_counts = {"total": 0, "ready": 0, "active": 0, "awaiting_acceptance": 0, "blocked": 0, "pending": 0, "done": 0}
    for t in (item for item in tasks_list if item.state != "cancelled"):
        bucket = goal_task_counts if task_alignment[t.task_id]["track"] == "goal" else other_task_counts
        bucket["total"] += 1
        if t.state in ("claimed", "verifying"):
            bucket["active"] += 1
        elif t.state in bucket:
            bucket[t.state] += 1

    return {
        "catalog": catalog.to_summary_dict(),
        "task_alignment": task_alignment,
        "drifts": drifts,
        "tracks": {
            "goal": goal_task_counts,
            "other": other_task_counts,
        },
    }


def _normalize_goal_item_codes(items: Any, code_by_id: dict[str, str]) -> list[str] | None:
    """Map legacy catalog node IDs in a list to current semantic codes while preserving order."""
    if not isinstance(items, list):
        return None
    out: list[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        mapped = code_by_id.get(s, s)
        if mapped not in out:
            out.append(mapped)
    return out


def _sibling_blocks_completion(
    sibling: TaskRecord | None, node: GoalNode, *, independent_review: bool, manual_tasks: list[str],
) -> bool:
    if sibling is None:
        return True
    if sibling.state in ("done", "cancelled"):
        return False
    if sibling.state != "awaiting_acceptance" or task_completion_holds(sibling):
        return True
    required_node: str | None = node.node_id
    if node.accepted:
        ctx = sibling.context
        review = ctx.get("last_acceptance_review")
        if ctx.get("rework_priority") or ctx.get("review_feedback"):
            return True
        if review is not None and (not isinstance(review, dict) or review.get("verdict") != "pass"):
            return True
        if not independent_review or is_manual_acceptance_task(sibling.to_dict(), manual_tasks):
            return False
        # A task reviewed after the award can have no outstanding node IDs.
        if review and review.get("node_ids") == []:
            required_node = None
    return not current_acceptance_pass(sibling, [node.node_id], sibling_node=required_node)


def completion_requirements(
    conn: Connection, board: TaskBoard, spec: ProjectSpec, task: TaskRecord, *,
    catalog_loader: Callable[[ProjectSpec], GoalCatalog | None] = load_project_goal_catalog,
    rule_evaluator: Callable = evaluate_task_acceptance_rule, plugins: PluginRegistry | None = None,
    awarded_ids: tuple[str, ...] = (), gated_land: bool = False,
) -> CompletionRequirements:
    """Resolve catalog, sibling and adapter facts using the caller's transaction."""
    catalog = catalog_loader(spec)
    rule = rule_evaluator(spec, task) if has_acceptance_rules(spec.config) else {}
    cfg = review_post_land_cfg(spec.config)
    manual_tasks = cfg.get("manual_acceptance_tasks") or []
    facts = CompletionRequirements(
        catalog_missing=catalog is None and "goal_catalog" in spec.config,
        rule=rule, manual=is_manual_acceptance_task(task.to_dict(), manual_tasks),
        signoff=bool(rule.get("requires_human_signoff")),
    )
    children = list(board._consolidated_children(conn, spec.project_id, task.task_id, task.context))
    facts.consolidated = bool(children)
    facts.child_blockers = sorted({hold for child in children for hold in task_completion_holds(child)})
    codes = set()
    if catalog is None:
        alignment = task.context.get("goal_alignment") or {}
        facts.unaccepted = [str(it.get("code") or it["id"]) for it in alignment.get("unaccepted_items") or ()]
    else:
        unit, issues = build_task_lookup_maps([task, *children])
        nodes = [n for n in catalog.all_nodes() if n.kind != "baseline"
                 and (unit.keys() & n.tasks or issues.keys() & n.issues)]
        facts.bound_ids = [n.node_id for n in nodes]
        facts.unaccepted = [n.display_code for n in nodes if not n.accepted and n.node_id not in awarded_ids]
        codes = set(facts.bound_ids) | {n.display_code for n in nodes}
        shared = [n for n in nodes if n.bound_ref_count > 1]
        if shared:
            summary = task.context.get("completion_summary") or {}
            independent_review = (
                gated_land or bool(summary.get("post_land_review_required")) or completion_review_scope(spec.config) == "all"
            )
            rows = conn.execute("SELECT * FROM tasks WHERE project_id = ?", (spec.project_id,))
            by_id, by_issue = build_task_lookup_maps([board._row_to_task(row) for row in rows])
            waiting = set()
            for node in shared:
                for tid, sibling in resolve_catalog_item_bindings(node.issues, node.tasks, by_id, by_issue):
                    if tid in unit:
                        continue
                    if sibling and sibling.context.get("consolidated_into") in by_id:
                        sibling = by_id[sibling.context["consolidated_into"]]
                    if sibling is None or sibling.state != "done":
                        facts.unfinished_siblings = True
                    if _sibling_blocks_completion(sibling, node, independent_review=independent_review, manual_tasks=manual_tasks):
                        waiting.add(tid)
            facts.waiting_siblings = sorted(waiting)
    acceptance = (plugins or default_registry()).get(spec.adapter).acceptance
    if acceptance and acceptance.requires_human_signoff(spec, task.task_id, tuple(sorted(codes))):
        facts.signoff = True
    return facts


def _alignment_context_patch(
    task: TaskRecord, alignment: dict[str, Any], state: str, decision: CompletionDecision | None = None,
    *, code_by_id: dict[str, str], valid_codes: set[str],
) -> dict[str, Any]:
    ctx_patch: dict[str, Any] = {}
    existing_al = task.context.get("goal_alignment")
    if existing_al != alignment:
        ctx_patch["goal_alignment"] = alignment

    existing_comp = task.context.get("completion_summary")
    if isinstance(existing_comp, dict):
        updated_comp = dict(existing_comp)
        live_unacc_codes = [str(it.get("code") or it["id"]) for it in alignment["unaccepted_items"]]
        live_bound_codes = [str(c) for c in (alignment.get("all_bound_codes") or ()) if str(c).strip()]
        if state == "done":
            if alignment["all_bound_accepted"] and live_bound_codes:
                updated_comp.pop("awaiting_goal_items", None)
                existing_acc = _normalize_goal_item_codes(updated_comp.get("goal_items_accepted"), code_by_id)
                if existing_acc is None or any(c not in valid_codes for c in existing_acc):
                    updated_comp["goal_items_accepted"] = live_bound_codes
                else:
                    updated_comp["goal_items_accepted"] = existing_acc
            else:
                if "awaiting_goal_items" in updated_comp:
                    norm_aw = _normalize_goal_item_codes(updated_comp.get("awaiting_goal_items"), code_by_id)
                    if norm_aw is not None:
                        updated_comp["awaiting_goal_items"] = norm_aw
                if "goal_items_accepted" in updated_comp:
                    norm_acc = _normalize_goal_item_codes(updated_comp.get("goal_items_accepted"), code_by_id)
                    if norm_acc is not None:
                        updated_comp["goal_items_accepted"] = norm_acc
        else:
            if "awaiting_goal_items" in updated_comp or (state == "awaiting_acceptance" and live_unacc_codes):
                updated_comp["awaiting_goal_items"] = live_unacc_codes
            if "goal_items_accepted" in updated_comp:
                norm_acc = _normalize_goal_item_codes(updated_comp.get("goal_items_accepted"), code_by_id)
                if norm_acc is not None:
                    updated_comp["goal_items_accepted"] = norm_acc
        if updated_comp != existing_comp:
            ctx_patch["completion_summary"] = updated_comp

    if decision and decision.blockers:
        existing_comp = ctx_patch.get("completion_summary", task.context.get("completion_summary") or {})
        refreshed = {**existing_comp, **decision.summary()}
        if refreshed != existing_comp:
            ctx_patch["completion_summary"] = refreshed
    return ctx_patch


def reconcile_goal_alignment(
    projects: ProjectRegistry,
    tasks: TaskBoard,
    project_id: str,
    *,
    auto_calibrate_premature_done: bool = False,
    promote_accepted: bool = True,
    plugins: PluginRegistry | None = None,
    sync_github_overrides: dict[str, bool] | None = None,
    queue_github_close: bool | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Sync catalog bindings into TaskBoard metadata, promote newly accepted tasks, and report drifts."""
    ts = time.time() if now is None else now
    promoted: list[str] = []
    calibrated: list[str] = []
    annotated = 0
    for snapshot in catalog_snapshots(projects, project_id):
        catalog = snapshot.catalog
        if catalog is None:
            if snapshot.matches(projects.get(project_id)):
                return None
            continue
        tasks_list = tasks.list_tasks(project_id)
        report = compute_goal_alignment(catalog, tasks_list)
        alignments = report["task_alignment"]

        code_by_id: dict[str, str] = {}
        for n in catalog.all_nodes():
            code_by_id[n.node_id] = n.display_code
        for gap in catalog.post_gate_gaps:
            code_by_id.setdefault(gap.gap_id, gap.display_code)
        valid_codes = set(code_by_id.values())

        auto_accept = promote_accepted and parse_acceptance_rules(snapshot.project.spec.config).auto_accept_when_goal_awarded
        context_patch = partial(_alignment_context_patch, code_by_id=code_by_id, valid_codes=valid_codes)
        resolver = snapshot.resolver(plugins or default_registry())

        for t in tasks_list:
            al = alignments[t.task_id]
            promote = auto_accept and t.state == "awaiting_acceptance" and al["all_bound_accepted"]
            calibrate = (auto_calibrate_premature_done and t.state == "done" and al["unaccepted_items"]
                         and not t.context.get("pending_split_settlement"))
            if not calibrate and not context_patch(t, al, t.state):
                if not promote:
                    continue
                with tasks.db.read() as conn:
                    conn.execute("BEGIN")
                    if not snapshot.matches(projects.get(project_id, conn=conn)):
                        break
                    decision = evaluate_task_completion(conn, tasks, project_id, t.task_id, resolve=resolver)
                    if decision.blockers and not context_patch(t, al, t.state, decision):
                        continue
            with tasks.db.write() as conn:
                if not snapshot.matches(projects.get(project_id, conn=conn)):
                    break
                live = tasks.get(project_id, t.task_id, conn=conn)
                if live.depends_on != t.depends_on or live.context.get("issue_number") != t.context.get("issue_number"):
                    break
                t = live
                # The report is a projection. Recheck live bindings and all other gates under the write lock.
                decision = None
                if auto_accept and t.state == "awaiting_acceptance" and al["all_bound_accepted"]:
                    decision = evaluate_task_completion(
                        conn, tasks, project_id, t.task_id, resolve=resolver,
                    )
                if decision and not decision.blockers and set(al["all_bound_ids"]) <= set(decision.requirements.bound_ids):
                    sync_pref = t.context.get("sync_github_on_complete")
                    pref = sync_pref if isinstance(sync_pref, bool) else queue_github_close
                    pref = (sync_github_overrides or {}).get(t.task_id, pref)
                    complete_catalog_task(conn, tasks, snapshot, t, al, pref, now=ts)
                    promoted.append(t.task_id)
                    continue

                # 2. Optional explicit calibration: revert `premature_done` -> `awaiting_acceptance`
                cur_state = t.state
                if auto_calibrate_premature_done and t.state == "done" and al["unaccepted_items"] and not t.context.get("pending_split_settlement"):
                    ids_str = ", ".join(it.get("code") or it["id"] for it in al["unaccepted_items"])
                    tasks.mark_awaiting_acceptance(
                        project_id,
                        t.task_id,
                        note=f"按能力验收目录校准：代码已合入，待补齐 {ids_str} 真实运行/验收证据后核销",
                        now=ts,
                        conn=conn,
                    )
                    calibrated.append(t.task_id)
                    cur_state = "awaiting_acceptance"

                # 3. Persist compact `goal_alignment` and keep `completion_summary` item codes synced ONLY when changed
                ctx_patch = context_patch(t, al, cur_state, decision)
                if ctx_patch:
                    # Catalog annotations are projections and must not invalidate a reserved split's CAS version.
                    annotation_time = t.updated_at if t.context.get("pending_split_settlement") else ts
                    tasks.update_task_context(project_id, t.task_id, ctx_patch, now=annotation_time, conn=conn)
                    annotated += 1
        else:
            if snapshot.matches(projects.get(project_id)):
                break

    # Dependency reconciliation also takes a writer; skip it when the board is already aligned.
    if promoted or calibrated:
        tasks_list = tasks.list_tasks(project_id)
    done = {t.task_id for t in tasks_list if t.state == "done"}
    needs_dep_sync = any(
        (t.state == "ready") != done.issuperset(t.depends_on)
        for t in tasks_list if t.state in ("pending", "ready") and not t.context.get("pending_split_settlement")
    )
    dep_sync = (tasks.sync_dependency_states(project_id, now=ts) if needs_dep_sync
                else {"demoted_to_pending": [], "promoted_to_ready": []})

    # Recompute clean final alignment snapshot if any task state changed
    if promoted or calibrated or dep_sync["demoted_to_pending"] or dep_sync["promoted_to_ready"]:
        report = compute_goal_alignment(catalog, tasks.list_tasks(project_id))

    report["reconciled"] = {
        "promoted_to_done": promoted,
        "calibrated_to_awaiting_acceptance": calibrated,
        "demoted_to_pending": dep_sync["demoted_to_pending"],
        "promoted_to_ready": dep_sync["promoted_to_ready"],
        "annotated": annotated,
        "at": ts,
    }
    return report


# ---------------------------------------------------------------------------
# Project-agnostic Task Track & Goal Catalog Creation Contract (Single Source)
# ---------------------------------------------------------------------------

TASK_TRACK_CHOICES: tuple[str, ...] = ("bug", "roadmap", "chore", "post-gate", "gate")
TASK_TRACK_LABELS: dict[str, str] = {
    "bug": "bug",
    "roadmap": "roadmap",
    "chore": "chore",
    "post-gate": "post-gate",
    "gate": "scope:gate",
}


def _build_task_track_specs(gate_label: str = "scope:gate") -> tuple[dict[str, str], ...]:
    g_lbl = str(gate_label or "").strip() or TASK_TRACK_LABELS["gate"]
    return (
        {
            "track": "bug",
            "label": "bug",
            "role": "maintenance",
            "ui_label": "缺陷修复 (bug · 独立维护，不卡准入)",
            "description": "Non-gate defect fix (shown in 独立维护 · 缺陷修复; does NOT block catalog gate)",
        },
        {
            "track": "roadmap",
            "label": "roadmap",
            "role": "maintenance",
            "ui_label": "演进优化 (roadmap · 独立维护，不卡准入)",
            "description": "Non-gate planned improvement/feature (shown in 独立维护 · 演进优化)",
        },
        {
            "track": "chore",
            "label": "chore",
            "role": "maintenance",
            "ui_label": "日常维护 (chore · 独立维护，不卡准入)",
            "description": "Non-gate maintenance/refactoring/cleanup (shown in 独立维护 · 演进优化)",
        },
        {
            "track": "post-gate",
            "label": "post-gate",
            "role": "excluded",
            "ui_label": "后续事项 (post-gate · 不计入本次准入)",
            "description": "Post-gate follow-up work (excluded from gate scorecard)",
        },
        {
            "track": "gate",
            "label": g_lbl,
            "role": "gate",
            "ui_label": f"准入门禁项 ({g_lbl} · 需绑定验收项)",
            "description": "Catalog gate blocker (bind to a goal_catalog node or link upstream of a bound gate task)",
        },
    )


TASK_TRACK_SPECS: tuple[dict[str, str], ...] = _build_task_track_specs()
NON_GATE_LABEL_MARKERS: tuple[str, ...] = ("post-gate",)
DEFAULT_GATE_SCOPE_LABELS: frozenset[str] = frozenset({"scope:gate", "scope:release"})
MAINTENANCE_FOLLOWUP_LABELS: frozenset[str] = frozenset({"review:followup", "review:out-of-scope"})
MAINTENANCE_BUG_LABELS: frozenset[str] = frozenset({"bug"})
MAINTENANCE_ROADMAP_LABELS: frozenset[str] = frozenset({"roadmap", "chore", "maintenance", "ops:maintenance"})


def _normalize_labels_casefold(labels: Iterable[str] | None) -> set[str]:
    out: set[str] = set()
    for raw in labels or ():
        if isinstance(raw, str) and raw.strip():
            out.add(raw.strip().casefold())
    return out


def has_non_gate_label(
    labels: Iterable[str] | None,
    *,
    extra_non_gate_labels: Iterable[str] = (),
) -> bool:
    extra_set = _normalize_labels_casefold(extra_non_gate_labels)
    for low in _normalize_labels_casefold(labels):
        if (
            low in ("optional-validation", "scope:optional-validation")
            or low in extra_set
            or any(marker in low for marker in NON_GATE_LABEL_MARKERS)
        ):
            return True
    return False


def classify_unbound_task_track(
    labels: Iterable[str] | None,
    *,
    source: str = "",
    gate_scope_labels: Iterable[str] = (),
    non_gate_labels: Iterable[str] = (),
) -> str | None:
    """Classify an unbound task into `'gate_unbound'`, `'followup'`, `'bug'`, `'roadmap'`, or `None` (excluded)."""
    if has_non_gate_label(labels, extra_non_gate_labels=non_gate_labels):
        return None
    lbls = _normalize_labels_casefold(labels)
    eff_gate_scopes = DEFAULT_GATE_SCOPE_LABELS | _normalize_labels_casefold(gate_scope_labels)
    if lbls & eff_gate_scopes:
        return "gate_unbound"
    if (lbls & MAINTENANCE_FOLLOWUP_LABELS) or str(source or "").strip().lower() == "acceptance_proposal":
        return "followup"
    if lbls & MAINTENANCE_BUG_LABELS:
        return "bug"
    if lbls & MAINTENANCE_ROADMAP_LABELS:
        return "roadmap"
    return "gate_unbound"


def has_explicit_task_track(
    labels: Iterable[str] | None,
    *,
    source: str = "",
    gate_scope_labels: Iterable[str] = (),
    non_gate_labels: Iterable[str] = (),
) -> bool:
    """Return True iff the task explicitly declares a track (maintenance, post-gate/excluded, or gate scope)."""
    if has_non_gate_label(labels, extra_non_gate_labels=non_gate_labels):
        return True
    lbls = _normalize_labels_casefold(labels)
    eff_gate_scopes = DEFAULT_GATE_SCOPE_LABELS | _normalize_labels_casefold(gate_scope_labels)
    if lbls & eff_gate_scopes:
        return True
    if (lbls & MAINTENANCE_FOLLOWUP_LABELS) or str(source or "").strip().lower() == "acceptance_proposal":
        return True
    if lbls & (MAINTENANCE_BUG_LABELS | MAINTENANCE_ROADMAP_LABELS):
        return True
    return False


def has_gate_scope_label(
    labels: Iterable[str] | None,
    *,
    gate_scope_labels: Iterable[str] = (),
) -> bool:
    """Return True iff the task carries an explicit catalog gate scope label."""
    lbls = _normalize_labels_casefold(labels)
    eff_gate_scopes = DEFAULT_GATE_SCOPE_LABELS | _normalize_labels_casefold(gate_scope_labels)
    return bool(lbls & eff_gate_scopes)


def catalog_bound_task_ids(catalog: GoalCatalog | None) -> set[str]:
    """Return all task IDs (including `gh-<N>`) explicitly bound to catalog nodes or post_gate_gaps."""
    if catalog is None:
        return set()
    out: set[str] = set()
    for node in catalog.all_nodes():
        out.update(str(t).strip() for t in node.tasks if str(t).strip())
        out.update(f"gh-{num}" for num in node.issues)
    for gap in catalog.post_gate_gaps:
        out.update(str(t).strip() for t in gap.tasks if str(t).strip())
        out.update(f"gh-{num}" for num in gap.issues)
    return out


ACTIVE_ORPHAN_GATE_CHECK_STATES: frozenset[str] = frozenset(
    {"pending", "ready", "claimed", "verifying", "awaiting_acceptance", "escalated"}
)


def is_task_orphaned_gate(
    task: TaskRecord,
    *,
    alignment_entry: dict[str, Any] | None,
    bound_task_ids: set[str] | frozenset[str],
    gate_scope_labels: Iterable[str] = (),
    non_gate_labels: Iterable[str] = (),
) -> bool:
    """Return True iff an active task carries an explicit gate scope label but is detached from Goal Catalog."""
    if task.state not in ACTIVE_ORPHAN_GATE_CHECK_STATES:
        return False
    ctx = task.context if isinstance(task.context, dict) else {}
    labels = ctx.get("labels") or ()
    if has_non_gate_label(labels, extra_non_gate_labels=non_gate_labels):
        return False
    if not has_gate_scope_label(labels, gate_scope_labels=gate_scope_labels):
        return False
    tid = str(task.task_id or "").strip()
    if tid in bound_task_ids:
        return False
    issue_num = ctx.get("issue_number")
    if isinstance(issue_num, int) and not isinstance(issue_num, bool) and f"gh-{issue_num}" in bound_task_ids:
        return False
    if isinstance(alignment_entry, dict):
        if (
            alignment_entry.get("all_bound_ids")
            or alignment_entry.get("unaccepted_items")
            or alignment_entry.get("blocks_goal_tasks")
        ):
            return False
        if str(alignment_entry.get("track") or "").strip().lower() in ("goal", "post_gate"):
            return False
    return True


def resolve_goal_catalog_track_policy(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve declarative Goal Catalog task-track creation policy from project config."""
    cfg = config if isinstance(config, dict) else {}
    gc = cfg.get("goal_catalog")
    enabled = isinstance(gc, dict) and bool(gc)
    gate_scopes = [str(x).strip() for x in (gc.get("gate_scope_labels") or []) if str(x).strip()] if enabled else []
    raw_gate_track = str(gc.get("gate_track_label") or "").strip() if enabled else ""
    gate_track_label = raw_gate_track or (gate_scopes[0] if gate_scopes else TASK_TRACK_LABELS["gate"])
    if (
        raw_gate_track
        and raw_gate_track.casefold() not in {x.casefold() for x in gate_scopes}
        and raw_gate_track.casefold() not in DEFAULT_GATE_SCOPE_LABELS
    ):
        gate_scopes = [raw_gate_track, *gate_scopes]
    non_gate = [str(x).strip() for x in (gc.get("non_gate_labels") or []) if str(x).strip()] if enabled else []
    stage_labels = normalize_stage_labels(gc.get("stage_labels")) if enabled else {}
    track_labels = {**TASK_TRACK_LABELS, "gate": gate_track_label}
    return {
        "enabled": enabled,
        "require_track_label": bool(gc.get("require_track_label", False)) if enabled else False,
        "require_category_label": bool(gc.get("require_category_label", False)) if enabled else False,
        "gate_track_label": gate_track_label,
        "gate_scope_labels": gate_scopes,
        "non_gate_labels": non_gate,
        "stage_labels": stage_labels,
        "track_labels": track_labels,
        "tracks": [dict(spec) for spec in _build_task_track_specs(gate_track_label)],
    }


def resolve_task_track_labels(config: dict[str, Any] | None = None) -> dict[str, str]:
    """Return the effective `{track: canonical_label}` mapping for a project config."""
    return dict(resolve_goal_catalog_track_policy(config)["track_labels"])


def resolve_task_track_label(track: str, config: dict[str, Any] | None = None) -> str | None:
    """Resolve a `--track` choice to its project-specific canonical label, or None if invalid."""
    key = str(track or "").strip().lower()
    return resolve_task_track_labels(config).get(key)
