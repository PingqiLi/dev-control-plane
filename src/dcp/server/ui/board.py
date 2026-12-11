"""Main TaskBoard page assembly for DCP Web UI."""

from __future__ import annotations

import time
from typing import Any

from ...core.policy import delivery_mode_for
from ...core.review_policy import review_post_land_cfg
from ...core.tasks.fsm import GoalBlockedSummary, TERMINAL_TASK_STATES, compute_goal_blocked_summary
from ...executors import is_manual_acceptance_task
from ...pipeline.goal_catalog import build_task_lookup_maps, resolve_goal_catalog_track_policy
from ...pipeline.milestone_views import build_dependency_graph
from .bottlenecks import render_bottlenecks
from .cards import build_live_task_datasets, render_attention_section, render_filter_controls, render_task_groups
from .category_progress import compose_scorecard_body_html
from .chrome import _render_project_inline_logo, _render_portal_nav_bar, render_modals, render_sidebar_and_cross_project
from .prompt_templates import collect_goal_prompt_targets
from .common import (
    _PREFIX_TOKEN_RE,
    _build_lease_acquired_map,
    _classify_task_bucket,
    _esc,
    _extract_catalog_prefixes,
    _fmt_age,
    _fmt_elapsed_short,
    _truncate_text,
    inbox_count,
)
from .compound import compound_nav_counts, render_compound_panel
from .delivery import render_delivery_panel, render_status_and_review_panel
from .details import is_pre_land_review_enabled
from .goal_views import render_milestone_editor_modal
from .scorecard import _build_board_url, is_scored_goal_catalog, render_progress_panel, resolve_active_milestone_view

from .static import asset_url


_VIEW_LEADS = {
    "inbox": "集中处理需要你决策或签收的事项，核实结果未明的操作，查看阻塞主线的任务。",
    "tasks": "用看板按状态看进度，用列表逐项查找或按领域分组，用依赖图看哪些任务必须先完成。",
    "infra": "实时监控交付流水线：正在跑的自动化验证与合入队列、各执行者当前锁定的代码路径，以及最近交付结果；平时无报错无需介入，排查卡单或失败时来这里看现场。",
    "review": "查看合入前预审与合入后独立验收的队列、结论和复审报告。",
    "scorecard": "查看目标（里程碑/准入门禁）的前置闭环进度，以及各任务类别的在途与交付分布。",
    "goal": "查看达成项目核心目标还要完成哪些任务，以及哪些前置任务阻碍了进度。",
    "compound": "沉淀从历史返工与复审中提炼的避坑经验卡与改进提案；按任务路径自动挂载给开发 Agent 并追踪 30 天实证效果。",
}


def _view_leads():
    return "".join(f'<p class="view-slot board-view-lead" data-views="{view}">{lead}</p>'
                   for view, lead in _VIEW_LEADS.items())


def _render_group_by_bar(
    *,
    active_pid: str,
    group_by: str,
    show_milestone_tab: bool,
    all_mvs: list[dict[str, Any]],
    active_mv: dict[str, Any] | None,
    selected_milestone: str | None,
    has_dep_edges: bool = False,
) -> str:
    """Render the segmented board grouping switcher (`按状态` / `按依赖 / 里程碑` / `按领域`)."""
    preserve_ms = selected_milestone or (
        str(active_mv.get("id") or "").strip() if (active_mv is not None and len(all_mvs) > 1) else None
    )
    tabs: list[tuple[str, str]] = [("status", "按状态")]
    if show_milestone_tab:
        tabs.append(("milestone", "按依赖 / 里程碑"))
    tabs.append(("domain", "按领域"))

    hints = {"status": "按任务的推进阶段分组", "milestone": "按前置依赖和所属里程碑分组",
             "domain": "把属于同一业务或技术领域的任务放在一起"}
    tab_links: list[str] = []
    for key, label in tabs:
        is_cur = group_by == key
        href = _build_board_url(
            active_pid,
            group_by=key,
            milestone=preserve_ms,
        )
        tab_links.append(
            f'<a class="group-by-tab{" is-active" if is_cur else ""}" '
            f'href="{_esc(href)}" data-group-by-option="{_esc(key)}" '
            f'aria-current="{"page" if is_cur else "false"}" title="{hints[key]}">{_esc(label)}</a>'
        )

    ms_sub_html = ""
    if group_by == "milestone" and len(all_mvs) > 1:
        cur_mv_id = str((active_mv or {}).get("id") or "").strip()
        ms_pills: list[str] = []
        for mv in all_mvs:
            vid = str(mv.get("id") or "").strip()
            vname = str(mv.get("name") or vid).strip()
            is_cur = vid == cur_mv_id
            href = _build_board_url(active_pid, group_by="milestone", milestone=vid)
            ms_pills.append(
                f'<a class="milestone-pill{" is-active" if is_cur else ""}" '
                f'href="{_esc(href)}" data-milestone-id="{_esc(vid)}" '
                f'aria-current="{"true" if is_cur else "false"}">{_esc(vname)}</a>'
            )
        ms_sub_html = f'<div class="group-bar-milestones" aria-label="里程碑切换">{"".join(ms_pills)}</div>'

    dag_jump_html = ""
    if group_by != "status" and has_dep_edges:
        base_dag_url = _build_board_url(active_pid, milestone=preserve_ms)
        sep = "&" if "?" in base_dag_url else "?"
        dag_href = f"{base_dag_url}{sep}layout=dag&from_group_by={group_by}"
        dag_jump_html = (
            f'<a class="group-bar-dag-link" href="{_esc(dag_href)}" '
            f'title="切换到全项目交互式任务依赖图">查看全项目依赖图 →</a>'
        )

    return (
        f'<nav class="board-group-bar" id="board-group-bar" aria-label="任务分组视角">'
        f'<div class="group-by-switch" role="group" aria-label="切换任务分组方式">{"".join(tab_links)}</div>'
        f"{ms_sub_html}"
        f"{dag_jump_html}"
        f"</nav>"
    )


def _status_list(lines: list[str]) -> str:
    return '<ul class="ac-list">' + "".join(f"<li>{_esc(line)}</li>" for line in lines) + "</ul>"


def _render_goal_blocked_banner(goal_blocked_heads: GoalBlockedSummary | list[dict[str, Any]]) -> str:
    """Render a compact, high-visibility alert banner when active external blockers stall goal work."""
    # Legacy callers may supply only sampled heads, which cannot yield exact totals.
    impact_txt = ""
    if isinstance(goal_blocked_heads, dict):
        downstream_count = goal_blocked_heads["unique_downstream_count"]
        goal_count = goal_blocked_heads["unique_goal_count"]
        impact_bits = []
        if downstream_count > 0:
            impact_bits.append(f"阻塞下游 {downstream_count} 项任务")
        if goal_count > 0:
            impact_bits.append(f"涉及 {goal_count} 项核心目标任务")
        if impact_bits:
            impact_txt = "（" + " · ".join(impact_bits) + "）"
        goal_blocked_heads = goal_blocked_heads["heads"]
    if not goal_blocked_heads:
        return ""
    head_cnt = len(goal_blocked_heads)
    chips: list[str] = []
    for h in goal_blocked_heads[:4]:
        tid = str(h.get("task_id") or "")
        dur = float(h.get("blocked_duration_seconds") or 0.0)
        dur_txt = _fmt_elapsed_short(dur) if dur >= 60.0 else ""
        dur_tail = f" · {dur_txt}" if dur_txt else ""
        reason_tip = _truncate_text(str(h.get("blocked_reason") or "等待外部条件"), 100)
        chips.append(
            f'<button type="button" class="blocked-head-chip js-jump-task" '
            f'data-jump-task-id="{_esc(tid)}" title="{_esc(reason_tip)}">'
            f'<code>{_esc(tid)}</code>{_esc(dur_tail)}</button>'
        )
    if head_cnt > 4:
        chips.append(f'<span class="muted">+{head_cnt - 4} 条</span>')
    return (
        f'<section class="card goal-blocked-banner" id="goal-blocked-banner" role="alert" aria-label="主线受阻预警">'
        f'<div class="goal-blocked-main">'
        f'<span class="badge st-blocked">主线受阻预警</span>'
        f'<span class="goal-blocked-text">当前有 <strong>{head_cnt}</strong> 条外部阻塞链头卡住核心主线'
        f'<span class="muted">{_esc(impact_txt)}</span></span>'
        f'<div class="goal-blocked-chips">{"".join(chips)}</div>'
        f'</div>'
        f'<div class="goal-blocked-actions">'
        f'<button type="button" class="btn btn-primary btn-xs js-goto-blocked-heads" data-target-id="blocked-heads-section">前往处理卡点 →</button>'
        f'</div>'
        f'</section>'
    )


def _render_notify_health_pill(notify_health: dict[str, Any] | None, ts_now: float) -> str:
    """Render non-blocking operator notification delivery health status."""
    if not isinstance(notify_health, dict) or not notify_health.get("enabled"):
        return ""
    status = str(notify_health.get("status") or "ok").strip().lower()
    transport = str(notify_health.get("transport") or "pull_relay")
    pending_cnt = int(notify_health.get("pending_count") or 0)
    delivering_cnt = int(notify_health.get("delivering_count") or 0)
    uncertain_cnt = int(notify_health.get("uncertain_count") or 0)
    failed_24h = int(notify_health.get("failed_24h_count") or 0)
    submitted_24h = int(notify_health.get("submitted_24h_count") or 0)
    max_24h = int(notify_health.get("max_per_24h") or 20)
    relay_seen = notify_health.get("relay_last_seen_at")
    last_sub = notify_health.get("last_submitted_at")
    last_err = str(notify_health.get("last_error") or "").strip()

    if status == "paused":
        badge_cls = "st-escalated"
        label = "通知中继暂停发送"
        summary = "通知中继处于暂停状态，待发提醒无法投递"
    elif status == "attention":
        badge_cls = "st-escalated"
        parts = []
        if uncertain_cnt > 0:
            parts.append(f"{uncertain_cnt} 条待核实")
        if failed_24h > 0:
            parts.append(f"{failed_24h} 条失败")
        label = "通知回执需核实"
        summary = " · ".join(parts) if parts else "存在异常通知回执"
    elif status == "degraded":
        badge_cls = "st-awaiting"
        label = "通知中继离线或超时"
        if relay_seen:
            summary = f"上次心跳 {_fmt_age(relay_seen, ts_now)}，请检查通知中继"
        else:
            summary = "尚未收到 Relay 心跳，请启动通知中继"
    else:
        return ""

    lines = [
        f"传输模式：{transport} · 24h 配额：{submitted_24h}/{max_24h}",
        f"队列状态：待发 {pending_cnt} · 投递中 {delivering_cnt} · 待核实 {uncertain_cnt} · 24h 失败 {failed_24h}",
    ]
    if relay_seen:
        lines.append(f"最近 Relay 心跳：{_fmt_age(relay_seen, ts_now)}")
    if last_sub:
        prov_id = str(notify_health.get("last_provider_id") or "").strip()
        prov_tail = f"（providerId: {prov_id[:24]}）" if prov_id else ""
        lines.append(f"最近成功投递：{_fmt_age(last_sub, ts_now)}{prov_tail}")
    if last_err:
        lines.append(f"最近错误：{_truncate_text(last_err, 160)}")
    if status == "paused":
        lines.append("处理建议：恢复中继发送后，待发队列将自动恢复投递。")
    elif status == "degraded":
        lines.append("处理建议：检查通知中继是否运行。")
    elif status == "attention":
        lines.append("处理建议：运行 `dcp notify status` 查看详情，对 uncertain 回执做只读核对（切勿盲目重放）。")

    return (
        f'<details class="card notify-health-pill is-{_esc(status)}" id="notify-health-pill" data-notify-status="{_esc(status)}">'
        f'<summary class="notify-head">'
        f'<span class="badge {badge_cls}">{_esc(label)}</span>'
        f'<span class="notify-health-summary">{_esc(summary)}</span>'
        f'<span class="muted notify-hint">通知链路详情</span>'
        f'</summary>'
        f'<div class="notify-body">{_status_list(lines)}</div>'
        f'</details>'
    )


def _classify_board_tasks(
    tasks: list[dict[str, Any]],
    acceptance_status: dict[str, Any] | None,
) -> tuple[
    dict[str, tuple[str, str, str]],
    dict[str, int],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any] | None,
    bool,
    bool,
    dict[str, Any] | None,
]:
    """Classify every task into its unified UI status bucket (shared by SSR and live-sync API)."""
    acc_pol: dict[str, Any] = {}
    acc_trg: dict[str, Any] = {}
    acc_ip: dict[str, Any] | None = None
    run_state_reported = False
    trigger_reported = False
    last_rep: dict[str, Any] | None = None
    if isinstance(acceptance_status, dict):
        acc_pol = review_post_land_cfg(acceptance_status)
        if isinstance(acceptance_status.get("trigger"), dict):
            acc_trg = acceptance_status["trigger"]
            trigger_reported = True
        if "in_progress" in acceptance_status:
            run_state_reported = True
            raw_ip = acceptance_status.get("in_progress")
            if isinstance(raw_ip, dict) and str(raw_ip.get("status") or "").lower() == "running":
                acc_ip = raw_ip
        if isinstance(acceptance_status.get("last_report"), dict):
            last_rep = acceptance_status["last_report"]

    active_ip_ids: set[str] = set()
    if acc_ip and not acc_ip.get("stale"):
        active_ip_ids = {str(x).strip() for x in (acc_ip.get("task_ids") or []) if str(x).strip()}
    if trigger_reported:
        active_ip_ids |= {str(x).strip() for x in (acc_trg.get("in_progress_task_ids") or []) if str(x).strip()}
    queued_ids = {str(x).strip() for x in (acc_trg.get("task_ids") or []) if str(x).strip()} - active_ip_ids
    manual_ids = {str(x).strip() for x in (acc_trg.get("manual_task_ids") or []) if str(x).strip()} - active_ip_ids
    # Fall back to policy manual list / label only when caller omitted server task_ids classification
    if not trigger_reported or ("task_ids" not in acc_trg and "manual_task_ids" not in acc_trg):
        policy_manual = {str(x).strip() for x in (acc_pol.get("manual_acceptance_tasks") or []) if str(x).strip()}
        for t in tasks:
            if t.get("state") != "awaiting_acceptance":
                continue
            tid = str(t.get("task_id") or "")
            if is_manual_acceptance_task(t, policy_manual):
                manual_ids.add(tid)
            elif tid not in active_ip_ids:
                queued_ids.add(tid)

    bucket_by_tid: dict[str, tuple[str, str, str]] = {}
    bucket_counts: dict[str, int] = {}
    for t in tasks:
        tid = str(t["task_id"])
        b_key, b_lbl, b_cls = _classify_task_bucket(
            t,
            reviewing_ids=active_ip_ids,
            queued_ids=queued_ids,
            manual_ids=manual_ids,
        )
        bucket_by_tid[tid] = (b_key, b_lbl, b_cls)
        bucket_counts[b_key] = bucket_counts.get(b_key, 0) + 1
    return (
        bucket_by_tid,
        bucket_counts,
        acc_pol,
        acc_trg,
        acc_ip,
        run_state_reported,
        trigger_reported,
        last_rep,
    )


def _extract_preland_by_tid(
    tasks: list[dict[str, Any]],
    pre_land_status: dict[str, Any] | None,
) -> dict[str, dict[str, str]]:
    """Build per-task active/recent pre-land review badge metadata (shared by SSR and live-sync API)."""
    preland_by_tid: dict[str, dict[str, str]] = {}
    if not isinstance(pre_land_status, dict):
        return preland_by_tid
    open_tids = {
        str(t.get("task_id") or "")
        for t in tasks
        if str(t.get("state") or "") not in TERMINAL_TASK_STATES
    }
    for job in (pre_land_status.get("queue") or ()):
        if not isinstance(job, dict):
            continue
        jtid = str(job.get("task_id") or "").strip()
        jst = str(job.get("status") or "").strip().lower()
        if not jtid or jtid not in open_tids or jst not in ("claimed", "pending"):
            continue
        if jtid in preland_by_tid and preland_by_tid[jtid].get("status") == "claimed":
            continue
        jsha = str(job.get("commit_sha") or "")[:8]
        jrunner = str(job.get("claimed_by") or "")
        if jst == "claimed":
            lbl = "合入前复审中"
            tip = f"合入前预审进行中（{jsha}{' · ' + jrunner if jrunner else ''}）"
        else:
            lbl = "合入前排队"
            tip = f"合入前预审排队中（{jsha}）" if jsha else "合入前预审排队中"
        preland_by_tid[jtid] = {"status": jst, "label": lbl, "tip": tip}
    verdict_meta = {
        "reject": ("合入前打回", "最近一次合入前预审未通过"),
        "needs_human": ("合入前需人工", "最近一次合入前预审建议人工确认"),
        "pass": ("合入前通过", "最近一次合入前预审已通过"),
    }
    for rev in (pre_land_status.get("reviews") or ()):
        if not isinstance(rev, dict):
            continue
        rtid = str(rev.get("task_id") or "").strip()
        if not rtid or rtid not in open_tids or rtid in preland_by_tid:
            continue
        rver = str(rev.get("verdict") or "").strip().lower()
        if rver not in verdict_meta:
            continue
        rlbl, rdesc = verdict_meta[rver]
        rsha = str(rev.get("commit_sha") or "")[:8]
        tip = f"{rdesc}（{rsha}）" if rsha else rdesc
        preland_by_tid[rtid] = {"status": rver, "label": rlbl, "tip": tip}
    return preland_by_tid


def board_blocked_summary(tasks, goal_cat, milestone_views_data, ts_now=None):
    default_view = (milestone_views_data or {}).get("default_view")
    milestone_ids = default_view.get("task_ids") if goal_cat is None and isinstance(default_view, dict) else None
    return compute_goal_blocked_summary(
        tasks, now=ts_now, goal_task_ids=set(milestone_ids) if milestone_ids else None,
    )


def goal_open_count(tasks):
    return sum(t.get("state") not in TERMINAL_TASK_STATES and
               ((t.get("context") or {}).get("goal_alignment") or {}).get("track") == "goal" for t in tasks)


def _show_review(acc_pol, proj_cfg, last_rep, acc_ip, pre_land_status, tasks):
    pre = pre_land_status or {}
    return bool(
        acc_pol.get("enabled") or is_pre_land_review_enabled(proj_cfg) or last_rep or acc_ip
        or pre.get("reviews") or pre.get("queue") or (pre.get("summary") or {}).get("total_reviews")
        or any((t.get("context") or {}).get("last_acceptance_review") for t in tasks)
    )


def _show_compound(active_project, active_pid, compound_overview, initial_view):
    project = active_project or {}
    config = project.get("config") or (project.get("spec") or {}).get("config") or {}
    return bool(config.get("compound", {}).get("enabled") or project.get("has_compound_content")
                         or any(compound_nav_counts(compound_overview, active_pid)[:2]) or initial_view == "compound")


def _verify_names(config):
    names = []
    for index, cmd in enumerate(config.get("verify", {}).get("commands", ())):
        if not isinstance(cmd, dict):
            continue
        name = str(cmd.get("name", f"check-{index + 1}"))
        argv = cmd.get("cmd")
        executable = str(argv[0]).rsplit("/", 1)[-1] if isinstance(argv, list) and argv else ""
        names.append(f"{name}（{executable}）" if executable and executable != name else name)
    return "、".join(names) or "尚未配置"


def build_live_board_state(
    *,
    active_project: dict[str, Any],
    tasks: list[dict[str, Any]],
    progress: dict[str, Any] | None,
    ready_next_ids: set[str],
    operations: list[dict[str, Any]],
    acceptance_status: dict[str, Any] | None = None,
    pre_land_status: dict[str, Any] | None = None,
    board_revision: str = "",
    patrol_enabled: bool = True,
    patrol_state: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build lightweight live board/DAG task snapshot using the exact same projection as SSR."""
    ts_now = now if now is not None else time.time()
    active_pid = str(active_project.get("project_id") or "")
    prog = progress or {}
    goal_cat = prog.get("goal_catalog") if isinstance(prog.get("goal_catalog"), dict) else None
    milestone_views_data = prog.get("milestone_views") if isinstance(prog.get("milestone_views"), dict) else None
    dep_graph = prog.get("dependency_graph") if isinstance(prog.get("dependency_graph"), dict) else None
    if dep_graph is None and isinstance(milestone_views_data, dict):
        mv_dep = milestone_views_data.get("dependency_graph")
        if isinstance(mv_dep, dict):
            dep_graph = mv_dep
    if dep_graph is None:
        dep_graph = build_dependency_graph(tasks)

    bucket_by_tid, bucket_counts, _, _, _, _, _, _ = _classify_board_tasks(tasks, acceptance_status)
    blocked_summary = board_blocked_summary(tasks, goal_cat, milestone_views_data, ts_now)
    goal_blocked_heads = blocked_summary["heads"]

    spec = active_project.get("spec") or active_project
    proj_cfg = active_project.get("config") or spec.get("config") or {}
    label_prefix_rules = [
        r for r in (proj_cfg.get("task_display_prefixes") or []) if isinstance(r, dict)
    ]
    catalog_prefixes = _extract_catalog_prefixes(goal_cat)
    tasks_by_id, _ = build_task_lookup_maps(tasks)
    node_code_by_id: dict[str, str] = {}
    if isinstance(goal_cat, dict):
        for _g in goal_cat.get("groups") or []:
            for _n in _g.get("nodes") or []:
                _nid = str(_n.get("id") or "")
                if _nid:
                    node_code_by_id[_nid] = str(_n.get("code") or _nid)
        for _gap in goal_cat.get("post_gate_gaps") or []:
            if isinstance(_gap, dict) and _gap.get("id"):
                _gid = str(_gap["id"])
                node_code_by_id.setdefault(_gid, str(_gap.get("code") or _gid))

    preland_by_tid = _extract_preland_by_tid(tasks, pre_land_status)
    task_state_map = {str(t["task_id"]): str(t["state"]) for t in tasks}
    lease_acquired_by_tid = _build_lease_acquired_map(prog.get("active_leases"))
    live_datasets = build_live_task_datasets(
        tasks=tasks,
        goal_cat=goal_cat,
        bucket_by_tid=bucket_by_tid,
        task_state_map=task_state_map,
        ready_next_ids=ready_next_ids,
        label_prefix_rules=label_prefix_rules,
        catalog_prefixes=catalog_prefixes,
        node_code_by_id=node_code_by_id,
        ts_now=ts_now,
        dependency_graph=dep_graph,
        tasks_by_id=tasks_by_id,
        lease_acquired_by_tid=lease_acquired_by_tid,
        patrol_enabled=patrol_enabled,
        patrol_state=patrol_state,
        preland_by_tid=preland_by_tid,
        scored_catalog=is_scored_goal_catalog(proj_cfg),
    )

    uncertain_cnt = sum(1 for o in operations if o.get("state") == "uncertain")
    esc_cnt = bucket_counts.get("escalated", 0)
    manual_cnt = bucket_counts.get("manual_acceptance", 0)
    reviewing_cnt = bucket_counts.get("reviewing", 0)
    evidence_wait_cnt = bucket_counts.get("evidence_wait", 0)
    queued_cnt = bucket_counts.get("review_queued", 0)
    unknown_awaiting_cnt = bucket_counts.get("awaiting_unknown", 0)
    active_cnt = bucket_counts.get("active", 0)
    ready_cnt = bucket_counts.get("ready", 0)
    done_cnt = bucket_counts.get("done", 0)
    rework_cnt = sum(1 for ds in live_datasets if ds.get("isRework") == "1")
    open_cnt = sum(1 for ds in live_datasets if ds.get("isTerminal") != "1")

    return {
        "project_id": active_pid,
        "revision": board_revision,
        "server_time": ts_now,
        "project_task_count": len(tasks),
        "counts": {
            "total": len(live_datasets),
            "open": open_cnt,
            "active": active_cnt,
            "ready": ready_cnt,
            "rework": rework_cnt,
            "escalated": esc_cnt,
            "uncertain": uncertain_cnt,
            "blocked_heads": len(goal_blocked_heads),
            "manual": manual_cnt,
            "attention": esc_cnt + uncertain_cnt,
            "inbox": inbox_count(esc_cnt, uncertain_cnt, len(goal_blocked_heads), manual_cnt),
            "goal_open_cnt": goal_open_count(tasks),
            "review": reviewing_cnt + evidence_wait_cnt + queued_cnt + unknown_awaiting_cnt,
            "done": done_cnt,
        },
        "health_html": render_bottlenecks((patrol_state or {}).get("findings", [])) if patrol_enabled else "",
        "tasks": live_datasets,
    }


def _board_topbar(projects, active_project, health, portal_url, portal_label, user_login, sync_status, ts_now,
                 *, show_compound=False, show_review=False, show_goal=False):
    active_pid = active_project["project_id"] if active_project else None
    return _render_portal_nav_bar(
        portal_url=portal_url, portal_label=portal_label,
        projects=projects,
        active_pid=active_pid,
        active_project=active_project,
        health=health,
        user_login=user_login,
        sync_status=sync_status,
        ts_now=ts_now,
        show_review=show_review, show_goal=show_goal, show_compound=show_compound, extra_cls="mobile-topbar" if active_project is not None else "",
    )


def render_board_page(
    *,
    projects: list[dict[str, Any]],
    active_project: dict[str, Any] | None,
    tasks: list[dict[str, Any]],
    progress: dict[str, Any] | None,
    ready_next_ids: set[str],
    operations: list[dict[str, Any]],
    health: dict[str, Any],
    portal_url: str | None = None,
    portal_label: str = "Portal",
    user_login: str | None = None,
    sync_status: dict[str, Any] | None = None,
    acceptance_status: dict[str, Any] | None = None,
    pre_land_status: dict[str, Any] | None = None,
    board_revision: str = "",
    patrol_enabled: bool = True,
    patrol_state: dict[str, Any] | None = None,
    notify_health: dict[str, Any] | None = None,
    scorecard_group: str | None = None,
    scorecard_category: str | None = None,
    selected_task: str | None = None,
    group_by: str = "status",
    selected_milestone: str | None = None,
    compound_overview: dict[str, Any] | None = None,
    initial_view: str | None = None,
    now: float | None = None,
) -> str:
    ts_now = time.time() if now is None else now
    active_pid = active_project["project_id"] if active_project else None
    show_compound = _show_compound(active_project, active_pid, compound_overview, initial_view)
    if active_project is None:
        topbar = _board_topbar(projects, None, health, portal_url, portal_label, user_login, sync_status, ts_now)
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <link rel="manifest" href="/app.webmanifest" crossorigin="use-credentials">
  <meta name="apple-mobile-web-app-title" content="TaskBoard">
  <title>DCP TaskBoard</title>
  <link rel="icon" type="image/png" sizes="128x128" href="{asset_url('favicon.png')}">
  <link rel="apple-touch-icon" type="image/png" sizes="180x180" href="{asset_url('apple-touch-icon.png')}">
  <link rel="stylesheet" href="{asset_url('app.css')}"><link rel="stylesheet" href="{asset_url('settings.css')}">
</head>
<body>
  <a class="skip-link" href="#main-content">跳至主要内容</a>
  {topbar}
  <main class="container" id="main-content" tabindex="-1">
    <section class="card empty-card">
      <h1>尚未注册任何项目</h1>
      <p class="muted">运行 <code>dcp demo</code> 体验一次交付，或在已有 Git 仓库中运行 <code>dcp init</code> 接入项目。</p>
    </section>
  </main>
  <script src="{asset_url('app.js')}" defer></script>
</body>
</html>
"""

    prog = progress or {
        "total": 0,
        "done": 0,
        "completion_pct": 0.0,
        "counts": {},
        "active_leases": [],
        "escalations": [],
    }
    counts = prog.get("counts") or {}
    total = int(prog.get("total", len(tasks)))
    visible_total = sum(t.get("state") != "cancelled" or t["task_id"] == selected_task for t in tasks)
    done_cnt = int(counts.get("done", 0))
    active_cnt = int(counts.get("claimed", 0)) + int(counts.get("verifying", 0))
    ready_cnt = int(counts.get("ready", 0))
    pending_cnt = int(counts.get("pending", 0))
    esc_cnt = int(counts.get("escalated", 0))
    pct = float(prog.get("completion_pct", 0.0))

    eff_group_by = str(group_by or "status").strip().lower()
    if eff_group_by not in ("status", "milestone", "domain"):
        eff_group_by = "status"
    eff_milestone = str(selected_milestone or "").strip() or None

    goal_cat = prog.get("goal_catalog") if isinstance(prog.get("goal_catalog"), dict) else None
    alignment_drifts = [d for d in (prog.get("alignment_drifts") or []) if isinstance(d, dict)]
    overall = prog.get("overall") if isinstance(prog.get("overall"), dict) else None
    milestone_views_data = prog.get("milestone_views") if isinstance(prog.get("milestone_views"), dict) else None
    dep_graph = prog.get("dependency_graph") if isinstance(prog.get("dependency_graph"), dict) else None
    if dep_graph is None and isinstance(milestone_views_data, dict):
        mv_dep = milestone_views_data.get("dependency_graph")
        if isinstance(mv_dep, dict):
            dep_graph = mv_dep
    if dep_graph is None:
        dep_graph = build_dependency_graph(tasks)
    active_mv, all_mvs = resolve_active_milestone_view(milestone_views_data, eff_milestone)
    has_dep_edges = any(bool(v) for v in (dep_graph.get("depends_on") or {}).values())
    show_milestone_tab = bool(all_mvs) or has_dep_edges or eff_group_by == "milestone"

    # Extract authoritative 4-way awaiting_acceptance classification & unified buckets
    (
        bucket_by_tid,
        bucket_counts,
        acc_pol,
        acc_trg,
        acc_ip,
        run_state_reported,
        trigger_reported,
        last_rep,
    ) = _classify_board_tasks(tasks, acceptance_status)

    reviewing_cnt = bucket_counts.get("reviewing", 0)
    evidence_wait_cnt = bucket_counts.get("evidence_wait", 0)
    queued_cnt = bucket_counts.get("review_queued", 0)
    manual_cnt = bucket_counts.get("manual_acceptance", 0)
    unknown_awaiting_cnt = bucket_counts.get("awaiting_unknown", 0)
    blocked_cnt = bucket_counts.get("blocked", 0)
    parked_cnt = bucket_counts.get("parked", 0)
    blocked_summary = board_blocked_summary(tasks, goal_cat, milestone_views_data, ts_now)
    goal_blocked_heads = blocked_summary["heads"]
    goal_blocked_banner_html = _render_goal_blocked_banner(blocked_summary)
    notify_health_html = _render_notify_health_pill(notify_health, ts_now)

    goal_tasks_all = [t for t in tasks if ((t.get("context") or {}).get("goal_alignment") or {}).get("track") == "goal"]
    other_tasks_all = [t for t in tasks if ((t.get("context") or {}).get("goal_alignment") or {}).get("track") != "goal"]
    goal_open_cnt = goal_open_count(tasks)

    spec = active_project.get("spec") or active_project
    proj_cfg = active_project.get("config") or spec.get("config") or {}
    label_prefix_rules = [
        r for r in (proj_cfg.get("task_display_prefixes") or []) if isinstance(r, dict)
    ]
    category_prefix_options: list[tuple[str, str]] = []
    seen_cat_labels: set[str] = set()
    for _rule in label_prefix_rules:
        _rlbl = str(_rule.get("label") or "").strip()
        _rpre = str(_rule.get("prefix") or "").strip().upper()
        if not _rlbl or not _rpre or _rpre == "GH" or not _PREFIX_TOKEN_RE.match(_rpre):
            continue
        _rlbl_cf = _rlbl.casefold()
        if _rlbl_cf in seen_cat_labels:
            continue
        seen_cat_labels.add(_rlbl_cf)
        category_prefix_options.append((_rlbl, _rpre))
    gc_policy = resolve_goal_catalog_track_policy(proj_cfg)
    if category_prefix_options:
        cat_req_attr = " required" if gc_policy["require_category_label"] else ""
        cat_req_hint = "（必选）" if gc_policy["require_category_label"] else "（标签）"
        _cat_opt_parts = [
            '<option value="">（请选择方向分类）</option>'
            if gc_policy["require_category_label"]
            else '<option value="">（未指定方向分类）</option>'
        ]
        for _rlbl, _rpre in category_prefix_options:
            _cat_opt_parts.append(
                f'<option value="{_esc(_rlbl)}">{_esc(_rpre)} ({_esc(_rlbl)})</option>'
            )
        _cat_opts_html = "".join(_cat_opt_parts)
        new_task_category_html = (
            f'<label class="field"><span>任务方向分类{cat_req_hint}</span>'
            f'<select name="category_label" id="new-task-category" class="select-input"{cat_req_attr}>{_cat_opts_html}</select>'
            "</label>"
        )
        edit_task_category_html = (
            '<label class="field"><span>任务方向分类（标签）</span>'
            f'<select name="category_label" id="edit-task-category" aria-describedby="edit-task-category-hint" class="select-input">{_cat_opts_html}</select>'
            '<span class="muted hidden" id="edit-task-category-hint">更改分类后，任务 ID 不会自动重命名。</span>'
            "</label>"
        )
    else:
        new_task_category_html = ""
        edit_task_category_html = ""
    if gc_policy["enabled"] or goal_cat is not None:
        track_req_attr = " required" if gc_policy["require_track_label"] else ""
        track_req_hint = "（必选）" if gc_policy["require_track_label"] else "（建议选择）"
        _track_opts = [
            '<option value="">（请选择任务轨道）</option>'
            if gc_policy["require_track_label"]
            else '<option value="">（未指定轨道）</option>'
        ]
        for _tspec in gc_policy["tracks"]:
            _track_opts.append(
                f'<option value="{_esc(_tspec["track"])}">{_esc(_tspec["ui_label"])}</option>'
            )
        new_task_track_html = (
            f'<label class="field"><span>任务轨道{track_req_hint}</span>'
            f'<select name="track" id="new-task-track" class="select-input"{track_req_attr}>{"".join(_track_opts)}</select>'
            "</label>"
        )
    else:
        new_task_track_html = ""
    catalog_prefixes = _extract_catalog_prefixes(goal_cat)
    tasks = [dict(t, ui_status=bucket_by_tid[t["task_id"]]) for t in tasks]
    tasks_by_id, tasks_by_issue_num = build_task_lookup_maps(tasks)
    node_code_by_id: dict[str, str] = {}
    node_group_by_id: dict[str, str] = {}
    group_id_by_ref: dict[str, str] = {}
    if isinstance(goal_cat, dict):
        for _g in goal_cat.get("groups") or []:
            _grp_id = str(_g.get("id") or "")
            _grp_code = str(_g.get("code") or _grp_id)
            if _grp_id:
                group_id_by_ref[_grp_id] = _grp_id
                group_id_by_ref[_grp_code] = _grp_id
            for _n in _g.get("nodes") or []:
                _nid = str(_n.get("id") or "")
                _ncode = str(_n.get("code") or _nid)
                if _nid:
                    node_code_by_id[_nid] = _ncode
                    if _grp_id:
                        node_group_by_id[_nid] = _grp_id
                        node_group_by_id[_ncode] = _grp_id
        for _gap in goal_cat.get("post_gate_gaps") or []:
            if isinstance(_gap, dict) and _gap.get("id"):
                _gid = str(_gap["id"])
                node_code_by_id.setdefault(_gid, str(_gap.get("code") or _gid))

    # 1. Progress Panel + Collapsible Capability Scorecard
    prog_res = render_progress_panel(
        active_pid=active_pid,
        spec=spec,
        tasks=tasks,
        tasks_by_id=tasks_by_id,
        tasks_by_issue_num=tasks_by_issue_num,
        goal_cat=goal_cat,
        overall=overall,
        alignment_drifts=alignment_drifts,
        acc_pol=acc_pol,
        scorecard_group=scorecard_group,
        node_group_by_id=node_group_by_id,
        group_id_by_ref=group_id_by_ref,
        total=total,
        done_cnt=done_cnt,
        active_cnt=active_cnt,
        ready_cnt=ready_cnt,
        esc_cnt=esc_cnt,
        pct=pct,
        bucket_by_tid=bucket_by_tid,
        milestone_views=milestone_views_data,
        selected_milestone=eff_milestone,
        group_by=eff_group_by,
    )

    # 2. Status & AI Code Review Panel
    preland_by_tid = _extract_preland_by_tid(tasks, pre_land_status)

    review_res = render_status_and_review_panel(
        active_pid=active_pid,
        tasks=tasks,
        acceptance_status=acceptance_status,
        pre_land_status=pre_land_status,
        acc_pol=acc_pol,
        acc_trg=acc_trg,
        acc_ip=acc_ip,
        run_state_reported=run_state_reported,
        trigger_reported=trigger_reported,
        last_rep=last_rep,
        reviewing_cnt=reviewing_cnt,
        queued_cnt=queued_cnt,
        manual_cnt=manual_cnt,
        ts_now=ts_now,
    )

    # 3. Attention Section ("需要你处理")
    task_state_map = {str(t["task_id"]): str(t["state"]) for t in tasks}
    active_ops = [o for o in operations if o.get("state") in ("queued", "running", "cancel_requested", "uncertain")]
    uncertain_ops = [o for o in operations if o.get("state") == "uncertain"]
    recent_history_ops = [
        o for o in operations if o.get("state") not in ("queued", "running", "cancel_requested", "uncertain")
    ][:12]
    escalated_tasks = [t for t in tasks if t.get("state") == "escalated"]
    escalated_tids = {str(t["task_id"]) for t in escalated_tasks}

    effective_patrol_state = patrol_state if patrol_enabled else None
    attention_html = render_attention_section(
        active_pid=active_pid,
        escalated_tasks=escalated_tasks,
        uncertain_ops=uncertain_ops,
        goal_blocked_heads=goal_blocked_heads,
        tasks_by_id=tasks_by_id,
        label_prefix_rules=label_prefix_rules,
        catalog_prefixes=catalog_prefixes,
        node_code_by_id=node_code_by_id,
        ts_now=ts_now,
    )


    leases = prog.get("active_leases") or []
    lease_acquired_by_tid = _build_lease_acquired_map(leases)
    group_by_bar_html = _render_group_by_bar(
        active_pid=active_pid,
        group_by=eff_group_by,
        show_milestone_tab=show_milestone_tab,
        all_mvs=all_mvs,
        active_mv=active_mv,
        selected_milestone=eff_milestone,
        has_dep_edges=has_dep_edges,
    )
    sync_button = (
        f'<button type="button" class="btn btn-ghost btn-sm js-trigger-sync" data-project="{_esc(active_pid)}">同步 GitHub Issues</button>'
        if str(spec.get("provider") or "").lower() == "github" else ""
    )
    project_empty_html = (
        f'<section class="card empty-card{" hidden" if tasks else ""}" id="project-empty"><h2>项目已接入</h2>'
        f'<p>默认分支 <code>{_esc(spec.get("default_branch", "main"))}</code> · 验证命令 {_esc(_verify_names(proj_cfg))}</p>'
        '<div class="actions-row empty-actions"><button type="button" class="btn btn-primary btn-sm js-trigger-new-task">'
        f'新建首个任务</button>{sync_button}</div></section>'
    )
    groups_html = render_task_groups(
        active_pid=active_pid,
        tasks=tasks,
        goal_cat=goal_cat,
        goal_open_cnt=goal_open_cnt,
        bucket_by_tid=bucket_by_tid,
        task_state_map=task_state_map,
        ready_next_ids=ready_next_ids,
        escalated_tids=escalated_tids,
        label_prefix_rules=label_prefix_rules,
        catalog_prefixes=catalog_prefixes,
        node_code_by_id=node_code_by_id,
        acc_pol=acc_pol,
        ts_now=ts_now,
        group_by=eff_group_by,
        milestone_view=active_mv,
        dependency_graph=dep_graph,
        tasks_by_id=tasks_by_id,
        selected_task=selected_task,
        lease_acquired_by_tid=lease_acquired_by_tid,
        pre_land_review_enabled=is_pre_land_review_enabled(proj_cfg),
        patrol_enabled=patrol_enabled,
        patrol_state=effective_patrol_state,
        goal_blocked_heads=goal_blocked_heads,
        preland_by_tid=preland_by_tid,
        scored_catalog=is_scored_goal_catalog(proj_cfg),
    )

    # 5. Status/Scope Select Dropdowns
    status_opts_html, scope_select_html = render_filter_controls(
        total=visible_total,
        esc_cnt=esc_cnt,
        reviewing_cnt=reviewing_cnt,
        evidence_wait_cnt=evidence_wait_cnt,
        manual_cnt=manual_cnt,
        queued_cnt=queued_cnt,
        unknown_awaiting_cnt=unknown_awaiting_cnt,
        active_cnt=active_cnt,
        ready_cnt=ready_cnt,
        blocked_cnt=blocked_cnt,
        parked_cnt=parked_cnt,
        pending_cnt=pending_cnt,
        done_cnt=done_cnt,
        goal_cat=goal_cat,
        goal_tasks_count=len(goal_tasks_all),
        other_tasks_count=len(other_tasks_all),
    )

    delivery_slot_html = render_delivery_panel(
        active_project=active_project,
        spec=spec,
        proj_cfg=proj_cfg,
        tasks=tasks,
        operations=operations,
        active_ops=active_ops,
        recent_history_ops=recent_history_ops,
        leases=leases,
        ts_now=ts_now,
    )

    dmode = delivery_mode_for(spec.get("provider"), active_project.get("effective_policy") or proj_cfg)
    prompt_kw = dict(default_branch=str(spec.get("default_branch") or "main"), delivery_mode=dmode, has_compound=show_compound, has_goal_catalog=goal_cat is not None, has_pre_land_review=is_pre_land_review_enabled(proj_cfg))
    goal_prompt_targets = collect_goal_prompt_targets(tasks, milestone_views_data)

    overview_cls = "overview-grid has-status" if review_res.status_panel_html else "overview-grid"
    att_cnt = len(escalated_tasks) + len(uncertain_ops)
    blocked_heads_cnt = len(goal_blocked_heads)
    review_queue_total = reviewing_cnt + evidence_wait_cnt + queued_cnt + unknown_awaiting_cnt

    if compound_overview is not None:
        compound_slot_html = render_compound_panel(compound_overview, active_pid=active_pid, ts_now=ts_now)
    else:
        compound_slot_html = """
        <div class="view-slot slot-compound" data-views="compound" id="compound-view">
          <section class="compound-shell" id="compound-panel" data-compound-scope="project">
            <div id="compound-panel-body"><button type="button" class="btn js-compound-refresh">加载知识沉淀</button></div>
          </section>
        </div>"""
    active_cards, pending_proposals, any_due = compound_nav_counts(compound_overview, active_pid)
    compound_badge = f"{active_cards} 卡 · {pending_proposals} 提案" if compound_overview is not None else ""
    scored_cat = is_scored_goal_catalog(proj_cfg)
    scorecard_body_html, cat_detail_open = compose_scorecard_body_html(
        active_pid=active_pid, tasks=tasks, label_prefix_rules=label_prefix_rules, catalog_prefixes=catalog_prefixes,
        goal_scorecard_html=prog_res.goal_scorecard_html, goal_cat=goal_cat, scored_catalog=scored_cat, scorecard_group=scorecard_group, scorecard_category=scorecard_category, selected_milestone=str(active_mv["id"]).strip() if (eff_milestone and active_mv and active_mv.get("id")) else eff_milestone,
    )
    board_view = "scorecard" if (scorecard_group is not None or cat_detail_open) else "tasks"
    if initial_view == "compound":
        board_view = "compound"
    show_review = _show_review(acc_pol, proj_cfg, last_rep, acc_ip, pre_land_status, tasks)
    summary = {**(active_project.get("ui_summary") or {}), "open": sum(t.get("state") not in TERMINAL_TASK_STATES for t in tasks),
               "inbox": inbox_count(len(escalated_tasks), len(uncertain_ops), blocked_heads_cnt, manual_cnt),
               "escalated": len(escalated_tasks), "uncertain": len(uncertain_ops), "manual": manual_cnt,
               "goal_blocked_heads_count": blocked_heads_cnt, "goal_blocked_heads": goal_blocked_heads[:5], "active": active_cnt}
    projects = [{**p, "ui_summary": {**(p.get("ui_summary") or {}), **summary}}
                if p["project_id"] == active_pid else p for p in projects]
    topbar = _board_topbar(projects, active_project, health, portal_url, portal_label, user_login, sync_status, ts_now,
                          show_compound=show_compound, show_review=show_review, show_goal=goal_cat is not None)
    sidebar_html, cross_project_inbox_html, inbox_nudge_html, other_attn_total = render_sidebar_and_cross_project(
        show_compound=show_compound, compound_badge_text=compound_badge, compound_badge_accent=bool(pending_proposals or any_due),
        projects=projects,
        active_pid=active_pid,
        active_project=active_project,
        spec=spec,
        health=health,
        portal_url=portal_url, portal_label=portal_label,
        user_login=user_login,
        sync_status=sync_status,
        goal_cat=goal_cat,
        review_panel_html=review_res.review_panel_html if show_review else "",
        tasks=tasks,
        escalated_tasks=escalated_tasks,
        uncertain_ops=uncertain_ops,
        goal_blocked_heads=goal_blocked_heads,
        active_ops=[op for op in active_ops if op.get("kind") in ("verify", "deliver")],
        sidebar_progress_sub=prog_res.sidebar_progress_sub,
        sidebar_progress_title=prog_res.sidebar_progress_title,
        sidebar_has_goal=prog_res.has_goal,
        scored_catalog=scored_cat,
        patrol_count=len((effective_patrol_state or {}).get("findings", ())),
        total=visible_total,
        active_cnt=active_cnt,
        manual_cnt=manual_cnt,
        goal_open_cnt=goal_open_cnt,
        review_queue_total=review_queue_total,
        ts_now=ts_now,
    )

    gh_sync_cfg = proj_cfg.get("github_sync") if isinstance(proj_cfg.get("github_sync"), dict) else {}
    modals_html = render_modals(
        active_pid=active_pid,
        new_task_category_html=new_task_category_html,
        new_task_track_html=new_task_track_html,
        edit_task_category_html=edit_task_category_html,
        goal_prompt_targets=goal_prompt_targets, prompt_kw=prompt_kw,
        is_github_provider=str(spec.get("provider") or "").lower() == "github",
        auto_close_on_complete=bool(gh_sync_cfg.get("auto_close_on_complete", False)),
    )

    modals_html += render_milestone_editor_modal(active_pid=active_pid, tasks=tasks, dep_graph=dep_graph, milestone_views_cfg=proj_cfg.get("milestone_views"))
    has_milestone_panel = (not (goal_cat is not None and scored_cat)) and active_mv is not None
    board_rev_attr = f' data-board-revision="{_esc(board_revision)}"' if board_revision else ""
    milestone_panel_attr = ' data-has-milestone-panel="1"' if has_milestone_panel else ""
    scorecard_head_views = "scorecard tasks" if has_milestone_panel else "scorecard"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <link rel="manifest" href="/app.webmanifest" crossorigin="use-credentials">
  <meta name="apple-mobile-web-app-title" content="TaskBoard">
  <title>{_esc(active_pid)} · DCP TaskBoard</title>
  <link rel="icon" type="image/png" sizes="128x128" href="{asset_url('favicon.png')}">
  <link rel="apple-touch-icon" type="image/png" sizes="180x180" href="{asset_url('apple-touch-icon.png')}">
  <link rel="stylesheet" href="{asset_url('app.css')}"><link rel="stylesheet" href="{asset_url('settings.css')}">
</head>
<body data-active-project="{_esc(active_pid)}" data-view="{board_view}" data-layout="list" data-project-task-count="{len(tasks)}" data-group-by="{_esc(eff_group_by)}"{milestone_panel_attr}{board_rev_attr} data-attention-count="{att_cnt}" data-blocked-heads-count="{blocked_heads_cnt}" data-manual-count="{manual_cnt}" data-other-attention-count="{other_attn_total}" data-rendered-at="{int(ts_now)}">
  <a class="skip-link" href="#main-content">跳至主要内容</a>
  {topbar}

  <div class="app-shell">
    {sidebar_html}

    <main class="app-main" id="main-content" tabindex="-1">
      <div class="main-header desktop-only">
        <div class="main-header-left">
          <button type="button" class="crumb-project crumb-project-btn js-nav-view" data-nav-view="tasks" title="返回任务看板首页">{_render_project_inline_logo(active_project, cls="crumb-proj-logo", size=16)}{_esc(active_pid)}</button>
          <span class="crumb-sep" aria-hidden="true">/</span>
          <h1 class="main-view-title" id="main-view-title">{'知识沉淀' if board_view == 'compound' else '全部任务'}</h1>
          <span class="header-count" id="header-match-count">{_esc(compound_badge) if board_view == 'compound' else visible_total}</span>
        </div>
        <div class="main-header-right">
          <div class="header-task-controls view-only-tasks" id="desktop-header-controls"></div>
          <div class="layout-switch view-only-tasks" role="group" aria-label="切换看板、列表或依赖图视图">
            <button type="button" class="layout-btn is-active" data-layout-mode="board" title="4 列全景看板 (k 任意页面直达 / b 切换列表)">看板</button>
            <button type="button" class="layout-btn" data-layout-mode="list" title="每行一项任务，便于逐条浏览（b 切换）">列表</button>
            <button type="button" class="layout-btn" data-layout-mode="dag" title="交互式任务依赖图 (g 任意页面直达)">依赖图</button>
          </div>
          <button type="button" class="btn btn-primary btn-xs js-trigger-new-task">+ 新建</button>
        </div>
      </div>

      <div class="main-scroll">
        <div class="container">
          <div class="board-view-intro">{_view_leads()}</div>
          <div class="toast-bar"><span class="status-toast" id="status-toast" role="status" aria-live="polite"></span></div>
          <div class="detail-drift-warn hidden" id="github-writeback" role="status">
            <span></span><button type="button" id="github-retry" class="btn btn-ghost btn-sm">仅重试 GitHub 回写</button>
            <button type="button" id="github-dismiss" class="btn btn-subtle btn-sm">忽略</button>
          </div>
          <div class="board-stale-banner hidden" id="board-stale-banner" role="status" aria-live="polite">
            <span id="board-stale-text">看板有新进展</span>
            <div class="board-stale-actions">
              <button type="button" class="btn btn-primary btn-xs js-trigger-refresh" id="btn-board-stale-refresh">立即同步</button>
              <button type="button" class="icon-btn board-stale-dismiss" id="btn-board-stale-dismiss" title="暂不刷新" aria-label="暂不刷新">✕</button>
            </div>
          </div>

          <div class="view-slot" data-views="tasks">
            <nav class="phone-board-links" aria-label="看板快捷导航">
              <a href="#task-search">搜索任务</a>
              <a href="#board-group-bar">任务分组</a>
            </nav>
          </div>
          <div class="view-slot" data-views="inbox" id="board-health">{render_bottlenecks((effective_patrol_state or {}).get("findings", []))}</div>
          <div class="view-slot slot-nudge" data-views="tasks">
            {inbox_nudge_html}
          </div>
          {f'<div class="view-slot slot-goal-blocked" data-views="goal">{goal_blocked_banner_html}</div>' if goal_blocked_banner_html else ''}
          {f'<div class="view-slot slot-notify-health" data-views="inbox tasks goal">{notify_health_html}</div>' if notify_health_html else ''}

          <div class="view-slot slot-attention" data-views="inbox">
            {attention_html}
            {cross_project_inbox_html}
          </div>

          <div class="{overview_cls} slot-overview">
            <div class="view-slot slot-scorecard-head" data-views="{scorecard_head_views}">
              {prog_res.progress_panel_html}
            </div>
            <div class="view-slot slot-review-head" data-views="review">
              {review_res.status_panel_html}
            </div>
          </div>

          <div class="view-slot slot-scorecard-body" data-views="scorecard">
            {scorecard_body_html}
          </div>

          <div class="view-slot slot-tasks" data-views="inbox tasks goal review">
            <section class="workspace-bar" id="task-workspace" aria-label="任务筛选">
              <div class="toolbar" id="task-toolbar">
                <div class="search-wrap">
                  <input type="search" id="task-search" class="search-input" aria-label="搜索任务、编号或路径" placeholder="搜索…">
                  <kbd class="search-kbd desktop-only" aria-hidden="true">/</kbd>
                </div>
                {'<button type="button" class="btn mobile-dag-entry" id="mobile-dag-open">依赖图</button>' if eff_group_by == "status" else ""}
                <details class="filter-popover" id="filter-popover">
                  <summary class="filter-trigger" id="filter-trigger" aria-label="展开状态与范围筛选">
                    <span>筛选</span>
                    <span class="filter-active-count hidden" id="filter-active-count"></span>
                  </summary>
                  <div class="filter-popover-body">
                    <div class="toolbar-controls">
                      <label class="filter-field">
                        <span class="filter-field-label desktop-only">状态</span>
                        <select id="filter-status" class="select-input filter-select" aria-label="按状态筛选">
                          {status_opts_html}
                        </select>
                      </label>
                      {f'<label class="filter-field"><span class="filter-field-label desktop-only">范围</span>{scope_select_html}</label>' if scope_select_html else ''}
                      <span class="toolbar-count muted mobile-only-count" id="task-match-count">显示 {visible_total} 个任务</span>
                    </div>
                    <div class="filter-popover-foot">
                      <button type="button" class="btn btn-subtle btn-xs js-clear-filters">清除筛选</button>
                    </div>
                  </div>
                </details>
              </div>
            </section>

            {group_by_bar_html}

            {project_empty_html}
            <section class="board-sections" id="list-board" aria-label="任务看板">
              {groups_html}
            </section>

            <section class="kanban-board hidden" id="kanban-board" aria-label="多列流水线看板"></section>

            <section class="dag-board hidden" id="dag-board" aria-label="任务依赖图"></section>

            <dialog id="mobile-dag" aria-labelledby="mobile-dag-heading">
              <header class="mobile-dag-head">
                <button type="button" id="mobile-dag-back">‹ 返回</button>
                <strong id="mobile-dag-heading">依赖图</strong>
                <button type="button" class="js-trigger-refresh">刷新</button>
                <button type="button" id="mobile-dag-search-toggle" aria-expanded="false" aria-controls="mobile-dag-search">搜索</button>
                <button type="button" id="mobile-dag-more" aria-expanded="false" aria-controls="mobile-dag-options">更多</button>
              </header>
              <div id="mobile-dag-search" hidden>
                <input type="search" aria-label="搜索依赖图任务" placeholder="搜索任务名称或编号" autocomplete="off">
                <div class="mobile-dag-results"></div>
              </div>
              <section id="mobile-dag-sheet" aria-label="任务关系" hidden>
                <header>
                  <strong class="mobile-dag-task-id"></strong>
                  <button type="button" id="mobile-dag-detail">查看任务详情</button>
                  <button type="button" id="mobile-dag-expand" aria-expanded="false">展开</button>
                  <button type="button" id="mobile-dag-collapse">收起</button>
                </header>
                <div class="mobile-dag-sheet-body" tabindex="0">
                  <h2></h2><div class="mobile-dag-relations"></div>
                </div>
              </section>
            </dialog>

            <dialog id="mobile-task-detail" aria-labelledby="inspector-title"></dialog>

            <section class="list-empty-state hidden" id="list-empty-state" aria-live="polite">
              <p class="list-empty-title" id="list-empty-title">没有匹配的任务</p>
              <p class="muted list-empty-sub" id="list-empty-sub">当前筛选条件下暂无结果。</p>
              <div class="actions-row empty-actions">
                <button type="button" class="btn btn-ghost btn-sm js-clear-filters" id="btn-empty-clear">清除筛选</button>
                <button type="button" class="btn btn-primary btn-sm js-nav-view hidden" id="btn-empty-all-tasks" data-nav-view="tasks">查看全部任务</button>
              </div>
            </section>
          </div>
          {delivery_slot_html}
          {compound_slot_html}
        </div>
      </div>
    </main>

    <aside class="inspector-pane" id="inspector-pane" aria-label="任务详情检查器" aria-hidden="true">
      <div class="inspector-header">
        <div class="inspector-head-left">
          <span id="inspector-id"></span>
          <span id="inspector-badges"></span>
        </div>
        <div class="inspector-head-right">
          <button type="button" class="icon-btn" id="inspector-prev" title="上一条任务 (↑)" aria-label="上一条任务">↑</button>
          <button type="button" class="icon-btn" id="inspector-next" title="下一条任务 (j / ↓)" aria-label="下一条任务">↓</button>
          <button type="button" class="icon-btn" id="inspector-close" title="关闭检查器 (Esc)" aria-label="关闭检查器">✕</button>
        </div>
      </div>
      <div class="inspector-scroll">
        <h2 class="inspector-title" id="inspector-title" tabindex="-1"></h2>
        <p class="inspector-hint hidden" id="inspector-hint"></p>
        <div id="inspector-update" class="detail-drift-warn hidden" role="status">
          任务已更新，请重新核对后再提交。
          <button type="button" class="btn btn-ghost btn-sm" id="inspector-refresh">放弃草稿并刷新详情</button>
        </div>
        <div class="inspector-body" id="inspector-body">
          <p class="muted">点击左侧任意任务查看详情。</p>
        </div>
      </div>
    </aside>
  </div>
  {modals_html}

  <script src="{asset_url('app.js')}" defer></script>
</body>
</html>
"""


__all__ = ["_render_portal_nav_bar", "build_live_board_state", "render_board_page", "render_error_page"]
