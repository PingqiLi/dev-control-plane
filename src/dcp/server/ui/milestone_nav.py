"""Milestone view resolution (auto-advancing past completed defaults) and collapsible switcher UI."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .common import _esc


def is_milestone_view_completed(view: dict[str, Any] | None) -> bool:
    """Return True strictly when a milestone view has tasks, all are done, and no anchors are missing."""
    if not isinstance(view, dict):
        return False
    total = int(view.get("total", 0) or 0)
    done = int(view.get("done", 0) or 0)
    missing_anchors = view.get("missing_anchor_ids") or []
    return total > 0 and done >= total and not missing_anchors


def _configured_default_index(milestone_views: dict[str, Any], views: list[dict[str, Any]]) -> int:
    default_v = milestone_views.get("default_view")
    if isinstance(default_v, dict):
        default_v_id = str(default_v.get("id") or "").strip()
        if default_v_id:
            for idx, v in enumerate(views):
                if str(v.get("id") or "").strip() == default_v_id:
                    return idx
    default_id = str(milestone_views.get("default_view_id") or "").strip()
    if default_id:
        for idx, v in enumerate(views):
            if str(v.get("id") or "").strip() == default_id:
                return idx
    return 0


def resolve_active_milestone_view(
    milestone_views: dict[str, Any] | None,
    selected_milestone: str | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve `(active_view, all_views)` from `progress['milestone_views']` and `?milestone=<id>`.

    Explicit `?milestone=<id>` always wins so completed milestones remain directly inspectable.
    When no valid milestone is explicitly selected and the configured default milestone is already
    completed, automatically advance to the next incomplete milestone in order; fall back to the
    configured default only when every milestone is completed.
    """
    if not isinstance(milestone_views, dict):
        return None, []
    views = [v for v in (milestone_views.get("views") or []) if isinstance(v, dict)]
    if not views:
        default_v = milestone_views.get("default_view")
        if isinstance(default_v, dict):
            return default_v, [default_v]
        return None, []

    wanted = str(selected_milestone or "").strip()
    if wanted:
        for v in views:
            if str(v.get("id") or "").strip() == wanted:
                return v, views

    default_idx = _configured_default_index(milestone_views, views)
    configured_default = views[default_idx]
    if not is_milestone_view_completed(configured_default):
        return configured_default, views

    for candidate in views[default_idx + 1 :] + views[:default_idx]:
        if not is_milestone_view_completed(candidate):
            return candidate, views

    return configured_default, views


def _render_milestone_pill(
    mv_item: dict[str, Any],
    *,
    active_mv_id: str,
    href_builder: Callable[[str], str],
    show_pct: bool,
    completed: bool,
) -> str:
    vid = str(mv_item.get("id") or "").strip()
    vname = str(mv_item.get("name") or vid).strip()
    vpct = float(mv_item.get("completion_pct", 0.0))
    is_cur = vid == active_mv_id
    classes = ["milestone-pill"]
    if completed:
        classes.append("is-completed")
    if is_cur:
        classes.append("is-active")
    pill_href = href_builder(vid)
    check_html = '<span class="milestone-pill-check" aria-hidden="true">✓</span>' if completed else ""
    pct_html = f'<span class="milestone-pill-pct">{vpct:.0f}%</span>' if show_pct else ""
    return (
        f'<a class="{" ".join(classes)}" '
        f'href="{_esc(pill_href)}" data-milestone-id="{_esc(vid)}" '
        f'aria-current="{"true" if is_cur else "false"}" '
        f'data-milestone-completed="{"1" if completed else "0"}">'
        f"{check_html}<span>{_esc(vname)}</span>{pct_html}</a>"
    )


def render_milestone_switcher(
    all_mvs: list[dict[str, Any]],
    *,
    active_mv_id: str,
    href_builder: Callable[[str], str],
    container_tag: str = "nav",
    container_cls: str = "milestone-view-tabs",
    aria_label: str = "切换里程碑视图",
    show_pct: bool = True,
) -> str:
    """Render milestone pills with completed milestones folded into a collapsible `<details>`."""
    if len(all_mvs) <= 1:
        return ""

    incomplete: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for mv in all_mvs:
        if is_milestone_view_completed(mv):
            completed.append(mv)
        else:
            incomplete.append(mv)

    if not incomplete:
        pills = "".join(
            _render_milestone_pill(
                mv,
                active_mv_id=active_mv_id,
                href_builder=href_builder,
                show_pct=show_pct,
                completed=True,
            )
            for mv in completed
        )
        return f'<{container_tag} class="{container_cls}" aria-label="{_esc(aria_label)}">{pills}</{container_tag}>'

    active_pills = "".join(
        _render_milestone_pill(
            mv,
            active_mv_id=active_mv_id,
            href_builder=href_builder,
            show_pct=show_pct,
            completed=False,
        )
        for mv in incomplete
    )

    completed_html = ""
    if completed:
        completed_ids = {str(mv.get("id") or "").strip() for mv in completed}
        has_active_completed = bool(active_mv_id) and active_mv_id in completed_ids
        open_attr = " open" if has_active_completed else ""
        group_cls = "milestone-completed-group has-active" if has_active_completed else "milestone-completed-group"
        completed_pills = "".join(
            _render_milestone_pill(
                mv,
                active_mv_id=active_mv_id,
                href_builder=href_builder,
                show_pct=show_pct,
                completed=True,
            )
            for mv in completed
        )
        completed_html = (
            f'<details class="{group_cls}" data-completed-count="{len(completed)}"{open_attr}>'
            f'<summary class="milestone-completed-toggle" title="展开或收起已完成的里程碑">'
            f'已完成 <span class="milestone-completed-count">{len(completed)}</span>'
            f"</summary>"
            f'<div class="milestone-completed-list">{completed_pills}</div>'
            f"</details>"
        )

    return (
        f'<{container_tag} class="{container_cls}" aria-label="{_esc(aria_label)}">'
        f"{active_pills}{completed_html}</{container_tag}>"
    )
