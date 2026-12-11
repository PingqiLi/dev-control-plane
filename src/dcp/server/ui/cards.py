"""Attention cards, task groups/cards, and status/scope filter controls."""

from __future__ import annotations

from collections import deque
import json
import re
from typing import Any
from urllib.parse import quote

from ...core.tasks import get_effective_block_kind
from ...core.tasks.fsm import TERMINAL_TASK_STATES
from ...core.tasks.models import build_spec_status
from ...pipeline.patrol import index_patrol_findings_by_task

from .common import (
    _clean_display_title,
    _clean_inline_markdown,
    _esc,
    _escalation_source_chip_parts,
    _extract_manual_hint,
    _fmt_age,
    _fmt_duration_minutes,
    _fmt_elapsed_short,
    _format_harness_label,
    _has_raw_tech_noise,
    _humanize_task_hint,
    _is_consolidated_task,
    _local_short_id,
    _plain_task_display_id,
    _priority_badge,
    _project_task_ui,
    _render_escalation_source_html,
    _render_single_id,
    _resolve_active_assignee,
    _resolve_active_claimed_at,
    _resolve_task_prefix,
    _safe_http_url,
    _truncate_text,
)
from .task_tree import GoalNavigation
from .category_progress import resolve_domain_group as _resolve_domain_group
from .details import WAIVER_LABELS, active_waiver_badge, render_task_details_html
from .md_frontmatter import build_issue_task_map, frontmatter_issue_task_map


DECISION_CONSEQUENCES = {
    "cancel": "取消任务", "cancel_task": "取消任务",
    "release_lock": "释放路径锁", "release_paths": "释放路径锁",
    "block_and_release_lease": "挂起任务并释放路径锁",
    "waive": "豁免预审", "skip_review": "跳过预审", **WAIVER_LABELS,
    "allow_land_and_split_followup": "授权经 CI 合入并拆分后续任务",
    "accept_and_split_followup": "验收通过主单并拆分后续任务",
    "approve_accept": "核销验收得分", "complete": "标记任务完成",
    "approve_and_unblock": "批准任务并解除阻塞",
}


def render_attention_section(
    *,
    active_pid: str,
    escalated_tasks: list[dict[str, Any]],
    uncertain_ops: list[dict[str, Any]],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    node_code_by_id: dict[str, str],
    ts_now: float,
    goal_blocked_heads: list[dict[str, Any]] | None = None,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Render the unified '需要你决策' and '主线外部阻塞卡点' inbox sections."""
    heads = [h for h in (goal_blocked_heads or ()) if isinstance(h, dict) and str(h.get("task_id") or "").strip()]
    if not escalated_tasks and not uncertain_ops and not heads:
        return ""
    cards: list[str] = []
    for t in escalated_tasks:
        tid = str(t["task_id"])
        t_ctx = t.get("context") or {}
        decision_id = str(t_ctx.get("decision_id") or "").strip()
        exp_upd = t.get("updated_at")
        p_lbl, _ = _priority_badge(int(t.get("priority", 100)))
        disp_title = _clean_display_title(
            str(t.get("title") or ""),
            issue_number=t_ctx.get("issue_number"),
            priority_label=p_lbl,
        )
        t_prefix = _resolve_task_prefix(t, label_prefix_rules, catalog_prefixes=catalog_prefixes)
        single_id_html = _render_single_id(t, prefix=t_prefix)
        signoff_pending = t_ctx.get("human_signoff_pending") if isinstance(t_ctx.get("human_signoff_pending"), dict) else None
        decision_qs = [q for q in (t_ctx.get("decision_questions") or []) if isinstance(q, dict) and str(q.get("question") or "").strip()]
        rev_fb = t_ctx.get("review_feedback") if isinstance(t_ctx.get("review_feedback"), dict) else None
        source_html = _render_escalation_source_html(
            t_ctx, escalation_reason=t.get("escalation_reason")
        )
        complete_button = (
            f'<button type="button" class="btn btn-ghost btn-sm js-quick-complete" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">标记任务完成</button>'
        )
        if signoff_pending is not None:
            node_chips = "".join(
                f'<span class="chip chip-goal">{_esc(node_code_by_id.get(str(nid), str(nid)))}</span>'
                for nid in (signoff_pending.get("node_ids") or [])
            )
            sum_items = "".join(f"<li>{_esc(s)}</li>" for s in (signoff_pending.get("summaries") or [])[:6])
            sum_block = f'<ul class="ac-list signoff-summaries">{sum_items}</ul>' if sum_items else ""
            cards.append(
                f"""
<article class="attention-item signoff-card" id="attention-task-{_esc(tid)}" data-attention-task="{_esc(tid)}" data-decision-id="{_esc(decision_id)}" data-expected-updated-at="{_esc(exp_upd)}">
  <div class="attention-head">
    <span class="badge st-awaiting">AI 复审已通过 · 人工签收</span>
    {single_id_html}
    {node_chips}
  </div>
  <h3 class="attention-title">{_esc(disp_title)}</h3>
  {source_html}
  <p class="attention-reason">{_esc(t.get("escalation_reason") or "AI 复审已通过，批准后才会计入准入分数")}</p>
  {sum_block}
  <div class="decision-footer">
    <input type="text" class="text-input js-signoff-note" placeholder="可选：填写确认备注或打回要求">
    <div class="actions-row">
      <button type="button" class="btn btn-success btn-sm js-signoff-action" data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-decision-action="approve_accept">批准并核销得分</button>
      <button type="button" class="btn btn-danger-outline btn-sm js-signoff-action" data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-decision-action="requeue">打回返工</button>
    </div>
  </div>
</article>"""
            )
        elif decision_qs:
            arb_meta = (
                t_ctx.get("rework_arbitration_meta")
                if isinstance(t_ctx.get("rework_arbitration_meta"), dict)
                else None
            )
            has_arb_question = any(str(q.get("id") or "").strip() == "rework_arbitration" for q in decision_qs)
            arb_summary_html = ""
            if arb_meta is not None or has_arb_question:
                if arb_meta is not None:
                    rej_n = int(arb_meta.get("reject_count") or t_ctx.get("review_reject_count") or 0)
                    blk_n = int(arb_meta.get("blocker_count") or 0)
                    maj_n = int(arb_meta.get("major_count") or 0)
                else:
                    rej_n = int(t_ctx.get("review_reject_count") or 0)
                    last_acc_ctx = (
                        t_ctx.get("last_acceptance_review")
                        if isinstance(t_ctx.get("last_acceptance_review"), dict)
                        else None
                    )
                    fb_findings = (
                        (rev_fb.get("findings") if isinstance(rev_fb, dict) else None)
                        or (last_acc_ctx.get("findings") if last_acc_ctx is not None else None)
                        or []
                    )
                    blk_n = sum(
                        1
                        for f in fb_findings
                        if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "blocker"
                    )
                    maj_n = sum(
                        1
                        for f in fb_findings
                        if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "major"
                    )
                blk_cls = "arb-pill arb-pill-blocker" if blk_n > 0 else "arb-pill arb-pill-neutral"
                maj_cls = "arb-pill arb-pill-major" if maj_n > 0 else "arb-pill arb-pill-neutral"
                arb_summary_html = (
                    '<div class="arb-summary-bar" aria-label="验收打回与缺陷分布">'
                    f'<span class="arb-pill arb-pill-round">连续打回 {rej_n} 次</span>'
                    f'<span class="{blk_cls}">Blocker {blk_n}</span>'
                    f'<span class="{maj_cls}">Major {maj_n}</span>'
                    "</div>"
                )

            q_blocks: list[str] = []
            initial_answered = 0
            initial_selected_action = ""
            for q_idx, q in enumerate(decision_qs, 1):
                qid = str(q.get("id") or f"q{q_idx}")
                q_text = str(q.get("question") or "")
                is_multi = bool(q.get("multi_select", False))
                inp_type = "checkbox" if is_multi else "radio"
                inp_name = f"q_{tid}_{q_idx}"
                q_src = f'<span class="q-source">{_esc(q.get("source"))}</span>' if q.get("source") else ""
                mode_hint = "多选" if is_multi else "单选"
                opt_cards: list[str] = []
                prechecked_in_q = False
                for o_idx, opt in enumerate(q.get("options") or [], 1):
                    if not isinstance(opt, dict):
                        continue
                    o_lbl = str(opt.get("label") or "").strip()
                    if not o_lbl:
                        continue
                    option_id = str(opt.get("id") or "").strip() or o_lbl
                    o_det = str(opt.get("detail") or "").strip()
                    is_rec = bool(opt.get("recommended", False))
                    opt_action = str(opt.get("action") or "").strip().lower()
                    opt_action_attr = f' data-option-action="{_esc(opt_action)}"' if opt_action else ""
                    consequence = DECISION_CONSEQUENCES.get(opt_action) or DECISION_CONSEQUENCES.get(option_id.lower())
                    risk_attr = f' data-consequence="{_esc(consequence)}"' if consequence else ""
                    should_precheck = (
                        (not is_multi)
                        and not consequence
                        and is_rec
                        and (not prechecked_in_q)
                        and (opt_action in {"requeue", "keep_current_plan", "apply_guidance_and_requeue",
                                            "lock_rework_checklist", "rerun_acceptance"}
                             or (not opt_action and qid == "rework_arbitration"))
                    )
                    if should_precheck:
                        prechecked_in_q = True
                        if opt_action and not initial_selected_action:
                            initial_selected_action = opt_action
                    lbl_classes = ["option-card"]
                    if is_rec:
                        lbl_classes.append("is-recommended")
                    if should_precheck:
                        lbl_classes.append("is-selected")
                    checked_attr = " checked" if should_precheck else ""
                    rec_pill = '<span class="opt-rec">推荐</span>' if is_rec else ""
                    det_html = f'<span class="opt-detail">{_esc(o_det)}</span>' if o_det else ""
                    opt_cards.append(
                        f"""
        <label class="{" ".join(lbl_classes)}" data-opt-idx="{o_idx}">
          <input type="{inp_type}" class="opt-input" name="{_esc(inp_name)}" value="{_esc(o_lbl)}" data-option-id="{_esc(option_id)}"{opt_action_attr}{risk_attr}{checked_attr}>
          <span class="opt-body">
            <span class="opt-title-row"><span class="opt-label">{_esc(o_lbl)}</span>{rec_pill}</span>
            {det_html}
          </span>
        </label>"""
                    )
                if prechecked_in_q:
                    initial_answered += 1
                q_blocks.append(
                    f"""
    <fieldset class="decision-q" data-qid="{_esc(qid)}" data-question="{_esc(q_text)}" data-multi="{1 if is_multi else 0}">
      <legend class="q-head">
        <span class="q-num">Q{q_idx}</span>
        <span class="q-title">{_esc(q_text)}</span>
        <span class="q-mode">{mode_hint}</span>
        {q_src}
      </legend>
      <div class="option-list">{"".join(opt_cards)}</div>
      <input type="text" class="text-input q-custom-input" placeholder="自定义补充或填写其他方案（可选）">
    </fieldset>"""
                )
            fb_drawer = ""
            if rev_fb and (rev_fb.get("findings") or rev_fb.get("summaries")):
                fb_lines = [
                    f'<li><span class="badge st-escalated">{_esc(f.get("severity"))}</span> <code>{_esc(f.get("location"))}</code> {_esc(f.get("detail"))}</li>'
                    for f in (rev_fb.get("findings") or [])[:8]
                    if isinstance(f, dict)
                ]
                if fb_lines:
                    fb_drawer = (
                        f'<details class="history-drawer"><summary>查看复审依据（{len(fb_lines)} 条）</summary>'
                        f'<ul class="ac-list">{"".join(fb_lines)}</ul></details>'
                    )
            q_progress_pill = (
                f'<span class="meta-pill js-q-progress">已答 {initial_answered}/{len(decision_qs)} 问</span>'
                if len(decision_qs) > 1
                else ""
            )
            submit_label_map = {
                "approve_and_unblock": "批准并解除阻塞",
                "cancel_task": "放弃并取消任务",
                "accept_and_split_followup": "验收通过主单并拆 P2 follow-up",
                **WAIVER_LABELS,
                "allow_land_and_split_followup": "授权经 CI 合入并拆 P2 follow-up",
                "lock_rework_checklist": "锁定缺陷清单放回返工",
                "apply_guidance_and_requeue": "应用指导并放回继续",
                "block_and_release_lease": "挂起任务并释放路径锁",
                "keep_current_plan": "维持原方案继续",
                "rerun_acceptance": "重新运行验收",
                "requeue": "提交决策并放回待开发",
            }
            submit_label = submit_label_map.get(initial_selected_action, "提交决策并放回待开发")
            if has_arb_question:
                dec_badge = "返工仲裁 · 需你决策"
            else:
                dec_badge = f"需你决策 · {len(decision_qs)} 问"
            cards.append(
                f"""
<article class="attention-item decision-card" id="attention-task-{_esc(tid)}" data-attention-task="{_esc(tid)}" data-decision-id="{_esc(decision_id)}" data-expected-updated-at="{_esc(exp_upd)}">
  <div class="attention-head">
    <span class="badge st-escalated">{_esc(dec_badge)}</span>
    {single_id_html}
    {q_progress_pill}
  </div>
  <h3 class="attention-title">{_esc(disp_title)}</h3>
  {source_html}
  {arb_summary_html}
  <p class="attention-reason">{_esc(t.get("escalation_reason") or "需要你决策后继续推进")}</p>
  {fb_drawer}
  <form class="decision-form js-decision-form" data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-total-q="{len(decision_qs)}" data-decision-id="{_esc(decision_id)}" data-expected-updated-at="{_esc(exp_upd)}">
    {"".join(q_blocks)}
    <div class="decision-footer">
      <textarea name="custom_note" class="text-input decision-note" rows="2" placeholder="补充整体说明（可选）"></textarea>
      <div class="actions-row">
        <button type="submit" class="btn btn-primary btn-sm" data-default-label="{_esc(submit_label)}">{_esc(submit_label)}</button>
        {complete_button}
      </div>
    </div>
  </form>
</article>"""
            )
        else:
            raw_att_reason = str(t.get("escalation_reason") or "").strip()
            if raw_att_reason and _has_raw_tech_noise(raw_att_reason):
                att_reason_txt = _humanize_task_hint(raw_att_reason)
                att_raw_drawer = (
                    f'<details class="detail-snapshot"><summary>查看原始技术详情</summary>'
                    f'<pre class="detail-pre">{_esc(raw_att_reason)}</pre></details>'
                )
            else:
                att_reason_txt = raw_att_reason or "重试次数已达上限或需要人工决策"
                att_raw_drawer = ""
            cards.append(
                f"""
<article class="attention-item" id="attention-task-{_esc(tid)}" data-attention-task="{_esc(tid)}" data-decision-id="{_esc(decision_id)}" data-expected-updated-at="{_esc(exp_upd)}">
  <div class="attention-head">
    <span class="badge st-escalated">需你决策</span>
    {single_id_html}
  </div>
  <h3 class="attention-title">{_esc(disp_title)}</h3>
  {source_html}
  <p class="attention-reason">{_esc(att_reason_txt)}</p>
  {att_raw_drawer}
  <div class="attention-meta muted">失败次数：{_esc(t.get("failure_count", 0))}/{_esc(t.get("max_auto_retries", 3))} · {_fmt_age(t.get("updated_at"), ts_now)}更新</div>
  <form class="inline-action-form js-task-action" data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-action="requeue">
    <input type="text" name="note" class="text-input" placeholder="补充指导意见（可选）">
    <button type="submit" class="btn btn-primary btn-sm">放回待开发重试</button>
    {complete_button}
  </form>
</article>"""
            )
    for op in uncertain_ops:
        cards.append(
            f"""
<article class="attention-item attention-op" id="operation-{_esc(op['operation_id'])}">
  <div class="attention-head">
    <span class="badge st-escalated">交付核实</span>
    <code class="tid">{_esc(op["operation_id"])}</code>
    <strong>{_esc(op["kind"])} · {_esc(op["aggregate_key"])}</strong>
  </div>
  <a href="/ui/projects/{quote(active_pid, safe='')}?view=infra&amp;operation_id={quote(str(op['operation_id']), safe='')}">查看持锁资源</a>
  <p class="attention-reason">外部操作结果未知（v{_esc(op.get("version"))}），请核实后通过 <code>dcp recover resolve</code> 结算，不要盲目重试。</p>
</article>"""
        )
    sections: list[str] = []
    total_att = len(escalated_tasks) + len(uncertain_ops)
    if total_att > 0:
        sections.append(
            f"""
<section class="card attention-banner" id="attention-section" aria-label="需要你决策">
  <div class="section-head">
    <div class="attention-title-wrap">
      <h2>需要你决策（<span id="attention-remaining-count">{total_att}</span>）</h2>
    </div>
    <button type="button" class="btn btn-primary btn-sm hidden" id="btn-attention-refresh">刷新看板</button>
  </div>
  <div class="attention-list">{''.join(cards)}</div>
</section>"""
        )

    if heads:
        head_cards: list[str] = []
        t_map = tasks_by_id or {}
        for h in heads:
            hid = str(h["task_id"])
            task_obj = t_map.get(hid) or {"task_id": hid, "title": h.get("title") or hid, "priority": h.get("priority", 100), "context": {}}
            t_ctx = task_obj.get("context") or {}
            p_lbl, _ = _priority_badge(int(task_obj.get("priority", h.get("priority", 100))))
            disp_title = _clean_display_title(
                str(task_obj.get("title") or h.get("title") or hid),
                issue_number=t_ctx.get("issue_number"),
                priority_label=p_lbl,
            )
            t_prefix = _resolve_task_prefix(task_obj, label_prefix_rules, catalog_prefixes=catalog_prefixes)
            single_id_html = _render_single_id(task_obj, prefix=t_prefix)
            dur_s = float(h.get("blocked_duration_seconds") or 0.0)
            dur_pill = f'<span class="meta-pill">已阻塞 {_esc(_fmt_elapsed_short(dur_s))}</span>' if dur_s >= 60.0 else '<span class="meta-pill">刚刚阻塞</span>'
            ds_cnt = int(h.get("downstream_count") or 0)
            ag_cnt = int(h.get("affected_goal_count") or 0)
            impact_parts = []
            if ds_cnt > 0:
                impact_parts.append(f"阻塞下游 {ds_cnt} 项")
            if ag_cnt > 0:
                impact_parts.append(f"涉及 {ag_cnt} 项核心目标")
            impact_pill = f'<span class="meta-pill">{_esc(" · ".join(impact_parts))}</span>' if impact_parts else ""
            reason_txt = _clean_inline_markdown(str(h.get("blocked_reason") or "等待外部条件满足"))
            ds_ids = [str(x) for x in (h.get("downstream_task_ids") or ()) if str(x).strip()]
            ds_chips = "".join(
                f'<button type="button" class="dep-chip dep-chip-down js-jump-task" data-jump-task-id="{_esc(did)}">{_esc(did)}</button>'
                for did in ds_ids[:4]
            )
            if len(ds_ids) > 4:
                ds_chips += f'<span class="dep-more-chip">+{len(ds_ids) - 4}</span>'
            ds_row = f'<div class="task-dep-row"><span class="muted">受阻下游：</span>{ds_chips}</div>' if ds_chips else ""
            head_cards.append(
                f"""
<article class="attention-item blocked-head-card" id="blocked-head-{_esc(hid)}" data-blocked-head-task="{_esc(hid)}">
  <div class="attention-head">
    <span class="badge st-blocked">主线阻塞卡点</span>
    {single_id_html}
    {dur_pill}
    {impact_pill}
  </div>
  <h3 class="attention-title">{_esc(disp_title)}</h3>
  <p class="attention-reason">{_esc(reason_txt)}</p>
  {ds_row}
  <div class="actions-row">
    <button type="button" class="btn btn-primary btn-sm js-quick-unblock" data-project="{_esc(active_pid)}" data-task="{_esc(hid)}">批注解封</button>
    <button type="button" class="btn btn-ghost btn-sm js-quick-escalate" data-project="{_esc(active_pid)}" data-task="{_esc(hid)}">转需决策</button>
    <button type="button" class="btn btn-ghost btn-sm js-quick-block" data-project="{_esc(active_pid)}" data-task="{_esc(hid)}">延后 / 标记搁置</button>
    <button type="button" class="btn btn-subtle btn-sm js-jump-task" data-jump-task-id="{_esc(hid)}">查看详情</button>
  </div>
</article>"""
            )
        sections.append(
            f"""
<section class="card attention-banner blocked-heads-banner" id="blocked-heads-section" aria-label="主线外部阻塞卡点">
  <div class="section-head">
    <div class="attention-title-wrap">
      <h2>主线外部阻塞卡点（<span id="blocked-heads-remaining-count">{len(heads)}</span>）</h2>
      <p class="muted">以下为需先解决此任务的阻塞，后续主线任务才能推进（已自动过滤远期搁置与未到期延后项）。</p>
    </div>
  </div>
  <div class="attention-list">{''.join(head_cards)}</div>
</section>"""
        )

    return "".join(sections)


_DOMAIN_ID_FALLBACK_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]{1,11})-\d+$")
_DOMAIN_STATE_URGENCY: dict[str, int] = {
    "escalated": 0,
    "claimed": 1,
    "verifying": 1,
    "awaiting_acceptance": 2,
    "ready": 3,
    "blocked": 4,
    "pending": 5,
    "done": 6,
    "cancelled": 7,
}


_DAG_HIGHLIGHT_TAG = "dag:highlight"


def _extract_dag_highlight(task: dict[str, Any]) -> tuple[bool, str]:
    """Return `(is_highlighted, badge_label)` from task labels (`dag:highlight` or `dag:highlight:<label>`)."""
    ctx = task.get("context") or {}
    raw_labels = list(task.get("labels") or ()) + list(ctx.get("labels") or ())
    matched = False
    badge = ""
    for raw in raw_labels:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        cf = s.casefold()
        if cf == _DAG_HIGHLIGHT_TAG:
            matched = True
        elif cf.startswith(f"{_DAG_HIGHLIGHT_TAG}:"):
            matched = True
            custom = s.split(":", 2)[2].strip()
            if custom and not badge:
                badge = custom[:32]
    return matched, badge


# `_resolve_domain_group` is imported from `.category_progress` (single source of truth).


def _compute_task_card_meta(
    t: dict[str, Any],
    *,
    bucket_tuple: tuple[str, str, str],
    task_state_map: dict[str, str],
    t_by_id: dict[str, dict[str, Any]],
    depends_on_map: dict[str, list[str]],
    ready_next_ids: set[str],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    node_code_by_id: dict[str, str],
    navigation: GoalNavigation,
    ts_now: float,
    lease_acquired_by_tid: dict[str, float] | None = None,
    patrol_enabled: bool = True,
    patrol_by_tid: dict[str, list[dict[str, Any]]] | None = None,
    preland_by_tid: dict[str, dict[str, str]] | None = None, scored_catalog: bool = True,
) -> dict[str, Any]:
    """Compute canonical UI card metadata & camelCase `dataset` shared by SSR and live-sync API."""
    tid = str(t["task_id"])
    st = str(t["state"])
    projection = _project_task_ui(t, bucket_tuple)
    b_key, b_lbl, b_cls = projection.bucket, projection.bucket_label, projection.badge_cls
    prio_num = int(t.get("priority", 100))
    p_lbl, p_cls = _priority_badge(prio_num)
    ctx = t.get("context") or {}
    raw_title = str(t.get("title") or "")
    issue_num = ctx.get("issue_number")
    disp_title = _clean_display_title(raw_title, issue_number=issue_num, priority_label=p_lbl)
    t_prefix = _resolve_task_prefix(t, label_prefix_rules, catalog_prefixes=catalog_prefixes)
    goal_al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else None
    scope_val = "goal" if (goal_al and str(goal_al.get("track") or "") == "goal") else "other"
    unmet_deps = [str(d) for d in (t.get("depends_on") or []) if task_state_map.get(str(d)) != "done"]
    dag_highlighted, dag_hl_label = _extract_dag_highlight(t)
    esc_src_parts = (
        _escalation_source_chip_parts(ctx, escalation_reason=t.get("escalation_reason"))
        if b_key == "escalated"
        else None
    )
    esc_src_search = esc_src_parts[2] if esc_src_parts is not None else ""
    pl_info = active_waiver_badge(t, ts_now) or ((preland_by_tid or {}).get(tid) if not projection.is_terminal else None)
    pl_status = str((pl_info or {}).get("status") or "").strip()
    pl_label = str((pl_info or {}).get("label") or "").strip()
    pl_tip = str((pl_info or {}).get("tip") or pl_label).strip()

    goal_tip = ""
    if goal_al and scope_val == "goal":
        unacc = goal_al.get("unaccepted_items") or []
        if unacc:
            ids_txt = ",".join(
                str(it.get("code") or node_code_by_id.get(str(it.get("id") or ""), str(it.get("id") or "")))
                for it in unacc[:2]
            )
            if len(unacc) > 2:
                ids_txt += f"+{len(unacc) - 2}"
            rem_w = int(goal_al.get("remaining_weight", 0))
            goal_tip = f"准入必做项：{ids_txt}（占 {rem_w} 分）" if scored_catalog else f"准入必做项：{ids_txt}"
    if not goal_tip and tid in navigation.anchors:
        goal_tip = navigation.tooltip(tid)

    raw_labels = [
        str(lbl)
        for lbl in (ctx.get("labels") or [])
        if isinstance(lbl, str) and not lbl.lower().startswith(("priority:", "priority/", "p0", "p1", "p2", "p3"))
    ]
    env_clean = ""
    for lbl in raw_labels:
        if lbl.lower().startswith("env:"):
            clean_val = lbl.split(":", 1)[1].strip() or lbl
            if not env_clean:
                env_clean = clean_val

    spec_st = build_spec_status(ctx, state=st)
    active_owner, active_harness, active_assignee, lease_expired = _resolve_active_assignee(t, ts_now)
    claimed_at_ts, elapsed_approx = _resolve_active_claimed_at(
        t,
        lease_acquired_by_tid=lease_acquired_by_tid,
    )
    claimed_at_attr = f"{claimed_at_ts:.3f}".rstrip("0").rstrip(".") if claimed_at_ts is not None else ""
    elapsed_txt = _fmt_elapsed_short(ts_now - claimed_at_ts) if claimed_at_ts is not None else ""
    if tid in depends_on_map:
        card_deps = [
            d
            for d in depends_on_map[tid]
            if d != tid and task_state_map.get(d) != "cancelled"
        ]
    else:
        seen_d: set[str] = set()
        card_deps = []
        for raw_d in t.get("depends_on") or ():
            ds = str(raw_d or "").strip()
            if (
                ds
                and ds != tid
                and ds in t_by_id
                and task_state_map.get(ds) != "cancelled"
                and ds not in seen_d
            ):
                seen_d.add(ds)
                card_deps.append(ds)
    depends_json = json.dumps(card_deps, ensure_ascii=False, separators=(",", ":"))
    ready_next_flag = "1" if (tid in ready_next_ids and not unmet_deps) else "0"
    raw_blk_reason = str(t.get("blocked_reason") or "").strip()
    if _is_consolidated_task(t):
        cons_tgt = str(ctx.get("consolidated_into") or "").strip()
        if not cons_tgt and raw_blk_reason.startswith("consolidated_into:"):
            cons_tgt = raw_blk_reason.split(":", 1)[1].strip()
        blocked_reason_short = f"已归拢至 {cons_tgt}" if cons_tgt else "已归拢待结算"
    else:
        blocked_reason_short = (
            _truncate_text(_clean_inline_markdown(raw_blk_reason), 80)
            if b_key in ("blocked", "parked")
            else ""
        )
    block_kind_val = get_effective_block_kind(ctx) if st == "blocked" else ""
    esc_reason_short = (
        _humanize_task_hint(str(t.get("escalation_reason") or ""), limit=80)
        if b_key == "escalated"
        else ""
    )

    goal_ids_blob = " ".join(
        tok
        for it in ((goal_al or {}).get("unaccepted_items") or [])
        for tok in (str(it.get("id") or ""), str(it.get("code") or ""))
        if tok
    )
    issue_tok = f"#{issue_num}" if issue_num else ""
    short_id_tok = _local_short_id(t) or ""
    id_plain = _plain_task_display_id(t, prefix=t_prefix)
    local_number = t.get("local_number") or ctx.get("local_number")
    number_alias = f"T-{local_number}" if local_number else ""
    aliases = " ".join(
        str(a) for a in dict.fromkeys((issue_tok, number_alias, short_id_tok, *(ctx.get("legacy_task_ids") or ()))) if a
    )
    search_blob = " ".join(
        part
        for part in (
            tid,
            issue_tok,
            p_cls.removeprefix("prio-"),
            p_lbl,
            aliases[:320],
            t_prefix,
            id_plain,
            disp_title,
            raw_title if raw_title != disp_title else "",
            str(t.get("owner_thread") or ""),
            active_harness,
            active_assignee,
            esc_src_search,
            " ".join(raw_labels),
            goal_ids_blob,
            scope_val,
            b_lbl,
        )
        if part
    ).lower()[:1500]
    search_blob += " " + " ".join(t.get("owned_paths") or []).lower()

    age_txt = _fmt_age(t.get("updated_at"), ts_now) if t.get("updated_at") else ""
    issue_url = _safe_http_url(ctx.get("issue_url")) or ""
    esc_kind = (
        "signoff"
        if isinstance(ctx.get("human_signoff_pending"), dict)
        else ("decision" if b_key == "escalated" else "")
    )
    harness_txt = _format_harness_label(ctx.get("last_owner_harness"))
    rework_flag = str(int(projection.is_rework))

    patrol_items_for_tid = (patrol_by_tid or {}).get(tid) or ()
    if patrol_items_for_tid:
        patrol_tip = _truncate_text(str(patrol_items_for_tid[0].get("summary") or ""), 120)
    else:
        patrol_tip = ""

    dataset: dict[str, str] = {
        "taskId": tid,
        "taskVersion": str(t.get("updated_at", "")),
        "state": st,
        "blockKind": block_kind_val,
        "aliases": aliases,
        "statusBucket": b_key,
        "bucketLabel": b_lbl,
        "bucketCls": b_cls,
        "scope": scope_val,
        "search": search_blob,
        "title": disp_title,
        "prio": p_lbl,
        "prioCls": p_cls,
        "prioNum": str(prio_num),
        "idText": id_plain,
        "issueNumber": str(issue_num) if issue_num else "",
        "issueUrl": issue_url,
        "age": age_txt,
        "escalatedKind": esc_kind,
        "harness": harness_txt,
        "owner": active_owner,
        "activeHarness": active_harness,
        "assignee": active_assignee,
        "leaseExpired": "1" if lease_expired else "0",
        "claimedAt": claimed_at_attr,
        "elapsed": elapsed_txt,
        "elapsedApprox": "1" if elapsed_approx else "0",
        "depends": depends_json,
        "readyNext": ready_next_flag,
        "blockedReason": blocked_reason_short,
        "escReason": esc_reason_short,
        "rework": rework_flag,
        "isRework": rework_flag,
        "isTerminal": str(int(projection.is_terminal)),
        "env": env_clean,
        "goalTip": goal_tip,
        "dagHighlight": "1" if dag_highlighted else "0",
        "dagHighlightLabel": dag_hl_label,
        "patrolTip": patrol_tip,
        "prelandStatus": pl_status,
        "prelandLabel": pl_label,
        "prelandTip": pl_tip,
    }
    return {
        "dataset": dataset,
        "projection": projection,
        "ctx": ctx,
        "prio_num": prio_num,
        "p_lbl": p_lbl,
        "p_cls": p_cls,
        "raw_title": raw_title,
        "issue_num": issue_num,
        "disp_title": disp_title,
        "t_prefix": t_prefix,
        "goal_al": goal_al,
        "scope_val": scope_val,
        "unmet_deps": unmet_deps,
        "dag_highlighted": dag_highlighted,
        "dag_hl_label": dag_hl_label,
        "esc_src_parts": esc_src_parts,
        "pl_status": pl_status,
        "pl_label": pl_label,
        "pl_tip": pl_tip,
        "goal_tip": goal_tip,
        "raw_labels": raw_labels,
        "spec_st": spec_st,
        "active_owner": active_owner,
        "active_harness": active_harness,
        "active_assignee": active_assignee,
        "lease_expired": lease_expired,
        "claimed_at_attr": claimed_at_attr,
        "elapsed_txt": elapsed_txt,
        "elapsed_approx": elapsed_approx,
        "age_txt": age_txt,
    }


def build_live_task_datasets(
    *,
    tasks: list[dict[str, Any]],
    goal_cat: dict[str, Any] | None,
    bucket_by_tid: dict[str, tuple[str, str, str]],
    task_state_map: dict[str, str],
    ready_next_ids: set[str],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    node_code_by_id: dict[str, str],
    ts_now: float,
    dependency_graph: dict[str, dict[str, list[str]]] | None = None,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    lease_acquired_by_tid: dict[str, float] | None = None,
    patrol_enabled: bool = True,
    patrol_state: dict[str, Any] | None = None,
    preland_by_tid: dict[str, dict[str, str]] | None = None,
    scored_catalog: bool = True,
) -> list[dict[str, str]]:
    """Build canonical task card `dataset` payloads for live in-place DAG/Board updates."""
    patrol_by_tid = index_patrol_findings_by_task(patrol_state if patrol_enabled else None)
    t_by_id = tasks_by_id if tasks_by_id is not None else {str(t["task_id"]): t for t in tasks}
    navigation = GoalNavigation(goal_cat, t_by_id)
    dep_graph = dependency_graph if isinstance(dependency_graph, dict) else {}
    depends_on_map: dict[str, list[str]] = {
        str(k): [str(d) for d in (v or [])]
        for k, v in (dep_graph.get("depends_on") or {}).items()
    }
    out: list[dict[str, str]] = []
    for t in tasks:
        if str(t.get("state") or "") == "cancelled":
            continue
        tid = str(t["task_id"])
        meta = _compute_task_card_meta(
            t,
            bucket_tuple=bucket_by_tid[tid],
            task_state_map=task_state_map,
            t_by_id=t_by_id,
            depends_on_map=depends_on_map,
            ready_next_ids=ready_next_ids,
            label_prefix_rules=label_prefix_rules,
            catalog_prefixes=catalog_prefixes,
            node_code_by_id=node_code_by_id,
            navigation=navigation,
            ts_now=ts_now,
            lease_acquired_by_tid=lease_acquired_by_tid,
            patrol_enabled=patrol_enabled,
            patrol_by_tid=patrol_by_tid,
            preland_by_tid=preland_by_tid,
            scored_catalog=scored_catalog,
        )
        out.append(meta["dataset"])
    return out


def render_task_groups(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]],
    goal_cat: dict[str, Any] | None,
    goal_open_cnt: int,
    bucket_by_tid: dict[str, tuple[str, str, str]],
    task_state_map: dict[str, str],
    ready_next_ids: set[str],
    escalated_tids: set[str],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    node_code_by_id: dict[str, str],
    acc_pol: dict[str, Any],
    ts_now: float,
    group_by: str = "status",
    milestone_view: dict[str, Any] | None = None,
    dependency_graph: dict[str, dict[str, list[str]]] | None = None,
    tasks_by_id: dict[str, dict[str, Any]] | None = None,
    selected_task: str | None = None,
    lease_acquired_by_tid: dict[str, float] | None = None,
    pre_land_review_enabled: bool = False,
    patrol_enabled: bool = True,
    patrol_state: dict[str, Any] | None = None,
    goal_blocked_heads: list[dict[str, Any]] | None = None,
    preland_by_tid: dict[str, dict[str, str]] | None = None,
    scored_catalog: bool = True,
) -> str:
    """Render grouped task list HTML across `status`, `milestone`, and `domain` views."""
    goal_blocked_head_ids = {
        str(h.get("task_id") or "").strip()
        for h in (goal_blocked_heads or ())
        if isinstance(h, dict) and str(h.get("task_id") or "").strip()
    }
    patrol_by_tid = index_patrol_findings_by_task(patrol_state if patrol_enabled else None)
    eff_group_by = group_by if group_by in ("status", "milestone", "domain") else "status"
    t_by_id = tasks_by_id if tasks_by_id is not None else {str(t["task_id"]): t for t in tasks}
    issue_task_map = build_issue_task_map(list(t_by_id.values()))
    navigation = GoalNavigation(goal_cat, t_by_id)
    dep_graph = dependency_graph if isinstance(dependency_graph, dict) else {}
    depends_on_map: dict[str, list[str]] = {
        str(k): [str(d) for d in (v or [])]
        for k, v in (dep_graph.get("depends_on") or {}).items()
    }
    blocks_map: dict[str, list[str]] = {
        str(k): [str(b) for b in (v or [])]
        for k, v in (dep_graph.get("blocks") or {}).items()
    }
    mv_anchor_set: set[str] = set()
    if isinstance(milestone_view, dict):
        mv_anchor_set = {str(a).strip() for a in (milestone_view.get("anchor_tasks") or []) if str(a).strip()}

    human_signoff_set = {
        str(x).strip() for x in (acc_pol.get("human_signoff_items") or []) if str(x).strip()
    }

    def _task_chip_disp(ref_tid: str) -> tuple[str, str]:
        ref_t = t_by_id.get(ref_tid)
        if ref_t is None:
            return ref_tid, ref_tid
        disp = _local_short_id(ref_t) or ref_tid
        ref_ctx = ref_t.get("context") or {}
        ref_prio, _ = _priority_badge(int(ref_t.get("priority", 100)))
        ref_title = _clean_display_title(
            str(ref_t.get("title") or ref_tid),
            issue_number=ref_ctx.get("issue_number"),
            priority_label=ref_prio,
        )
        return disp, f"{disp} · {ref_title}"

    def _render_dep_chips(tid: str, st: str) -> str:
        if eff_group_by == "status":
            return ""
        unmet_up = [d for d in depends_on_map.get(tid, ()) if task_state_map.get(d) != "done"]
        # Cancellation closes the task but leaves its dependents' prerequisite unmet.
        down_blk = (
            [b for b in blocks_map.get(tid, ()) if task_state_map.get(b) not in TERMINAL_TASK_STATES]
            if st != "done"
            else []
        )
        if not unmet_up and not down_blk:
            return ""
        parts: list[str] = []
        for dep_id in unmet_up[:4]:
            dep_disp, dep_tip = _task_chip_disp(dep_id)
            parts.append(
                f'<button type="button" class="dep-chip dep-chip-up js-jump-task" '
                f'data-jump-task-id="{_esc(dep_id)}" title="跳转到前置依赖 {_esc(dep_tip)}">'
                f"依赖: {_esc(dep_disp)}</button>"
            )
        if len(unmet_up) > 4:
            parts.append(f'<span class="dep-more-chip" title="另有 {len(unmet_up) - 4} 项前置依赖">+{len(unmet_up) - 4}</span>')
        for blk_id in down_blk[:4]:
            blk_disp, blk_tip = _task_chip_disp(blk_id)
            parts.append(
                f'<button type="button" class="dep-chip dep-chip-down js-jump-task" '
                f'data-jump-task-id="{_esc(blk_id)}" title="本任务阻塞了下游任务 {_esc(blk_tip)}">'
                f"阻塞下游: {_esc(blk_disp)}</button>"
            )
        if len(down_blk) > 4:
            parts.append(f'<span class="dep-more-chip" title="另有 {len(down_blk) - 4} 项下游任务">+{len(down_blk) - 4}</span>')
        return f'<div class="task-dep-row">{"".join(parts)}</div>'

    selected_rendered = False

    def _render_task_card(t: dict[str, Any]) -> str:
        nonlocal selected_rendered
        if t["task_id"] == selected_task:
            selected_rendered = True
        tid = str(t["task_id"])
        st = str(t["state"])
        meta = _compute_task_card_meta(
            t,
            bucket_tuple=bucket_by_tid[tid],
            task_state_map=task_state_map,
            t_by_id=t_by_id,
            depends_on_map=depends_on_map,
            ready_next_ids=ready_next_ids,
            label_prefix_rules=label_prefix_rules,
            catalog_prefixes=catalog_prefixes,
            node_code_by_id=node_code_by_id,
            navigation=navigation,
            ts_now=ts_now,
            lease_acquired_by_tid=lease_acquired_by_tid,
            patrol_enabled=patrol_enabled,
            patrol_by_tid=patrol_by_tid,
            preland_by_tid=preland_by_tid,
            scored_catalog=scored_catalog,
        )
        ds = meta["dataset"]
        projection = meta["projection"]
        b_key, b_lbl, b_cls = projection.bucket, projection.bucket_label, projection.badge_cls
        p_lbl, p_cls = meta["p_lbl"], meta["p_cls"]
        ctx = meta["ctx"]
        disp_title = meta["disp_title"]
        t_prefix = meta["t_prefix"]
        single_id_html = _render_single_id(t, prefix=t_prefix)

        # High-signal surface chips ordered by decision priority: anchor > rework > ready-next > goal > env
        # Desktop list rows show only the top primary chip (1-chip budget); Inspector/Board/Mobile retain all.
        prioritized_chips: list[tuple[int, str, str, str]] = []
        goal_al = meta["goal_al"]
        scope_val = meta["scope_val"]
        unmet_deps = meta["unmet_deps"]
        dag_highlighted = meta["dag_highlighted"]
        dag_hl_label = meta["dag_hl_label"]
        if dag_highlighted:
            hl_text = f"★ {dag_hl_label}" if dag_hl_label else "★ 关键节点"
            hl_tip = f"依赖图关键节点：{dag_hl_label}" if dag_hl_label else "依赖图关键节点"
            prioritized_chips.append((0, "chip-highlight", hl_tip, hl_text))
        if eff_group_by == "milestone" and tid in mv_anchor_set:
            prioritized_chips.append((0, "chip-anchor", "里程碑终局锚点任务", "里程碑锚点"))
        if tid in goal_blocked_head_ids:
            prioritized_chips.append((1, "chip-rework", "需先解决此任务的阻塞，后续主线任务才能推进", "主线阻塞卡点"))
        if projection.is_rework:
            prioritized_chips.append((1, "chip-rework", "复审打回后优先返工", "返工高优"))
        esc_src_parts = meta["esc_src_parts"]
        if esc_src_parts is not None:
            esc_src_tip, esc_src_lbl, _ = esc_src_parts
            prioritized_chips.append((1, "chip-source", esc_src_tip, esc_src_lbl))
        pl_status = meta["pl_status"]
        pl_label = meta["pl_label"]
        pl_tip = meta["pl_tip"]
        if pl_status and pl_label:
            pl_chip_cls = (
                "chip-rework"
                if pl_status in ("reject", "needs_human")
                else ("chip-go" if pl_status == "pass" else "chip-preland")
            )
            pl_prio = 1 if pl_status in ("claimed", "pending") else 2
            prioritized_chips.append((pl_prio, pl_chip_cls, pl_tip, pl_label))
        if tid in ready_next_ids and not unmet_deps:
            prioritized_chips.append((2, "chip-go", "无路径锁冲突，可立即开工", "可立即开工"))
        goal_tip = meta["goal_tip"]
        if goal_al and scope_val == "goal" and (goal_al.get("unaccepted_items") or []):
            prioritized_chips.append((3, "chip-goal", goal_tip, "准入必做"))
        elif goal_tip and tid in navigation.anchors:
            prioritized_chips.append((3, "chip-goal", goal_tip, "准入前置"))

        for lbl in meta["raw_labels"]:
            if lbl.lower().startswith("env:"):
                clean_val = lbl.split(":", 1)[1].strip() or lbl
                prioritized_chips.append((4, "chip-env", f"运行环境：{clean_val}", clean_val))

        prioritized_chips.sort(key=lambda item: item[0])
        spec_st = meta["spec_st"]
        surface_chips: list[str] = []
        if eff_group_by != "status":
            surface_chips.append(f'<span class="badge {_esc(b_cls)} row-state-badge">{_esc(b_lbl)}</span>')
        if spec_st["spec_changed"]:
            chg_sum = str((spec_st.get("last_spec_change") or {}).get("summary") or "任务内容已更新")
            surface_chips.append(
                f'<span class="chip chip-spec-pending chip-primary" '
                f'title="需求第 {spec_st["spec_rev"]} 版待执行者确认：{_esc(chg_sum)}">第 {spec_st["spec_rev"]} 版待确认</span>'
            )
        if ds["patrolTip"]:
            surface_chips.append(f'<span class="chip chip-primary" title="{_esc(ds["patrolTip"])}">瓶颈</span>')
        for idx, (_, c_cls, c_title, c_txt) in enumerate(prioritized_chips):
            prim_cls = " chip-primary" if idx == 0 else " chip-secondary"
            surface_chips.append(
                f'<span class="chip {c_cls}{prim_cls}" title="{_esc(c_title)}">{_esc(c_txt)}</span>'
            )

        dep_chips_html = _render_dep_chips(tid, st)

        # Optional Line 2: concise 1-line next-step or blocker hint (omitted when nothing useful to say)
        hint_html = ""
        if b_key == "escalated":
            reason_s = _humanize_task_hint(str(t.get("escalation_reason") or "需要你处理"), limit=120)
            jump_a = f'<a class="hint-link" href="#attention-task-{_esc(tid)}">去处理 →</a> ' if tid in escalated_tids else ""
            hint_html = f'<p class="task-hint" title="{_esc(reason_s)}">{jump_a}{_esc(reason_s)}</p>'
        elif b_key == "reviewing":
            hint_html = '<p class="task-hint">正在本批 AI 代码复审中</p>'
        elif b_key == "evidence_wait":
            ev_wait = ctx.get("evidence_wait") if isinstance(ctx.get("evidence_wait"), dict) else {}
            ev_reason = _truncate_text(_clean_inline_markdown(str(ev_wait.get("reason") or "等待运行期证据到位")), 120)
            ev_check = str(ev_wait.get("earliest_check_at") or "").strip()
            ev_tail = f" · 最早核查 {ev_check}" if ev_check else ""
            full_ev = f"等待运行期证据：{ev_reason}{ev_tail}"
            hint_html = f'<p class="task-hint" title="{_esc(full_ev)}">{_esc(full_ev)}</p>'
        elif b_key == "manual_acceptance":
            m_hint = _extract_manual_hint(t)
            hint_html = f'<p class="task-hint" title="{_esc(m_hint)}">{_esc(m_hint)}</p>'
        elif b_key == "review_queued":
            hint_html = '<p class="task-hint">代码已合入，等待进入下一批 AI 代码复审</p>'
        elif b_key == "awaiting_unknown":
            last_acc_s = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
            if last_acc_s and last_acc_s.get("verdict"):
                hint_html = f'<p class="task-hint">同一提交已有复审结论（{_esc(last_acc_s.get("verdict"))}），请核对下一步</p>'
            else:
                hint_html = '<p class="task-hint">验收状态待确认</p>'
        elif st == "verifying":
            hint_html = '<p class="task-hint">正在验证改动</p>'
        elif b_key in ("blocked", "parked"):
            is_cons = _is_consolidated_task(t)
            cons_target = str(ctx.get("consolidated_into") or "").strip()
            if not cons_target and str(t.get("blocked_reason") or "").strip().startswith("consolidated_into:"):
                cons_target = str(t.get("blocked_reason") or "").split(":", 1)[1].strip()
            if is_cons and cons_target:
                full_blk = f"已归拢至 {cons_target}（主任务完成后自动结算）"
                hint_html = f'<p class="task-hint" title="{_esc(full_blk)}">{_esc(full_blk)}</p>'
            else:
                blk_clean = _clean_inline_markdown(str(t.get("blocked_reason") or ("远期搁置" if b_key == "parked" else "等待外部条件满足")))
                blk_reason = _truncate_text(blk_clean, 140)
                defer_ts = t.get("defer_until")
                defer_tail = ""
                if isinstance(defer_ts, (int, float)) and defer_ts > ts_now:
                    defer_tail = f" · 预计 {_fmt_duration_minutes(defer_ts - ts_now)}后自动唤醒"
                blk_prefix = "远期搁置" if b_key == "parked" else "外部阻塞"
                full_blk = f"{blk_prefix}：{blk_reason}{defer_tail}"
                hint_html = f'<p class="task-hint" title="{_esc(full_blk)}">{_esc(full_blk)}</p>'
        elif b_key == "pending":
            waiting_deps = [str(d) for d in (t.get("depends_on") or []) if task_state_map.get(str(d)) != "done"]
            if waiting_deps:
                dep_disp = "、".join(
                    f"#{d[3:]}" if d.startswith("gh-") and d[3:].isdigit() else d for d in waiting_deps[:4]
                )
                hint_html = f'<p class="task-hint">等待上游完成：{_esc(dep_disp)}</p>'
        elif b_key == "ready" and unmet_deps:
            dep_disp = "、".join(
                f"#{d[3:]}" if d.startswith("gh-") and d[3:].isdigit() else d for d in unmet_deps[:4]
            )
            hint_html = f'<p class="task-hint">等待上游验收完成：{_esc(dep_disp)}（当前不可领取）</p>'
        elif b_key == "ready" and projection.is_rework:
            rev_fb_t = ctx.get("review_feedback") if isinstance(ctx.get("review_feedback"), dict) else None
            fb_sum = (rev_fb_t.get("summaries") or [None])[0] if rev_fb_t else None
            if fb_sum:
                fb_txt = _humanize_task_hint(str(fb_sum), limit=120)
                hint_html = f'<p class="task-hint" title="{_esc(fb_txt)}">返工重点：{_esc(fb_txt)}</p>'

        lazy_details = len(tasks) > 12

        active_assignee = meta["active_assignee"]
        lease_expired = meta["lease_expired"]
        claimed_at_attr = meta["claimed_at_attr"]
        elapsed_txt = meta["elapsed_txt"]
        elapsed_approx = meta["elapsed_approx"]

        toggle_summary_html = (
            '<summary class="task-detail-toggle">'
            '<span class="toggle-closed">详情</span>'
            '<span class="toggle-open">收起</span>'
            "</summary>"
        )
        if lazy_details:
            inner_details = '<p class="muted">展开加载详情…</p>'
        else:
            with frontmatter_issue_task_map(issue_task_map):
                inner_details = render_task_details_html(
                    t, bottlenecks=patrol_by_tid.get(tid, ()),
                    active_pid=active_pid,
                    task_state_map=task_state_map,
                    navigation=navigation,
                    node_code_by_id=node_code_by_id,
                    human_signoff_ids=human_signoff_set,
                    status_label=b_lbl,
                    now=ts_now,
                    lease_acquired_by_tid=lease_acquired_by_tid,
                    pre_land_review_enabled=pre_land_review_enabled,
                    scored_catalog=scored_catalog,
                )
        # Even a small board with inline task text fetches live correspondence on first open.
        details_markup = (
            f'<details class="task-details" data-lazy-detail="1" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">'
            f'{toggle_summary_html}<div class="details-body">{inner_details}</div></details>'
        )


        age_txt = meta["age_txt"]
        age_html = f'<span class="row-age desktop-only">{_esc(age_txt)}</span>' if age_txt and age_txt != "-" else ""

        # Dedicated active assignee slot (immune to desktop 1-chip budget suppression)
        assignee_bits: list[str] = []
        if st == "verifying":
            assignee_bits.append('<span class="row-state-pill row-state-verifying">验证中</span>')
        elif lease_expired:
            assignee_bits.append(
                '<span class="row-state-pill row-state-expired" '
                'title="服务端快照中领取租约已到期，请核实当前执行状态">租约已到期，待核实</span>'
            )
        if active_assignee:
            assignee_cls = "row-assignee is-expired" if lease_expired else "row-assignee"
            assignee_tip = (
                f"记录执行者（租约已到期，待核实）：{active_assignee}"
                if lease_expired
                else f"当前执行者：{active_assignee}"
            )
            assignee_bits.append(
                f'<span class="{assignee_cls}" title="{_esc(assignee_tip)}">'
                f'<span class="assignee-dot" aria-hidden="true"></span>'
                f'<span class="assignee-text">{_esc(active_assignee)}</span>'
                f"</span>"
            )
        if elapsed_txt:
            elapsed_cls = "row-elapsed is-expired" if lease_expired else "row-elapsed"
            approx_prefix = "约 " if elapsed_approx else ""
            elapsed_tip = (
                f"租约已到期 · 已持续 {approx_prefix}{elapsed_txt}"
                if lease_expired
                else f"已执行 {approx_prefix}{elapsed_txt}"
            )
            assignee_bits.append(
                f'<span class="{elapsed_cls}" data-live-elapsed="{_esc(claimed_at_attr)}" '
                f'data-elapsed-approx="{"1" if elapsed_approx else "0"}" '
                f'data-elapsed-expired="{"1" if lease_expired else "0"}" '
                f'title="{_esc(elapsed_tip)}">{_esc(elapsed_txt)}</span>'
            )
        assignee_row_html = (
            f'<div class="row-assignee-wrap">{"".join(assignee_bits)}</div>'
            if assignee_bits
            else ""
        )

        return f"""
<article class="task-card" tabindex="0" data-task-id="{_esc(ds["taskId"])}" data-state="{_esc(ds["state"])}" data-block-kind="{_esc(ds["blockKind"])}" data-aliases="{_esc(ds["aliases"])}" data-status-bucket="{_esc(ds["statusBucket"])}" data-bucket-label="{_esc(ds["bucketLabel"])}" data-bucket-cls="{_esc(ds["bucketCls"])}" data-scope="{_esc(ds["scope"])}" data-search="{_esc(ds["search"])}" data-title="{_esc(ds["title"])}" data-prio="{_esc(ds["prio"])}" data-prio-cls="{_esc(ds["prioCls"])}" data-prio-num="{_esc(ds["prioNum"])}" data-id-text="{_esc(ds["idText"])}" data-issue-number="{_esc(ds["issueNumber"])}" data-issue-url="{_esc(ds["issueUrl"])}" data-age="{_esc(ds["age"])}" data-escalated-kind="{_esc(ds["escalatedKind"])}" data-harness="{_esc(ds["harness"])}" data-owner="{_esc(ds["owner"])}" data-active-harness="{_esc(ds["activeHarness"])}" data-assignee="{_esc(ds["assignee"])}" data-lease-expired="{_esc(ds["leaseExpired"])}" data-claimed-at="{_esc(ds["claimedAt"])}" data-elapsed="{_esc(ds["elapsed"])}" data-elapsed-approx="{_esc(ds["elapsedApprox"])}" data-depends="{_esc(ds["depends"])}" data-ready-next="{_esc(ds["readyNext"])}" data-blocked-reason="{_esc(ds["blockedReason"])}" data-esc-reason="{_esc(ds["escReason"])}" data-rework="{_esc(ds["rework"])}" data-is-rework="{_esc(ds["isRework"])}" data-is-terminal="{_esc(ds["isTerminal"])}" data-env="{_esc(ds["env"])}" data-goal-tip="{_esc(ds["goalTip"])}" data-dag-highlight="{_esc(ds["dagHighlight"])}" data-dag-highlight-label="{_esc(ds["dagHighlightLabel"])}" data-patrol-tip="{_esc(ds["patrolTip"])}" data-preland-status="{_esc(ds["prelandStatus"])}" data-preland-label="{_esc(ds["prelandLabel"])}" data-preland-tip="{_esc(ds["prelandTip"])}" data-task-version="{_esc(ds["taskVersion"])}">
  <div class="task-row-grid">
    <span class="prio-cell {p_cls}" title="优先级 {_esc(p_lbl)}">
      <span class="prio-glyph" aria-hidden="true"><i></i><i></i><i></i></span>
      <span class="badge {p_cls} prio-label">{_esc(p_lbl)}</span>
    </span>
    <span class="row-status-dot row-dot-{_esc(b_key)}" title="{_esc(b_lbl)}" aria-hidden="true"></span>
    <div class="row-id-col">{single_id_html}</div>
    <div class="row-main-col">
      <h3 class="task-title">{_esc(disp_title)}</h3>
      {dep_chips_html}
      {hint_html}
    </div>
    <div class="task-meta-row">
      {assignee_row_html}
      <div class="task-meta-left">{"".join(surface_chips)}</div>
      {age_html}
    </div>
  </div>
  {details_markup}
</article>"""

    groups_html_parts: list[str] = []

    if eff_group_by == "milestone":
        placed: set[str] = set()
        milestone_sections: list[tuple[str, str, list[dict[str, Any]], bool]] = []

        def _prio_key(t: dict[str, Any]) -> tuple[int, str]:
            return (int(t.get("priority", 100)), str(t.get("task_id") or ""))

        def _frontier_key(t: dict[str, Any]) -> tuple[int, int, str]:
            st = str(t.get("state") or "")
            return (0 if st in ("claimed", "verifying") else 1, int(t.get("priority", 100)), str(t.get("task_id") or ""))

        def _attention_key(t: dict[str, Any]) -> tuple[int, int, str]:
            st = str(t.get("state") or "")
            rank = 0 if st == "escalated" else (1 if st == "awaiting_acceptance" else 2)
            return (rank, int(t.get("priority", 100)), str(t.get("task_id") or ""))

        if isinstance(milestone_view, dict):
            in_scope_ids = {str(x) for x in (milestone_view.get("task_ids") or []) if str(x).strip()}
            depth_map: dict[str, int] = {
                str(k): int(v) for k, v in (milestone_view.get("depth_by_task_id") or {}).items()
            }
            anchor_order = [str(a).strip() for a in (milestone_view.get("anchor_tasks") or []) if str(a).strip()]
            anchor_tasks_list: list[dict[str, Any]] = []
            for aid in anchor_order:
                if aid in in_scope_ids and aid in t_by_id and aid not in placed:
                    anchor_tasks_list.append(t_by_id[aid])
                    placed.add(aid)

            frontier_tasks: list[dict[str, Any]] = []
            attention_tasks: list[dict[str, Any]] = []
            waiting_tasks: list[dict[str, Any]] = []
            outside_tasks: list[dict[str, Any]] = []
            done_tasks: list[dict[str, Any]] = []

            for t in tasks:
                tid = str(t["task_id"])
                if tid in placed:
                    continue
                st = str(t.get("state") or "")
                if st == "cancelled":
                    continue
                if tid in in_scope_ids:
                    if st == "done":
                        done_tasks.append(t)
                    elif st in ("ready", "claimed", "verifying"):
                        frontier_tasks.append(t)
                    elif st in ("awaiting_acceptance", "blocked", "escalated"):
                        attention_tasks.append(t)
                    else:
                        waiting_tasks.append(t)
                else:
                    if st == "done":
                        done_tasks.append(t)
                    else:
                        outside_tasks.append(t)
                placed.add(tid)

            frontier_tasks.sort(key=_frontier_key)
            attention_tasks.sort(key=_attention_key)
            waiting_tasks.sort(
                key=lambda t: (
                    depth_map.get(str(t["task_id"]), 10**9),
                    int(t.get("priority", 100)),
                    str(t["task_id"]),
                )
            )
            outside_tasks.sort(key=_prio_key)
            done_tasks.sort(
                key=lambda t: (
                    0 if str(t["task_id"]) in in_scope_ids else 1,
                    int(t.get("priority", 100)),
                    str(t["task_id"]),
                )
            )

            milestone_sections = [
                ("milestone_anchors", "里程碑锚点（终局任务）", anchor_tasks_list, False),
                ("milestone_frontier", "当前可立即推进（前沿）", frontier_tasks, False),
                ("milestone_attention", "待验收 / 需关注", attention_tasks, False),
                ("milestone_waiting", "等待前置依赖", waiting_tasks, False),
                ("milestone_outside", "闭环外 / 后续演进", outside_tasks, True),
                ("milestone_done", "已完成", done_tasks, True),
            ]
        else:
            # Pure dependency_graph mode (no milestone_views configured)
            sink_tasks: list[dict[str, Any]] = []
            for t in tasks:
                tid = str(t["task_id"])
                st = str(t.get("state") or "")
                if st in TERMINAL_TASK_STATES:
                    continue
                if depends_on_map.get(tid) and not blocks_map.get(tid):
                    sink_tasks.append(t)
                    placed.add(tid)
            sink_tasks.sort(key=_prio_key)

            # Shortest upstream distance from sinks for deterministic topological ordering of waiting tasks
            sink_depth: dict[str, int] = {}
            q_bfs: deque[str] = deque()
            for st_t in sink_tasks:
                stid = str(st_t["task_id"])
                sink_depth[stid] = 0
                q_bfs.append(stid)
            while q_bfs:
                cur = q_bfs.popleft()
                cur_d = sink_depth[cur]
                for dep_id in depends_on_map.get(cur, ()):
                    if dep_id not in sink_depth:
                        sink_depth[dep_id] = cur_d + 1
                        q_bfs.append(dep_id)

            frontier_tasks = []
            attention_tasks = []
            waiting_tasks = []
            done_tasks = []
            for t in tasks:
                tid = str(t["task_id"])
                if tid in placed:
                    continue
                st = str(t.get("state") or "")
                if st == "cancelled":
                    continue
                if st == "done":
                    done_tasks.append(t)
                elif st in ("ready", "claimed", "verifying"):
                    frontier_tasks.append(t)
                elif st in ("awaiting_acceptance", "blocked", "escalated"):
                    attention_tasks.append(t)
                else:
                    waiting_tasks.append(t)
                placed.add(tid)

            frontier_tasks.sort(key=_frontier_key)
            attention_tasks.sort(key=_attention_key)
            waiting_tasks.sort(
                key=lambda t: (
                    sink_depth.get(str(t["task_id"]), 10**9),
                    int(t.get("priority", 100)),
                    str(t["task_id"]),
                )
            )
            done_tasks.sort(key=_prio_key)

            milestone_sections = [
                ("milestone_sinks", "下游汇合点 / 终局任务", sink_tasks, False),
                ("milestone_frontier", "当前可立即推进（无阻塞前沿）", frontier_tasks, False),
                ("milestone_attention", "待验收 / 阻塞 / 决策", attention_tasks, False),
                ("milestone_waiting", "等待前置依赖", waiting_tasks, False),
                ("milestone_done", "已完成", done_tasks, True),
            ]

        for gkey, gtitle, gtasks, default_closed in milestone_sections:
            if not gtasks:
                continue
            collapsed = "" if default_closed else " open"
            cards_html = "".join(_render_task_card(t) for t in gtasks)
            groups_html_parts.append(
                f"""
<details class="task-group task-group-milestone" data-group="{_esc(gkey)}" data-default-open="{"0" if default_closed else "1"}"{collapsed}>
  <summary class="group-summary">
    <span class="group-head-left">
      <span class="group-chevron" aria-hidden="true"></span>
      <span class="group-dot group-dot-{_esc(gkey)}" aria-hidden="true"></span>
      <span class="group-title">{_esc(gtitle)}</span>
      <span class="group-count">{len(gtasks)}</span>
    </span>
  </summary>
  <div class="task-list">{cards_html}</div>
</details>"""
            )
    elif eff_group_by == "domain":
        domain_buckets: dict[str, list[dict[str, Any]]] = {}
        for t in tasks:
            if str(t.get("state") or "") == "cancelled":
                continue
            dom = _resolve_domain_group(t, label_prefix_rules, catalog_prefixes)
            domain_buckets.setdefault(dom, []).append(t)

        domain_rows: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]] = []
        for dom, dtasks in domain_buckets.items():
            open_ts = [t for t in dtasks if t.get("state") not in TERMINAL_TASK_STATES]
            done_ts = [t for t in dtasks if str(t.get("state") or "") == "done"]
            open_ts.sort(
                key=lambda t: (
                    _DOMAIN_STATE_URGENCY.get(str(t.get("state") or ""), 5),
                    int(t.get("priority", 100)),
                    str(t.get("task_id") or ""),
                )
            )
            done_ts.sort(key=lambda t: (int(t.get("priority", 100)), str(t.get("task_id") or "")))
            domain_rows.append((dom, dtasks, open_ts, done_ts))

        domain_rows.sort(key=lambda row: (-len(row[2]), 1 if row[0] == "其他" else 0, row[0]))

        for dom, dtasks, open_ts, done_ts in domain_rows:
            default_closed = len(open_ts) == 0
            collapsed = "" if default_closed else " open"
            open_html = (
                f'<div class="task-list">{"".join(_render_task_card(t) for t in open_ts)}</div>'
                if open_ts
                else ""
            )
            done_html = ""
            if done_ts:
                done_open_attr = " open" if not open_ts else ""
                done_html = (
                    f'<details class="domain-done-fold"{done_open_attr}>'
                    f'<summary class="domain-done-summary">已完成（{len(done_ts)}）</summary>'
                    f'<div class="task-list">{"".join(_render_task_card(t) for t in done_ts)}</div>'
                    f"</details>"
                )
            groups_html_parts.append(
                f"""
<details class="task-group task-group-domain" id="domain-group-{_esc(dom)}" data-group="domain:{_esc(dom)}" data-default-open="{"0" if default_closed else "1"}"{collapsed}>
  <summary class="group-summary">
    <span class="group-head-left">
      <span class="group-chevron" aria-hidden="true"></span>
      <span class="group-dot group-dot-domain" aria-hidden="true"></span>
      <span class="group-title">{_esc(dom)}</span>
      <span class="group-count">{len(dtasks)}</span>
    </span>
    <span class="group-domain-meta">已完成 {len(done_ts)} / {len(dtasks)} · 未完成 {len(open_ts)}</span>
  </summary>
  {open_html}
  {done_html}
</details>"""
            )
    else:
        def _bucket_tasks(bkey: str) -> list[dict[str, Any]]:
            return [t for t in tasks if bucket_by_tid[str(t["task_id"])][0] == bkey]

        if goal_cat is not None:
            ready_tasks = _bucket_tasks("ready")
            groups: list[tuple[str, str, list[dict[str, Any]]]] = [
                ("escalated", "需你决策", _bucket_tasks("escalated")),
                ("reviewing", "AI 正在复审", _bucket_tasks("reviewing")),
                ("evidence_wait", "等待运行期证据", _bucket_tasks("evidence_wait")),
                ("manual_acceptance", "待实跑或人工验收", _bucket_tasks("manual_acceptance")),
                ("review_queued", "待 AI 代码复审", _bucket_tasks("review_queued")),
                ("awaiting_unknown", "验收状态待确认", _bucket_tasks("awaiting_unknown")),
                ("active", "执行中", _bucket_tasks("active")),
                (
                    "goal_ready",
                    "待开发 · 准入必做",
                    [t for t in ready_tasks if ((t.get("context") or {}).get("goal_alignment") or {}).get("track") == "goal"],
                ),
                ("blocked", "等待外部条件", _bucket_tasks("blocked")),
                ("pending", "等待依赖", _bucket_tasks("pending")),
                (
                    "other_ready",
                    "待开发 · 其他任务",
                    [t for t in ready_tasks if ((t.get("context") or {}).get("goal_alignment") or {}).get("track") != "goal"],
                ),
                ("parked", "远期搁置", _bucket_tasks("parked")),
                ("done", "任务已完成", _bucket_tasks("done")),
            ]
        else:
            groups = [
                ("escalated", "需你决策", _bucket_tasks("escalated")),
                ("reviewing", "AI 正在复审", _bucket_tasks("reviewing")),
                ("evidence_wait", "等待运行期证据", _bucket_tasks("evidence_wait")),
                ("manual_acceptance", "待实跑或人工验收", _bucket_tasks("manual_acceptance")),
                ("review_queued", "待 AI 代码复审", _bucket_tasks("review_queued")),
                ("awaiting_unknown", "验收状态待确认", _bucket_tasks("awaiting_unknown")),
                ("active", "执行中", _bucket_tasks("active")),
                ("ready", "待开发", _bucket_tasks("ready")),
                ("blocked", "等待外部条件", _bucket_tasks("blocked")),
                ("pending", "等待依赖", _bucket_tasks("pending")),
                ("parked", "远期搁置", _bucket_tasks("parked")),
                ("done", "任务已完成", _bucket_tasks("done")),
            ]

        long_tail_groups = {"review_queued", "awaiting_unknown", "blocked", "parked", "pending", "done"}
        for gkey, gtitle, gtasks in groups:
            if not gtasks:
                continue
            has_goal_blocker = gkey == "blocked" and any(str(t.get("task_id") or "") in goal_blocked_head_ids for t in gtasks)
            if gkey == "parked":
                default_closed = True
            elif gkey == "other_ready":
                default_closed = goal_open_cnt > 0
            elif has_goal_blocker:
                default_closed = False
            else:
                default_closed = len(tasks) > 12 and gkey in long_tail_groups
            collapsed = "" if default_closed else " open"
            cards_html = "".join(_render_task_card(t) for t in gtasks)
            groups_html_parts.append(
                f"""
<details class="task-group" data-group="{_esc(gkey)}" data-default-open="{"0" if default_closed else "1"}"{collapsed}>
  <summary class="group-summary">
    <span class="group-head-left">
      <span class="group-chevron" aria-hidden="true"></span>
      <span class="group-dot group-dot-{_esc(gkey)}" aria-hidden="true"></span>
      <span class="group-title">{_esc(gtitle)}</span>
      <span class="group-count">{len(gtasks)}</span>
    </span>
  </summary>
  <div class="task-list">{cards_html}</div>
</details>"""
            )

    selected = t_by_id.get(selected_task or "")
    if selected and selected.get("state") == "cancelled" and not selected_rendered:
        groups_html_parts.append(
            '<details class="task-group" data-group="cancelled" data-default-open="1" open>'
            '<summary class="group-summary">已取消</summary>'
            f'<div class="task-list">{_render_task_card(selected)}</div></details>'
        )

    return "".join(groups_html_parts)


def render_filter_controls(
    *,
    total: int,
    esc_cnt: int,
    reviewing_cnt: int,
    manual_cnt: int,
    queued_cnt: int,
    unknown_awaiting_cnt: int,
    active_cnt: int,
    ready_cnt: int,
    blocked_cnt: int,
    pending_cnt: int,
    done_cnt: int,
    goal_cat: dict[str, Any] | None,
    goal_tasks_count: int,
    other_tasks_count: int,
    evidence_wait_cnt: int = 0,
    parked_cnt: int = 0,
) -> tuple[str, str]:
    """Return `(status_opts_html, scope_select_html)` for the task toolbar filter popover."""
    status_options: list[tuple[str, str]] = [("all", f"全部状态（{total}）")]
    if esc_cnt > 0:
        status_options.append(("escalated", f"需你决策（{esc_cnt}）"))
    if reviewing_cnt > 0:
        status_options.append(("reviewing", f"AI 正在复审（{reviewing_cnt}）"))
    if evidence_wait_cnt > 0:
        status_options.append(("evidence_wait", f"等待运行期证据（{evidence_wait_cnt}）"))
    if manual_cnt > 0:
        status_options.append(("manual_acceptance", f"待实跑或人工验收（{manual_cnt}）"))
    if queued_cnt > 0 or goal_cat is not None:
        status_options.append(("review_queued", f"待 AI 代码复审（{queued_cnt}）"))
    if unknown_awaiting_cnt > 0:
        status_options.append(("awaiting_unknown", f"验收状态待确认（{unknown_awaiting_cnt}）"))
    status_options.append(("active", f"执行中（{active_cnt}）"))
    status_options.append(("ready", f"待开发（{ready_cnt}）"))
    if blocked_cnt > 0:
        status_options.append(("blocked", f"等待外部条件（{blocked_cnt}）"))
    if parked_cnt > 0:
        status_options.append(("parked", f"远期搁置（{parked_cnt}）"))
    status_options.append(("pending", f"等待依赖（{pending_cnt}）"))
    status_options.append(("done", f"任务已完成（{done_cnt}）"))
    status_opts_html = "".join(f'<option value="{_esc(k)}">{_esc(lbl)}</option>' for k, lbl in status_options)

    scope_select_html = ""
    if goal_cat is not None:
        scope_select_html = f"""
        <select id="filter-scope" class="select-input filter-select" aria-label="按范围筛选">
          <option value="all">全部范围</option>
          <option value="goal">准入必做（{goal_tasks_count}）</option>
          <option value="other">其他任务（{other_tasks_count}）</option>
        </select>"""

    return status_opts_html, scope_select_html
