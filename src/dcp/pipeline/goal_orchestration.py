"""Read-only goal-driven live orchestration view, end-state gap report, and shadow comparison.

Reuses `TaskBoard`, `typed_dependencies`, `milestone_views`, `goal_catalog`, live `operations`,
`path_leases`, and `coord_endpoints` strictly inside read transactions (zero state mutation).
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from ..core.db import StateDB
from ..core.errors import ValidationError
from ..core.projects import RegisteredProject
from ..core.review_policy import review_post_land_cfg
from ..core.tasks.dag_priority import project_gate_markers, propagate_dag_priorities
from ..core.tasks.fsm import (
    TERMINAL_TASK_STATES,
    get_effective_block_kind,
    get_escalation_kind,
    is_claim_holding_task,
)
from ..core.tasks.models import (
    TaskRecord,
    is_shared_non_exclusive_path,
    paths_overlap,
    remaining_claim_paths,
    resolve_shared_non_exclusive_paths,
)
from ..core.tasks.typed_dependencies import (
    HARD_LINK_KINDS,
    diagnose_goal_graph,
    diagnose_milestone_views,
    effective_dependency_edges,
    evaluate_conditional_link,
    format_goal_diagnostics,
)
from .goal_catalog import compute_goal_alignment, load_project_goal_catalog
from .milestone_views import MilestoneViewSpec, evaluate_task_acceptance_rule, parse_milestone_views


def _split_csv_param(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    out: list[str] = []
    for part in str(raw).split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _read_live_runtime(
    db: StateDB,
    pid: str,
    task_ids: set[str],
    now: float,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[str, list[str]]]:
    """Read active/uncertain operations, live session endpoints, and path leases without writing."""
    ops_by_task: dict[str, dict[str, Any]] = {}
    endpoints: dict[tuple[str, str], dict[str, Any]] = {}
    leases: dict[str, list[str]] = defaultdict(list)

    with db.read() as conn:
        for row in conn.execute(
            "SELECT operation_id, kind, state, aggregate_key, cancel_requested, "
            "json_extract(payload_inline, '$.task_id') AS tid, payload_cas_sha256, updated_at "
            "FROM operations WHERE project_id = ? "
            "AND state IN ('queued', 'running', 'cancel_requested', 'uncertain') "
            "ORDER BY CASE state WHEN 'uncertain' THEN 0 WHEN 'running' THEN 1 "
            "WHEN 'cancel_requested' THEN 2 ELSE 3 END, updated_at DESC",
            (pid,),
        ):
            tid = row["tid"]
            if not tid and row["payload_cas_sha256"]:
                unpacked = db.unpack_json(None, row["payload_cas_sha256"])
                if isinstance(unpacked, Mapping):
                    tid = unpacked.get("task_id")
            if not tid and isinstance(row["aggregate_key"], str) and row["aggregate_key"].startswith("task:"):
                tid = row["aggregate_key"].removeprefix("task:")
            if isinstance(tid, str) and tid in task_ids and tid not in ops_by_task:
                ops_by_task[tid] = {
                    "operation_id": row["operation_id"],
                    "kind": row["kind"],
                    "state": row["state"],
                    "cancel_requested": bool(row["cancel_requested"]),
                }

        has_endpoints = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'coord_endpoints'"
        ).fetchone()
        if has_endpoints:
            for row in conn.execute(
                "SELECT harness, session_id, host_id, model, runtime_state, active_subagents, "
                "waiting_reason, state_updated_at FROM coord_endpoints "
                "WHERE project_id = ? AND expires_at > ?",
                (pid, now),
            ):
                endpoints[(str(row["harness"]).lower(), str(row["session_id"]))] = {
                    "host_id": row["host_id"],
                    "model": row["model"],
                    "runtime_state": row["runtime_state"] or "unknown",
                    "active_subagents": int(row["active_subagents"] or 0),
                    "waiting_reason": row["waiting_reason"],
                    "state_updated_at": row["state_updated_at"],
                }

        for tid, path in conn.execute(
            "SELECT task_id, path_prefix FROM path_leases WHERE project_id = ?", (pid,)
        ):
            leases[str(tid)].append(str(path))

    return ops_by_task, endpoints, leases


def _path_contention_for_ready(
    project: RegisteredProject,
    tasks_by_id: Mapping[str, TaskRecord],
    leases: Mapping[str, Sequence[str]],
    now: float,
) -> dict[str, list[dict[str, Any]]]:
    """Identify exclusive path lease holders blocking ready tasks (empty when parallel_paths=True)."""
    cfg = project.spec.config if isinstance(project.spec.config, dict) else {}
    if isinstance(cfg.get("tasks"), dict) and cfg["tasks"].get("parallel_paths"):
        return {}
    shared_patterns, protected_paths = resolve_shared_non_exclusive_paths(cfg)

    def _shared(path: str) -> bool:
        return is_shared_non_exclusive_path(path, shared_patterns=shared_patterns, protected_paths=protected_paths)

    active_holders: list[tuple[str, str, bool]] = []
    for task in tasks_by_id.values():
        if not is_claim_holding_task(
            task.state, task.context, owner_thread=task.owner_thread, claim_token=task.claim_token
        ):
            continue
        if task.claim_lease_until is not None and task.claim_lease_until <= now:
            continue
        exclusive = {p.rstrip("/") or "." for p in leases.get(task.task_id, ())}
        for path in exclusive.union(remaining_claim_paths(task.owned_paths, task.context)):
            norm = path.rstrip("/") or "."
            active_holders.append((task.task_id, norm, norm not in exclusive and _shared(norm)))

    blocked_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for task in tasks_by_id.values():
        if task.state != "ready" or not task.owned_paths:
            continue
        seen_holders: set[tuple[str, str]] = set()
        for wanted in task.owned_paths:
            norm_w = wanted.rstrip("/") or "."
            req_shared = _shared(norm_w)
            for holder_id, held_path, held_shared in active_holders:
                if holder_id == task.task_id or (req_shared and held_shared):
                    continue
                if paths_overlap(norm_w, held_path) and (holder_id, held_path) not in seen_holders:
                    seen_holders.add((holder_id, held_path))
                    blocked_by[task.task_id].append({"holder_task_id": holder_id, "path": held_path})
    return blocked_by


def _owner_snapshot(
    task: TaskRecord,
    endpoints: Mapping[tuple[str, str], dict[str, Any]],
    now: float,
) -> dict[str, Any]:
    ctx = task.context
    thread = task.owner_thread
    harness = str(ctx.get("last_owner_harness") or "").strip() or None
    lease_until = task.claim_lease_until
    lease_expired = bool(
        thread and lease_until is not None and lease_until <= now
        and task.state in ("claimed", "verifying", "escalated")
    )
    ep = endpoints.get((harness.lower(), thread)) if (thread and harness) else None
    return {
        "owner_thread": thread,
        "last_owner_thread": ctx.get("last_owner_thread"),
        "harness": harness,
        "lease_until": lease_until,
        "lease_expired": lease_expired,
        "session_runtime_state": ep["runtime_state"] if ep else ("unregistered" if thread else None),
        "active_subagents": ep["active_subagents"] if ep else 0,
        "waiting_reason": ep["waiting_reason"] if ep else None,
    }


def _formal_acceptance_holds(
    project: RegisteredProject,
    task: TaskRecord,
    alignment_entry: Mapping[str, Any] | None,
) -> list[str]:
    """Inspect formal acceptance/signoff holds without equating task `done` with business GO."""
    ctx = task.context
    holds: list[str] = []
    if ctx.get("evidence_wait"):
        holds.append("evidence_wait")
    if isinstance(ctx.get("human_signoff_pending"), Mapping) or ctx.get("requires_human_signoff"):
        holds.append("requires_human_signoff")
    rule = evaluate_task_acceptance_rule(project.spec, task)
    if rule.get("requires_human_signoff") and "requires_human_signoff" not in holds:
        holds.append("requires_human_signoff")
    if rule.get("requires_acceptance") and task.state != "done":
        holds.append("acceptance_rule")
    post_cfg = review_post_land_cfg(project.spec.config)
    labels_cf = {str(lbl).strip().casefold() for lbl in (ctx.get("labels") or ()) if isinstance(lbl, str)}
    if task.task_id in (post_cfg.get("manual_acceptance_tasks") or ()) or "acceptance:manual" in labels_cf:
        if task.state != "done":
            holds.append("manual_acceptance")
    unaccepted = list((alignment_entry or {}).get("unaccepted_items") or ())
    if unaccepted:
        holds.append("unaccepted_goal")
    comp = ctx.get("completion_summary")
    if isinstance(comp, Mapping):
        ab = comp.get("acceptance_blocker")
        if isinstance(ab, str) and ab and ab not in holds and task.state == "awaiting_acceptance":
            holds.append(ab)
    return holds


def _analyze_task_item(
    *,
    project: RegisteredProject,
    task: TaskRecord,
    role: str,
    tasks_by_id: Mapping[str, TaskRecord],
    ops_by_task: Mapping[str, dict[str, Any]],
    endpoints: Mapping[tuple[str, str], dict[str, Any]],
    contention: Mapping[str, list[dict[str, Any]]],
    alignment_entry: Mapping[str, Any] | None,
    hard_cycle_ids: set[str],
    now: float,
) -> dict[str, Any]:
    tid = task.task_id
    ctx = task.context
    owner = _owner_snapshot(task, endpoints, now)
    active_op = ops_by_task.get(tid)
    blockers: list[dict[str, Any]] = []
    start_blocked = False
    unsat_acc_ids: list[str] = []
    unsat_cond_ids: list[str] = []

    if project.state != "active" and task.state not in TERMINAL_TASK_STATES:
        blockers.append({"code": "project_paused", "scope": "project", "detail": f"Project '{project.spec.project_id}' is paused"})
        start_blocked = True

    if active_op is not None:
        code = "uncertain_operation" if active_op["state"] == "uncertain" else "active_operation"
        blockers.append({
            "code": code,
            "scope": "operation",
            "operation_id": active_op["operation_id"],
            "detail": f"Operation {active_op['operation_id']} ({active_op['kind']}) is {active_op['state']}",
        })
        start_blocked = True

    if tid in hard_cycle_ids and task.state not in TERMINAL_TASK_STATES:
        blockers.append({"code": "dependency_cycle", "scope": "graph", "detail": f"{tid} participates in a hard dependency cycle"})
        start_blocked = True

    for edge in effective_dependency_edges(task):
        target_id = edge["task_id"]
        kind = edge["kind"]
        target = tasks_by_id.get(target_id)
        t_state = target.state if target is not None else "missing"
        if task.state in TERMINAL_TASK_STATES:
            continue
        if kind == "start":
            if t_state != "done":
                code = "broken_dependency" if t_state in ("missing", "cancelled") else "start_dependency_unsatisfied"
                blockers.append({
                    "code": code,
                    "scope": "start",
                    "blocker_task_id": target_id,
                    "detail": f"Start prerequisite {target_id} is {t_state}",
                })
                start_blocked = True
        elif kind == "acceptance":
            if t_state != "done":
                unsat_acc_ids.append(target_id)
                code = "broken_dependency" if t_state in ("missing", "cancelled") else "acceptance_dependency_unsatisfied"
                blockers.append({
                    "code": code,
                    "scope": "completion",
                    "blocker_task_id": target_id,
                    "detail": f"Acceptance dependency {target_id} is {t_state} (parallel work allowed, gates completion)",
                })
        elif kind == "conditional":
            ev = evaluate_conditional_link(edge, task, target.state if target is not None else None, phase="any")
            if ev["blocking"]:
                gp = ev["gate_phase"]
                unsat_cond_ids.append(target_id)
                blockers.append({
                    "code": f"conditional_{gp}_unsatisfied",
                    "scope": "start" if gp == "start" else ("completion" if gp == "acceptance" else "run"),
                    "blocker_task_id": target_id,
                    "detail": f"Conditional {gp}-phase gate on {target_id} ({t_state}) is active and unsatisfied",
                })
                if gp == "start":
                    start_blocked = True

    if task.state == "blocked":
        bkind = get_effective_block_kind(ctx)
        blockers.append({
            "code": bkind,
            "scope": "lifecycle",
            "detail": str(task.blocked_reason or f"Task is blocked ({bkind})"),
            **({"defer_until": task.defer_until} if task.defer_until else {}),
        })
        start_blocked = True
    elif task.state == "escalated":
        ekind = get_escalation_kind(ctx, escalation_reason=task.escalation_reason)
        blockers.append({
            "code": ekind,
            "scope": "human_decision",
            "detail": str(task.escalation_reason or f"Task escalated ({ekind})"),
            **({"decision_id": ctx.get("decision_id")} if ctx.get("decision_id") else {}),
        })
        start_blocked = True

    formal_holds = _formal_acceptance_holds(project, task, alignment_entry)
    if task.state == "awaiting_acceptance":
        blockers.append({
            "code": "formal_acceptance_pending",
            "scope": "acceptance",
            "holds": formal_holds,
            "detail": f"Awaiting acceptance ({', '.join(formal_holds) if formal_holds else 'review'})",
        })
        start_blocked = True

    if owner["lease_expired"]:
        blockers.append({"code": "lease_expired", "scope": "lease", "detail": f"Claim lease expired for {tid}"})

    for conflict in contention.get(tid, ()):
        blockers.append({
            "code": "path_lease_contention",
            "scope": "lease",
            "blocker_task_id": conflict["holder_task_id"],
            "detail": f"Path '{conflict['path']}' reserved by {conflict['holder_task_id']}",
        })
        start_blocked = True

    parallelizable = bool(task.state == "ready" and not start_blocked)
    next_action = _derive_next_action(
        project=project,
        task=task,
        owner=owner,
        active_op=active_op,
        parallelizable=parallelizable,
        blockers=blockers,
        formal_holds=formal_holds,
        unsat_acc_ids=unsat_acc_ids,
        unsat_cond_ids=unsat_cond_ids,
    )
    return {
        "task_id": tid,
        "title": task.title,
        "state": task.state,
        "priority": task.priority,
        "role": role,
        "non_gating": role == "optional",
        "parallelizable": parallelizable,
        "owner": owner,
        "active_operation": active_op,
        "blocking_reasons": blockers,
        "formal_acceptance_holds": formal_holds,
        "unsatisfied_acceptance_dependencies": unsat_acc_ids,
        "unsatisfied_conditional_dependencies": unsat_cond_ids,
        "next_action": next_action,
    }


def _derive_next_action(
    *,
    project: RegisteredProject,
    task: TaskRecord,
    owner: Mapping[str, Any],
    active_op: Mapping[str, Any] | None,
    parallelizable: bool,
    blockers: Sequence[Mapping[str, Any]],
    formal_holds: Sequence[str],
    unsat_acc_ids: Sequence[str],
    unsat_cond_ids: Sequence[str],
) -> dict[str, Any]:
    tid = task.task_id
    if task.state in TERMINAL_TASK_STATES:
        return {"action": "none", "target_task_id": tid, "summary": f"{tid} is {task.state}"}
    if active_op is not None and active_op["state"] == "uncertain":
        return {
            "action": "reconcile_uncertain_op",
            "target_task_id": tid,
            "operation_id": active_op["operation_id"],
            "summary": f"Verify side effects and resolve uncertain operation {active_op['operation_id']} (never blind retry)",
        }
    if project.state != "active":
        return {
            "action": "resume_project",
            "target_task_id": tid,
            "summary": f"Resume paused project '{project.spec.project_id}' before continuing {tid}",
        }
    if any(b["code"] in ("dependency_cycle", "broken_dependency") and b["scope"] in ("start", "graph") for b in blockers):
        return {
            "action": "repair_dependency_graph",
            "target_task_id": tid,
            "summary": f"Repair broken/cancelled or cyclic hard dependency blocking {tid}",
        }
    if task.state == "escalated":
        action = "await_human_signoff" if "requires_human_signoff" in formal_holds else "resolve_escalation"
        return {"action": action, "target_task_id": tid, "summary": f"Human decision required for escalated task {tid}"}
    if active_op is not None:
        return {
            "action": "wait_active_operation",
            "target_task_id": tid,
            "operation_id": active_op["operation_id"],
            "summary": f"Wait for in-flight {active_op['kind']} operation {active_op['operation_id']} ({active_op['state']})",
        }
    if parallelizable:
        return {"action": "claim_and_start", "target_task_id": tid, "summary": f"Claim and execute {tid} in parallel"}
    if task.state == "ready":
        return {"action": "resolve_path_contention", "target_task_id": tid, "summary": f"Negotiate or wait for path leases blocking {tid}"}
    if task.state in ("claimed", "verifying"):
        if owner["lease_expired"]:
            return {"action": "release_or_reclaim_expired_lease", "target_task_id": tid, "summary": f"Release expired claim lease on {tid} and resume"}
        if owner["session_runtime_state"] == "idle":
            return {"action": "resume_idle_owner", "target_task_id": tid, "summary": f"Owner session {owner['owner_thread']} is idle on active task {tid}; recheck live state and continue"}
        return {"action": "continue_in_progress", "target_task_id": tid, "summary": f"In progress by {owner['owner_thread'] or 'unassigned'}"}
    if task.state == "awaiting_acceptance":
        if unsat_acc_ids or unsat_cond_ids:
            waiting = ", ".join([*unsat_acc_ids, *unsat_cond_ids])
            return {"action": "wait_acceptance_dependencies", "target_task_id": tid, "summary": f"Wait for completion dependencies ({waiting}) before finalizing {tid}"}
        if "requires_human_signoff" in formal_holds or "manual_acceptance" in formal_holds:
            return {"action": "await_human_signoff", "target_task_id": tid, "summary": f"Await formal human signoff for {tid}"}
        if "evidence_wait" in formal_holds:
            return {"action": "await_evidence", "target_task_id": tid, "summary": f"Await post-landing runtime evidence for {tid}"}
        return {"action": "await_formal_acceptance", "target_task_id": tid, "summary": f"Run or complete formal acceptance review for {tid}"}
    if task.state == "blocked":
        if get_effective_block_kind(task.context) == "parked":
            return {"action": "unpark_when_ready", "target_task_id": tid, "summary": f"{tid} is explicitly parked"}
        return {"action": "await_external_blocker", "target_task_id": tid, "summary": f"Clear external blocker on {tid}"}
    return {"action": "await_start_dependencies", "target_task_id": tid, "summary": f"Wait for start prerequisites of {tid}"}


def _build_end_state_gap(
    *,
    project: RegisteredProject,
    hard_items: Sequence[dict[str, Any]],
    optional_items: Sequence[dict[str, Any]],
    tasks_by_id: Mapping[str, TaskRecord],
    alignments: Mapping[str, Mapping[str, Any]],
    catalog_unavailable: bool,
    diag: Mapping[str, Any],
) -> dict[str, Any]:
    closure = diag["closure"]
    subtask_items = [it for it in hard_items if it["role"] != "anchor"]
    hard_total = len(hard_items)
    hard_done = sum(1 for it in hard_items if it["state"] == "done")
    all_hard_done = bool(hard_total > 0 and hard_done == hard_total)
    all_subtasks_done = bool(subtask_items and all(it["state"] == "done" for it in subtask_items))

    open_hard = [it["task_id"] for it in hard_items if it["state"] != "done"]
    awaiting_items = [
        {"task_id": it["task_id"], "holds": it["formal_acceptance_holds"]}
        for it in hard_items
        if it["state"] == "awaiting_acceptance"
    ]
    pending_signoffs = [
        it["task_id"]
        for it in hard_items
        if "requires_human_signoff" in it["formal_acceptance_holds"]
        and (it["state"] != "done" or isinstance(tasks_by_id[it["task_id"]].context.get("human_signoff_pending"), Mapping))
    ]
    unaccepted_goal_items = sorted({
        str(entry.get("code") or entry.get("id"))
        for it in hard_items
        for entry in (alignments.get(it["task_id"], {}).get("unaccepted_items") or ())
        if isinstance(entry, Mapping) and (entry.get("code") or entry.get("id"))
    })
    unsat_acc = [
        {"task_id": it["task_id"], "waiting_on": it["unsatisfied_acceptance_dependencies"]}
        for it in hard_items
        if it["unsatisfied_acceptance_dependencies"]
    ]
    unsat_cond = [
        {"task_id": it["task_id"], "waiting_on": it["unsatisfied_conditional_dependencies"]}
        for it in hard_items
        if it["unsatisfied_conditional_dependencies"]
    ]
    uncertain_ops = [
        {"task_id": it["task_id"], "operation_id": it["active_operation"]["operation_id"]}
        for it in hard_items
        if it["active_operation"] and it["active_operation"]["state"] == "uncertain"
    ]
    hard_id_set = {it["task_id"] for it in hard_items}
    broken_hard = [b for b in diag["broken_dependencies"] if b["severity"] == "high" and b["task_id"] in hard_id_set]
    view_hard_cycles = [c for c in diag["cycles"]["hard_cycles"] if set(c) & hard_id_set]
    high_missing_links = [m for m in diag["missing_links"] if m.get("affects_health")]

    business_go_reasons: list[str] = []
    for cond, code in (
        (project.state != "active", "project_paused"),
        (bool(open_hard), "open_hard_tasks"),
        (bool(awaiting_items), "awaiting_formal_acceptance"),
        (bool(pending_signoffs), "pending_human_signoff"),
        (catalog_unavailable, "goal_catalog_unavailable"),
        (bool(unaccepted_goal_items), "unaccepted_goal_catalog_items"),
        (bool(unsat_acc), "unsatisfied_acceptance_dependencies"),
        (bool(unsat_cond), "unsatisfied_conditional_dependencies"),
        (bool(high_missing_links), "unreachable_contract_references"),
        (bool(broken_hard), "broken_hard_dependencies"),
        (bool(view_hard_cycles), "hard_dependency_cycles"),
        (bool(uncertain_ops), "uncertain_operations"),
        (bool(closure["missing_anchor_ids"]), "missing_anchor_tasks"),
    ):
        if cond:
            business_go_reasons.append(code)

    return {
        "hard_total": hard_total,
        "hard_done": hard_done,
        "subtasks_total": len(subtask_items),
        "subtasks_done": sum(1 for it in subtask_items if it["state"] == "done"),
        "all_subtasks_done": all_subtasks_done,
        "all_hard_tasks_done": all_hard_done,
        "formal_acceptance_ready": bool(all_hard_done and not business_go_reasons),
        "business_go_blocked_reasons": business_go_reasons,
        "open_hard_tasks": open_hard,
        "awaiting_acceptance_tasks": awaiting_items,
        "pending_human_signoffs": pending_signoffs,
        "unaccepted_goal_items": unaccepted_goal_items,
        "unsatisfied_acceptance_dependencies": unsat_acc,
        "unsatisfied_conditional_dependencies": unsat_cond,
        "unreachable_contract_references": high_missing_links,
        "omitted_goal_tasks": diag["omitted_tasks"],
        "assigned_other_milestone_tasks": diag.get("assigned_other_milestone_tasks", []),
        "justified_standalone_tasks": diag["justified_standalone_tasks"],
        "diagnostics_summary": dict(diag["summary"]),
        "optional_open_tasks": [
            {"task_id": it["task_id"], "state": it["state"], "non_gating": True}
            for it in optional_items
            if it["state"] not in TERMINAL_TASK_STATES
        ],
        "uncertain_operations": uncertain_ops,
    }


def _build_shadow_comparison(
    *,
    legacy_ids: list[str],
    hard_ids: list[str],
    optional_ids: list[str],
    tracked_ids: list[str],
    tasks_by_id: Mapping[str, TaskRecord],
    diag: Mapping[str, Any],
) -> dict[str, Any]:
    legacy_set = set(legacy_ids)
    hard_set = set(hard_ids)
    missing_ref_ids = sorted({m["referenced_task_id"] for m in diag["missing_links"] if m.get("affects_health")})
    review_ref_ids = sorted({m["referenced_task_id"] for m in diag["missing_links"] if m.get("severity") == "medium"})
    in_flight_states = {"ready", "claimed", "verifying", "awaiting_acceptance", "blocked", "escalated"}
    return {
        "read_only": True,
        "legacy_depends_on_task_ids": legacy_ids,
        "typed_hard_task_ids": hard_ids,
        "typed_tracked_task_ids": tracked_ids,
        "newly_visible_hard_task_ids": sorted(hard_set - legacy_set),
        "newly_visible_optional_task_ids": sorted(optional_ids),
        "missing_contract_task_ids": missing_ref_ids,
        "review_reference_task_ids": review_ref_ids,
        "diagnostics_summary": dict(diag["summary"]),
        "legacy_in_flight_count": sum(1 for tid in legacy_ids if tid in tasks_by_id and tasks_by_id[tid].state in in_flight_states),
        "typed_hard_in_flight_count": sum(1 for tid in hard_ids if tid in tasks_by_id and tasks_by_id[tid].state in in_flight_states),
        "typed_tracked_in_flight_count": sum(1 for tid in tracked_ids if tid in tasks_by_id and tasks_by_id[tid].state in in_flight_states),
        "with_missing_refs_in_flight_count": sum(
            1 for tid in set(tracked_ids) | set(missing_ref_ids)
            if tid in tasks_by_id and tasks_by_id[tid].state in in_flight_states
        ),
    }


_ACTION_RANK: dict[str, int] = {
    "reconcile_uncertain_op": 0,
    "resume_project": 1,
    "repair_dependency_graph": 2,
    "await_human_signoff": 3,
    "resolve_escalation": 4,
    "release_or_reclaim_expired_lease": 5,
    "resume_idle_owner": 6,
    "claim_and_start": 7,
    "await_formal_acceptance": 8,
    "wait_acceptance_dependencies": 9,
    "await_evidence": 10,
    "resolve_path_contention": 11,
    "wait_active_operation": 12,
    "continue_in_progress": 13,
    "await_external_blocker": 14,
    "await_start_dependencies": 15,
    "unpark_when_ready": 16,
}


def _build_goal_view(
    *,
    project: RegisteredProject,
    view: MilestoneViewSpec,
    tasks_by_id: Mapping[str, TaskRecord],
    ops_by_task: Mapping[str, dict[str, Any]],
    endpoints: Mapping[tuple[str, str], dict[str, Any]],
    contention: Mapping[str, list[dict[str, Any]]],
    alignments: Mapping[str, Mapping[str, Any]],
    catalog_unavailable: bool,
    shadow_compare: bool,
    legacy_board_fallback: bool,
    now: float,
    precomputed_diag: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task_list = list(tasks_by_id.values())
    diag = (
        precomputed_diag
        if precomputed_diag is not None
        else diagnose_goal_graph(
            task_list,
            anchor_ids=view.anchor_tasks,
            include_labels=view.include_labels,
            exclude_labels=view.exclude_labels,
        )
    )
    closure = diag["closure"]
    anchor_set = set(view.anchor_tasks)
    anchor_ids, gate_labels = project_gate_markers(project.spec.config)
    dag_priorities = propagate_dag_priorities(
        task_list,
        gate_task_ids=anchor_ids | anchor_set,
        gate_labels=gate_labels,
    )

    def _eff_prio(tid: str) -> int:
        info = dag_priorities.get(tid)
        return int(info["effective_priority"]) if info else tasks_by_id[tid].priority

    if legacy_board_fallback:
        hard_ids = sorted(tid for tid, t in tasks_by_id.items() if t.state != "cancelled")
        optional_ids: list[str] = []
        label_only_ids: list[str] = []
        tracked_ids = list(hard_ids)
        legacy_ids = list(hard_ids)
    else:
        def _keep(ids: Sequence[str]) -> list[str]:
            if view.include_cancelled:
                return list(ids)
            return [tid for tid in ids if tid in tasks_by_id and tasks_by_id[tid].state != "cancelled"]

        hard_dag = _keep(closure["hard_task_ids"])
        label_only_ids = _keep(closure["label_only_task_ids"])
        hard_ids = sorted(
            set(hard_dag) | set(label_only_ids),
            key=lambda tid: (_eff_prio(tid), tasks_by_id[tid].priority, tid),
        )
        hard_set = set(hard_ids)
        optional_ids = [tid for tid in _keep(closure["optional_task_ids"]) if tid not in hard_set]
        tracked_ids = [*hard_ids, *optional_ids]
        legacy_ids = _keep(closure["legacy_depends_on_ids"])

    hard_cycle_ids = {tid for group in diag["cycles"]["hard_cycles"] for tid in group}
    items = []
    for tid in tracked_ids:
        item = _analyze_task_item(
            project=project,
            task=tasks_by_id[tid],
            role=(
                "anchor" if tid in anchor_set
                else ("optional" if tid in optional_ids else ("label_only" if tid in label_only_ids else "hard"))
            ),
            tasks_by_id=tasks_by_id,
            ops_by_task=ops_by_task,
            endpoints=endpoints,
            contention=contention,
            alignment_entry=alignments.get(tid),
            hard_cycle_ids=hard_cycle_ids,
            now=now,
        )
        pinfo = dag_priorities.get(tid)
        item["effective_priority"] = int(pinfo["effective_priority"]) if pinfo else item["priority"]
        item["priority_inherited_from"] = pinfo.get("priority_inherited_from") if pinfo else None
        item["blocks_gate"] = bool(pinfo.get("blocks_gate")) if pinfo else False
        items.append(item)

    hard_items = [it for it in items if not it["non_gating"]]
    optional_items = [it for it in items if it["non_gating"]]
    parallelizable = sorted(
        [it for it in items if it["parallelizable"]],
        key=lambda it: (it["non_gating"], not it["blocks_gate"], it["effective_priority"], it["priority"], it["task_id"]),
    )
    goal_actions = [
        it["next_action"]
        for it in sorted(
            [it for it in items if it["next_action"]["action"] != "none"],
            key=lambda it: (
                _ACTION_RANK.get(it["next_action"]["action"], 99),
                it["non_gating"],
                not it["blocks_gate"],
                it["effective_priority"],
                it["priority"],
                it["task_id"],
            ),
        )
    ]
    high_missing_links = [m for m in diag["missing_links"] if m.get("affects_health")]
    if high_missing_links:
        goal_actions.insert(0, {
            "action": "link_unreachable_contract_tasks",
            "target_task_ids": sorted({m["referenced_task_id"] for m in high_missing_links}),
            "summary": f"{len(high_missing_links)} contract-referenced task(s) are unreachable from goal anchors",
        })

    out: dict[str, Any] = {
        "id": view.id,
        "name": view.name,
        "description": view.description,
        "default": view.default,
        "legacy_board_fallback": legacy_board_fallback,
        "anchor_tasks": list(view.anchor_tasks),
        "missing_anchor_ids": closure["missing_anchor_ids"],
        "parallelizable_tasks": [
            {
                "task_id": it["task_id"],
                "title": it["title"],
                "priority": it["priority"],
                "effective_priority": it["effective_priority"],
                "priority_inherited_from": it["priority_inherited_from"],
                "blocks_gate": it["blocks_gate"],
                "role": it["role"],
                "non_gating": it["non_gating"],
                "unsatisfied_acceptance_dependencies": it["unsatisfied_acceptance_dependencies"],
            }
            for it in parallelizable
        ],
        "tasks": items,
        "next_actions": goal_actions,
        "end_state_gap": _build_end_state_gap(
            project=project,
            hard_items=hard_items,
            optional_items=optional_items,
            tasks_by_id=tasks_by_id,
            alignments=alignments,
            catalog_unavailable=catalog_unavailable,
            diag=diag,
        ),
        "diagnostics": format_goal_diagnostics(diag),
    }
    if shadow_compare:
        out["shadow_comparison"] = _build_shadow_comparison(
            legacy_ids=legacy_ids,
            hard_ids=hard_ids,
            optional_ids=optional_ids,
            tracked_ids=tracked_ids,
            tasks_by_id=tasks_by_id,
            diag=diag,
        )
    return out


def compute_goal_orchestration(
    db: StateDB,
    project: RegisteredProject,
    tasks: Sequence[TaskRecord],
    *,
    milestone: str | None = None,
    anchors: tuple[str, ...] = (),
    include_labels: tuple[str, ...] = (),
    exclude_labels: tuple[str, ...] = (),
    shadow_compare: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute strictly read-only live goal/milestone orchestration projection."""
    ts = time.time() if now is None else float(now)
    if milestone is not None and (anchors or include_labels or exclude_labels):
        raise ValidationError("milestone cannot be combined with ad-hoc anchor or scope labels")

    tasks_by_id = {t.task_id: t for t in tasks}
    ops_by_task, endpoints, leases = _read_live_runtime(db, project.spec.project_id, set(tasks_by_id), ts)
    contention = _path_contention_for_ready(project, tasks_by_id, leases, ts)

    alignments: dict[str, dict[str, Any]] = {}
    catalog_unavailable = False
    if tasks and "goal_catalog" in project.spec.config:
        try:
            catalog = load_project_goal_catalog(project.spec)
            if catalog is not None:
                alignments = compute_goal_alignment(catalog, tasks)["task_alignment"]
            else:
                catalog_unavailable = True
        except ValidationError:
            catalog_unavailable = True

    configured = parse_milestone_views(project.spec.config)
    legacy_fallback = False
    if anchors or include_labels or exclude_labels:
        selected_views = [
            MilestoneViewSpec(
                id="adhoc",
                name="Ad-hoc Goal Scope",
                anchor_tasks=anchors,
                include_labels=include_labels,
                exclude_labels=exclude_labels,
                default=True,
            )
        ]
    elif milestone is not None:
        matched = [v for v in configured if v.id == milestone.strip()]
        if not matched:
            raise ValidationError(f"unknown milestone view: {milestone!r}")
        selected_views = matched
    elif configured:
        selected_views = configured
    else:
        legacy_fallback = True
        selected_views = [
            MilestoneViewSpec(
                id="board",
                name="Board Overview",
                anchor_tasks=(),
                default=True,
            )
        ]

    precomputed_by_id: dict[str, dict[str, Any]] = {}
    if configured and not (anchors or include_labels or exclude_labels):
        precomputed_by_id = diagnose_milestone_views(list(tasks_by_id.values()), configured)["by_view_id"]

    goals = [
        _build_goal_view(
            project=project,
            view=v,
            tasks_by_id=tasks_by_id,
            ops_by_task=ops_by_task,
            endpoints=endpoints,
            contention=contention,
            alignments=alignments,
            catalog_unavailable=catalog_unavailable,
            shadow_compare=shadow_compare,
            legacy_board_fallback=legacy_fallback,
            now=ts,
            precomputed_diag=precomputed_by_id.get(v.id),
        )
        for v in selected_views
    ]
    default_goal = next((g for g in goals if g["default"]), goals[0] if goals else None)
    return {
        "project_id": project.spec.project_id,
        "project_state": project.state,
        "read_only": True,
        "shadow_compare": bool(shadow_compare),
        "evaluated_at": ts,
        "default_goal_id": default_goal["id"] if default_goal else None,
        "goals": goals,
    }


def query_goal_orchestration(app: Any, pid: str, query: Mapping[str, str]) -> dict[str, Any]:
    """HTTP query adapter for `GET /v1/projects/{pid}/goals/orchestration`."""
    proj = app.projects.get(pid)
    tasks = app.tasks.list_tasks(pid)
    milestone = query.get("milestone")
    if milestone is not None:
        milestone = milestone.strip() or None
    anchors = _split_csv_param(query.get("anchor"))
    include_labels = _split_csv_param(query.get("scope_label") or query.get("include_label"))
    exclude_labels = _split_csv_param(query.get("scope_exclude_label") or query.get("exclude_label"))
    raw_shadow = str(query.get("shadow_compare") or "").strip().lower()
    if raw_shadow not in ("", "0", "1", "true", "false"):
        raise ValidationError("shadow_compare must be true or false")
    shadow = raw_shadow in ("1", "true")
    return compute_goal_orchestration(
        app.db,
        proj,
        tasks,
        milestone=milestone,
        anchors=anchors,
        include_labels=include_labels,
        exclude_labels=exclude_labels,
        shadow_compare=shadow,
    )
