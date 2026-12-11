"""Preview and apply confirmed task state changes against the live acceptance catalog."""

from __future__ import annotations

import time
from collections.abc import Iterable
from math import isfinite
from sqlite3 import Connection
from typing import Any

from ..core import ConflictError, NotFoundError, ProjectRegistry, TaskBoard, ValidationError
from ..core.schema import sha256_json
from ..core.tasks import TaskRecord, _linked_issue_num_for, evaluate_task_completion, has_active_delivery_fence
from ..core.tasks.fsm import CompletionResolver
from ..plugins.protocol import PluginRegistry
from .goal_catalog import (
    CatalogSnapshot, build_task_lookup_maps, catalog_write, compute_goal_alignment, resolve_catalog_item_bindings,
)
from .goal_completion import catalog_close_enabled, complete_catalog_task
from .milestone_views import parse_acceptance_rules


def _validate_versions(versions: Any, ids: Iterable[str] | None = None) -> None:
    if (not isinstance(versions, dict) or (ids is not None and set(versions) != set(ids))
            or any(type(v) not in (float, int) or (isinstance(v, float) and not isfinite(v)) for v in versions.values())):
        raise ValidationError("expected_versions must include a numeric version for every task ID")


def calibrate_confirmed_tasks(
    projects: ProjectRegistry, tasks: TaskBoard, project_id: str, task_ids: list[str],
    expected_versions: dict[str, float],
) -> dict[str, Any]:
    _validate_versions(expected_versions, task_ids)
    calibrated: list[str] = []
    skipped: list[dict[str, str]] = []
    with catalog_write(projects, project_id) as (conn, snapshot):
        records = []
        for tid in task_ids:
            try:
                records.append(tasks.get(project_id, tid, conn=conn))
            except NotFoundError:
                skipped.append({"task_id": tid, "reason": "任务已移除"})

        by_id, by_issue = build_task_lookup_maps(records)
        codes = {t.task_id: [] for t in records}
        if snapshot.catalog:
            for node in snapshot.catalog.unaccepted_nodes():
                for tid, task in resolve_catalog_item_bindings(node.issues, node.tasks, by_id, by_issue):
                    if task is not None:
                        codes[tid].append(node.display_code)

        for task in records:
            tid = task.task_id
            if task.state != "done":
                reason = f"当前状态为 {task.state}"
            elif task.updated_at != expected_versions[tid]:
                reason = "任务版本已变化"
            elif not codes[tid]:
                reason = "已无待补验收项"
            elif task.context.get("pending_split_settlement"):
                reason = "正在结算拆单"
            else:
                try:
                    tasks.return_done_to_acceptance(
                        task, conn=conn, summary={"awaiting_goal_items": codes[tid]},
                        note=f"按能力验收目录校准：代码已合入，待补齐 {', '.join(codes[tid])} 真实运行/验收证据后核销",
                    )
                except ConflictError as exc:
                    reason = str(exc)
                else:
                    calibrated.append(tid)
                    continue
            skipped.append({"task_id": tid, "reason": reason})
    return {
        "configured": snapshot.catalog is not None, "project_id": project_id,
        "reconciled": {"calibrated_to_awaiting_acceptance": calibrated, "skipped": skipped, "promoted_to_done": []},
    }


def _task_detail(task: TaskRecord, reason: str) -> dict[str, Any]:
    return {"task_id": task.task_id, "title": task.title, "updated_at": task.updated_at, "reason": reason}


def _promotion_blocker(
    conn: Connection, tasks: TaskBoard, task: TaskRecord, alignment: dict[str, Any], resolver: CompletionResolver,
) -> str | None:
    decision = evaluate_task_completion(conn, tasks, task.project_id, task.task_id, resolve=resolver)
    if decision.blockers:
        return "、".join(decision.blockers)
    if not set(alignment["all_bound_ids"]).issubset(decision.requirements.bound_ids):
        return "验收项绑定已变化"
    return None


def _completion_group(conn: Connection, tasks: TaskBoard, task: TaskRecord, now: float) -> list[TaskRecord]:
    children = tasks._consolidated_children(conn, task.project_id, task.task_id, task.context)
    return [task] + [child for child in children if not has_active_delivery_fence(child.context, now=now)]


def _project_plan(
    conn: Connection, tasks: TaskBoard, snapshot: CatalogSnapshot, plugins: PluginRegistry, now: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    project = snapshot.project.spec
    records = tasks.list_tasks(project.project_id, conn=conn)
    versions = {t.task_id: t.updated_at for t in records}
    demote, promote, closes = [], [], []
    skipped = {"demote_to_awaiting_acceptance": [], "promote_to_done": []}
    alignments = {}
    if snapshot.catalog:
        alignments = compute_goal_alignment(snapshot.catalog, records)["task_alignment"]
    resolver = snapshot.resolver(plugins)
    auto_accept = parse_acceptance_rules(project.config).auto_accept_when_goal_awarded
    # An umbrella's completion settles its consolidated children in the same transaction.
    settled = set()
    for task in sorted(records, key=lambda t: (bool(t.context.get("consolidated_into")), t.task_id)):
        al = alignments.get(task.task_id)
        if not al or task.task_id in settled:
            continue
        fence = has_active_delivery_fence(task.context, now=now)
        if task.state == "done" and al["unaccepted_items"]:
            codes = [it.get("code") or it["id"] for it in al["unaccepted_items"]]
            hold = "正在结算拆单" if task.context.get("pending_split_settlement") else fence
            if hold:
                skipped["demote_to_awaiting_acceptance"].append(_task_detail(task, hold))
            else:
                demote.append(_task_detail(task, "待补验收项 " + "、".join(codes)))
        elif task.state == "awaiting_acceptance" and al["all_bound_accepted"]:
            hold = fence or ("项目未启用验收后自动完成" if not auto_accept else None)
            hold = hold or _promotion_blocker(conn, tasks, task, al, resolver)
            if hold:
                skipped["promote_to_done"].append(_task_detail(task, hold))
                continue
            close = catalog_close_enabled(project, task.context.get("sync_github_on_complete"))
            for member in _completion_group(conn, tasks, task, now):
                reason = ("验收项已通过 " + "、".join(al["all_bound_codes"]) if member == task
                          else f"随归拢任务 {task.task_id} 完成")
                detail = _task_detail(member, reason)
                if member != task:
                    detail["completed_via"] = task.task_id
                promote.append(detail)
                settled.add(member.task_id)
                issue = _linked_issue_num_for(member.task_id, member.context)
                deferred = (member.context.get("local_edit_drift") or {}).get("pending_issue_create")
                next_generation = int(member.context.get("completion_gen") or 0) + 1
                if close and (issue or deferred) and member.context.get("github_synced_done_gen") != next_generation:
                    closes.append({**detail, "issue_number": issue})
    plan = {
        "project_id": project.project_id, "configured": snapshot.catalog is not None,
        "demote_to_awaiting_acceptance": demote, "promote_to_done": promote,
        "github_close_candidates": closes, "expected_versions": versions, "skipped": skipped,
    }
    source_commit = snapshot.catalog.source_commit if snapshot.catalog else None
    plan["snapshot"] = sha256_json([plan, snapshot.project.to_dict(), snapshot.file_version, source_commit])
    return plan, alignments


def preview_project_calibration(
    projects: ProjectRegistry, tasks: TaskBoard, project_id: str, plugins: PluginRegistry,
) -> dict[str, Any]:
    with tasks.db.read() as conn:
        conn.execute("BEGIN")
        snapshot = CatalogSnapshot.load(projects.get(project_id, conn=conn))
        plan, _ = _project_plan(conn, tasks, snapshot, plugins, time.time())
        return plan


def confirm_project_calibration(
    projects: ProjectRegistry, tasks: TaskBoard, project_id: str, plugins: PluginRegistry, body: dict[str, Any],
) -> dict[str, Any]:
    if body.get("mode") != "full_project" or body.get("confirmed") is not True or not body.get("snapshot"):
        raise ValidationError("全项目双向校准需要明确确认预览快照")
    versions = body.get("expected_versions")
    _validate_versions(versions)
    with catalog_write(projects, project_id) as (conn, snapshot):
        now = time.time()
        plan, alignments = _project_plan(conn, tasks, snapshot, plugins, now)
        if plan["snapshot"] != body["snapshot"] or versions != plan["expected_versions"]:
            raise ConflictError("任务、验收目录或 GitHub 关闭清单已变化，请重新预览")
        result = {direction: {"changed": [], "skipped": skipped} for direction, skipped in plan["skipped"].items()}
        for row in plan["demote_to_awaiting_acceptance"]:
            task = tasks.get(project_id, row["task_id"], conn=conn)
            codes = [it.get("code") or it["id"] for it in alignments[task.task_id]["unaccepted_items"]]
            tasks.return_done_to_acceptance(task, note=row["reason"], summary={"awaiting_goal_items": codes}, conn=conn)
            result["demote_to_awaiting_acceptance"]["changed"].append(row)
        if plan["demote_to_awaiting_acceptance"]:
            tasks._demote_unsatisfied_ready_tasks(conn, project_id, now)

        resolver = snapshot.resolver(plugins)
        promotion = result["promote_to_done"]
        groups = {}
        for row in plan["promote_to_done"]:
            groups.setdefault(row.get("completed_via", row["task_id"]), []).append(row)
        for task_id, rows in groups.items():
            task = tasks.get(project_id, task_id, conn=conn)
            al = alignments[task_id]
            hold = _promotion_blocker(conn, tasks, task, al, resolver)
            if {t.task_id for t in _completion_group(conn, tasks, task, now)} != {row["task_id"] for row in rows}:
                hold = "归拢任务清单已变化"
            if hold:
                promotion["skipped"].extend({**row, "reason": hold} for row in rows)
                continue
            complete_catalog_task(conn, tasks, snapshot, task, al, task.context.get("sync_github_on_complete"), now=now)
            promotion["changed"].extend(rows)
        promoted = {row["task_id"] for row in promotion["changed"]}
        current = projects.get(project_id, conn=conn)
        if not snapshot.matches(current) or (
            snapshot.catalog and snapshot.catalog.source_commit and CatalogSnapshot.load(current) != snapshot
        ):
            raise ConflictError("验收目录已变化，请重新预览")
        return {"project_id": project_id, "reconciled": result,
                "github_close_candidates": [row for row in plan["github_close_candidates"] if row["task_id"] in promoted]}
