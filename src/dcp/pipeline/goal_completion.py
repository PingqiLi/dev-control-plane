"""Shared completion summary and GitHub intent for tasks accepted by the goal catalog."""

from __future__ import annotations

from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from ..core.projects import ProjectSpec
from ..core.tasks import TaskBoard, TaskRecord
from .github_policy import resolve_github_sync_policy

if TYPE_CHECKING:
    from .goal_catalog import CatalogSnapshot


def catalog_close_enabled(spec: ProjectSpec, preference: bool | None) -> bool:
    policy = resolve_github_sync_policy(spec)
    return policy["enabled"] and (preference if isinstance(preference, bool) else policy["auto_close_on_complete"])


def complete_catalog_task(
    conn: Connection, tasks: TaskBoard, snapshot: CatalogSnapshot, task: TaskRecord, alignment: dict[str, Any],
    preference: bool | None, *, now: float,
) -> None:
    summary = dict(task.context.get("completion_summary") or {})
    summary.pop("awaiting_goal_items", None)
    summary.pop("acceptance_blocker", None)
    tasks.complete_task(
        task.project_id, task.task_id, conn=conn, now=now, actor="goal-catalog-reconcile",
        summary={**summary, "goal_items_accepted": list(alignment["all_bound_codes"]),
                 "catalog_commit": snapshot.catalog.source_commit, "accepted_reconciled_at": now},
        queue_github_close=True if catalog_close_enabled(snapshot.project.spec, preference) else None,
        github_sync_explicit=preference is True,
    )
