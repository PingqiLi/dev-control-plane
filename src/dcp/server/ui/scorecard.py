"""Goal scorecard, acceptance records, completion summary, and progress panel views."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from urllib.parse import quote

from ...pipeline.goal_catalog import (
    build_task_lookup_maps,
    classify_unbound_task_track,
    has_non_gate_label,
    merge_stage_labels,
    resolve_catalog_item_bindings,
    resolve_goal_catalog_track_policy,
)
from .goal_views import compute_goal_catalog_closure, render_no_goal_inventory_panel
from .task_tree import issue_number, prerequisite_ids, task_link
from .common import (
    present_task_status,
    _clean_display_title,
    _clean_inline_markdown,
    _esc,
    _local_short_id,
    _post_gate_stage_badge,
    _priority_badge,
    _render_single_id,
    _truncate_text,
)


_LANDED_TASK_STATES = frozenset({"done", "awaiting_acceptance", "signoff_awaiting"})
_ACTIVE_UNBOUND_CHECK_STATES = frozenset(
    {"ready", "claimed", "verifying", "pending", "awaiting_acceptance", "escalated"}
)
_MAINTENANCE_KIND_ORDER = ("bug", "followup", "roadmap")
_MAINTENANCE_KIND_META: dict[str, tuple[str, str]] = {
    "bug": ("缺陷修复", "maint-kind-bug"),
    "followup": ("复审跟进", "maint-kind-followup"),
    "roadmap": ("演进优化", "maint-kind-roadmap"),
}


@dataclass(frozen=True)
class _NodeTaskStats:
    task_ids: tuple[str, ...]
    landed_linked: int
    unfinished_linked: int
    active_linked: int = 0
    ready_linked: int = 0
    waiting_linked: int = 0

    @property
    def total_linked(self) -> int:
        return len(self.task_ids)


def _effective_task_state(task: dict[str, Any]) -> str:
    st = str(task.get("state") or "")
    if st == "escalated" and isinstance((task.get("context") or {}).get("human_signoff_pending"), dict):
        return "signoff_awaiting"
    return st


def _task_labels_casefold(task: dict[str, Any]) -> set[str]:
    ctx = task.get("context") or {}
    out: set[str] = set()
    for raw_lbl in list(task.get("labels") or ()) + list(ctx.get("labels") or ()):
        if isinstance(raw_lbl, str) and raw_lbl.strip():
            out.add(raw_lbl.strip().casefold())
    return out


def _has_non_gate_label(
    task: dict[str, Any],
    *,
    extra_non_gate_labels: tuple[str, ...] | list[str] | set[str] = (),
) -> bool:
    return has_non_gate_label(
        _task_labels_casefold(task),
        extra_non_gate_labels=extra_non_gate_labels,
    )


def _classify_unbound_active_task(
    task: dict[str, Any],
    *,
    gate_scope_labels: tuple[str, ...] | list[str] | set[str] = (),
    non_gate_labels: tuple[str, ...] | list[str] | set[str] = (),
) -> str | None:
    """Classify an unbound active task into `'gate_unbound'`, `'followup'`, `'bug'`, `'roadmap'`, or `None` (excluded)."""
    ctx = task.get("context") or {}
    return classify_unbound_task_track(
        _task_labels_casefold(task),
        source=str(ctx.get("source") or ""),
        gate_scope_labels=gate_scope_labels,
        non_gate_labels=non_gate_labels,
    )


def _compute_goal_task_visibility(
    goal_cat: dict[str, Any],
    tasks: list[dict[str, Any]],
    tasks_by_id: dict[str, dict[str, Any]],
    tasks_by_issue_num: dict[int, Any],
    *,
    gate_scope_labels: tuple[str, ...] | list[str] | set[str] = (),
    non_gate_labels: tuple[str, ...] | list[str] | set[str] = (),
    maintenance_tasks_out: list[tuple[str, dict[str, Any]]] | None = None,
) -> tuple[
    dict[str, int],
    dict[str, list[str]],
    dict[str, _NodeTaskStats],
    int,
    list[dict[str, Any]],
]:
    """Compute per-node bound states, linked task completion stats, and unbound active tasks."""
    node_weights: dict[str, int] = {}
    node_bound_states: dict[str, list[str]] = {}
    node_seen_tids: dict[str, set[str]] = {}
    node_board_tasks: dict[str, dict[str, str]] = {}
    code_to_unaccepted_nid: dict[str, str] = {}
    catalog_bound_tids: set[str] = set()
    catalog_bound_issues: set[int] = set()
    catalog_has_nodes = False

    def _collect_item_bound_refs(item: dict[str, Any]) -> list[tuple[str, Any | None]]:
        raw_issues = item.get("issues") or ()
        raw_tasks = item.get("tasks") or ()
        for raw_num in raw_issues:
            if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num > 0:
                catalog_bound_issues.add(raw_num)
                catalog_bound_tids.add(f"gh-{raw_num}")
        for raw_tid in raw_tasks:
            tid_s = str(raw_tid or "").strip()
            if tid_s:
                catalog_bound_tids.add(tid_s)
        bindings = resolve_catalog_item_bindings(
            raw_issues,
            raw_tasks,
            tasks_by_id,
            tasks_by_issue_num,
        )
        for binding_key, bt in bindings:
            if binding_key:
                catalog_bound_tids.add(str(binding_key))
            if bt is not None:
                bt_tid = str(bt.get("task_id") or "").strip()
                if bt_tid:
                    catalog_bound_tids.add(bt_tid)
        return bindings

    for grp in goal_cat.get("groups") or []:
        for node in grp.get("nodes") or []:
            catalog_has_nodes = True
            bindings = _collect_item_bound_refs(node)
            if node.get("kind") == "baseline" or node.get("accepted"):
                continue
            nid = str(node.get("id") or "")
            if not nid:
                continue
            node_weights[nid] = int(node.get("remaining_weight", 0))
            ncode = str(node.get("code") or "").strip()
            if ncode:
                code_to_unaccepted_nid.setdefault(ncode, nid)
            seen_for_node = node_seen_tids.setdefault(nid, set())
            board_for_node = node_board_tasks.setdefault(nid, {})
            for binding_key, bt in bindings:
                if bt is None:
                    node_bound_states.setdefault(nid, []).append("missing_on_board")
                    continue
                bt_tid = str(bt.get("task_id") or binding_key)
                if bt_tid in seen_for_node:
                    continue
                seen_for_node.add(bt_tid)
                eff_st = _effective_task_state(bt)
                node_bound_states.setdefault(nid, []).append(eff_st)
                if eff_st != "cancelled":
                    board_for_node[bt_tid] = eff_st

    for gap in goal_cat.get("post_gate_gaps") or []:
        if isinstance(gap, dict):
            _collect_item_bound_refs(gap)

    # Supplement task-level bindings ONLY for currently unaccepted catalog nodes (never resurrect accepted nodes!).
    for t in tasks:
        bt_tid = str(t.get("task_id") or "")
        eff_st = _effective_task_state(t)
        t_ctx = t.get("context") or {}
        al = t_ctx.get("goal_alignment")
        if isinstance(al, dict):
            for it in al.get("unaccepted_items") or []:
                if not isinstance(it, dict):
                    continue
                raw_nid = str(it.get("id") or "").strip()
                raw_code = str(it.get("code") or "").strip()
                nid = raw_nid
                if catalog_has_nodes:
                    if nid not in node_weights:
                        nid = code_to_unaccepted_nid.get(raw_code, "")
                        if not nid or nid not in node_weights:
                            continue  # Already accepted or retired in live catalog
                else:
                    if not nid:
                        continue
                    node_weights.setdefault(nid, int(it.get("remaining_weight", 0)))
                seen_for_node = node_seen_tids.setdefault(nid, set())
                if bt_tid in seen_for_node:
                    continue
                seen_for_node.add(bt_tid)
                node_bound_states.setdefault(nid, []).append(eff_st)
                if eff_st != "cancelled":
                    node_board_tasks.setdefault(nid, {})[bt_tid] = eff_st

    node_task_stats: dict[str, _NodeTaskStats] = {}
    unfinished_tids_all: set[str] = set()
    for nid, task_states in node_board_tasks.items():
        if not task_states:
            continue
        total_linked = len(task_states)
        landed_linked = 0
        active_linked = 0
        ready_linked = 0
        waiting_linked = 0
        for tid_k, eff_st in task_states.items():
            if eff_st in _LANDED_TASK_STATES:
                landed_linked += 1
            else:
                unfinished_tids_all.add(tid_k)
                if eff_st in ("claimed", "verifying"):
                    active_linked += 1
                elif eff_st == "ready":
                    ready_linked += 1
                else:
                    waiting_linked += 1
        node_task_stats[nid] = _NodeTaskStats(
            task_ids=tuple(task_states),
            landed_linked=landed_linked,
            unfinished_linked=total_linked - landed_linked,
            active_linked=active_linked,
            ready_linked=ready_linked,
            waiting_linked=waiting_linked,
        )

    unbound_active_tasks: list[dict[str, Any]] = []
    for t in tasks:
        st = str(t.get("state") or "")
        if st not in _ACTIVE_UNBOUND_CHECK_STATES:
            continue
        tid = str(t.get("task_id") or "").strip()
        t_ctx = t.get("context") or {}
        if tid in catalog_bound_tids:
            continue
        issue_num = t_ctx.get("issue_number")
        if isinstance(issue_num, int) and not isinstance(issue_num, bool) and issue_num in catalog_bound_issues:
            continue
        if tid.startswith("gh-") and tid[3:].isdigit() and int(tid[3:]) in catalog_bound_issues:
            continue
        al = t_ctx.get("goal_alignment")
        if isinstance(al, dict):
            if al.get("all_bound_ids") or al.get("unaccepted_items") or al.get("blocks_goal_tasks"):
                continue
            if str(al.get("track") or "").strip().lower() in ("goal", "post_gate"):
                continue
        track_kind = _classify_unbound_active_task(
            t,
            gate_scope_labels=gate_scope_labels,
            non_gate_labels=non_gate_labels,
        )
        if track_kind is None:
            continue
        if track_kind == "gate_unbound":
            unbound_active_tasks.append(t)
        elif maintenance_tasks_out is not None:
            maintenance_tasks_out.append((track_kind, t))

    unbound_active_tasks.sort(key=lambda t: (int(t.get("priority", 100)), str(t.get("task_id") or "")))
    if maintenance_tasks_out is not None:
        maintenance_tasks_out.sort(key=lambda pair: (int(pair[1].get("priority", 100)), str(pair[1].get("task_id") or "")))
    return node_weights, node_bound_states, node_task_stats, len(unfinished_tids_all), unbound_active_tasks


def _render_node_task_progress(stats: _NodeTaskStats | None) -> str:
    if stats is None or stats.total_linked <= 0:
        return ""
    detail_bits: list[str] = []
    if stats.landed_linked > 0:
        detail_bits.append(f"已合入 {stats.landed_linked}")
    if stats.active_linked > 0:
        detail_bits.append(f"进行中 {stats.active_linked}")
    if stats.ready_linked > 0:
        detail_bits.append(f"待开发 {stats.ready_linked}")
    if stats.waiting_linked > 0:
        detail_bits.append(f"等待/阻塞 {stats.waiting_linked}")
    tip = " · ".join(detail_bits)
    if stats.unfinished_linked > 0:
        pill_cls = "badge st-progress score-task-pill score-task-unfinished"
        pill_txt = f"关联任务 {stats.landed_linked}/{stats.total_linked}（未完 {stats.unfinished_linked}）"
        breakdown = f'<span class="score-task-breakdown">{_esc(tip)}</span>' if detail_bits else ""
    else:
        pill_cls = "badge st-progress score-task-pill score-task-landed"
        pill_txt = f"关联任务 {stats.landed_linked}/{stats.total_linked}"
        breakdown = '<span class="score-task-breakdown">均已合入，待验收</span>'
    return (
        f'<div class="score-task-meta">'
        f'<span class="{pill_cls}" title="{_esc(tip)}">{pill_txt}</span>'
        f"{breakdown}"
        f"</div>"
    )


def _render_unbound_active_strip(
    unbound_tasks: list[dict[str, Any]],
    *,
    bucket_by_tid: dict[str, tuple[str, str, str]] | None = None,
) -> str:
    if not unbound_tasks:
        return ""
    chips: list[str] = []
    rows: list[str] = []
    for idx, t in enumerate(unbound_tasks):
        tid = str(t.get("task_id") or "").strip()
        disp_id = _local_short_id(t) or tid
        ctx = t.get("context") or {}
        issue = ctx.get("issue_number")
        prio_lbl, _ = _priority_badge(int(t.get("priority", 100)))
        clean_title = _clean_display_title(t.get("title") or "", issue_number=issue, priority_label=prio_lbl)
        if bucket_by_tid and tid in bucket_by_tid:
            _, st_lbl, st_cls = bucket_by_tid[tid]
        else:
            _, st_lbl, st_cls = present_task_status(t)
        if idx < 4:
            chips.append(
                f'<button type="button" class="unbound-id-chip js-jump-task" '
                f'data-jump-task-id="{_esc(tid)}" title="{_esc(disp_id)} · {_esc(clean_title)}">'
                f"{_esc(disp_id)}</button>"
            )
        rows.append(
            f'<li class="unbound-task-row">'
            f'<button type="button" class="unbound-task-link js-jump-task" data-jump-task-id="{_esc(tid)}">'
            f'<span class="unbound-task-id">{_esc(disp_id)}</span>'
            f'<span class="unbound-task-title">{_esc(clean_title)}</span>'
            f"</button>"
            f'<span class="badge {_esc(st_cls)}">{_esc(st_lbl)}</span>'
            f"</li>"
        )
    more_html = (
        f'<span class="unbound-more-chip">+{len(unbound_tasks) - 4}</span>'
        if len(unbound_tasks) > 4
        else ""
    )
    return (
        f'<details class="unbound-tasks-strip" role="status">'
        f'<summary class="unbound-strip-summary">'
        f'<div class="unbound-strip-left">'
        f'<span class="badge st-unbound">未绑定提醒</span>'
        f'<span class="unbound-strip-label">另有 {len(unbound_tasks)} 项活跃任务未绑定验收项</span>'
        f'<span class="unbound-chip-row">{"".join(chips)}{more_html}</span>'
        f"</div>"
        f'<span class="unbound-toggle-hint">清单</span>'
        f"</summary>"
        f'<ul class="unbound-task-list">{"".join(rows)}</ul>'
        f"</details>"
    )


def _render_non_gate_maintenance_strip(
    maintenance_tasks: list[tuple[str, dict[str, Any]]],
    *,
    bucket_by_tid: dict[str, tuple[str, str, str]] | None = None,
) -> str:
    """Render a calm neutral collapsible summary for non-gate active tasks (bugs, review followups, roadmap)."""
    if not maintenance_tasks:
        return ""
    counts: dict[str, int] = {}
    rows: list[str] = []
    for kind, t in maintenance_tasks:
        counts[kind] = counts.get(kind, 0) + 1
        tid = str(t.get("task_id") or "").strip()
        disp_id = _local_short_id(t) or tid
        ctx = t.get("context") or {}
        issue = ctx.get("issue_number")
        prio_lbl, _ = _priority_badge(int(t.get("priority", 100)))
        clean_title = _clean_display_title(t.get("title") or "", issue_number=issue, priority_label=prio_lbl)
        kind_lbl, kind_cls = _MAINTENANCE_KIND_META.get(kind, ("维护", "maint-kind-roadmap"))
        if bucket_by_tid and tid in bucket_by_tid:
            _, st_lbl, st_cls = bucket_by_tid[tid]
        else:
            _, st_lbl, st_cls = present_task_status(t)
        rows.append(
            f'<li class="maint-task-row">'
            f'<button type="button" class="unbound-task-link js-jump-task" data-jump-task-id="{_esc(tid)}">'
            f'<span class="maint-task-id">{_esc(disp_id)}</span>'
            f'<span class="unbound-task-title">{_esc(clean_title)}</span>'
            f"</button>"
            f'<span class="maint-row-badges">'
            f'<span class="maint-kind-pill {_esc(kind_cls)}">{_esc(kind_lbl)}</span>'
            f'<span class="badge {_esc(st_cls)}">{_esc(st_lbl)}</span>'
            f"</span>"
            f"</li>"
        )
    summary_chips: list[str] = []
    for k in _MAINTENANCE_KIND_ORDER:
        cnt = counts.get(k, 0)
        if cnt <= 0:
            continue
        lbl, cls = _MAINTENANCE_KIND_META[k]
        summary_chips.append(f'<span class="maint-kind-chip {_esc(cls)}">{_esc(lbl)} {cnt}</span>')
    return (
        f'<details class="maintenance-tasks-strip">'
        f'<summary class="maint-strip-summary">'
        f'<div class="unbound-strip-left">'
        f'<span class="badge st-maint">独立维护</span>'
        f'<span class="maint-strip-label">另有 {len(maintenance_tasks)} 项非门禁活跃任务</span>'
        f'<span class="unbound-chip-row">{"".join(summary_chips)}</span>'
        f"</div>"
        f'<span class="maint-toggle-hint">清单</span>'
        f"</summary>"
        f'<ul class="maint-task-list">{"".join(rows)}</ul>'
        f"</details>"
    )


def _format_completion_summary_for_display(
    summary: Any,
    code_map: dict[str, str],
    *,
    goal_al: dict[str, Any] | None = None,
    task_state: str = "",
) -> Any:
    """Return a display-safe copy of completion_summary with catalog node IDs mapped to semantic codes."""
    if not isinstance(summary, dict):
        return summary

    def _map_list(vals: Any) -> Any:
        if not isinstance(vals, list):
            return vals
        out: list[Any] = []
        for v in vals:
            if isinstance(v, str):
                mapped = code_map.get(v, v)
                if mapped not in out:
                    out.append(mapped)
            else:
                out.append(v)
        return out

    disp = dict(summary)
    valid_codes = set(code_map.values())
    al = goal_al if isinstance(goal_al, dict) else None
    if al is not None:
        live_unacc = [
            str(it.get("code") or code_map.get(str(it.get("id") or ""), str(it.get("id") or "")))
            for it in (al.get("unaccepted_items") or [])
            if isinstance(it, dict) and (it.get("code") or it.get("id"))
        ]
        live_bound = [str(c) for c in (al.get("all_bound_codes") or []) if str(c).strip()]
        if task_state == "done" and al.get("all_bound_accepted") and live_bound:
            disp.pop("awaiting_goal_items", None)
            mapped_acc = _map_list(disp.get("goal_items_accepted"))
            if not isinstance(mapped_acc, list) or (valid_codes and any(str(c) not in valid_codes for c in mapped_acc)):
                disp["goal_items_accepted"] = live_bound
            else:
                disp["goal_items_accepted"] = mapped_acc
        else:
            if "awaiting_goal_items" in disp:
                disp["awaiting_goal_items"] = live_unacc
            if "goal_items_accepted" in disp and code_map:
                disp["goal_items_accepted"] = _map_list(disp["goal_items_accepted"])
    elif code_map:
        if "awaiting_goal_items" in disp:
            disp["awaiting_goal_items"] = _map_list(disp["awaiting_goal_items"])
        if "goal_items_accepted" in disp:
            disp["goal_items_accepted"] = _map_list(disp["goal_items_accepted"])

    award = disp.get("award")
    if isinstance(award, dict) and code_map:
        award_disp = dict(award)
        if "node_ids" in award_disp:
            award_disp["node_ids"] = _map_list(award_disp["node_ids"])
        if "already_accepted_ids" in award_disp:
            award_disp["already_accepted_ids"] = _map_list(award_disp["already_accepted_ids"])
        disp["award"] = award_disp
    return disp


def _render_acceptance_records(
    project_id: str,
    drifts: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    *,
    section_id: str,
) -> str:
    if not drifts:
        return ""
    tasks_by_id = {t["task_id"]: t for t in tasks}
    rows = []
    notes = []
    for drift in drifts:
        if drift.get("kind") != "premature_done":
            notes.append(f'<li>{_esc(drift.get("message"))}</li>')
            continue
        tid = str(drift["task_id"])
        task = tasks_by_id.get(tid, {"task_id": tid})
        issue = (task.get("context") or {}).get("issue_number")
        priority, _ = _priority_badge(int(task.get("priority", 100)))
        title = _clean_display_title(
            drift.get("title") or task.get("title") or "", issue_number=issue, priority_label=priority
        )
        items = "".join(f'<code>{_esc(item)}</code>' for item in drift.get("goal_items") or [])
        rows.append(
            f'<li class="acceptance-row" data-task-id="{_esc(tid)}" data-version="{_esc(task.get("updated_at"))}">{_render_single_id(task)}'
            f'<strong>{_esc(title)}</strong><span class="acceptance-items">{items}</span></li>'
        )

    action = ""
    task_list = ""
    if rows:
        action = (
            f'<button type="button" class="btn btn-primary btn-sm js-reconcile-goal" '
            f'data-project="{_esc(project_id)}">将 {len(rows)} 个任务改为待验收</button>'
        )
        task_list = (
            '<p class="acceptance-note">这些任务已标为完成，关联的验收项仍缺少通过记录。'
            '如果已经验收，请补录证据。</p>'
            f'<ul class="acceptance-rows">{"".join(rows)}</ul>'
        )
    detail = ""
    if notes:
        open_attr = "" if rows else " open"
        detail = (
            f'<details class="acceptance-notes"{open_attr}><summary>查看验收项提醒（{len(notes)}）</summary>'
            f'<ul class="ac-list">{"".join(notes)}</ul></details>'
        )
    return (
        f'<section class="card acceptance-records" id="{_esc(section_id)}" aria-label="验收记录待核对">'
        '<div class="section-head"><h2>验收记录待核对</h2>'
        f'{action}</div>{task_list}{detail}</section>'
    )


def _scorecard_prerequisites(project: str, anchor: dict, anchor_ids: set[str], tasks: dict) -> str:
    pending, done = [], []
    for tid in prerequisite_ids(anchor["task_id"], tasks, lambda tid: tasks[tid].get("depends_on") or ()):
        if tid not in anchor_ids:
            task = tasks[tid]
            (done if task.get("state") == "done" else pending).append(task)
    total = len(pending) + len(done)
    if not total:
        return ""
    active = {"awaiting_acceptance", "claimed", "verifying", "escalated"}
    pending.sort(key=lambda t: (t.get("state") not in active, t.get("priority", 100), t["task_id"]))
    done.sort(key=lambda t: t["task_id"])

    def rows(tasks):
        return '<ul class="score-l2-list">' + "".join(
            f'<li>{task_link(project, t, "score-l2-link")}</li>' for t in tasks
        ) + "</ul>"

    status = f"仅剩 {len(pending)} 项" if pending else "全部就绪"
    parts = [f'<div class="score-l2-header">前置子任务 {len(done)}/{total} 已完成 · {status}</div>']
    if pending:
        parts.append(rows(pending[:5]))
    if len(pending) > 5:
        parts.append(f'<details><summary>另有 {len(pending)-5} 项未完成前置</summary>{rows(pending[5:])}</details>')
    if done:
        parts.append(f'<details class="score-l2-done-fold"><summary>查看 {len(done)} 项已完成前置</summary>{rows(done)}</details>')
    return f'<div class="score-l2-box">{"".join(parts)}</div>'


def _scorecard_issue_links(
    item: dict, repo: str, tasks_by_id: dict | None = None, *,
    project: str, tasks_by_issue_num: dict | None = None, pending: bool = False, active_ids: tuple[str, ...] | None = None,
) -> str:
    tasks = tasks_by_id or {}
    if tasks_by_issue_num is None:
        _, tasks_by_issue_num = build_task_lookup_maps(list(tasks.values()))
    bindings = resolve_catalog_item_bindings(item.get("issues"), item.get("tasks"), tasks, tasks_by_issue_num)
    if active_ids is None:
        active_ids = tuple(tid for tid, task in bindings if task and task.get("state") != "cancelled")
    anchors = set(active_ids)
    references = [(tid, task) for tid, task in bindings if tid not in anchors]
    bindings = [(tid, tasks[tid]) for tid in active_ids] + references
    if not bindings:
        return ""
    rows = []
    for tid, task in bindings:
        num = issue_number(tid, task)
        link = ""
        if task:
            link = task_link(project, task, "score-task-link")
        elif not (num and repo):
            link = f'<span>{_esc(f"#{num}" if num else tid)}</span>'
        if num and repo:
            label = f"在 GitHub 打开 #{num}"
            link += (
                f'<a class="score-gh-ext" href="https://github.com/{_esc(repo)}/issues/{num}" '
                f'target="_blank" rel="noopener" title="{label}" aria-label="{label}">↗ #{num}</a>'
            )
        if tid not in anchors:
            rows.append(f'<div class="score-reference muted">参考 · {link}</div>')
            continue
        rows.append(f'<div class="score-l1-row">{link}</div>')
        if pending:
            rows.append(_scorecard_prerequisites(project, task, anchors, tasks))
    heading = '<div class="score-l1-header">终局交付任务 · L1</div>' if pending else ""
    return f'<div class="score-task-tree">{heading}{"".join(rows)}</div>'


def _scorecard_section(title: str, meta: str, body: str, *, opened: bool = False) -> str:
    return (
        f'<details class="score-section"{" open" if opened else ""}>'
        f'<summary><span>{_esc(title)}</span><span class="score-meta">{_esc(meta)}</span></summary>'
        f'{body}</details>'
    )


def is_scored_goal_catalog(config: dict[str, Any] | None) -> bool:
    """Return False when weighted scoring is disabled (progress_mode='tasks' or scoring=False)."""
    cfg = config if isinstance(config, dict) else {}
    gc = cfg.get("goal_catalog") if isinstance(cfg.get("goal_catalog"), dict) else {}
    if gc.get("scoring") is False:
        return False
    return str(gc.get("progress_mode") or "weight").strip().lower() != "tasks"


def _group_node_counts(group: dict[str, Any]) -> tuple[int, int]:
    nodes = [n for n in (group.get("nodes") or []) if isinstance(n, dict) and n.get("kind") != "baseline"]
    if not nodes:
        nodes = [n for n in (group.get("nodes") or []) if isinstance(n, dict)]
    accepted = sum(
        1 for n in nodes
        if n.get("kind") == "baseline" or n.get("accepted")
        or (int(n.get("weight", 0)) > 0 and int(n.get("earned", 0)) >= int(n.get("weight", 0)))
    )
    return accepted, len(nodes)


def _scorecard_node(
    node: dict[str, Any],
    *,
    project: str,
    repo: str,
    signoff: set[str],
    group_url: str = "",
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    tasks_by_issue_num: dict | None = None,
    node_task_stats: dict[str, _NodeTaskStats] | None = None,
    scored: bool = True,
) -> str:
    nid = str(node.get("id") or "")
    code = _esc(node.get("code") or nid)
    remaining = int(node.get("remaining_weight", 0))
    pending = node.get("kind") != "baseline" and not node.get("accepted")
    outcome = _clean_inline_markdown(str(node.get("outcome") or ""))
    action = ""
    signoff_tag = ""
    task_progress_html = ""
    anchor = f'score-node-{nid}'
    ident = f'<code>{code}</code>'
    row_id = f' id="{_esc(anchor)}" tabindex="-1"'
    if group_url:
        ident = f'<a href="{group_url}#{quote(anchor, safe="")}">{ident}</a>'
        outcome = _truncate_text(outcome, 180)
    if pending:
        score = f"待验收 {remaining} 分" if scored else "待验收"
        manual = nid in signoff or str(node.get("code") or "") in signoff
        if manual:
            signoff_tag = '<span class="badge st-escalated">人工签收</span>'
        if nid and node_task_stats:
            task_progress_html = _render_node_task_progress(node_task_stats.get(nid))
        if nid:
            action = (
                f'<button type="button" class="btn btn-sm btn-success-outline js-award-goal-node" '
                f'data-project="{_esc(project)}" data-node-id="{_esc(nid)}" data-node-code="{code}" '
                f'data-weight="{remaining}" data-human-signoff="{int(manual)}" '
                f'aria-label="核销节点 {code}">核销节点</button>'
            )
    elif scored:
        score = f'{int(node.get("earned", 0))} / {int(node.get("weight", 0))} 分'
    else:
        score = "基线" if node.get("kind") == "baseline" else "已验收"
    evidence = node.get("evidence")
    evidence_html = f'<p class="score-evidence">验收依据 · {_esc(evidence)}</p>' if evidence else ""
    stats = (node_task_stats or {}).get(nid)
    tree = _scorecard_issue_links(
        node, repo, tasks_by_id, project=project, tasks_by_issue_num=tasks_by_issue_num, pending=pending,
        active_ids=stats.task_ids if stats else None,
    )
    return (
        f'<li class="score-row"{row_id}><div class="score-id">{ident}'
        f'<span class="badge score-role-badge">验收目标</span><span>{score}</span>{signoff_tag}</div>'
        f'<div class="score-copy">{_esc(outcome)}{evidence_html}{task_progress_html}{tree}</div>'
        f'{action}</li>'
    )


def _scorecard_followup(
    catalog: dict[str, Any],
    repo: str,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    *,
    project: str,
    tasks_by_issue_num: dict,
    stage_labels: dict[str, Any] | None = None,
    scored: bool = True,
) -> str:
    gaps = [gap for gap in (catalog.get("post_gate_gaps") or []) if isinstance(gap, dict)]
    if not gaps:
        return ""
    eff_stage_labels = merge_stage_labels(catalog.get("stage_labels"), stage_labels)
    stages: dict[tuple[str, str, str, str], list[str]] = {}
    for gap in gaps:
        stage = _post_gate_stage_badge(gap.get("stage"), stage_labels=eff_stage_labels)
        title = str(gap.get("title") or "").removeprefix(f"【{stage[1]}】").strip()
        links = _scorecard_issue_links(gap, repo, tasks_by_id, project=project, tasks_by_issue_num=tasks_by_issue_num)
        stages.setdefault(stage, []).append(
            f'<li class="score-row"><div class="score-id"><code>{_esc(gap.get("code") or gap.get("id"))}</code></div>'
            f'<div class="score-copy"><strong>{_esc(title or gap.get("title"))}</strong>'
            f'<p>{_esc(gap.get("summary") or "")}</p>{links}</div></li>'
        )
    blocks = []
    for (key, label, cls, tip), rows in stages.items():
        blocks.append(
            f'<h3 class="score-stage"><span class="badge gap-stage-badge {_esc(cls)}" '
            f'data-stage="{_esc(key)}" title="{_esc(tip)}">{_esc(label)}</span>'
            f'<span class="score-meta">{len(rows)} 项</span></h3>'
            f'<ul class="score-list">{"".join(rows)}</ul>'
        )
    note = catalog.get("post_gate_note")
    if note:
        blocks.append(f'<details class="score-note"><summary>查看项目说明</summary><p>{_esc(note)}</p></details>')
    title = str(catalog.get("post_gate_label") or "").strip()
    if not title or re.match(r"^红线之外(?:\s*[：:]|$)", title):
        title = "后续事项"
    meta = f"{len(gaps)} 项 · 不计入准入评分" if scored else f"{len(gaps)} 项 · 后续演进"
    return _scorecard_section(title, meta, "".join(blocks))


def _render_goal_scorecard(
    catalog: dict[str, Any],
    *,
    project: str,
    repo: str,
    signoff: set[str],
    group_id: str | None,
    records: str,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    tasks_by_issue_num: dict | None = None,
    node_task_stats: dict[str, _NodeTaskStats] | None = None,
    stage_labels: dict[str, Any] | None = None,
    scored: bool = True,
) -> str:
    if tasks_by_issue_num is None:
        _, tasks_by_issue_num = build_task_lookup_maps(list((tasks_by_id or {}).values()))
    if node_task_stats is None:
        tasks = tasks_by_id or {}
        _, _, node_task_stats, _, _ = _compute_goal_task_visibility(catalog, list(tasks.values()), tasks, tasks_by_issue_num)
    groups = catalog.get("groups") or []
    selected = next((g for g in groups if group_id and g.get("id") == group_id), None)
    base_url = f'/ui/projects/{quote(project, safe="")}?view=scorecard'
    source = catalog.get("source_commit")
    source_html = (
        f'目录来源 <code>{_esc(catalog.get("source_path"))}</code> · <code>{_esc(str(source)[:9])}</code>'
        if source else f'目录版本 {_esc(catalog.get("version"))}'
    )
    if selected:
        sections: dict[str, list[str]] = {"待验收项": [], "已验收项": [], "基线项": []}
        for node in selected.get("nodes") or []:
            title = "基线项" if node.get("kind") == "baseline" else ("已验收项" if node.get("accepted") else "待验收项")
            sections[title].append(
                _scorecard_node(
                    node, project=project, repo=repo, signoff=signoff, tasks_by_id=tasks_by_id,
                    tasks_by_issue_num=tasks_by_issue_num, node_task_stats=node_task_stats, scored=scored,
                )
            )
        blocks = [
            _scorecard_section(title, f"{len(rows)} 项", f'<ul class="score-list">{"".join(rows)}</ul>', opened=idx == 0)
            for idx, (title, rows) in enumerate((k, v) for k, v in sections.items() if v)
        ] or ['<p class="muted">此分组暂无验收项。</p>']
        if scored:
            sel_meta = f'已验收 {int(selected.get("earned", 0))} / {int(selected.get("weight", 0))} 分'
        else:
            acc_n, tot_n = _group_node_counts(selected)
            sel_meta = f"已验收 {acc_n} / {tot_n} 项"
        return (
            f'<section class="card goal-scorecard score-detail" id="goal-scorecard" tabindex="-1">'
            f'<a class="score-back" href="{base_url}#goal-scorecard">← 全部能力分组</a>'
            f'<header class="score-detail-head"><div><code>{_esc(selected.get("code") or group_id)}</code>'
            f'<h2>{_esc(selected.get("name") or group_id)}</h2></div>'
            f'<span class="score-meta">{sel_meta}</span></header>'
            f'<div class="score-sections">{"".join(blocks)}</div><footer>{source_html}</footer></section>'
        )

    cards = []
    pending = []
    for group in groups:
        gid = str(group.get("id") or "")
        url = f'{base_url}&amp;group={quote(gid, safe="")}'
        if scored:
            pct = float(group.get("completion_pct", 0))
            has_pending = int(group.get("remaining_weight", max(0, int(group.get("weight", 0)) - int(group.get("earned", 0))))) > 0
            grp_score_txt = f'已验收 {int(group.get("earned", 0))} / {int(group.get("weight", 0))} 分'
        else:
            acc_n, tot_n = _group_node_counts(group)
            pct = (acc_n / tot_n) * 100.0 if tot_n > 0 else 100.0
            has_pending = acc_n < tot_n
            grp_score_txt = f"已验收 {acc_n} / {tot_n} 项"
        cards.append(
            f'<a class="goal-group-row" href="{url}#goal-scorecard" data-group-id="{_esc(gid)}" data-has-pending="{"1" if has_pending else "0"}">'
            f'<span class="goal-group-top"><code>{_esc(group.get("code") or gid)}</code>'
            f'<span class="score-arrow" aria-hidden="true">→</span></span>'
            f'<strong>{_esc(group.get("name") or gid)}</strong>'
            f'<progress class="goal-mini-bar" aria-hidden="true" value="{pct:.1f}" max="100"></progress>'
            f'<span class="goal-group-score"><span>{grp_score_txt}</span><b>{pct:.0f}%</b></span></a>'
        )
        for node in group.get("nodes") or []:
            if node.get("kind") != "baseline" and not node.get("accepted"):
                pending.append(
                    _scorecard_node(
                        node, project=project, repo=repo, signoff=signoff, group_url=url,
                        tasks_by_id=tasks_by_id, tasks_by_issue_num=tasks_by_issue_num,
                        node_task_stats=node_task_stats, scored=scored,
                    )
                )
    pending_meta = f'{len(pending)} 项 · 剩余 {int(catalog.get("remaining_weight", 0))} 分' if scored else f"{len(pending)} 项"
    pending_section = (
        _scorecard_section("待验收项", pending_meta, f'<ul class="score-list">{"".join(pending)}</ul>')
        if pending else '<p class="muted">当前没有待验收项。</p>'
    )
    followup = _scorecard_followup(
        catalog, repo, tasks_by_id, project=project, tasks_by_issue_num=tasks_by_issue_num,
        stage_labels=stage_labels, scored=scored,
    )
    return (
        f'<details class="card collapsible-card goal-scorecard" id="goal-scorecard"{" open" if group_id is not None else ""}>'
        f'<summary class="collapsible-summary"><h2 class="score-groups-title">能力分组'
        f' <span class="score-meta">{len(cards)} 组</span></h2></summary>'
        f'<div class="collapsible-body"><nav class="goal-group-grid" aria-label="各组验收明细">{"".join(cards)}</nav>'
        f'<div class="score-sections">{pending_section}{followup}</div>'
        f'{records}<button type="button" class="btn btn-ghost btn-sm" id="preview-calibration">全项目双向校准…</button>'
        '<dialog class="modal" id="dlg-calibration" aria-labelledby="calibration-title"><div class="modal-body">'
        '<h2 id="calibration-title">全项目双向校准</h2><div id="calibration-details"></div>'
        '<p id="calibration-status" role="status"></p><div class="actions-row">'
        '<button type="button" class="btn btn-ghost js-close-dialog" autofocus="autofocus">关闭</button>'
        '<button type="button" class="btn btn-primary" id="confirm-calibration">确认执行</button>'
        f'</div></div></dialog><footer>{source_html}</footer></div></details>'
    )


@dataclass(frozen=True)
class ProgressPanelResult:
    progress_panel_html: str
    goal_scorecard_html: str
    display_pct: float
    sidebar_progress_label: str
    sidebar_progress_sub: str
    sidebar_progress_bar_html: str
    sidebar_blocking_gates: int
    sidebar_progress_title: str = ""
    has_goal: bool = True


def _build_board_url(
    project_id: str,
    *,
    view: str | None = None,
    group_by: str | None = None,
    milestone: str | None = None,
    group: str | None = None,
) -> str:
    """Build a canonical `/ui/projects/<pid>` URL preserving view/grouping/milestone query params."""
    base = f'/ui/projects/{quote(project_id, safe="")}'
    parts: list[str] = []
    if view:
        parts.append(f'view={quote(view, safe="")}')
    if group and view == "scorecard":
        parts.append(f'group={quote(group, safe="")}')
    if group_by:
        parts.append(f'group_by={quote(group_by, safe="")}')
    if milestone:
        parts.append(f'milestone={quote(milestone, safe="")}')
    return f"{base}?{'&'.join(parts)}" if parts else base


def resolve_active_milestone_view(
    milestone_views: dict[str, Any] | None,
    selected_milestone: str | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve `(active_view, all_views)` from `progress['milestone_views']` and `?milestone=<id>`."""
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
    default_v = milestone_views.get("default_view")
    if isinstance(default_v, dict):
        return default_v, views
    default_id = str(milestone_views.get("default_view_id") or "").strip()
    if default_id:
        for v in views:
            if str(v.get("id") or "").strip() == default_id:
                return v, views
    return views[0], views


def _build_goal_catalog_artifacts(
    *,
    active_pid: str,
    spec: dict[str, Any],
    spec_cfg: dict[str, Any],
    tasks: list[dict[str, Any]],
    tasks_by_id: dict[str, dict[str, Any]],
    tasks_by_issue_num: dict[int, Any],
    goal_cat: dict[str, Any],
    alignment_drifts: list[dict[str, Any]],
    acc_pol: dict[str, Any],
    scorecard_group: str | None,
    node_group_by_id: dict[str, str],
    group_id_by_ref: dict[str, str],
    bucket_by_tid: dict[str, tuple[str, str, str]] | None,
    scored: bool,
) -> dict[str, Any]:
    """Compute goal_catalog visibility, hard-gate strip, unbound/maintenance strips, and scorecard HTML."""
    gc_policy = resolve_goal_catalog_track_policy(spec_cfg)
    maintenance_active_tasks: list[tuple[str, dict[str, Any]]] = []
    (
        node_weights, node_bound_states, node_task_stats, total_unfinished_linked, unbound_active_tasks,
    ) = _compute_goal_task_visibility(
        goal_cat, tasks, tasks_by_id, tasks_by_issue_num,
        gate_scope_labels=gc_policy["gate_scope_labels"],
        non_gate_labels=gc_policy["non_gate_labels"],
        maintenance_tasks_out=maintenance_active_tasks,
    )

    hard_gates = goal_cat.get("hard_gates") if isinstance(goal_cat.get("hard_gates"), dict) else None
    scorecard_base_url = f'/ui/projects/{quote(active_pid, safe="")}?view=scorecard'
    sidebar_blocking_gates = 0
    if hard_gates and hard_gates.get("items") and not hard_gates.get("all_passed"):
        gate_chip_parts: list[str] = []
        first_blocking_gid = ""
        for it in hard_gates["items"]:
            is_passed = bool(it.get("passed"))
            if not is_passed:
                sidebar_blocking_gates += 1
            it_id = str(it.get("id") or "")
            it_code = str(it.get("code") or it_id)
            it_kind = str(it.get("kind") or "")
            cls = "gate-pass" if is_passed else "gate-block"
            if it_kind == "group":
                target_gid = group_id_by_ref.get(it_id) or group_id_by_ref.get(it_code) or it_id
            else:
                target_gid = (
                    node_group_by_id.get(it_id) or node_group_by_id.get(it_code)
                    or group_id_by_ref.get(it_id) or group_id_by_ref.get(it_code) or ""
                )
            if not is_passed and target_gid and not first_blocking_gid:
                first_blocking_gid = target_gid
            chip_text = (
                f'{_esc(it_code)} ({int(it.get("earned", 0))}/{int(it.get("weight", 0))})'
                if scored
                else f'{_esc(it_code)} · {"已通过" if is_passed else "待验收"}'
            )
            if target_gid:
                chip_href = f'{scorecard_base_url}&amp;group={quote(target_gid, safe="")}#goal-scorecard'
                gate_chip_parts.append(
                    f'<a class="gate-chip {cls}" href="{chip_href}" '
                    f'data-gate-group="{_esc(target_gid)}" data-gate-passed="{"1" if is_passed else "0"}" '
                    f'title="查看 {_esc(it_code)} 所属分组验收明细">{chip_text}</a>'
                )
            else:
                gate_chip_parts.append(f'<span class="gate-chip {cls}">{chip_text}</span>')
        gate_chips = " ".join(gate_chip_parts)
        detail_target_attr = f' data-target-group="{_esc(first_blocking_gid)}"' if first_blocking_gid else ""
        hard_gate_html = (
            f'<div class="hard-gate-strip" role="status">'
            f'<div class="hard-gate-left">'
            f'<span class="badge st-escalated">未达生产准入门槛</span>'
            f"{gate_chips}"
            f"</div>"
            f'<button type="button" class="link-btn js-open-scorecard"{detail_target_attr}>明细 ›</button>'
            f"</div>"
        )
    else:
        hard_gate_html = '<div class="gate-footer-row"><button type="button" class="link-btn js-open-scorecard">查看能力分组 ›</button></div>'

    unbound_tasks_html = _render_unbound_active_strip(
        unbound_active_tasks, bucket_by_tid=bucket_by_tid,
    ) + _render_non_gate_maintenance_strip(
        maintenance_active_tasks, bucket_by_tid=bucket_by_tid,
    )
    goal_scorecard_html = _render_goal_scorecard(
        goal_cat,
        project=active_pid,
        repo=spec.get("repository_slug") or "",
        signoff={str(x).strip() for x in (acc_pol.get("human_signoff_items") or [])},
        group_id=scorecard_group,
        records=_render_acceptance_records(active_pid, alignment_drifts, tasks, section_id="acceptance-records"),
        tasks_by_id=tasks_by_id,
        tasks_by_issue_num=tasks_by_issue_num,
        node_task_stats=node_task_stats,
        stage_labels=gc_policy["stage_labels"],
        scored=scored,
    )
    return {
        "node_weights": node_weights,
        "node_bound_states": node_bound_states,
        "total_unfinished_linked": total_unfinished_linked,
        "sidebar_blocking_gates": sidebar_blocking_gates,
        "hard_gate_html": hard_gate_html,
        "unbound_tasks_html": unbound_tasks_html,
        "goal_scorecard_html": goal_scorecard_html,
    }


def render_progress_panel(
    *,
    active_pid: str,
    spec: dict[str, Any],
    tasks: list[dict[str, Any]],
    tasks_by_id: dict[str, dict[str, Any]],
    tasks_by_issue_num: dict[int, Any],
    goal_cat: dict[str, Any] | None,
    overall: dict[str, Any] | None,
    alignment_drifts: list[dict[str, Any]],
    acc_pol: dict[str, Any],
    scorecard_group: str | None,
    node_group_by_id: dict[str, str],
    group_id_by_ref: dict[str, str],
    total: int,
    done_cnt: int,
    active_cnt: int,
    ready_cnt: int,
    esc_cnt: int,
    pct: float,
    bucket_by_tid: dict[str, tuple[str, str, str]] | None = None,
    milestone_views: dict[str, Any] | None = None,
    selected_milestone: str | None = None,
    group_by: str = "status",
) -> ProgressPanelResult:
    """Render the Goal Progress Panel, Hard Gate strip, Milestone View panel, and Capability Scorecard."""
    goal_scorecard_html = ""
    hard_gate_html = ""
    unbound_tasks_html = ""
    scope_pills_html = ""
    milestone_switcher_html = ""
    milestone_desc_html = ""
    progress_legend_html = ""
    awaiting_explain_html = ""
    sidebar_progress_label = "进度概览"
    sidebar_progress_sub = f"{done_cnt}/{total}"
    sidebar_progress_title = f"已完成 {done_cnt}/{total} 项"
    sidebar_progress_bar_html = ""
    sidebar_blocking_gates = 0
    spec_cfg = spec.get("config") if isinstance(spec.get("config"), dict) else {}
    scored_goal_cat = (goal_cat is not None) and is_scored_goal_catalog(spec_cfg)
    active_mv, all_mvs = resolve_active_milestone_view(milestone_views, selected_milestone)
    active_mv_id = str(active_mv.get("id") or "").strip() if active_mv is not None else ""
    mv_id_attr = f' data-milestone-id="{_esc(active_mv_id)}"' if active_mv_id else ""
    manage_goals_btn = (
        f'<button type="button" class="btn btn-ghost btn-xs js-open-milestone-modal" '
        f'data-project="{_esc(active_pid)}"{mv_id_attr} title="配置里程碑目标与终局锚点">管理目标</button>'
    )

    gc_extra: dict[str, Any] | None = None
    if goal_cat is not None:
        gc_extra = _build_goal_catalog_artifacts(
            active_pid=active_pid, spec=spec, spec_cfg=spec_cfg, tasks=tasks,
            tasks_by_id=tasks_by_id, tasks_by_issue_num=tasks_by_issue_num,
            goal_cat=goal_cat, alignment_drifts=alignment_drifts, acc_pol=acc_pol,
            scorecard_group=scorecard_group, node_group_by_id=node_group_by_id,
            group_id_by_ref=group_id_by_ref, bucket_by_tid=bucket_by_tid, scored=scored_goal_cat,
        )
        goal_scorecard_html = gc_extra["goal_scorecard_html"]
        sidebar_blocking_gates = gc_extra["sidebar_blocking_gates"]

    if scored_goal_cat and goal_cat is not None and gc_extra is not None:
        gate_label = str(goal_cat.get("gate_label") or "").strip()
        progress_heading = gate_label or "准入进度"
        sidebar_progress_label = _truncate_text(re.sub(r"[（(].*?[)）]", "", progress_heading).strip() or "准入进度", 12)
        bar_total = int(goal_cat.get("total_weight", 0))
        bar_done = int(goal_cat.get("earned_weight", 0))
        display_pct = float(goal_cat.get("completion_pct", 0.0))
        awaiting_states = {"awaiting_acceptance", "signoff_awaiting"}
        full_awaiting_w = partial_awaiting_w = 0
        for nid, states_list in gc_extra["node_bound_states"].items():
            w = gc_extra["node_weights"].get(nid, 0)
            if w <= 0 or not states_list:
                continue
            if any(s in awaiting_states for s in states_list):
                if all(s in _LANDED_TASK_STATES for s in states_list):
                    full_awaiting_w += w
                else:
                    partial_awaiting_w += w
        awaiting_weight = min(full_awaiting_w, max(0, bar_total - bar_done))
        partial_awaiting_weight = min(partial_awaiting_w, max(0, bar_total - bar_done - awaiting_weight))
        done_pct_w = (bar_done / bar_total) * 100.0 if bar_total > 0 else 0.0
        awaiting_pct_w = (awaiting_weight / bar_total) * 100.0 if bar_total > 0 else 0.0
        unstarted_weight = max(0, bar_total - bar_done - awaiting_weight)

        sidebar_progress_sub = f"{bar_done}/{bar_total}分"
        sidebar_progress_title = f"已验收 {bar_done}/{bar_total} 分（{display_pct:.1f}%）"
        progress_metric_html = f'<span class="pct-num">{display_pct:.1f}%</span><span class="pct-frac">已验收 {bar_done} / {bar_total} 分</span>'
        awaiting_seg_html = (
            f'<div class="seg seg-awaiting" data-pct="{awaiting_pct_w:.2f}" '
            f'title="已合入，待验收 {awaiting_weight} 分（未计入 {display_pct:.1f}%）"></div>'
            if awaiting_weight > 0 else ""
        )
        progress_bar_html = f"""
      <div class="progress-track" role="progressbar" aria-label="{_esc(progress_heading)}" aria-valuenow="{int(round(display_pct))}" aria-valuemin="0" aria-valuemax="100">
        <div class="seg seg-done" data-pct="{done_pct_w:.2f}" title="已验收 {bar_done} 分"></div>
        {awaiting_seg_html}
      </div>"""
        sidebar_progress_bar_html = (
            f'<div class="mini-progress-track">'
            f'<div class="seg seg-done" data-pct="{done_pct_w:.2f}"></div>'
            f'{f"""<div class="seg seg-awaiting" data-pct="{awaiting_pct_w:.2f}"></div>""" if awaiting_weight > 0 else ""}'
            f"</div>"
        )
        note_bits: list[str] = []
        if awaiting_weight > 0:
            note_bits.append(f"已合入，待验收 {awaiting_weight} 分，尚未计入 {display_pct:.1f}%")
        if partial_awaiting_weight > 0:
            note_bits.append(f"另有 {partial_awaiting_weight} 分部分已合入（尚有未合入关联任务）")
        if gc_extra["total_unfinished_linked"] > 0:
            note_bits.append(f"未验收节点下尚有 {gc_extra['total_unfinished_linked']} 项未完成关联任务")
        if note_bits:
            awaiting_explain_html = f'<p class="progress-note">{"；".join(note_bits)}</p>'
        progress_legend_html = (
            f'<div class="progress-legend">'
            f'<span class="legend-item"><span class="legend-swatch swatch-done"></span>已验收 {bar_done} 分</span>'
            f'<span class="legend-item"><span class="legend-swatch swatch-awaiting"></span>已合入，待验收 {awaiting_weight} 分</span>'
            f'<span class="legend-item"><span class="legend-swatch swatch-rem"></span>其余未验收 {unstarted_weight} 分</span>'
            f"</div>"
        )
        hard_gate_html = gc_extra["hard_gate_html"]
        unbound_tasks_html = gc_extra["unbound_tasks_html"]
    elif active_mv is not None:
        mv_id = str(active_mv.get("id") or "").strip()
        mv_name = str(active_mv.get("name") or mv_id or "里程碑进度").strip()
        mv_desc = str(active_mv.get("description") or "").strip()
        mv_total = int(active_mv.get("total", 0))
        mv_done = int(active_mv.get("done", 0))
        mv_awaiting = int(active_mv.get("awaiting_acceptance", 0))
        mv_active = int(active_mv.get("in_progress", 0)) + int(active_mv.get("verifying", 0))
        mv_ready = int(active_mv.get("ready", 0))
        mv_pending = int(active_mv.get("pending", 0))
        mv_blocked_esc = int(active_mv.get("blocked", 0)) + int(active_mv.get("escalated", 0))
        display_pct = float(active_mv.get("completion_pct", 0.0))

        progress_heading = mv_name
        progress_metric_html = (
            f'<span class="pct-num">{display_pct:.1f}%</span>'
            f'<span class="pct-frac">已完成 {mv_done} / {mv_total} 项</span>'
        )
        if len(all_mvs) > 1:
            pill_parts: list[str] = []
            for mv_item in all_mvs:
                vid = str(mv_item.get("id") or "").strip()
                vname = str(mv_item.get("name") or vid).strip()
                vpct = float(mv_item.get("completion_pct", 0.0))
                is_cur = vid == mv_id
                pill_href = _build_board_url(
                    active_pid,
                    group_by=group_by if group_by != "status" else None,
                    milestone=vid,
                )
                pill_parts.append(
                    f'<a class="milestone-pill{" is-active" if is_cur else ""}" '
                    f'href="{_esc(pill_href)}" data-milestone-id="{_esc(vid)}" '
                    f'aria-current="{"true" if is_cur else "false"}">'
                    f'<span>{_esc(vname)}</span>'
                    f'<span class="milestone-pill-pct">{vpct:.0f}%</span></a>'
                )
            milestone_switcher_html = (
                f'<nav class="milestone-view-tabs" aria-label="切换里程碑视图">{"".join(pill_parts)}</nav>'
            )
        if mv_desc:
            milestone_desc_html = f'<p class="milestone-desc muted">{_esc(mv_desc)}</p>'

        def _seg_w_m(n: int) -> str:
            return f"{(n / mv_total) * 100.0:.2f}" if mv_total > 0 else "0.00"

        progress_bar_html = f"""
      <div class="progress-track" role="progressbar" aria-label="{_esc(progress_heading)}" aria-valuenow="{int(round(display_pct))}" aria-valuemin="0" aria-valuemax="100">
        <div class="seg seg-done" data-pct="{_seg_w_m(mv_done)}" title="已完成 {mv_done} 项"></div>
        <div class="seg seg-awaiting" data-pct="{_seg_w_m(mv_awaiting)}" title="待验收 {mv_awaiting} 项"></div>
        <div class="seg seg-active" data-pct="{_seg_w_m(mv_active)}" title="进行中 {mv_active} 项"></div>
        <div class="seg seg-ready" data-pct="{_seg_w_m(mv_ready)}" title="可推进 {mv_ready} 项"></div>
        <div class="seg seg-escalated" data-pct="{_seg_w_m(mv_blocked_esc)}" title="阻塞/决策 {mv_blocked_esc} 项"></div>
      </div>"""

        sidebar_progress_label = _truncate_text(progress_heading, 12)
        sidebar_progress_sub = f"{mv_done}/{mv_total}"
        sidebar_progress_title = f"{mv_name}：已完成 {mv_done}/{mv_total} 项（{display_pct:.1f}%）"
        sb_bar_segs = [f'<div class="seg seg-done" data-pct="{_seg_w_m(mv_done)}"></div>']
        if mv_awaiting > 0:
            sb_bar_segs.append(f'<div class="seg seg-awaiting" data-pct="{_seg_w_m(mv_awaiting)}"></div>')
        if mv_active > 0:
            sb_bar_segs.append(f'<div class="seg seg-active" data-pct="{_seg_w_m(mv_active)}"></div>')
        sidebar_progress_bar_html = f'<div class="mini-progress-track">{"".join(sb_bar_segs)}</div>'

        legend_items = [f'<span class="legend-item"><span class="legend-swatch swatch-done"></span>已完成 {mv_done}</span>']
        for cnt, sw, lbl in (
            (mv_awaiting, "swatch-awaiting", "待验收"), (mv_active, "swatch-active", "进行中"),
            (mv_ready, "swatch-ready", "待开发"), (mv_pending, "swatch-rem", "等待依赖"),
            (mv_blocked_esc, "swatch-escalated", "阻塞/决策"),
        ):
            if cnt > 0:
                legend_items.append(f'<span class="legend-item"><span class="legend-swatch {sw}"></span>{lbl} {cnt}</span>')
        progress_legend_html = f'<div class="progress-legend">{"".join(legend_items)}</div>'

        ready_frontier_ids = [str(x) for x in (active_mv.get("ready_frontier_ids") or []) if str(x).strip()]
        blocked_ids = [str(x) for x in (active_mv.get("blocked_ids") or []) if str(x).strip()]
        outside_info = active_mv.get("outside") if isinstance(active_mv.get("outside"), dict) else {}
        outside_total = int(outside_info.get("total", 0))
        outside_active = int(outside_info.get("active", 0))

        status_bits: list[str] = [f"当前可推进 {len(ready_frontier_ids)} 项"]
        if mv_awaiting > 0:
            status_bits.append(f"待验收 {mv_awaiting} 项")
        if blocked_ids:
            status_bits.append(f"阻塞/决策 {len(blocked_ids)} 项")
        if outside_total > 0:
            status_bits.append(f"闭环外演进 {outside_active} 项")
        awaiting_explain_html = f'<p class="progress-note">{" · ".join(status_bits)}</p>'

        anchor_chips: list[str] = []
        for raw_aid in active_mv.get("anchor_tasks") or []:
            aid = str(raw_aid or "").strip()
            if not aid:
                continue
            a_task = tasks_by_id.get(aid)
            if a_task is not None:
                a_disp = _local_short_id(a_task) or aid
                a_ctx = a_task.get("context") or {}
                a_prio, _ = _priority_badge(int(a_task.get("priority", 100)))
                a_title = _clean_display_title(str(a_task.get("title") or aid), issue_number=a_ctx.get("issue_number"), priority_label=a_prio)
                anchor_chips.append(
                    f'<button type="button" class="milestone-anchor-chip js-jump-task" '
                    f'data-jump-task-id="{_esc(aid)}" title="{_esc(a_disp)} · {_esc(a_title)}">'
                    f"{_esc(a_disp)}</button>"
                )
            else:
                anchor_chips.append(f'<span class="milestone-anchor-chip is-missing" title="任务板中暂未找到此锚点">{_esc(aid)}</span>')

        if anchor_chips:
            anchors_html = f'<div class="milestone-anchors"><span class="milestone-anchors-label">锚点:</span><span class="milestone-anchor-list">{"".join(anchor_chips)}</span></div>'
        else:
            inc_lbls = [str(x).strip() for x in (active_mv.get("include_labels") or []) if str(x).strip()]
            anchors_html = (
                f'<div class="milestone-anchors"><span class="milestone-anchors-label">标签范围:</span>'
                f'<span class="milestone-anchor-list">{"".join(f"<span class=chip>{_esc(lbl)}</span>" for lbl in inc_lbls[:4])}</span></div>'
                if inc_lbls else '<div class="milestone-anchors"></div>'
            )

        milestone_board_href = _build_board_url(
            active_pid, view="tasks", group_by="milestone",
            milestone=mv_id if (len(all_mvs) > 1 or selected_milestone) else None,
        )
        hard_gate_html = (
            f'<div class="milestone-footer-row">'
            f"{anchors_html}"
            f'<div class="milestone-footer-actions">{manage_goals_btn}'
            f'<a class="link-btn milestone-switch-link" href="{_esc(milestone_board_href)}">按依赖视角查看「{_esc(mv_name)}」 ›</a></div>'
            f"</div>"
        )
        if gc_extra is not None:
            hard_gate_html += gc_extra["hard_gate_html"]
            unbound_tasks_html = gc_extra["unbound_tasks_html"]
    elif goal_cat is not None and gc_extra is not None:
        gate_label = str(goal_cat.get("gate_label") or "").strip()
        cleaned_gate = re.sub(r"[（(].*?[)）]", "", gate_label).strip()
        progress_heading = "目标准入进度" if (not cleaned_gate or "计分" in cleaned_gate or "评分" in cleaned_gate) else cleaned_gate
        sidebar_progress_label = "进度概览"

        closure = compute_goal_catalog_closure(goal_cat, tasks, tasks_by_id, tasks_by_issue_num)
        if closure.total > 0:
            task_total, task_done = closure.total, closure.done
            task_awaiting, task_active = closure.awaiting, closure.active
            task_ready, task_pending, task_blocked_esc = closure.ready, closure.pending, closure.blocked_esc
        else:
            task_total, task_done = closure.fallback_nodes_total, closure.fallback_nodes_accepted
            task_awaiting = task_active = task_ready = task_pending = task_blocked_esc = 0
        display_pct = closure.pct

        def _seg_w_t(n: int) -> str:
            return f"{(n / task_total) * 100.0:.2f}" if task_total > 0 else "0.00"

        sidebar_progress_sub = f"{task_done}/{task_total}"
        sidebar_progress_title = f"已完成 {task_done}/{task_total} 项（{display_pct:.1f}%）"
        progress_metric_html = f'<span class="pct-num">{display_pct:.1f}%</span><span class="pct-frac">已完成 {task_done} / {task_total} 项</span>'
        progress_bar_html = f"""
      <div class="progress-track" role="progressbar" aria-label="{_esc(progress_heading)}" aria-valuenow="{int(round(display_pct))}" aria-valuemin="0" aria-valuemax="100">
        <div class="seg seg-done" data-pct="{_seg_w_t(task_done)}" title="已完成 {task_done} 项"></div>
        <div class="seg seg-awaiting" data-pct="{_seg_w_t(task_awaiting)}" title="待验收 {task_awaiting} 项"></div>
        <div class="seg seg-active" data-pct="{_seg_w_t(task_active)}" title="进行中 {task_active} 项"></div>
        <div class="seg seg-ready" data-pct="{_seg_w_t(task_ready)}" title="待开发 {task_ready} 项"></div>
        <div class="seg seg-escalated" data-pct="{_seg_w_t(task_blocked_esc)}" title="阻塞/决策 {task_blocked_esc} 项"></div>
      </div>"""
        sb_segs = [f'<div class="seg seg-done" data-pct="{_seg_w_t(task_done)}"></div>']
        if task_awaiting > 0:
            sb_segs.append(f'<div class="seg seg-awaiting" data-pct="{_seg_w_t(task_awaiting)}"></div>')
        if task_active > 0:
            sb_segs.append(f'<div class="seg seg-active" data-pct="{_seg_w_t(task_active)}"></div>')
        sidebar_progress_bar_html = f'<div class="mini-progress-track">{"".join(sb_segs)}</div>'

        t_legend = [f'<span class="legend-item"><span class="legend-swatch swatch-done"></span>已完成 {task_done}</span>']
        for cnt, sw, lbl in (
            (task_awaiting, "swatch-awaiting", "待验收"), (task_active, "swatch-active", "进行中"),
            (task_ready, "swatch-ready", "待开发"), (task_pending, "swatch-rem", "等待依赖"),
            (task_blocked_esc, "swatch-escalated", "阻塞/决策"),
        ):
            if cnt > 0:
                t_legend.append(f'<span class="legend-item"><span class="legend-swatch {sw}"></span>{lbl} {cnt}</span>')
        progress_legend_html = f'<div class="progress-legend">{"".join(t_legend)}</div>'
        note_parts: list[str] = []
        if closure.total > 0:
            note_parts.append(f"按目标门禁及 DAG 前置闭环统计（含 {closure.seed_count} 项门禁关联任务）")
        if closure.outside_open > 0:
            note_parts.append(f"闭环外另有 {closure.outside_open} 项在途任务")
        if gc_extra["total_unfinished_linked"] > 0:
            note_parts.append(f"未验收节点下尚有 {gc_extra['total_unfinished_linked']} 项未完成关联任务")
        if note_parts:
            awaiting_explain_html = f'<p class="progress-note">{" · ".join(note_parts)}</p>'
        hard_gate_html = gc_extra["hard_gate_html"]
        unbound_tasks_html = gc_extra["unbound_tasks_html"]
        milestone_switcher_html = manage_goals_btn
    elif overall is not None:
        bar_total = int(overall.get("total", total))
        bar_done = int(overall.get("done", done_cnt))
        display_pct = float(overall.get("completion_pct", pct))
        gh_closed_cnt = int(overall.get("github_closed", 0))
        progress_heading = "整体进度"
        progress_metric_html = f'<span class="pct-num">{display_pct:.1f}%</span><span class="pct-frac">{bar_done} / {bar_total} 整体完成（含历史已关闭 {gh_closed_cnt}）</span>'

        def _seg_w_o(n: int) -> str:
            return f"{(n / bar_total) * 100.0:.2f}" if bar_total > 0 else "0"

        progress_bar_html = f"""
      <div class="progress-track" role="progressbar" aria-label="整体进度" aria-valuenow="{int(round(display_pct))}" aria-valuemin="0" aria-valuemax="100">
        <div class="seg seg-done" data-pct="{_seg_w_o(bar_done)}" title="任务已完成 {bar_done}"></div>
        <div class="seg seg-active" data-pct="{_seg_w_o(active_cnt)}" title="执行中 {active_cnt}"></div>
        <div class="seg seg-ready" data-pct="{_seg_w_o(ready_cnt)}" title="待开发 {ready_cnt}"></div>
        <div class="seg seg-escalated" data-pct="{_seg_w_o(esc_cnt)}" title="需你决策 {esc_cnt}"></div>
      </div>"""
        sidebar_progress_label = "整体进度"
        sidebar_progress_sub = f"{bar_done}/{bar_total}"
        sidebar_progress_title = f"已完成 {bar_done}/{bar_total} 项（{display_pct:.1f}%）"
        sidebar_progress_bar_html = f'<div class="mini-progress-track"><div class="seg seg-done" data-pct="{_seg_w_o(bar_done)}"></div></div>'
        if overall.get("scopes"):
            sp_parts = [
                f'<span class="meta-pill">{_esc(sc.get("name") or sc.get("label"))}: '
                f'<strong>{float(sc.get("completion_pct", 0.0)):.1f}%</strong> ({int(sc.get("closed", 0))}/{int(sc.get("total", 0))})</span>'
                for sc in overall["scopes"] if isinstance(sc, dict)
            ]
            if sp_parts:
                scope_pills_html = f'<div class="chip-row scope-pills">{"".join(sp_parts)}</div>'
        milestone_switcher_html = manage_goals_btn
    else:
        no_goal_html, sb_sub, sb_title = render_no_goal_inventory_panel(active_pid=active_pid, tasks=tasks)
        return ProgressPanelResult(
            progress_panel_html=no_goal_html,
            goal_scorecard_html="",
            display_pct=0.0,
            sidebar_progress_label="进度概览",
            sidebar_progress_sub=sb_sub,
            sidebar_progress_bar_html="",
            sidebar_blocking_gates=0,
            sidebar_progress_title=sb_title,
            has_goal=False,
        )

    progress_meta_html = ""
    if progress_legend_html or awaiting_explain_html:
        progress_meta_html = f'<div class="progress-meta-row">{progress_legend_html}{awaiting_explain_html}</div>'

    panel_title_block = (
        f'<div class="panel-title-wrap"><h1 class="panel-title">{_esc(progress_heading)}</h1>{milestone_switcher_html}</div>'
        if milestone_switcher_html
        else f'<h1 class="panel-title">{_esc(progress_heading)}</h1>'
    )
    panel_cls = "card progress-panel progress-panel-milestone" if (not scored_goal_cat and active_mv is not None) else "card progress-panel"

    progress_panel_html = f"""
    <section class="{panel_cls}" aria-label="{_esc(progress_heading)}">
      <div class="panel-head">
        {panel_title_block}
        <div class="pct-inline">{progress_metric_html}</div>
      </div>
      {milestone_desc_html}
      {progress_bar_html}
      {progress_meta_html}
      {hard_gate_html}
      {unbound_tasks_html}
      {scope_pills_html}
    </section>"""

    return ProgressPanelResult(
        progress_panel_html=progress_panel_html,
        goal_scorecard_html=goal_scorecard_html,
        display_pct=display_pct,
        sidebar_progress_label=sidebar_progress_label,
        sidebar_progress_sub=sidebar_progress_sub,
        sidebar_progress_bar_html=sidebar_progress_bar_html,
        sidebar_blocking_gates=sidebar_blocking_gates,
        sidebar_progress_title=sidebar_progress_title,
        has_goal=True,
    )
