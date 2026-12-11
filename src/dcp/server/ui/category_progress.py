"""Project-agnostic task category progress cards and category drill-down view for `view=scorecard`."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from urllib.parse import quote

from ...core.tasks.fsm import TERMINAL_TASK_STATES
from .common import (
    _clean_display_title,
    _esc,
    _plain_task_display_id,
    _priority_badge,
    _resolve_task_prefix,
)

_DOMAIN_ID_FALLBACK_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]{1,11})-\d+$")


def resolve_domain_group(
    task: dict[str, Any],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
) -> str:
    """Resolve a project-agnostic semantic domain prefix (fallback `'其他'`)."""
    prefix = _resolve_task_prefix(task, label_prefix_rules, catalog_prefixes=catalog_prefixes)
    if prefix:
        return prefix
    tid = str(task.get("task_id") or "").strip()
    m = _DOMAIN_ID_FALLBACK_RE.fullmatch(tid)
    if m:
        cand = m.group(1).upper()
        if cand != "GH":
            return cand
    return "其他"

_STATE_META: dict[str, tuple[str, str, int]] = {
    "escalated": ("需决策", "st-escalated", 0),
    "blocked": ("阻塞", "st-blocked", 1),
    "awaiting_acceptance": ("待验收", "st-awaiting", 2),
    "verifying": ("验证中", "st-verifying", 3),
    "claimed": ("进行中", "st-claimed", 4),
    "ready": ("待开发", "st-ready", 5),
    "pending": ("等待依赖", "st-pending", 6),
    "done": ("已完成", "st-done", 7),
}


@dataclass(frozen=True)
class CategoryBucket:
    key: str
    subtitle: str
    tasks: tuple[dict[str, Any], ...]
    total: int
    done: int
    awaiting: int
    active: int
    ready: int
    pending: int
    blocked: int
    cancelled: int

    @property
    def open_cnt(self) -> int:
        return max(0, self.total - self.done)

    @property
    def pct(self) -> float:
        return round((self.done / self.total) * 100.0, 1) if self.total > 0 else 100.0


def _build_category_subtitles(label_prefix_rules: list[dict[str, Any]]) -> dict[str, str]:
    labels_by_prefix: dict[str, list[str]] = {}
    for rule in label_prefix_rules:
        if not isinstance(rule, dict):
            continue
        pref = str(rule.get("prefix") or "").strip().upper()
        lbl = str(rule.get("label") or "").strip()
        if not pref or not lbl:
            continue
        bucket = labels_by_prefix.setdefault(pref, [])
        if lbl not in bucket:
            bucket.append(lbl)
    subtitles: dict[str, str] = {}
    for pref, lbls in labels_by_prefix.items():
        subtitles[pref] = lbls[0] if len(lbls) == 1 else f"{lbls[0]} 等 {len(lbls)} 项标签"
    return subtitles


def summarize_task_categories(
    tasks: list[dict[str, Any]],
    *,
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
) -> list[CategoryBucket]:
    """Partition project tasks by semantic category prefix (`CORE`, `UI`, `OPS`, ...)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    cancelled_by_cat: dict[str, int] = {}
    for task in tasks:
        cat = resolve_domain_group(task, label_prefix_rules, catalog_prefixes)
        if str(task.get("state") or "") == "cancelled":
            cancelled_by_cat[cat] = cancelled_by_cat.get(cat, 0) + 1
            continue
        grouped.setdefault(cat, []).append(task)

    subtitles = _build_category_subtitles(label_prefix_rules)
    buckets: list[CategoryBucket] = []
    for cat, ctasks in grouped.items():
        done = awaiting = active = ready = pending = blocked = 0
        for task in ctasks:
            st = str(task.get("state") or "")
            if st == "done":
                done += 1
            elif st == "awaiting_acceptance":
                awaiting += 1
            elif st in ("claimed", "verifying"):
                active += 1
            elif st == "ready":
                ready += 1
            elif st == "pending":
                pending += 1
            elif st in ("blocked", "escalated"):
                blocked += 1
        sub = subtitles.get(cat) or ("未分类任务" if cat == "其他" else "")
        buckets.append(
            CategoryBucket(
                key=cat,
                subtitle=sub,
                tasks=tuple(ctasks),
                total=len(ctasks),
                done=done,
                awaiting=awaiting,
                active=active,
                ready=ready,
                pending=pending,
                blocked=blocked,
                cancelled=cancelled_by_cat.get(cat, 0),
            )
        )

    buckets.sort(
        key=lambda b: (
            0 if b.open_cnt > 0 else 1,
            1 if b.key == "其他" else 0,
            -b.open_cnt,
            -b.total,
            b.key,
        )
    )
    return buckets


def _render_segmented_bar(bucket: CategoryBucket, *, large: bool = False) -> str:
    total = bucket.total
    if total <= 0:
        return ""

    def _w(n: int) -> str:
        return f"{(n / total) * 100.0:.2f}"

    segs: list[str] = []
    for cnt, cls, label in (
        (bucket.done, "seg-done", "已完成"),
        (bucket.awaiting, "seg-awaiting", "待验收"),
        (bucket.active, "seg-active", "进行中"),
        (bucket.ready, "seg-ready", "待开发"),
        (bucket.blocked, "seg-escalated", "阻塞/决策"),
    ):
        if cnt > 0:
            segs.append(f'<div class="seg {cls}" data-pct="{_w(cnt)}" title="{label} {cnt} 项"></div>')
    cls = "cat-progress-bar is-lg" if large else "cat-progress-bar"
    return f'<div class="{cls}" aria-hidden="true">{"".join(segs)}</div>'


def _render_state_pills(bucket: CategoryBucket) -> str:
    if bucket.open_cnt == 0:
        return '<span class="cat-pill cat-pill-done">均已交付</span>'
    pills: list[str] = []
    for cnt, cls, lbl in (
        (bucket.blocked, "cat-pill-esc", "阻塞"),
        (bucket.awaiting, "cat-pill-awaiting", "待验收"),
        (bucket.active, "cat-pill-active", "进行中"),
        (bucket.ready, "cat-pill-ready", "待开发"),
        (bucket.pending, "cat-pill-muted", "等依赖"),
    ):
        if cnt > 0:
            pills.append(f'<span class="cat-pill {cls}">{lbl} {cnt}</span>')
    return "".join(pills)


def _render_category_task_row(
    task: dict[str, Any],
    *,
    active_pid: str,
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    selected_milestone: str | None = None,
) -> str:
    tid = str(task.get("task_id") or "")
    ctx = task.get("context") or {}
    prefix = _resolve_task_prefix(task, label_prefix_rules, catalog_prefixes=catalog_prefixes)
    disp_id = _plain_task_display_id(task, prefix=prefix)
    prio_lbl, prio_cls = _priority_badge(int(task.get("priority", 100)))
    title = _clean_display_title(
        str(task.get("title") or tid),
        issue_number=ctx.get("issue_number"),
        priority_label=prio_lbl,
    )
    st = str(task.get("state") or "")
    st_lbl, st_cls, _ = _STATE_META.get(st, (st or "未知", "st-pending", 9))
    ms_q = f'&amp;milestone={quote(selected_milestone, safe="")}' if selected_milestone else ""
    href = f'/ui/projects/{quote(active_pid, safe="")}?view=tasks&amp;task={quote(tid, safe="")}{ms_q}'
    return (
        f'<li class="cat-task-row">'
        f'<div class="cat-task-left">'
        f'<a class="cat-task-id js-jump-task" href="{href}" data-jump-task-id="{_esc(tid)}"><code>{_esc(disp_id)}</code></a>'
        f'<span class="badge prio-badge {_esc(prio_cls)}">{_esc(prio_lbl)}</span>'
        f'<span class="badge {_esc(st_cls)}">{_esc(st_lbl)}</span>'
        f"</div>"
        f'<a class="cat-task-title js-jump-task" href="{href}" data-jump-task-id="{_esc(tid)}">{_esc(title)}</a>'
        f"</li>"
    )


def _render_category_detail(
    bucket: CategoryBucket,
    *,
    active_pid: str,
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    selected_milestone: str | None = None,
) -> str:
    ms_id = str(selected_milestone or "").strip() or None
    ms_q = f'&amp;milestone={quote(ms_id, safe="")}' if ms_id else ""
    base_url = f'/ui/projects/{quote(active_pid, safe="")}?view=scorecard{ms_q}'
    domain_url = f'/ui/projects/{quote(active_pid, safe="")}?view=tasks&amp;group_by=domain{ms_q}#domain-group-{quote(bucket.key, safe="")}'
    open_tasks = [t for t in bucket.tasks if str(t.get("state") or "") not in TERMINAL_TASK_STATES]
    done_tasks = [t for t in bucket.tasks if str(t.get("state") or "") == "done"]
    open_tasks.sort(
        key=lambda t: (
            _STATE_META.get(str(t.get("state") or ""), ("", "", 9))[2],
            int(t.get("priority", 100)),
            str(t.get("task_id") or ""),
        )
    )
    done_tasks.sort(key=lambda t: (int(t.get("priority", 100)), str(t.get("task_id") or "")))

    sections: list[str] = []
    if open_tasks:
        rows = "".join(
            _render_category_task_row(
                t, active_pid=active_pid, label_prefix_rules=label_prefix_rules,
                catalog_prefixes=catalog_prefixes, selected_milestone=ms_id,
            )
            for t in open_tasks
        )
        sections.append(
            f'<details class="score-section" open>'
            f'<summary><span>未完成任务</span><span class="score-meta">{len(open_tasks)} 项</span></summary>'
            f'<ul class="cat-task-list">{rows}</ul></details>'
        )
    if done_tasks:
        rows = "".join(
            _render_category_task_row(
                t, active_pid=active_pid, label_prefix_rules=label_prefix_rules,
                catalog_prefixes=catalog_prefixes, selected_milestone=ms_id,
            )
            for t in done_tasks
        )
        done_open = " open" if not open_tasks else ""
        sections.append(
            f'<details class="score-section"{done_open}>'
            f'<summary><span>已完成任务</span><span class="score-meta">{len(done_tasks)} 项</span></summary>'
            f'<ul class="cat-task-list">{rows}</ul></details>'
        )

    sub_html = f'<span class="cat-detail-sub">{_esc(bucket.subtitle)}</span>' if bucket.subtitle else ""
    cancel_note = f" · 另有 {bucket.cancelled} 项已取消（不计入统计）" if bucket.cancelled else ""
    return (
        f'<section class="card category-progress-card score-detail" id="category-progress" tabindex="-1">'
        f'<a class="score-back" href="{base_url}#category-progress">← 全部任务类别</a>'
        f'<header class="score-detail-head cat-detail-head">'
        f'<div class="cat-detail-title-wrap">'
        f'<div class="cat-detail-code-row"><span class="cat-card-code">{_esc(bucket.key)}</span>{sub_html}</div>'
        f'<h2>{_esc(bucket.key)} 类别任务</h2>'
        f"</div>"
        f'<div class="cat-detail-actions">'
        f'<span class="score-meta">在途 {bucket.open_cnt} 项 · 累计已完成 {bucket.done} 项{_esc(cancel_note)}</span>'
        f'<a class="btn btn-ghost btn-xs" href="{domain_url}">在任务看板查看 →</a>'
        f"</div>"
        f"</header>"
        f'<div class="cat-detail-pills">{_render_state_pills(bucket)}</div>'
        f'<div class="score-sections">{"".join(sections) or "<p class=muted>此类别暂无任务。</p>"}</div>'
        f"</section>"
    )


def render_category_progress_panel(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    selected_category: str | None = None,
    selected_milestone: str | None = None,
) -> tuple[str, bool]:
    """Render category progress cards (or a focused category drill-down when `selected_category` matches).

    Returns `(html, matched_detail)` where `matched_detail` is True when rendering a `.score-detail` view.
    """
    buckets = summarize_task_categories(
        tasks,
        label_prefix_rules=label_prefix_rules,
        catalog_prefixes=catalog_prefixes,
    )
    if not buckets:
        return "", False

    ms_id = str(selected_milestone or "").strip() or None
    ms_q = f'&amp;milestone={quote(ms_id, safe="")}' if ms_id else ""
    wanted = str(selected_category or "").strip()
    if wanted:
        selected = next((b for b in buckets if b.key == wanted), None) or next(
            (b for b in buckets if b.key.casefold() == wanted.casefold()), None
        )
        if selected is not None:
            return (
                _render_category_detail(
                    selected,
                    active_pid=active_pid,
                    label_prefix_rules=label_prefix_rules,
                    catalog_prefixes=catalog_prefixes,
                    selected_milestone=ms_id,
                ),
                True,
            )

    base_url = f'/ui/projects/{quote(active_pid, safe="")}?view=scorecard'
    domain_board_url = f'/ui/projects/{quote(active_pid, safe="")}?view=tasks&amp;group_by=domain{ms_q}'
    sum_done = sum(b.done for b in buckets)
    sum_open = sum(b.open_cnt for b in buckets)
    sum_cancelled = sum(b.cancelled for b in buckets)
    cancel_meta = f" · {sum_cancelled} 项已取消不计入" if sum_cancelled else ""
    cards: list[str] = []
    for b in buckets:
        href = f'{base_url}&amp;category={quote(b.key, safe="")}{ms_q}#category-progress'
        sub_html = f'<span class="cat-card-label">{_esc(b.subtitle)}</span>' if b.subtitle else ""
        cancel_tip = f"（另有 {b.cancelled} 项已取消不计入）" if b.cancelled else ""
        title_attr = f"{b.key}：在途 {b.open_cnt} 项 · 累计已完成 {b.done} 项{cancel_tip}"
        card_cls = "cat-card is-complete" if b.open_cnt == 0 else "cat-card"
        open_tag = (
            f'<span class="cat-card-open-tag is-open">{b.open_cnt} 在途</span>'
            if b.open_cnt > 0
            else '<span class="cat-card-open-tag">无在途</span>'
        )
        cards.append(
            f'<a class="{card_cls}" href="{href}" data-category="{_esc(b.key)}" '
            f'data-has-open="{"1" if b.open_cnt else "0"}" title="{_esc(title_attr)}">'
            f'<div class="cat-card-top">'
            f'<span class="cat-card-code">{_esc(b.key)}</span>'
            f'<span class="cat-card-right">{open_tag}'
            f'<span class="score-arrow" aria-hidden="true">→</span></span>'
            f"</div>"
            f"{sub_html}"
            f'<div class="cat-card-foot">'
            f'<span class="cat-card-frac">累计已完成 <b>{b.done}</b> 项</span>'
            f'<span class="cat-card-pills">{_render_state_pills(b)}</span>'
            f"</div>"
            f"</a>"
        )

    html = (
        f'<section class="card category-progress-card" id="category-progress" aria-label="全项目按类别分布">'
        f'<div class="cat-prog-head">'
        f"<div>"
        f'<h2 class="cat-prog-title">全项目按类别分布 '
        f'<span class="score-meta">{len(buckets)} 类 · 在途 {sum_open} · 累计已完成 {sum_done} 项{_esc(cancel_meta)}</span></h2>'
        f'<p class="cat-prog-sub">汇总全项目各任务类别的在途与累计交付分布（不随里程碑筛选，不含已取消任务），点击卡片查看该类别全部任务。</p>'
        f"</div>"
        f'<a class="btn btn-ghost btn-xs" href="{domain_board_url}">按类别查看看板 →</a>'
        f"</div>"
        f'<nav class="cat-card-grid" aria-label="各任务类别分布卡片">{"".join(cards)}</nav>'
        f"</section>"
    )
    return html, False


def render_task_progress_legend(tasks: list[dict[str, Any]]) -> str:
    """Render a compact status legend for progress bars (strictly excluding cancelled tasks)."""
    if not tasks:
        return ""
    done = awaiting = active = ready = pending = blocked = 0
    for t in tasks:
        st = str(t.get("state") or "")
        if st == "done":
            done += 1
        elif st == "awaiting_acceptance":
            awaiting += 1
        elif st in ("claimed", "verifying"):
            active += 1
        elif st == "ready":
            ready += 1
        elif st == "pending":
            pending += 1
        elif st in ("blocked", "escalated"):
            blocked += 1
    if not (done or awaiting or active or ready or pending or blocked):
        return ""
    items = [f'<span class="legend-item"><span class="legend-swatch swatch-done"></span>已完成 {done}</span>']
    for cnt, sw, lbl in (
        (awaiting, "swatch-awaiting", "待验收"),
        (active, "swatch-active", "进行中"),
        (ready, "swatch-ready", "待开发"),
        (pending, "swatch-rem", "等待依赖"),
        (blocked, "swatch-escalated", "阻塞/决策"),
    ):
        if cnt > 0:
            items.append(f'<span class="legend-item"><span class="legend-swatch {sw}"></span>{lbl} {cnt}</span>')
    return f'<div class="progress-legend">{"".join(items)}</div>'


def compose_scorecard_body_html(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]],
    label_prefix_rules: list[dict[str, Any]],
    catalog_prefixes: set[str],
    goal_scorecard_html: str,
    goal_cat: dict[str, Any] | None,
    scored_catalog: bool,
    scorecard_group: str | None = None,
    scorecard_category: str | None = None,
    selected_milestone: str | None = None,
) -> tuple[str, bool]:
    """Compose `slot-scorecard-body` HTML combining category cards with optional goal scorecard.

    Returns `(html, category_detail_matched)`.
    """
    if str(scorecard_group or "").strip() and goal_scorecard_html:
        return goal_scorecard_html, False
    cat_html, detail_matched = render_category_progress_panel(
        active_pid=active_pid,
        tasks=tasks,
        label_prefix_rules=label_prefix_rules,
        catalog_prefixes=catalog_prefixes,
        selected_category=scorecard_category,
        selected_milestone=selected_milestone,
    )
    if detail_matched:
        return cat_html, True
    if goal_cat is None or not goal_scorecard_html:
        return cat_html, False
    if not scored_catalog:
        return f"{cat_html}{goal_scorecard_html}", False
    return f"{goal_scorecard_html}{cat_html}", False

