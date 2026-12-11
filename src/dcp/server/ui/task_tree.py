"""Shared navigation between scorecard goals, terminal tasks and prerequisites."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import quote

from ...pipeline.goal_catalog import build_task_lookup_maps, resolve_catalog_item_bindings
from .common import _clean_display_title, _esc, _local_short_id, _priority_badge, present_task_status


def issue_number(tid: str, task: dict | None) -> int | None:
    num = ((task or {}).get("context") or {}).get("issue_number")
    if isinstance(num, int) and not isinstance(num, bool) and num > 0:
        return num
    if tid.startswith("gh-") and tid[3:].isdigit():
        return int(tid[3:])
    return None


def task_label(task: dict) -> str:
    tid = task["task_id"]
    if tid.startswith("gh-") and tid[3:].isdigit():
        return f"#{tid[3:]}"
    return _local_short_id(task) or tid


def task_link(project: str, task: dict, css_class: str) -> str:
    tid = task["task_id"]
    _, label, badge = present_task_status(task)
    priority, _ = _priority_badge(int(task.get("priority", 100)))
    title = _clean_display_title(task.get("title"), issue_number=issue_number(tid, task), priority_label=priority)
    href = f'/ui/projects/{quote(project, safe="")}?view=tasks&amp;task={quote(tid, safe="")}'
    return (
        f'<a class="{css_class} js-jump-task" href="{href}" data-jump-task-id="{_esc(tid)}">'
        f'<span class="badge {_esc(badge)}">{_esc(label)}</span><code>{_esc(task_label(task))}</code>'
        f'<span class="score-task-title">{_esc(title)}</span><span aria-hidden="true">›</span></a>'
    )


def prerequisite_ids(anchor: str, tasks: dict, dependencies: Callable[[str], Iterable[str]]) -> Iterator[str]:
    seen = {anchor}
    stack = list(dependencies(anchor))
    while stack:
        tid = stack.pop()
        if tid in seen or tid not in tasks:
            continue
        seen.add(tid)
        stack.extend(dependencies(tid))
        if tasks[tid].get("state") != "cancelled":
            yield tid


class GoalNavigation:
    """Index a board snapshot once, including reverse paths through indirect blockers."""

    def __init__(self, catalog: dict | None, tasks: dict[str, dict[str, Any]]):
        self.tasks = tasks
        self.groups: dict[str, str] = {}
        self.goals: dict[str, list[dict]] = {}
        self.anchors: dict[str, dict[str, list[dict]]] = {}
        _, issues = build_task_lookup_maps(list(tasks.values()))
        for group in (catalog or {}).get("groups") or []:
            for node in group.get("nodes") or []:
                if not node.get("id"):
                    continue
                self.groups[node["id"]] = group.get("id") or ""
                if node.get("accepted") or node.get("kind") == "baseline":
                    continue
                for tid, task in resolve_catalog_item_bindings(node.get("issues"), node.get("tasks"), tasks, issues):
                    if task:
                        self.goals.setdefault(tid, []).append(node)

        dependencies: dict[str, set[str]] = {}
        for tid, task in tasks.items():
            deps = dependencies.setdefault(tid, set())
            deps.update(task.get("depends_on") or ())
            alignment = (task.get("context") or {}).get("goal_alignment") or {}
            for item in alignment.get("unaccepted_items") or ():
                goals = self.goals.setdefault(tid, [])
                if all(node.get("id") != item.get("id") for node in goals):
                    goals.append(item)
            for blocked in alignment.get("blocks_goal_tasks") or ():
                dependencies.setdefault(blocked, set()).add(tid)
        for anchor, goals in self.goals.items():
            if tasks[anchor].get("state") == "cancelled":
                continue
            for tid in prerequisite_ids(anchor, tasks, dependencies.__getitem__):
                direct_ids = {node.get("id") for node in self.goals.get(tid, ())}
                indirect = [node for node in goals if node.get("id") not in direct_ids]
                if indirect:
                    self.anchors.setdefault(tid, {})[anchor] = indirect

    def goal_link(self, project: str, item: dict, code: str) -> str:
        nid = str(item.get("id") or "")
        if nid not in self.groups:
            return f'<code class="tid">{_esc(code)}</code>'
        gid = self.groups[nid]
        group = f'&amp;group={quote(gid, safe="")}' if gid else ""
        href = f'/ui/projects/{quote(project, safe="")}?view=scorecard{group}#score-node-{quote(nid, safe="")}'
        return f'<a class="detail-goal-link" href="{href}"><code class="tid">{_esc(code)}</code></a>'

    def tooltip(self, tid: str) -> str:
        paths = []
        for anchor, goals in self.anchors.get(tid, {}).items():
            codes = "、".join(str(n.get("code") or n["id"]) for n in goals)
            paths.append(f"目标 {codes} ← 阻塞 {task_label(self.tasks[anchor])}")
        return "；".join(paths)
