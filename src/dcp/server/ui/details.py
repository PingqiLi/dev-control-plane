"""Task details drawer rendering (SSR & lazy API) for DCP TaskBoard Web UI."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import quote

from ...core.review_policy import review_pre_land_cfg
from ...core.tasks import (
    allowed_ui_actions_for_state,
    format_escalation_source_text,
    get_blocked_since,
    get_effective_block_kind,
)
from ...core.tasks.models import build_spec_status
from .a2a import render_timeline
from .bottlenecks import render_bottlenecks
from .common import (
    present_task_status,
    _ACTIVE_REWORK_STATES,
    _CHECKLIST_ITEM_RE,
    _clean_display_title,
    _clean_inline_markdown,
    _dedupe_notes,
    _esc,
    _fmt_age,
    _fmt_duration_minutes,
    _fmt_elapsed_short,
    _format_harness_label,
    _has_raw_tech_noise,
    _humanize_task_hint,
    _local_short_id,
    _priority_badge,
    _render_escalation_source_html,
    _render_safe_inline_md,
    _render_safe_markdown,
    _resolve_active_claimed_at,
    _session_target,
)
from .md_frontmatter import render_markdown_frontmatter_html, split_markdown_frontmatter
from .scorecard import _format_completion_summary_for_display
from .path_progress import progress_files, progress_text
from .task_tree import GoalNavigation, task_link


WAIVER_LABELS = {
    "waive_pre_land": "豁免本次预审并允许合入",
    "allow_land_direct": "人工豁免直通完成",
}

_COPY_ICON_SVG = (
    '<svg class="copy-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/>'
    '<path d="M3.5 10.5H3a1.5 1.5 0 0 1-1.5-1.5V3A1.5 1.5 0 0 1 3 1.5h6A1.5 1.5 0 0 1 10.5 3v.5"/>'
    "</svg>"
)


def is_pre_land_review_enabled(project_config: dict[str, Any]) -> bool:
    review = review_pre_land_cfg(project_config)
    return str(review.get("mode") or "").strip().lower() in ("gated", "shadow")


def active_waiver_badge(task, now):
    waiver = (task.get("context") or {}).get("pre_land_waiver")
    if (task.get("state") in ("ready", "claimed", "escalated", "verifying") and isinstance(waiver, dict)
            and waiver.get("action") in WAIVER_LABELS and not waiver.get("consumed_operation_id")
            and isinstance(waiver.get("expires_at"), (float, int)) and waiver["expires_at"] > now):
        return {"status": "waived", "label": WAIVER_LABELS[waiver["action"]],
                "tip": f'{waiver.get("expected_commit_sha", "")[:12]} · {waiver.get("note", "")}'}
    return None


def _public_receipt(value):
    if isinstance(value, dict):
        return {k: _public_receipt(v) for k, v in value.items() if k not in {"claim_token", "owner_gen"}}
    if isinstance(value, list):
        return [_public_receipt(item) for item in value]
    return value


def render_claim_button(state: str, pid: str, tid: str) -> str:
    if "claim" not in allowed_ui_actions_for_state(state):
        return ""
    return (
        f'<button type="button" class="btn btn-primary js-claim-task" data-project="{_esc(pid)}" '
        f'data-task="{_esc(tid)}">认领任务</button>'
    )


def _render_accordion(
    title: str,
    body_html: str,
    *,
    meta: str = "",
    opened: bool = False,
    extra_cls: str = "",
    raw_summary: str | None = None,
) -> str:
    cls = f"detail-accordion {extra_cls}".strip()
    open_attr = " open" if opened else ""
    if raw_summary is not None:
        summary_inner = raw_summary
    else:
        meta_html = f'<span class="detail-acc-meta">{_esc(meta)}</span>' if meta else ""
        summary_inner = f"<h4>{_esc(title)}</h4>{meta_html}"
    return (
        f'<details class="{_esc(cls)}"{open_attr}>'
        f"<summary>{summary_inner}</summary>"
        f'<div class="detail-acc-body">{body_html}</div>'
        "</details>"
    )


def _render_chip_overflow(items: list[str], *, limit: int, more_label: str) -> str:
    if len(items) <= limit:
        return f'<div class="detail-prop-chips">{"".join(items)}</div>'
    head = "".join(items[:limit])
    tail = "".join(items[limit:])
    extra = len(items) - limit
    return (
        f'<div class="detail-prop-chips">{head}</div>'
        f'<details class="detail-inline-more"><summary>+ 其余 {extra} {_esc(more_label)}</summary>'
        f'<div class="detail-prop-chips">{tail}</div></details>'
    )


def _render_markdown_card(
    heading: str,
    raw_text: str,
    *,
    label: str = "需求说明",
    task_state_map: dict[str, str] | None = None,
) -> str:
    entries, body_md = split_markdown_frontmatter(raw_text)
    body_clean = body_md.strip()
    fm_html = render_markdown_frontmatter_html(
        entries,
        task_state_map=task_state_map,
        standalone=not body_clean,
    )
    body_wrap_html = ""
    if body_clean:
        rendered_md = _render_safe_markdown(body_clean) or f"<p>{_esc(body_clean)}</p>"
        is_long = len(body_clean) > 520 or body_clean.count("\n") >= 9
        wrap_cls = "detail-desc-wrap is-collapsible is-collapsed" if is_long else "detail-desc-wrap"
        expand_btn = (
            '<button type="button" class="detail-expand-btn js-toggle-desc-expand" aria-expanded="false">'
            "展开全部说明 ▾</button>"
            if is_long
            else ""
        )
        body_wrap_html = (
            f'<div class="{wrap_cls}">'
            f'<div class="detail-markdown md-body">{rendered_md}</div>'
            f"{expand_btn}"
            "</div>"
        )
    elif not fm_html:
        rendered_md = _render_safe_markdown(raw_text) or f"<p>{_esc(raw_text)}</p>"
        body_wrap_html = f'<div class="detail-desc-wrap"><div class="detail-markdown md-body">{rendered_md}</div></div>'
    return (
        '<div class="detail-block detail-desc-block detail-surface-card">'
        '<div class="detail-block-head">'
        f"<h4>{_esc(heading)}</h4>"
        '<button type="button" class="btn btn-subtle btn-xs detail-copy-btn js-copy-markdown" '
        f'data-copy-label="{_esc(label)}" title="复制原始 Markdown" aria-label="复制{_esc(label)} Markdown">'
        f'{_COPY_ICON_SVG}<span class="js-copy-btn-text">复制</span></button>'
        "</div>"
        f"{fm_html}"
        f"{body_wrap_html}"
        f'<textarea class="detail-md-source hidden" readonly tabindex="-1" aria-hidden="true">{_esc(raw_text)}</textarea>'
        "</div>"
    )


def _render_issue_snapshot_block(
    raw_text: str,
    *,
    task_state_map: dict[str, str] | None = None,
) -> str:
    entries, body_md = split_markdown_frontmatter(raw_text)
    body_clean = body_md.strip()
    fm_html = render_markdown_frontmatter_html(
        entries,
        task_state_map=task_state_map,
        standalone=not body_clean,
    )
    if body_clean:
        rendered_md = _render_safe_markdown(body_clean) or f"<p>{_esc(body_clean)}</p>"
        body_html = f'<div class="detail-markdown md-body">{rendered_md}</div>'
    elif not fm_html:
        rendered_md = _render_safe_markdown(raw_text) or f"<p>{_esc(raw_text)}</p>"
        body_html = f'<div class="detail-markdown md-body">{rendered_md}</div>'
    else:
        body_html = ""
    return (
        '<div class="detail-block detail-desc-block">'
        + _render_accordion(
            "GitHub Issue 离线快照（离线可读）",
            '<div class="detail-snapshot-tools">'
            '<button type="button" class="btn btn-subtle btn-xs detail-copy-btn js-copy-markdown" '
            'data-copy-label="Issue 正文" title="复制原始 Markdown" aria-label="复制 Issue 正文 Markdown">'
            f'{_COPY_ICON_SVG}<span class="js-copy-btn-text">复制</span></button></div>'
            f"{fm_html}{body_html}"
            f'<textarea class="detail-md-source hidden" readonly tabindex="-1" aria-hidden="true">{_esc(raw_text)}</textarea>',
            extra_cls="detail-snapshot",
        )
        + "</div>"
    )


def _compound_mount_block(cards: list[dict], task: dict | None = None) -> str:
    task = task or {}
    sources = {"opening": "开工提示", "plan": "开工提示", "candidate": "候选提交补充",
               "observation": "工作树补充"}
    stage = sources.get(task.get("compound_source"), "阶段未知")
    items = []
    for card in cards:
        paths = "、".join(_esc(path) for path in card["matched_paths"])
        basis = {"anchor": "代码锚点", "exact_path": "精确路径", "path_overlap": "目录覆盖"}.get(card.get("match_basis"))
        attribution = " · ".join(_esc(x) for x in (card.get("domain"), basis) if x)
        label = f" · {attribution}" if attribution else ""
        items.append(
            f'<li><strong>{_esc(card["title"])}</strong>{label} · 命中 <code>{paths}</code>'
            f'<p>{_esc(card["check"])}</p>来源 <code>{_esc(card["path"])}</code></li>'
        )
    history = [
        f'<li><code>{_esc(item["id"])}</code> · {sources.get(item.get("source"), "阶段未知")}</li>'
        for item in task.get("compound_history") or ()
    ]
    prior = (f'<p class="muted">首次展示记录 · 仅统计实际展示，回放结果另计</p>'
             f'<ul class="ac-list">{"".join(history)}</ul>') if history else ""
    return _render_accordion(
        f"本次已自动挂载 {len(cards)} 条避坑经验卡",
        f'<ul class="ac-list">{"".join(items)}</ul>{prior}',
        meta=f"最近展示 · {stage}" if cards else "最近未展示新卡片",
    )


def _render_props_card(
    t: dict[str, Any],
    ctx: dict[str, Any],
    *,
    st: str,
    task_state_map: dict[str, str],
    raw_labels: list[str],
    det_lease_expired: bool,
) -> str:
    rows: list[str] = []
    if t.get("owner_thread"):
        owner_id = f"<code>{_esc(t['owner_thread'])}</code>"
        harness_label = _format_harness_label(ctx.get("last_owner_harness"))
        owner_val = f'<span class="chip">{_esc(harness_label)}</span> {owner_id}' if harness_label else owner_id
        owner_val = _session_target(owner_val, harness_label, t["owner_thread"])
        if det_lease_expired:
            owner_val += ' <span class="badge st-escalated">租约已到期</span>'
        owner_lbl = "当前执行者" if st in ("claimed", "verifying") else "上次执行者"
        rows.append(f'<div class="detail-prop-row"><dt><span class="row-label">{owner_lbl}</span></dt><dd>{owner_val}</dd></div>')

    dep_chips: list[str] = []
    for d in t.get("depends_on") or []:
        dst = task_state_map.get(str(d), "unknown")
        if dst == "done":
            dep_chips.append(
                f'<button type="button" data-jump-task-id="{_esc(d)}" class="js-jump-task chip chip-dep-done" title="依赖已完成">✓ {_esc(d)}</button>'
            )
        else:
            dep_chips.append(
                f'<button type="button" data-jump-task-id="{_esc(d)}" class="js-jump-task chip chip-dep-wait" title="等待依赖完成">⏳ {_esc(d)}</button>'
            )
    if dep_chips:
        rows.append(
            f'<div class="detail-prop-row"><dt><span class="row-label">依赖</span>'
            f'<span class="detail-prop-cnt">{len(dep_chips)}</span></dt>'
            f'<dd>{_render_chip_overflow(dep_chips, limit=6, more_label="项依赖")}</dd></div>'
        )

    info = t.get("path_info") or {}

    def path_row(label, paths, *, note="", added=()):
        chips = [f'<code class="path-chip">{"＋ " if path in added else ""}{_esc(path)}</code>' for path in paths]
        count = f'<span class="detail-prop-cnt">{len(chips)}</span>' if chips else ""
        caption = f'<small class="muted">{_esc(note)}</small>' if note else ""
        values = _render_chip_overflow(chips, limit=3, more_label="条路径") if chips else ""
        rows.append(f'<div class="detail-prop-row detail-path"><dt><span class="row-label">{label}</span>'
                    f'{count}</dt><dd>{values}{caption}</dd></div>')

    plan = t.get("owned_paths") or ()
    if info.get("parallel_paths") is True and "authorized_paths" in info:
        authorized = info.get("authorized_paths") or ()
        ordinary = info.get("ordinary_plan_paths") or ()
        active_task = st not in ("done", "cancelled", "awaiting_acceptance")
        if authorized:
            auth_note = "受保护 / 敏感 / 非 adaptive 授权"
        elif active_task:
            auth_note = "无（普通代码免声明，填写计划不会自动锁定文件）"
        else:
            auth_note = "无"
        path_row("授权路径", authorized, note=auth_note)
        if ordinary:
            ord_chips = [f'<code class="path-chip">{_esc(path)}</code>' for path in ordinary]
            ord_note = "执行上下文已过滤，填写计划不会自动锁定文件" if active_task else "历史参考路径"
            rows.append(
                f'<div class="detail-prop-row detail-path"><dt><span class="row-label">参考路径</span></dt>'
                f'<dd><details class="detail-path-legacy"><summary class="muted">历史参考 {len(ordinary)} 条（{ord_note}）</summary>'
                f'<div style="margin-top:6px">{_render_chip_overflow(ord_chips, limit=6, more_label="条路径")}</div>'
                f'</details></dd></div>'
            )
    else:
        plan_note = "" if plan else "未填写"
        if plan and info.get("parallel_paths") is True and st not in ("done", "cancelled", "awaiting_acceptance"):
            plan_note = "仅作参考入口（非修改边界），填写计划不会自动锁定文件"
        path_row("预计修改", plan, note=plan_note)
    if "exclusive" in info and not det_lease_expired:
        exclusive = info["exclusive"]
        path_row("排他占用", exclusive, note="" if exclusive else "暂无排他占用")
        shared = info.get("shared")
        if shared:
            path_row("共享预留", shared)
    elif "path_info" not in t and t.get("reserved_paths") and not det_lease_expired:
        path_row("当前预留", t["reserved_paths"])
    if info.get("observed"):
        path_row("自动发现", info["observed"], added=set(info.get("added") or ()), note="来自工作树，尚未核验")
    for field, label in (("candidate", "候选改动"), ("landed", "实际合入")):
        fact = info.get(field)
        if fact and fact.get("paths"):
            path_row(label, fact["paths"], note=f'Git 核验 · {str(fact.get("commit") or "")[:10]}')
    if info.get("partial"):
        path_row("合入摘要", info["partial"], note="清单不完整，完整差异未知")
    elif not info.get("landed") and st in ("done", "awaiting_acceptance"):
        path_row("实际合入", (), note="未知，缺少可核验的交付记录")
    elif not info.get("candidate") and st in ("claimed", "verifying"):
        path_row("候选改动", (), note="未知，尚无已核验的候选差异")
    progress = info.get("delivery") or {}
    status, action = progress_text(progress)
    if status:
        def jump(tid):
            return f'<button type="button" data-jump-task-id="{_esc(tid)}" class="js-jump-task chip">{_esc(tid)}</button>'
        affected = progress_files(progress, link=jump)
        rows.append(f'<div class="detail-prop-row detail-path"><dt>合入进度</dt>'
                    f'<dd><strong>{status}</strong><span>{affected}</span><span>{action}</span></dd></div>')

    if raw_labels:
        lbl_chips = [f'<span class="chip">{_esc(lbl)}</span>' for lbl in raw_labels]
        rows.append(
            f'<div class="detail-prop-row"><dt><span class="row-label">标签</span>'
            f'<span class="detail-prop-cnt">{len(lbl_chips)}</span></dt>'
            f'<dd>{_render_chip_overflow(lbl_chips, limit=5, more_label="个标签")}</dd></div>'
        )

    if not rows:
        return ""
    return f'<section class="detail-block detail-props-card" aria-label="任务属性"><dl class="detail-props-grid">{"".join(rows)}</dl></section>'


def _build_ac_rows(items: list[Any]) -> tuple[list[str], bool]:
    has_check = False
    rows: list[str] = []
    for idx, item in enumerate(items, start=1):
        raw_item = str(item or "").strip()
        if not raw_item:
            continue
        m_chk = _CHECKLIST_ITEM_RE.match(raw_item)
        if m_chk:
            has_check = True
            checked = m_chk.group(1).lower() == "x"
            body_html = _render_safe_inline_md(m_chk.group(2))
            cls = "ac-check is-checked" if checked else "ac-check"
            mark = "✓" if checked else ""
            rows.append(
                f'<li class="{cls}"><span class="ac-box" aria-hidden="true">{mark}</span>'
                f'<span class="ac-text">{body_html}</span></li>'
            )
        else:
            rows.append(
                f'<li class="ac-plain"><span class="ac-idx" aria-hidden="true">{idx:02d}</span>'
                f'<span class="ac-text">{_render_safe_inline_md(raw_item)}</span></li>'
            )
    return rows, has_check


def _render_ac_blocks(t: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    blocks: list[str] = []
    ac_items = [x for x in (t.get("acceptance") or []) if str(x or "").strip()]
    if ac_items:
        ac_rows, has_check = _build_ac_rows(ac_items)
        ul_cls = "ac-list ac-checklist detail-ac-rows" if has_check else "ac-list detail-ac-rows"
        visible = "".join(ac_rows[:3])
        more_html = ""
        if len(ac_rows) > 3:
            more_html = (
                f'<details class="detail-inline-more detail-ac-more">'
                f'<summary>展开其余 {len(ac_rows) - 3} 条验收标准</summary>'
                f'<ul class="{ul_cls}">{"".join(ac_rows[3:])}</ul></details>'
            )
        blocks.append(
            f'<div class="detail-block detail-surface-card detail-ac-card">'
            f'<div class="detail-block-head"><h4>验收标准</h4>'
            f'<span class="detail-acc-meta">{len(ac_rows)} 条</span></div>'
            f'<ul class="{ul_cls}">{visible}</ul>{more_html}</div>'
        )

    exp_items = [x for x in (t.get("exploratory_acceptance") or ctx.get("exploratory_acceptance") or []) if str(x or "").strip()]
    if exp_items:
        exp_rows, exp_has_check = _build_ac_rows(exp_items)
        exp_ul_cls = "ac-list ac-checklist detail-ac-rows" if exp_has_check else "ac-list detail-ac-rows"
        blocks.append(
            _render_accordion(
                f"探索性关注项（非阻断 · 须给结论 · {len(exp_rows)} 条）",
                f'<ul class="{exp_ul_cls}">{"".join(exp_rows)}</ul>',
                extra_cls="detail-exploratory-ac",
            )
        )
    return blocks


def _render_review_blocks(ctx: dict[str, Any], *, st: str, ts_now: float) -> list[str]:
    blocks: list[str] = []
    last_acc = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
    keep_review_open = bool(
        st in ("escalated", "awaiting_acceptance")
        or ctx.get("rework_priority")
        or (last_acc or {}).get("verdict") == "reject"
    )
    if last_acc:
        acc_v = str(last_acc.get("verdict") or "")
        acc_items_parts: list[str] = []
        raw_acc_logs: list[str] = []
        for s in (last_acc.get("summaries") or [])[:4]:
            s_raw = str(s or "").strip()
            if not s_raw:
                continue
            if _has_raw_tech_noise(s_raw):
                acc_items_parts.append(f"<li>{_esc(_humanize_task_hint(s_raw))}</li>")
                raw_acc_logs.append(s_raw)
            else:
                acc_items_parts.append(f"<li>{_esc(s_raw)}</li>")
        acc_find_li = "".join(
            f'<li><span class="badge st-escalated">{_esc(f.get("severity"))}</span> '
            f'<code>{_esc(f.get("location"))}</code> {_esc(f.get("detail"))}</li>'
            for f in (last_acc.get("findings") or [])[:5]
            if isinstance(f, dict)
        )
        raw_acc_drawer = (
            f'<details class="detail-snapshot"><summary>查看原始技术详情</summary>'
            f'<pre class="detail-pre">{_esc(chr(10).join(raw_acc_logs))}</pre></details>'
            if raw_acc_logs
            else ""
        )
        body = f'<ul class="ac-list">{"".join(acc_items_parts)}{acc_find_li}</ul>{raw_acc_drawer}'
        blocks.append(
            _render_accordion(
                f"最近 AI 复审（{acc_v} · {_fmt_age(last_acc.get('at'), ts_now)}）",
                body,
                opened=keep_review_open,
                extra_cls="detail-review-acc" + (" is-urgent" if acc_v == "reject" else ""),
            )
        )

    rev_fb_det = ctx.get("review_feedback") if isinstance(ctx.get("review_feedback"), dict) else None
    if rev_fb_det and rev_fb_det.get("summaries"):
        fb_parts: list[str] = []
        raw_fb_logs: list[str] = []
        for s in (rev_fb_det.get("summaries") or []):
            s_raw = str(s or "").strip()
            if not s_raw:
                continue
            if _has_raw_tech_noise(s_raw):
                fb_parts.append(f"<li>{_esc(_humanize_task_hint(s_raw))}</li>")
                raw_fb_logs.append(s_raw)
            else:
                fb_parts.append(f"<li>{_esc(s_raw)}</li>")
        if fb_parts:
            raw_detail = (
                f'<details class="detail-snapshot"><summary>查看原始技术详情</summary>'
                f'<pre class="detail-pre">{_esc(chr(10).join(raw_fb_logs))}</pre></details>'
                if raw_fb_logs
                else ""
            )
            blocks.append(
                _render_accordion(
                    "复审反馈",
                    f'<ul class="ac-list">{"".join(fb_parts)}</ul>{raw_detail}',
                    meta=f"{len(fb_parts)} 条",
                    opened=keep_review_open,
                )
            )
    return blocks


def _render_history_accordions(
    ctx: dict[str, Any],
    *,
    task_notifications: list[dict[str, Any]] | None,
    technical: list[str],
    ts_now: float,
) -> list[str]:
    blocks: list[str] = []
    if ctx.get("human_decisions"):
        dec_items: list[str] = []
        for d in ctx["human_decisions"]:
            if not isinstance(d, dict):
                continue
            source = d.get("escalation_source")
            src_txt = format_escalation_source_text(source)
            src_suffix = f" · 抛出源：{_esc(src_txt)}" if src_txt else ""
            if src_txt and source.get("source_kind") in ("session", "system"):
                src_suffix = _session_target(src_suffix, source.get("harness"), source.get("session_id"))
            action_label = WAIVER_LABELS.get(d.get("action"), "")
            body_txt = _esc(d.get("custom_note") or json.dumps(_public_receipt(d.get("answers") or []), ensure_ascii=False)[:220])
            dec_items.append(
                f'<li><span class="muted">{_fmt_age(d.get("at"), ts_now)}{src_suffix}：</span>{_esc(action_label)} {body_txt}</li>'
            )
        if dec_items:
            blocks.append(_render_accordion("历史决定", f'<ul class="ac-list">{"".join(dec_items)}</ul>', meta=f"{len(dec_items)} 条"))

    rebuttals = [r for r in (ctx.get("rework_rebuttals") or ()) if isinstance(r, dict)]
    if rebuttals:
        reb_rows: list[str] = []
        for rb in reversed(rebuttals[-5:]):
            fid = str(rb.get("finding_id") or "").strip()
            fid_html = f"<code>{_esc(fid)}</code> " if fid else ""
            csha = str(rb.get("commit_sha") or "").strip()
            csha_html = f"（提交 <code>{_esc(csha[:10])}</code>）" if csha else ""
            r_sum = str(rb.get("summary") or rb.get("evidence") or "").strip()
            r_ev = str(rb.get("evidence") or "").strip()
            ev_tail = f'<div class="muted">证据：{_esc(r_ev[:200])}</div>' if r_ev and r_ev != r_sum else ""
            reb_rows.append(
                f'<li><span class="muted">{_fmt_age(rb.get("at"), ts_now)}：</span>'
                f"{fid_html}{_esc(r_sum[:200])}{csha_html}{ev_tail}</li>"
            )
        blocks.append(
            _render_accordion(
                f"返工申诉记录（{len(rebuttals)}）",
                f'<ul class="ac-list">{"".join(reb_rows)}</ul>',
                raw_summary=f'<h4>返工申诉记录（{len(rebuttals)}）</h4>',
            )
        )

    if ctx.get("human_notes"):
        deduped = _dedupe_notes(ctx["human_notes"])
        if deduped:
            note_rows: list[str] = []
            for n in deduped:
                cnt_pill = f' <span class="meta-pill">×{int(n["count"])}</span>' if n["count"] > 1 else ""
                note_rows.append(
                    f'<li><span class="muted">{_fmt_age(n.get("latest_at"), ts_now)}：</span>{_esc(n["note"])}{cnt_pill}</li>'
                )
            blocks.append(_render_accordion("指导记录", f'<ul class="ac-list">{"".join(note_rows)}</ul>', meta=f"{len(note_rows)} 条"))

    recent_commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
    if recent_commits:
        latest_sha = str(recent_commits[0].get("commit_sha") or "")[:8]
        rc_li = "".join(
            f'<li><code>{_esc(str(c.get("commit_sha", ""))[:10])}</code> '
            f'{_esc(c.get("subject") or "")} '
            f'<span class="muted">（{_fmt_age(c.get("landed_at"), ts_now)}）</span></li>'
            for c in recent_commits[:5]
        )
        meta_txt = f"{len(recent_commits)} 条" + (f" · 最新 {latest_sha}" if latest_sha else "")
        blocks.append(_render_accordion(f"最近合入提交（{len(recent_commits)}）", f'<ul class="ac-list">{rc_li}</ul>', meta=meta_txt))

    notif_rows = [n for n in (task_notifications or ()) if isinstance(n, dict)]
    if notif_rows:
        notif_state_meta = {
            "submitted": ("已投递", "st-done"),
            "pending": ("待发送", "st-awaiting"),
            "delivering": ("投递中", "st-claimed"),
            "uncertain": ("待核实", "st-escalated"),
            "failed": ("投递失败", "st-escalated"),
            "suppressed": ("已抑制", "st-pending"),
        }
        n_li: list[str] = []
        for n in notif_rows[:5]:
            nst = str(n.get("state") or "pending")
            nlbl, ncls = notif_state_meta.get(nst, (nst, "st-pending"))
            ev_k = str(n.get("event_kind") or "")
            prov = str(n.get("provider_id") or "").strip()
            err = str(n.get("last_error") or "").strip()
            tail = f" · 投递回执编号 <code>{_esc(prov[:24])}</code>" if prov else ""
            if err:
                technical.append(f'<pre class="detail-pre">{_esc(err)}</pre>')
            n_li.append(
                f'<li><span class="badge {ncls}">{_esc(nlbl)}</span> '
                f'<span class="muted">{_esc(ev_k)} · {_fmt_age(n.get("updated_at") or n.get("created_at"), ts_now)}</span> '
                f'{_esc(str(n.get("subject") or "")[:120])}{tail}</li>'
            )
        blocks.append(
            _render_accordion(
                f"最近邮件通知回执（{len(notif_rows)}）",
                f'<ul class="ac-list">{"".join(n_li)}</ul>',
                extra_cls="detail-notify-block",
            )
        )

    edit_hist = [h for h in (ctx.get("edit_history") or []) if isinstance(h, dict)]
    if edit_hist:
        eh_li = []
        for h in reversed(edit_hist[-5:]):
            f_list = ", ".join(str(x) for x in (h.get("changed_fields") or []) if str(x).strip())
            r_txt = f" — {_esc(str(h.get('reason'))[:140])}" if h.get("reason") else ""
            eh_li.append(
                f'<li><span class="muted">{_fmt_age(h.get("at"), ts_now)} · {_esc(h.get("actor") or "local")}：</span>'
                f'修改 <code>{_esc(f_list or "fields")}</code>{r_txt}</li>'
            )
        blocks.append(
            _render_accordion(
                f"变更审计记录（{len(edit_hist)}）",
                f'<ul class="ac-list">{"".join(eh_li)}</ul>',
                meta=f"近 {len(eh_li)} / {len(edit_hist)} 条",
            )
        )
    return blocks


def render_task_details_html(
    t: dict[str, Any],
    *,
    active_pid: str,
    task_state_map: dict[str, str],
    node_code_by_id: dict[str, str] | None = None,
    navigation: GoalNavigation | None = None,
    human_signoff_ids: set[str] | None = None,
    status_label: str | None = None,
    now: float | None = None,
    description_info: dict[str, Any] | None = None,
    issue_body_info: dict[str, Any] | None = None,
    lease_acquired_by_tid: dict[str, float] | None = None,
    pre_land_review_enabled: bool = False,
    bottlenecks: tuple | list = (),
    a2a_messages: list[dict[str, Any]] | None = None,
    owner_runtime: dict[str, Any] | None = None,
    task_notifications: list[dict[str, Any]] | None = None,
    scored_catalog: bool = True,
) -> str:
    """Render inner HTML for a single task's `<div class="details-body">` (SSR & lazy API)."""
    ts_now = time.time() if now is None else now
    code_map = node_code_by_id or {}
    signoff_set = human_signoff_ids or set()
    tid = str(t.get("task_id") or "")
    st = str(t.get("state") or "ready")
    ctx = t.get("context") or {}
    p_lbl, _ = _priority_badge(int(t.get("priority", 100)))
    raw_title = str(t.get("title") or "")
    issue_num = ctx.get("issue_number")
    disp_title = _clean_display_title(raw_title, issue_number=issue_num, priority_label=p_lbl)
    b_lbl = status_label or present_task_status(t)[1]
    goal_al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else None
    raw_labels = [
        str(lbl)
        for lbl in (ctx.get("labels") or [])
        if isinstance(lbl, str) and not lbl.lower().startswith(("priority:", "priority/", "p0", "p1", "p2", "p3"))
    ]
    technical: list[str] = [f"内部编号：<code>{_esc(tid)}</code>"]
    meta_bits: list[str] = []
    short_id = _local_short_id(t)
    if short_id and short_id != tid:
        meta_bits.append(f"短号：<code>{_esc(short_id)}</code>")
    meta_bits.append(f"状态：{_esc(b_lbl)}")
    if ctx.get("rework_priority"):
        if st in _ACTIVE_REWORK_STATES:
            meta_bits.append('<span class="chip chip-rework">返工高优</span>')
        elif st == "pending":
            meta_bits.append("待上游依赖满足后优先返工")
        elif st == "blocked":
            meta_bits.append("待解除外部阻塞后优先返工")
    legacy_ids = [
        str(x).strip()
        for x in (ctx.get("legacy_task_ids") or [])
        if isinstance(x, str) and str(x).strip() and str(x).strip() != tid
    ]
    if legacy_ids:
        technical.append(f"曾用编号：{' / '.join(f'<code>{_esc(x)}</code>' for x in legacy_ids)}")
    if t.get("updated_at"):
        meta_bits.append(f"{_fmt_age(t.get('updated_at'), ts_now)}更新")
    lease_until = t.get("claim_lease_until")
    det_lease_expired = (
        st == "claimed"
        and isinstance(lease_until, (int, float))
        and not isinstance(lease_until, bool)
        and float(lease_until) < ts_now
    )
    if t.get("owner_thread"):
        owner = f"<code>{_esc(t['owner_thread'])}</code>"
        harness_label = _format_harness_label(ctx.get("last_owner_harness"))
        if harness_label:
            owner = f"{_esc(harness_label)} · {owner}"
        owner_lbl = "当前执行者" if st in ("claimed", "verifying") else "上次执行者"
        if det_lease_expired:
            owner = f'{owner} <span class="badge st-escalated">租约已到期，待核实</span>'
        technical.append(_session_target(f"{owner_lbl}：{owner}", harness_label, t["owner_thread"]))
    det_claimed_at, det_elapsed_approx = _resolve_active_claimed_at(
        t,
        lease_acquired_by_tid=lease_acquired_by_tid,
    )
    if det_claimed_at is not None:
        det_elapsed_txt = _fmt_elapsed_short(ts_now - det_claimed_at)
        det_claimed_attr = f"{det_claimed_at:.3f}".rstrip("0").rstrip(".")
        det_elapsed_cls = "detail-elapsed is-expired" if det_lease_expired else "detail-elapsed"
        det_approx_lbl = "约 " if det_elapsed_approx else ""
        det_tip = (
            f"租约已到期 · 已持续 {det_approx_lbl}{det_elapsed_txt}"
            if det_lease_expired
            else f"已执行 {det_approx_lbl}{det_elapsed_txt}"
        )
        meta_bits.append(
            f'已执行：{det_approx_lbl}<span class="{det_elapsed_cls}" '
            f'data-live-elapsed="{_esc(det_claimed_attr)}" '
            f'data-elapsed-approx="{"1" if det_elapsed_approx else "0"}" '
            f'data-elapsed-expired="{"1" if det_lease_expired else "0"}" '
            f'title="{_esc(det_tip)}">{_esc(det_elapsed_txt)}</span>'
        )
    spec_st = build_spec_status(ctx, state=st)
    if spec_st["spec_rev"] > 1:
        if spec_st["spec_changed"]:
            rev_tag = f'rev{spec_st["spec_rev"]} <span class="badge st-escalated">待 Agent 确认</span>'
            meta_bits.append("需求已更新，等待执行者确认")
        elif st in ("claimed", "verifying"):
            rev_tag = f'rev{spec_st["spec_rev"]} <span class="badge st-done">Agent 已确认</span>'
        else:
            rev_tag = f'rev{spec_st["spec_rev"]}'
        technical.append(f"修订：{rev_tag}")

    blk_kind = get_effective_block_kind(ctx) if st == "blocked" else ""
    blk_kind_lbl = "远期搁置" if blk_kind == "parked" else "等待外部条件"
    blk_since = get_blocked_since(t) if st == "blocked" else None
    blk_dur = _fmt_elapsed_short(ts_now - blk_since) if blk_since is not None else ""
    if st == "blocked":
        technical.append(f"阻塞分类代码：<code>{_esc(blk_kind)}</code>")
        if blk_dur:
            meta_bits.append(f"已阻塞：{_esc(blk_dur)}")
    summary = f'<div class="detail-meta">{" · ".join(meta_bits)}</div>'

    last_acc = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
    actions, action_notes, advanced = _task_actions(t, ctx, st, active_pid, tid, pre_land_review_enabled, last_acc)
    notes_html = "".join(action_notes)
    action_bar_html = f'<div class="actions-row detail-action-bar">{"".join(actions)}</div>{notes_html}'

    # Tier 1b: Active Alerts & Blockers
    detail_blocks: list[str] = [render_bottlenecks(bottlenecks)] if bottlenecks else []
    if st == "blocked":
        reason = _clean_inline_markdown(t.get("blocked_reason") or "") or "等待外部条件满足"
        defer_until = t.get("defer_until")
        wakeup = (
            f'<p class="muted">预计 {_fmt_duration_minutes(defer_until - ts_now)}后自动唤醒</p>'
            if isinstance(defer_until, (int, float)) and defer_until > ts_now
            else ""
        )
        blk_meta_parts = [f"分类：{blk_kind_lbl}"]
        if blk_dur:
            blk_meta_parts.append(f"真实阻塞时长：{blk_dur}")
        if blk_since is not None:
            blk_meta_parts.append(f"始于 {_fmt_age(blk_since, ts_now)}")
        detail_blocks.append(
            f'<div class="detail-block detail-callout detail-callout-warn"><h4>外部阻塞原因</h4>'
            f'<p class="detail-text">{_esc(reason)}</p>'
            f'<p class="muted">{_esc(" · ".join(blk_meta_parts))}</p>{wakeup}</div>'
        )
    raw_esc_reason = str(t.get("escalation_reason") or "").strip()
    esc_source_html = _render_escalation_source_html(ctx, escalation_reason=raw_esc_reason) if st == "escalated" else ""
    if raw_esc_reason and _has_raw_tech_noise(raw_esc_reason):
        detail_blocks.append(
            f'<div class="detail-block detail-callout detail-callout-danger"><h4>升级原因</h4>'
            f'{esc_source_html}<p class="detail-text">{_esc(_humanize_task_hint(raw_esc_reason))}</p>'
            f'<details class="detail-snapshot"><summary>查看原始技术详情</summary>'
            f'<pre class="detail-pre">{_esc(raw_esc_reason)}</pre></details></div>'
        )
    elif raw_esc_reason or esc_source_html:
        reason_p = f'<p class="detail-text">{_esc(raw_esc_reason)}</p>' if raw_esc_reason else ""
        detail_blocks.append(f'<div class="detail-block detail-callout detail-callout-danger"><h4>升级原因</h4>{esc_source_html}{reason_p}</div>')

    ev_wait = ctx.get("evidence_wait") if isinstance(ctx.get("evidence_wait"), dict) else None
    if ev_wait:
        ev_bits: list[str] = []
        if ev_wait.get("reason"):
            ev_bits.append(f'<li>原因：{_esc(ev_wait.get("reason"))}</li>')
        if ev_wait.get("commit_sha"):
            ev_bits.append(f'<li>对应提交：<code>{_esc(str(ev_wait.get("commit_sha"))[:12])}</code></li>')
        if ev_wait.get("earliest_check_at"):
            ev_bits.append(f'<li>最早核查时间：{_esc(ev_wait.get("earliest_check_at"))}</li>')
        ev_refs = [str(r).strip() for r in (ev_wait.get("evidence_refs") or ()) if str(r).strip()]
        if ev_refs:
            ev_bits.append(f'<li>待收集证据：{" ".join(f"<code>{_esc(r)}</code>" for r in ev_refs[:6])}</li>')
        if ev_bits:
            detail_blocks.append(f'<div class="detail-block detail-callout"><h4>等待运行期证据</h4><ul class="ac-list">{"".join(ev_bits)}</ul></div>')

    waiver_badge = active_waiver_badge(t, ts_now)
    if waiver_badge:
        detail_blocks.append(
            f'<div class="detail-block detail-callout"><span class="badge st-awaiting js-active-waiver" '
            f'title="{_esc(waiver_badge["tip"])}">{_esc(waiver_badge["label"])}</span> '
            f'{_esc(waiver_badge["tip"])}</div>'
        )

    pending_close = ctx.get("github_pending_close") if isinstance(ctx.get("github_pending_close"), dict) else None
    if pending_close:
        pc_state = str(pending_close.get("state") or "pending")
        pc_attempts = int(pending_close.get("attempts") or 0)
        pc_issue = pending_close.get("issue_number") or issue_num
        pc_issue_lbl = f" #{pc_issue}" if pc_issue else ""
        pc_err = str(pending_close.get("last_error") or "").strip()
        if pc_err:
            technical.append(f'<pre class="detail-pre">{_esc(pc_err)}</pre>')
        if pc_state == "permanent_error":
            detail_blocks.append(
                f'<div class="detail-block detail-pending-close is-error">'
                f'<span class="badge st-escalated">GitHub 补关失败（永久错误）</span> '
                f'<span class="muted">Issue{_esc(pc_issue_lbl)} 关闭/回执被拒绝</span></div>'
            )
        else:
            detail_blocks.append(
                f'<div class="detail-block detail-pending-close">'
                f'<span class="badge st-awaiting">待同步关闭 GitHub Issue</span> '
                f'<span class="muted">本地已完成，Issue{_esc(pc_issue_lbl)} 处于 {_esc(pc_state)}（已尝试 {pc_attempts} 次），GitHub 恢复后将自动补写回执并关闭。</span></div>'
            )

    drift_info = ctx.get("local_edit_drift") if isinstance(ctx.get("local_edit_drift"), dict) else None
    if drift_info and not drift_info.get("synced_to_github"):
        drift_fields = ", ".join(str(x) for x in (drift_info.get("fields") or []) if str(x).strip())
        drift_txt = f"字段（{drift_fields}）" if drift_fields else "内容"
        detail_blocks.append(
            f'<div class="detail-block detail-drift-warn">'
            f'<span class="badge st-awaiting">GitHub 同步防漂移提醒</span> '
            f'<span class="muted">本地已修改{_esc(drift_txt)}且受防覆盖保护（拉取 GitHub 不会冲掉本地修改），可在「编辑任务」中勾选同步回写。</span></div>'
        )

    # Tier 2: Compact Structured Property Card (Owner, Dependencies, Paths, Labels)
    props_html = _render_props_card(
        t, ctx, st=st, task_state_map=task_state_map, raw_labels=raw_labels, det_lease_expired=det_lease_expired,
    )
    if props_html:
        detail_blocks.append(props_html)

    if disp_title != raw_title and raw_title:
        technical.append(f"原始标题：{_esc(raw_title)}")

    # Tier 3: Primary Content — Specification & Structured Acceptance Criteria
    rendered_desc_text = ""
    if isinstance(description_info, dict):
        d_status = str(description_info.get("status") or "empty")
        d_text = str(description_info.get("text") or "")
        if d_status == "missing_cas":
            ex = str(ctx.get("description_excerpt") or "").strip()
            ex_html = f'<p class="detail-text">{_esc(ex)}</p>' if ex else ""
            detail_blocks.append(
                '<div class="detail-block detail-drift-warn">'
                '<span class="badge st-escalated">需求说明快照不可用</span> '
                '<span class="muted">本地冷存储对象缺失或校验失败；编辑其他字段不会覆盖原正文。</span>'
                f"{ex_html}</div>"
            )
        elif d_text:
            rendered_desc_text = d_text
            detail_blocks.append(_render_markdown_card("需求说明", d_text, label="需求说明", task_state_map=task_state_map))
    else:
        desc_ex = str(ctx.get("description_excerpt") or "").strip()
        if desc_ex:
            rendered_desc_text = desc_ex
            detail_blocks.append(_render_markdown_card("需求说明（摘要）", desc_ex, label="需求说明", task_state_map=task_state_map))

    if not rendered_desc_text:
        if isinstance(issue_body_info, dict):
            b_status = str(issue_body_info.get("status") or "empty")
            b_text = str(issue_body_info.get("text") or "")
            if b_status == "missing_cas":
                detail_blocks.append(
                    '<div class="detail-block detail-drift-warn">'
                    '<span class="badge st-awaiting">Issue 离线快照缺失</span> '
                    '<span class="muted">本地缓存的 GitHub Issue 正文对象不可用，可在 GitHub 恢复后点击同步重新拉取。</span></div>'
                )
            elif b_text:
                detail_blocks.append(_render_issue_snapshot_block(b_text, task_state_map=task_state_map))
        else:
            body_ex = str(ctx.get("issue_body_excerpt") or "").strip()
            if body_ex:
                detail_blocks.append(
                    _render_accordion("GitHub Issue 离线摘要", f'<p class="detail-text">{_esc(body_ex)}</p>', extra_cls="detail-snapshot")
                )

    detail_blocks.extend(_render_ac_blocks(t, ctx))

    navigation = navigation or GoalNavigation(None, {})
    items = navigation.goals.get(tid) or (goal_al or {}).get("unaccepted_items")
    if items:
        gi_parts: list[str] = []
        for it in items:
            it_id = str(it.get("id") or "")
            it_code = str(it.get("code") or code_map.get(it_id, it_id))
            it_w = int(it.get("remaining_weight", 0))
            is_signoff = it_id in signoff_set or it_code in signoff_set
            signoff_badge = '<span class="badge st-escalated" title="需人工终审签收">人工签收</span>' if is_signoff else ""
            weight_badge = f'<span class="badge st-awaiting">{it_w} 分</span>' if scored_catalog else ""
            award_btn = (
                f'<button type="button" class="btn btn-sm btn-success-outline js-award-goal-node" '
                f'data-project="{_esc(active_pid)}" data-node-id="{_esc(it_id)}" '
                f'data-node-code="{_esc(it_code)}" data-weight="{it_w}" '
                f'data-human-signoff="{"1" if is_signoff else "0"}" '
                f'title="仅核销此单个节点，不会关闭仍含其他未验收节点的任务">核销节点</button>'
                if it_id
                else ""
            )
            gi_parts.append(
                f'<li class="detail-goal-item">'
                f'<span class="detail-goal-head">{navigation.goal_link(active_pid, it, it_code)}'
                f'{weight_badge}{signoff_badge}{award_btn}</span>'
                f'<span class="detail-goal-text">{_render_safe_inline_md(str(it.get("outcome") or ""))}</span></li>'
            )
        detail_blocks.append(
            _render_accordion(
                f"关联未验收能力（{len(items)} 项）",
                f'<ul class="detail-goal-list">{"".join(gi_parts)}</ul>',
                opened=scored_catalog and len(items) <= 2,
            )
        )

    if tid in navigation.anchors:
        paths = []
        for anchor, indirect in navigation.anchors[tid].items():
            goals = "、".join(
                navigation.goal_link(active_pid, node, node.get("code") or code_map.get(node["id"], node["id"]))
                for node in indirect
            )
            link = task_link(active_pid, navigation.tasks[anchor], "score-task-link")
            paths.append(f"<li>目标 {goals} ← 阻塞 {link}</li>")
        detail_blocks.append(
            _render_accordion(
                "所属验收路径（前置子任务 · L2）",
                f'<ul class="score-l2-list">{"".join(paths)}</ul>',
                extra_cls="detail-l2-path",
                opened=len(paths) <= 2,
            )
        )

    # Tier 4: Review, Collaboration & Folded Historical Records
    detail_blocks.extend(_render_review_blocks(ctx, st=st, ts_now=ts_now))
    if "compound_mounts" in t:
        detail_blocks.append(_compound_mount_block(t["compound_mounts"], t))
    if a2a_messages is not None:
        detail_blocks.append(render_timeline(a2a_messages, active_pid, tid, ts_now, owner_runtime))
    detail_blocks.extend(_render_history_accordions(ctx, task_notifications=task_notifications, technical=technical, ts_now=ts_now))

    if ctx.get("completion_summary"):
        disp_summary = _format_completion_summary_for_display(
            ctx["completion_summary"], code_map, goal_al=goal_al, task_state=st,
        )
        receipt = f'<pre class="code-box">{_esc(json.dumps(_public_receipt(disp_summary), ensure_ascii=False, indent=2))}</pre>'
        description = ""
        if st == "done":
            heading = "完成回执"
            sha = str((disp_summary or {}).get("commit_sha") or (disp_summary or {}).get("merged_commit_sha") or "")[:10] if isinstance(disp_summary, dict) else ""
            description = f'<p class="muted">已归档交付回执{f" · 提交 <code>{_esc(sha)}</code>" if sha else ""}，完整 JSON 见下方「技术详情 / 原始回执」。</p>'
        elif st == "awaiting_acceptance":
            heading = "待验收交付回执"
            description = '<p class="muted">代码已合入，等待独立验收，任务尚未完成。</p>'
        else:
            try:
                reject_count = int(ctx.get("review_reject_count") or 0)
            except (TypeError, ValueError):
                reject_count = 0
            if st == "cancelled":
                heading = "历史合入回执（任务已取消）"
            elif ctx.get("rework_priority") or reject_count > 0 or (last_acc or {}).get("verdict") == "reject":
                heading = "历史合入回执（已打回返工，尚未完成）"
            else:
                heading = "历史合入回执（任务未完成）"
            description = '<p class="muted">保留历史合入摘要，完整回执见下方「技术详情 / 原始回执」。</p>'
        detail_blocks.append(f'<div class="detail-block detail-receipt-banner"><h4>{heading}</h4>{description}</div>')
        technical.append(receipt)

    if advanced:
        detail_blocks.append(
            _render_accordion(
                "高级操作",
                f'<div class="detail-adv-actions">{"".join(advanced)}</div>',
                raw_summary="高级操作",
            )
        )
    if technical:
        detail_blocks.append(
            _render_accordion(
                "技术详情 / 原始回执",
                f'<div class="detail-tech-body">{" · ".join(technical)}</div>',
                raw_summary="技术详情 / 原始回执",
            )
        )
    return f"{summary}{action_bar_html}{''.join(detail_blocks)}"


def _task_actions(t, ctx, st, active_pid, tid, pre_land_review_enabled, last_acc):
    has_signoff = isinstance(ctx.get("human_signoff_pending"), dict)
    retry_review = bool(st == "awaiting_acceptance" and (last_acc or {}).get("infra_retryable"))
    allowed_actions = set(
        allowed_ui_actions_for_state(
            st,
            has_signoff_pending=has_signoff,
            is_infra_retryable=retry_review,
        )
    )
    action_btns: list[str] = []
    action_notes: list[str] = []
    advanced: list[str] = []

    claim_btn = render_claim_button(st, active_pid, tid)
    if claim_btn:
        action_btns.append(claim_btn)
    if "unblock" in allowed_actions:
        action_btns.append(
            f'<button type="button" class="btn btn-sm btn-primary js-quick-unblock" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">解除外部阻塞</button>'
        )
    if has_signoff and st == "escalated":
        action_btns.append(f'<a class="btn btn-sm btn-primary" href="?view=inbox&amp;task={quote(tid, safe="")}">批准签收</a>')
        action_notes.append('<p class="task-action-note">核对验收证据后，可在待办中批准签收。</p>')
    pending_delivery = (t.get("path_info") or {}).get("delivery") or {}
    if pending_delivery.get("status") in ("waiting", "ready", "retrying"):
        action_notes.append('<p class="task-action-note">合入请求已在队列中，无需再次提交。</p>')
    elif "complete" in allowed_actions:
        label = {"awaiting_acceptance": "批准签收", "claimed": "提交验收", "verifying": "提交验收"}.get(st, "完成任务")
        consequence = (
            "确认后按验收策略结算，通过后解锁下游任务。"
            if st == "awaiting_acceptance"
            else "提交后释放已持有的租约。需要独立验收的任务将进入待验收队列。"
        )
        btn_cls = "btn btn-sm btn-primary" if not claim_btn else "btn btn-sm btn-ghost"
        action_btns.append(
            f'<button type="button" class="{btn_cls} js-quick-complete" '
            f'data-decision-id="{_esc(ctx.get("decision_id"))}" data-expected-updated-at="{_esc(t.get("updated_at"))}" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-state="{_esc(st)}">{label}</button>'
        )
        action_notes.append(f'<p class="task-action-note">{consequence}</p>')
    if "edit" in allowed_actions:
        action_btns.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-edit-task" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">编辑任务</button>'
        )
    if st in ("ready", "pending", "claimed", "blocked"):
        action_btns.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-copy-worker-cmd" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">复制开工指令</button>'
        )
    if "reopen" in allowed_actions:
        action_btns.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-requeue" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" data-reopen="1">重新打开</button>'
        )
    if "requeue" in allowed_actions:
        target_list = action_btns if retry_review else advanced
        target_list.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-requeue" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">'
            f'{"清除退避并重跑复审" if retry_review else "释放并放回待开发"}</button>'
        )

    # Low-frequency / disruptive actions stay tidy under "高级操作"
    if "block" in allowed_actions:
        advanced.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-block" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">标记外部阻塞</button>'
        )
    if "escalate" in allowed_actions:
        advanced.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-escalate" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">上报决策</button>'
        )
    if "force_rework" in allowed_actions:
        advanced.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-requeue" data-force-rework="1" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">强制打回返工</button>'
        )
    if "cancel" in allowed_actions:
        advanced.append(
            f'<button type="button" class="btn btn-sm btn-ghost js-quick-cancel" '
            f'data-project="{_esc(active_pid)}" data-task="{_esc(tid)}">取消任务</button>'
        )
    if pre_land_review_enabled and (
        st in ("ready", "claimed") or (st == "escalated" and not has_signoff)
    ):
        feedback_sha = (ctx.get("review_feedback") or {}).get("commit_sha") or ""
        options = "".join(f'<option value="{action}">{label}</option>' for action, label in WAIVER_LABELS.items())
        advanced.append(
            f'<details class="detail-block detail-waiver-fold"><summary>预审豁免</summary>'
            f'<form class="js-pre-land-waiver" data-project="{_esc(active_pid)}" data-task="{_esc(tid)}" '
            f'data-decision-id="{_esc(ctx.get("decision_id"))}" data-expected-updated-at="{_esc(t.get("updated_at"))}">'
            f'<label>处理方式<select class="text-input" name="action">{options}</select></label>'
            f'<label>候选提交 SHA<input class="text-input" name="commit_sha" required pattern="[0-9a-f]{{40}}" '
            f'value="{_esc(feedback_sha)}" placeholder="40 位提交 SHA"></label>'
            '<label>豁免原因<textarea class="text-input" name="note" rows="2" required maxlength="2000"></textarea></label>'
            '<button type="submit" class="btn btn-sm btn-primary">确认豁免</button></form></details>'
        )
    return action_btns, action_notes, advanced
