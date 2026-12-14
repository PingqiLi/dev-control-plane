"""Server-rendered Compound project dashboard and cross-project feeds."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

from .common import _esc, _fmt_age, present_task_status


def _project(overview, pid):
    return next((p for p in (overview or {}).get("projects", []) if p["project_id"] == pid), {})


def compound_nav_counts(overview, active_pid) -> tuple[int, int, bool]:
    project = _project(overview, active_pid)
    due = (overview or {}).get("summary", {}).get("projects_due", [])
    return project.get("card_health", {}).get("active", 0), _pending_count(project), bool(due)


def _pending_count(project):
    return sum(p.get("status", "pending") == "pending" for p in project.get("pending_proposals", []))


def _broken_count(project):
    drift = project.get("card_drift", {})
    return max(project.get("card_health", {}).get("broken_anchor_count", 0),
               drift.get("broken_anchor_count", 0), len(drift.get("broken_anchor_cards", [])))


def _can_curate(project):
    health = project.get("card_health", {})
    if _broken_count(project) or health.get("expired") or health.get("invalid"):
        return True
    if any(p.get("kind") == "solution_card" and p.get("status", "pending") == "pending"
           for p in project.get("pending_proposals", [])):
        return True
    runs = project.get("recent_runs", [])  # The overview puts the newest run first.
    return bool(runs and any(runs[0].get(k) for k in ("retire_candidates", "merge_candidates", "renew_candidates")))


def _auto_governance(project):
    return bool(project.get("enabled") and project.get("config", {}).get("auto_create_governance_tasks"))


def _is_lean_mode(project):
    eff = project.get("effective") or {}
    return bool(
        project.get("enabled")
        and (eff.get("inject_author") or eff.get("inject_review"))
        and not eff.get("collect")
        and not eff.get("distill")
        and not _auto_governance(project)
        and _pending_count(project) == 0
    )


def _injection_scope_label(project):
    eff = project.get("effective") or {}
    author, review = bool(eff.get("inject_author")), bool(eff.get("inject_review"))
    if author and review:
        return "Author + Review"
    if author:
        return "仅 Author"
    if review:
        return "仅 Review"
    return "未开启"


def _catalog_entries(project):
    if "catalog" in project and isinstance(project["catalog"], list):
        return [str(line) for line in project["catalog"] if str(line).strip()]
    _, broken_ids = _card_telemetry(project)
    directory = _solutions_dir(project)
    lines = []
    for item in project.get("cards", []):
        if item.get("status") != "active" or item.get("expired") or item.get("card_id") in broken_ids:
            continue
        area = str(item.get("domain") or "").strip()
        if not area:
            rel = PurePosixPath(item.get("rel_path") or "")
            if rel.is_relative_to(directory) and len(rel.relative_to(directory).parts) >= 2:
                area = rel.relative_to(directory).parts[0]
        summary = " ".join(str(item.get("title") or item.get("plain_summary") or item.get("mechanism") or "").split())
        if len(summary) > 140:
            summary = summary[:137].rstrip() + "..."
        prefix = f"[{area}] " if area else ""
        lines.append(f"{prefix}{summary} -> {item.get('rel_path', '')}")
    return lines


def _catalog_preview(project):
    lines = _catalog_entries(project)
    if not lines:
        return ""
    items = "".join(f'<li><code>{_esc(line)}</code></li>' for line in lines)
    return (
        '<details class="compound-catalog-preview">'
        f'<summary>预览实时 1 行目录（Author &amp; Reviewer 实际可见 · {len(lines)} 条）</summary>'
        f'<ul class="compound-catalog-list">{items}</ul>'
        '</details>'
    )


def _link(pid, task=None):
    query = {"view": "tasks", "task": task} if task is not None else {"view": "compound", "scope": "project"}
    url = f"/ui/projects/{quote(pid, safe='')}?{urlencode(query)}"
    return f'<a href="{_esc(url)}">{_esc(task if task is not None else pid)}</a>'


def _badge(text, accent=False, *, title=""):
    tooltip = f' title="{_esc(title)}"' if title else ""
    return f'<span class="badge{" sb-badge-accent" if accent else ""}"{tooltip}>{_esc(text)}</span>'


def _warn_badge(text, *, title=""):
    tooltip = f' title="{_esc(title)}"' if title else ""
    return f'<span class="badge compound-warn-badge"{tooltip}>{_esc(text)}</span>'


def _empty(message):
    return f'<p class="compound-empty muted">{_esc(message)}</p>'


def _section(title, body, *, count=None, filters="", subtitle="", extra_cls=""):
    number = "" if count is None else _badge(count)
    cls = f"card compound-section {extra_cls}".strip()
    sub_html = f'<p class="compound-section-desc">{_esc(subtitle)}</p>' if subtitle else ""
    return (f'<section class="{_esc(cls)}"><header class="section-head"><h2>{_esc(title)}</h2>'
            f'{number}</header>{sub_html}{filters}{body}</section>')


def _details(item, path_key, *, omit=()):
    fields = []
    for key, label in (("mechanism", "失效机制"), ("check", "检查方式"), (path_key, "适用路径"),
                       ("guard_test", "防护测试"), ("evidence_tasks", "证据任务"), ("rationale", "理由")):
        value = item.get(key)
        if not value or key in omit:
            continue
        if key == path_key:
            content = " ".join(f'<code class="path-chip">{_esc(path)}</code>' for path in value)
        elif key == "evidence_tasks":
            content = " · ".join(_link(item["project_id"], tid) for tid in value)
        else:
            content = _esc(value)
        fields.append(f'<dt>{_esc(label)}</dt><dd>{content}</dd>')
    return f'<dl class="compound-fields">{"".join(fields)}</dl>'


def _project_badge(item, cross_project):
    return f'<span class="badge">{_link(item["project_id"])}</span>' if cross_project else ""


_KINDS = {"guard_test": "自动补测（CI 兜底）", "solution_card": "经验卡（注入上下文）",
          "rubric_update": "更新审查准则", "process_fix": "流程改进"}


def _mechanism_lead(item):
    mechanism = (item.get("mechanism") or "").strip()
    first = re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\n", mechanism, maxsplit=1)[0]
    return first if len(first) <= 120 else first[:119].rstrip() + "…"


def _proposal_queue(proposals, cross_project, auto_by_project, now=None):
    pending_items = [item for item in proposals if item.get("status", "pending") == "pending"]
    history_items = [item for item in proposals if item.get("status", "pending") != "pending"]
    # Surface proposals with human-readable summaries first and newest first so legacy backlog cannot bury new output.
    pending_items.sort(
        key=lambda item: (
            not bool((item.get("plain_summary") or "").strip()),
            -(item.get("recorded_at") or 0),
        )
    )
    pending = [_proposal(item, cross_project, auto_by_project.get(item["project_id"], False), now)
               for item in pending_items]
    history = [_proposal(item, cross_project, auto_by_project.get(item["project_id"], False), now)
               for item in history_items]
    archived = (f'<details><summary>已处理提案 · {len(history)}</summary>{"".join(history)}</details>'
                if history else "")
    return "".join(pending), archived, len(pending)


def _proposal(item, cross_project, auto_governance, now=None):
    pid, kind = item["project_id"], item.get("kind", "")
    status, prop_id = item.get("status", "pending"), item.get("proposal_id")
    actions = ""
    if status == "pending":
        state = _badge("排队等自动建单" if auto_governance else "待决定")
        if prop_id:
            attrs = f'data-project="{_esc(pid)}" data-proposal-id="{_esc(prop_id)}"'
            style, label = ("btn-ghost", "提前手动建单") if auto_governance else ("btn-primary", "采纳建单")
            actions = (f'<button type="button" class="btn {style} btn-xs js-compound-adopt" {attrs}>{label}</button>'
                       f'<button type="button" class="btn btn-ghost btn-xs js-compound-dismiss" {attrs}>忽略</button>')
    elif status == "adopted":
        link = _link(pid, item["adopted_task_id"]) if item.get("adopted_task_id") else ""
        state = f'<span class="badge">已转工单 {link}</span>'
    elif status == "dismissed":
        state = '<span class="badge muted">已忽略</span>'
        if item.get("dismissed_reason"):
            actions = f'<span class="muted">{_esc(item["dismissed_reason"])}</span>'
    else:
        state = _badge(status)
    if actions:
        actions = f'<div class="compound-card-actions">{actions}</div>'
    titles = item.get("evidence_task_titles") or {}
    sources = [_link(pid, tid) + (f' · {_esc(titles[tid])}' if titles.get(tid) else "")
               for tid in item.get("evidence_tasks", [])]
    origin = f'<p class="compound-origin">来源任务：{"、".join(sources)}</p>' if sources else ""
    lead = _esc((item.get("plain_summary") or "").strip())
    if not lead and (mechanism := _mechanism_lead(item)):
        lead = f'<span class="muted">问题要点：</span>{_esc(mechanism)}'
    summary = f'<p class="compound-plain-summary">{lead}</p>' if lead else ""
    age_html = (f'<span class="muted">{_esc(_fmt_age(item.get("recorded_at"), now))}</span>'
                if item.get("recorded_at") is not None and now is not None else "")
    return (f'<article class="compound-proposal-card compound-filter-item" data-project="{_esc(pid)}" '
            f'data-kind="{_esc(kind)}"><div class="compound-meta">{_project_badge(item, cross_project)}'
            f'{_badge(_KINDS.get(kind, kind))}{state}{age_html}</div><h3>{_esc(item.get("title"))}</h3>{origin}{summary}'
            '<details class="compound-tech-details"><summary>查看执行规格（供接单 Agent）</summary>'
            f'{_details(item, "target_paths", omit=("evidence_tasks",))}</details>{actions}</article>')


def _candidate_list(label, rows):
    return f'<details><summary>{_esc(label)}</summary><ul>{"".join(rows)}</ul></details>' if rows else ""


def _run(item, cross_project, now):
    candidates = []
    for candidate in item.get("retire_candidates", []):
        replacement = candidate.get("superseded_by")
        successor = f' · 替代卡片 {_esc(replacement)}' if replacement else ""
        candidates.append(f'<li><code>{_esc(candidate.get("card_id"))}</code> → '
                          f'{_esc(candidate.get("recommended_status"))} · {_esc(candidate.get("reason"))}{successor}</li>')
    merges = []
    for candidate in item.get("merge_candidates", []):
        sources = "、".join(_esc(cid) for cid in candidate.get("source_card_ids", []))
        merges.append(f'<li><code>{sources} → {_esc(candidate.get("target_card_id"))}</code>'
                      f' · {_esc(candidate.get("reason"))}</li>')
    renewals = [f'<li><code>{_esc(c.get("card_id"))}</code> · {_esc(c.get("reason"))}</li>'
                for c in item.get("renew_candidates", [])]
    suggestions = (_candidate_list("查看退休建议", candidates) + _candidate_list("查看合并建议", merges)
                   + _candidate_list("查看续期建议", renewals))
    reason = item.get("no_action_reason")
    note = f'<p>未采取行动 · {_esc(reason)}</p>' if reason else ""
    return (f'<article class="compound-run-card"><div class="compound-meta">{_project_badge(item, cross_project)}'
            f'{_badge(item.get("mode"))}<span class="muted">{_esc(_fmt_age(item.get("recorded_at"), now))}</span></div>'
            f'<h3>{_esc(item.get("summary"))}</h3><p>提案 {_esc(item.get("proposals_count", 0))} · '
            f'退休建议 {_esc(item.get("retire_candidates_count", len(candidates)))}</p>{note}{suggestions}</article>')


def _pass_rate(rate):
    return "—" if rate is None else f"{rate * 100:.1f}".removesuffix(".0") + "%"


_MD_HEADING_RE = re.compile(r"^#{1,6}\s+")


def _clean_card_text(raw: str) -> str:
    """Strip raw markdown heading lines so card summaries never show '## Context' dumps."""
    text = (raw or "").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    kept = [ln for ln in lines if not _MD_HEADING_RE.match(ln)]
    if kept:
        cleaned = " ".join(kept)
    else:
        cleaned = " ".join(_MD_HEADING_RE.sub("", ln).strip() for ln in lines)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _primary_domain(item):
    if item.get("domain"):
        return str(item["domain"])
    if not item.get("domain_basis"):
        return ""
    return "未归类"


def _card(item, cross_project, metrics, broken_ids, directory, *, lean=False):
    pid, status = item["project_id"], item.get("status")
    cid = item.get("card_id")
    metric = None if lean else metrics.get(cid)
    expired = bool(item.get("expired"))
    broken = bool(cid in broken_ids)
    category_dir = ""
    path = PurePosixPath(item.get("rel_path") or "")
    if path.is_relative_to(directory):
        parts = path.relative_to(directory).parts
        if len(parts) > 1:
            category_dir = parts[0]

    primary = _primary_domain(item)
    peers = [str(x) for x in item.get("related_domains") or []]
    topics = [str(x) for x in item.get("topics") or []]
    owner = str(item.get("owner") or "")
    domains = " ".join([primary or "未归类", *peers])
    is_healthy_active = status == "active" and not expired and not broken
    status_cls = "badge compound-status-badge is-active" if is_healthy_active else "badge compound-status-badge"
    badges = [f'<span class="{status_cls}">{_esc(status)}</span>']
    if primary or category_dir:
        badges.append(f'<span class="badge compound-domain-badge">{_esc(primary or category_dir)}</span>')
    if peers:
        badges.append(f'<span class="compound-domain-peer">关联 {_esc(" · ".join(peers))}</span>')
    if topics:
        badges.append(f'<span class="compound-topics">{_esc(" · ".join(topics))}</span>')
    if expired:
        badges.append(_warn_badge("已过期"))
    if broken:
        badges.append(_warn_badge("锚点失联", title="锚点失联 · 暂停注入，待整理"))

    raw_title = (item.get("title") or "").strip()
    display_title = raw_title or str(cid or "")
    has_distinct_title = bool(raw_title and cid and raw_title != cid)
    title_cls = "compound-card-title" if has_distinct_title else "compound-card-title is-mono"
    title_html = f'<h3 class="{title_cls}">{_esc(display_title)}</h3>'

    card_summary = (
        _clean_card_text(item.get("plain_summary") or "")
        or _clean_card_text(_mechanism_lead(item))
        or _clean_card_text(item.get("summary") or "")
    )
    summary_html = f'<p class="compound-card-summary">{_esc(card_summary)}</p>' if card_summary else ""

    code_anchors = [str(a) for a in (item.get("code_anchors") or []) if a]
    applies_to_paths = [str(p) for p in (item.get("applies_to_paths") or []) if p]
    evidence_tasks = [str(t) for t in (item.get("evidence_tasks") or []) if t]
    anchor_count = len(code_anchors) if code_anchors else len(applies_to_paths)

    foot_stats = []
    if anchor_count:
        foot_stats.append(f'<span>{anchor_count} 个锚点</span>')
    if metric is not None:
        foot_stats.append(
            f'<span>30日命中 {metric.get("hit_tasks_30d", 0)} · 一次通过 {_pass_rate(metric.get("first_pass_rate"))}</span>'
        )
    elif lean and item.get("verified_at"):
        foot_stats.append(f'<span>校验于 {_esc(item.get("verified_at"))}</span>')
    stats_html = f'<div class="compound-card-stats muted">{"".join(foot_stats)}</div>'

    payload = {
        "card_id": str(cid or ""),
        "title": display_title,
        "project_id": str(pid or ""),
        "status": str(status or ""),
        "category_dir": category_dir,
        "expired": expired,
        "broken": broken,
        "plain_summary": str(item.get("plain_summary") or "").strip(),
        "mechanism": str(item.get("mechanism") or "").strip(),
        "check": str(item.get("check") or "").strip(),
        "summary": str(item.get("summary") or "").strip(),
        "code_anchors": code_anchors,
        "applies_to_paths": applies_to_paths,
        "guard_test": str(item.get("guard_test") or "").strip(),
        "evidence_tasks": evidence_tasks,
        "verified_at": str(item.get("verified_at") or "").strip(),
        "expires_at": str(item.get("expires_at") or "").strip(),
        "rel_path": str(item.get("rel_path") or "").strip(),
        "metrics": (
            {
                "hit_tasks_30d": metric.get("hit_tasks_30d", 0),
                "first_pass_rate": metric.get("first_pass_rate"),
                "low_effectiveness": bool(metric.get("low_effectiveness")),
                "zero_hit_30d": bool(metric.get("zero_hit_30d")),
            }
            if metric is not None
            else None
        ),
    }
    if primary or peers or topics:
        payload.update(domain=primary, domain_basis=item.get("domain_basis"),
                       related_domains=peers, topics=topics, owner=owner)
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    search_parts = [
        display_title,
        str(cid or ""),
        str(pid or ""),
        str(status or ""),
        category_dir, domains, owner, *topics,
        payload["plain_summary"],
        payload["mechanism"],
        payload["check"],
        payload["summary"],
        payload["guard_test"],
        payload["rel_path"],
        *code_anchors,
        *applies_to_paths,
        *evidence_tasks,
    ]
    search_text = " ".join(part for part in search_parts if part).lower()

    category = "active" if is_healthy_active else "other"
    card_cls = "compound-solution-card compound-filter-item"
    if broken:
        card_cls += " is-broken"
    elif expired:
        card_cls += " is-expired"

    return (
        f'<article class="{card_cls}" data-project="{_esc(pid)}" '
        f'data-domains="{_esc(domains)}" data-status="{_esc(category)}" data-search-text="{_esc(search_text)}">'
        f'<div class="compound-meta">{_project_badge(item, cross_project)}{"".join(badges)}</div>'
        f'{title_html}{summary_html}'
        f'<footer class="compound-card-foot">{stats_html}'
        '<button type="button" class="btn btn-ghost btn-xs js-open-solution-card" aria-haspopup="dialog">查看详情 →</button>'
        '</footer>'
        f'<textarea class="hidden js-solution-card-data" readonly tabindex="-1" aria-hidden="true">{_esc(payload_json)}</textarea>'
        '</article>'
    )


def _solution_card_modal() -> str:
    return """<dialog class="modal compound-detail-modal" id="dlg-solution-card" aria-labelledby="dlg-sol-title">
  <div class="compound-modal-shell">
    <header class="compound-modal-head">
      <div class="compound-modal-head-main">
        <div class="compound-meta compound-modal-badges" id="dlg-sol-badges"></div>
        <h2 id="dlg-sol-title" class="compound-modal-title"></h2>
        <div class="compound-modal-id-row" id="dlg-sol-id-row" hidden><code id="dlg-sol-card-id"></code></div>
      </div>
      <button type="button" class="btn btn-ghost btn-xs compound-modal-close js-close-solution-modal" aria-label="关闭详情">✕</button>
    </header>
    <div class="compound-modal-body">
      <section class="compound-modal-block compound-modal-callout" id="dlg-sol-mechanism-sec" hidden>
        <h3 class="compound-modal-label">核心摘要 · 问题机制</h3>
        <p class="compound-modal-lead" id="dlg-sol-plain" hidden></p>
        <p class="compound-modal-text" id="dlg-sol-mechanism" hidden></p>
      </section>
      <section class="compound-modal-block compound-modal-check" id="dlg-sol-check-sec" hidden>
        <h3 class="compound-modal-label">执行检查要点</h3>
        <div class="compound-modal-check-text" id="dlg-sol-check"></div>
      </section>
      <section class="compound-modal-block" id="dlg-sol-summary-sec" hidden>
        <h3 class="compound-modal-label">详细背景说明</h3>
        <div class="compound-modal-prose" id="dlg-sol-summary"></div>
      </section>
      <section class="compound-modal-block" id="dlg-sol-paths-sec" hidden>
        <h3 class="compound-modal-label">代码锚点与触发路径</h3>
        <div class="compound-modal-path-groups" id="dlg-sol-paths"></div>
      </section>
      <section class="compound-modal-block" id="dlg-sol-meta-sec">
        <h3 class="compound-modal-label">30日实证与元信息</h3>
        <div class="compound-modal-alerts" id="dlg-sol-alerts" hidden></div>
        <dl class="compound-modal-kpi-grid" id="dlg-sol-meta"></dl>
      </section>
    </div>
    <footer class="compound-modal-foot">
      <code class="compound-modal-relpath muted" id="dlg-sol-relpath"></code>
      <button type="button" class="btn btn-ghost btn-sm js-close-solution-modal">关闭</button>
    </footer>
  </div>
</dialog>"""


def _domain_choices(cards):
    # A card belongs to a single primary count even when found through multiple peers.
    owners, peers = {}, {}
    for item in cards:
        key = (item["project_id"], item["card_id"])
        domain = _primary_domain(item) or "未归类"
        owners.setdefault(domain, set()).add(key)
        for related in item.get("related_domains") or ():
            peers.setdefault(related, set()).add(key)
    choices = []
    for name in sorted(owners.keys() | peers.keys()):
        main = owners.get(name, set())
        extra = len(peers.get(name, set()) - main)
        note = f" · 关联 {extra}" if extra else ""
        choices.append((name, f"{name} · 主责 {len(main)}{note}"))
    return [("", "全部领域"), *choices]


def _filters(group, *, projects=None, kinds=False, statuses=False, cards=()):
    prefix = f"compound-{group}"
    controls = [f'<label>关键词<input type="search" id="{_esc(prefix)}-search" class="search-input js-compound-filter" '
                'data-filter="search" placeholder="搜索关键词"></label>']
    options = []
    if projects is not None:
        options.append(("project", "项目", [("", "全部项目")] + [(p, p) for p in projects]))
    if any(c.get("domain_basis") or c.get("domain") for c in cards):
        options.append(("domains", "领域", _domain_choices(cards)))
    if kinds:
        options.append(("kind", "类型", [("", "全部类型"), *_KINDS.items()]))
    if statuses:
        options.append(("status", "状态", [("", "全部"), ("active", "Active"), ("other", "过期或非活跃")]))
    for key, label, choices in options:
        choices_html = "".join(f'<option value="{_esc(v)}">{_esc(name)}</option>' for v, name in choices)
        controls.append(f'<label>{_esc(label)}<select class="select-input js-compound-filter" '
                        f'id="{_esc(prefix)}-{_esc(key)}" data-filter="{_esc(key)}">{choices_html}</select></label>')
    return (f'<div class="compound-filter-bar">{"".join(controls)}</div>'
            '<p class="compound-filter-empty muted" role="status" hidden>没有匹配的结果</p>')


def _metric(label, value, detail="", *, warn=False, links=()):
    note = f'<small class="muted">{_esc(detail)}</small>' if detail else ""
    if links:
        note += f'<small>{" · ".join(links)}</small>'
    return (f'<div class="compound-metric{" compound-metric-warn" if warn else ""}">'
            f'<span>{_esc(label)}</span><strong>{_esc(value)}</strong>{note}</div>')


_SWITCHES = (
    ("enabled", "总开关", "控制本项目是否启用知识沉淀飞轮"),
    ("collect", "采集", "定时记录任务打回与完成信号，不调用 LLM"),
    ("distill", "蒸馏", "按双循环节奏复盘信号并生成提案"),
    ("inject_author", "作者注入", "为开发 Agent 挂载命中经验卡与活跃目录，返工时引导同单自沉淀"),
    ("inject_review", "复审注入", "审查时按需提供活跃经验卡目录，提醒核验历史高发雷区并坚持实证审查"),
    ("auto_create_governance_tasks", "自动建治理单", "高价值补测或卡片更新自动转为低优任务并受配额上限保护"),
)


_TRIGGER_REASONS = {
    "independent_rejections": "多个独立任务被退回", "fast_done_threshold": "达到快循环完成量阈值",
    "slow_done_threshold": "达到慢循环完成量阈值", "slow_max_interval": "达到最长复核间隔",
    "coalescing": "等待同批信号", "cooldown": "快循环冷却中", "daily_budget_exhausted": "当日快循环额度已用完",
    "broken_anchors": "卡片路径或测试失锚", "expired_cards": "到期卡片待复核", "invalid_cards": "存在解析失败卡片",
    "active_card_cap": "活跃卡片数量提示", "crowded_directory": "目录卡片数量提示",
    "pending_proposals_backlog": "待消化提案积压", "low_effectiveness_cards": "历史低通过率信号",
}


def _trigger_label(project):
    triggers = project.get("triggers", {})
    if not project.get("enabled"):
        return "未启用"
    return f'待触发 · {triggers.get("recommended_mode")}' if triggers.get("due") else "未到触发条件"


def _drift_notice(broken):
    if not broken:
        return ""
    rows = []
    for card in broken:
        details = []
        if card.get("missing_paths"):
            paths = "、".join(f'<code>{_esc(path)}</code>' for path in card["missing_paths"])
            details.append(f'缺少路径 {paths}')
        if card.get("missing_guard_test"):
            details.append(f'缺少防护测试 <code>{_esc(card["missing_guard_test"])}</code>')
        for key, label in (("missing_anchor_files", "缺少锚点文件"), ("missing_symbols", "缺少代码符号")):
            if card.get(key):
                anchors = "、".join(f'<code>{_esc(a)}</code>' for a in card[key])
                details.append(f"{label} {anchors}")
        if "missing_symbols" not in card and card.get("missing_code_anchors"):
            anchors = "、".join(f'<code>{_esc(anchor)}</code>' for anchor in card["missing_code_anchors"])
            details.append(f'缺少代码锚点 {anchors}')
        rows.append(f'<li><strong>{_esc(card.get("card_id"))}</strong> · {" · ".join(details)}</li>')
    return f'<div class="compound-notice compound-drift"><strong>锚点漂移告警</strong><ul>{"".join(rows)}</ul></div>'


def _prevention_panel(data):
    groups, evaluation = data["cohorts"], data["evaluation"]
    dates = [datetime.fromtimestamp(data[k], UTC).strftime("%Y-%m-%d") for k in ("window_start", "window_end")]
    subtitle = f"{dates[0]} 至 {dates[1]} UTC，按首次提交归组。一个根任务及其拆单合计一个任务族。"
    cards = []
    for key, label in (("injected", "注入组"), ("holdout", "对照组"), ("unmatched", "未命中组")):
        group = groups[key]
        note = (f'共 {group["families"]} 个任务族，已完成 {group["completed"]}，在途 {group["unfinished"]}。'
                f'首拒率 {_pass_rate(group["first_reject_rate"])}，重提 {group["resubmissions"]} 次。'
                f'可归因的拒绝中同类复发 {_pass_rate(group["same_defect_rate"])}，'
                f'另有 {group["unknown_defect"]} 个证据不足。')
        cards.append(_metric(label + "一次通过率", _pass_rate(group["first_pass_rate"]), note))
    verdict = {"positive": "有改善证据", "negative": "有退化证据", "insufficient_samples": "样本不足",
               "inconclusive": "结论不确定"}.get(evaluation["verdict"], "结论不确定")
    delta = evaluation["delta_first_pass_rate"]
    effect = "—" if delta is None else f"{100*delta:+.1f}"
    interval = evaluation["interval_95"]
    bounds = "—" if interval is None else " 至 ".join(f"{v*100:+.1f}" for v in interval)
    intervention = data["intervention"]
    result = (f'注入组与对照组已完成任务族的一次通过率相差 {effect} 个百分点，95% 区间为 {bounds} 个百分点。'
              f'每组至少 {evaluation["min_samples_per_cohort"]} 个完成样本，区间整体超过 ±{100*evaluation["min_effect"]:g} 个百分点才判定方向。')
    detail = (f'首提后才读卡的任务族有 {intervention["families"]} 个，其中 {intervention["rejected_after"]} 个读卡后再被拒，'
              f'{intervention["unfinished"]} 个在途。另有 {groups["unknown"]["families"]} 个任务族无法确定首提分组。')
    body = (f'<div class="compound-roi-grid">{"".join(cards)}</div>'
            f'<p class="compound-sample-note"><strong>{verdict}</strong>。{_esc(result)}</p><p class="muted">{_esc(detail)}</p>')
    return _section("实证效果（30 天）", body, subtitle=subtitle)


def _roi_panel(roi):
    if roi and roi.get("prevention"):
        return _prevention_panel(roi["prevention"])
    subtitle = "比较命中并注入、命中后留作对照及未命中任务的完成情况。"
    if not roi:
        return _section("实证效果（30 天）", _empty("尚无近 30 天的效果数据。"), subtitle=subtitle)
    cohorts = (("injected", "注入组"), ("holdout", "对照组（Holdout）"), ("unmatched", "未命中组"))
    metrics = "".join(_metric(f"{label}一次通过率", _pass_rate(roi.get(f"{key}_first_pass_rate")),
                              f'已完成 {roi.get(f"{key}_done_30d", 0)} 项') for key, label in cohorts)
    warnings = "".join(_warn_badge(f"{label} {len(roi[key])}")
                       for key, label in (("low_effectiveness_cards", "低通过率或重复返工"), ("zero_hit_cards", "零命中"))
                       if roi.get(key))
    if warnings:
        warnings = f'<div class="compound-meta">{warnings}</div>'
    hint = ""
    done = [roi.get(f"{key}_done_30d", 0) for key, _ in cohorts]
    if any(done) and min(done[:2]) < 10:
        hint = '<p class="compound-sample-note">注入组/对照组样本仍在积累中（&lt; 10 项），建议攒够样本后再评估净提升。</p>'
    return _section("实证效果（30 天）", f'<div class="compound-roi-grid">{metrics}</div>{hint}{warnings}', subtitle=subtitle)


def _card_telemetry(project):
    metrics = project.get("roi_summary", {}).get("card_metrics", {})
    broken_ids = {b["card_id"] for b in project.get("card_drift", {}).get("broken_anchor_cards", [])}
    return metrics, broken_ids


def _solutions_dir(project):
    return project.get("config", {}).get("solutions_dir", "docs/solutions")


def _queue_banner(p):
    items = p.get("open_governance_items", [])
    used = p.get("open_governance_tasks", len(items))
    limit = p.get("max_open_governance_tasks")
    full = limit is not None and used >= limit
    pending = _pending_count(p)
    if not items and not (full and pending):
        return ""
    quota = f'{used}/{limit}' if limit is not None else f'{used} 项'
    notice = f'治理任务占用配额 {_esc(quota)}'
    if pending:
        if not _auto_governance(p):
            notice += f'，还有 {pending} 条提案待决定'
        elif limit == 0:
            notice += f'，配额上限为 0，{pending} 条提案待派发'
        elif full:
            notice += f'，其余 {pending} 条提案将在空槽后自动派发'
        else:
            notice += f'，还有 {pending} 条提案排队'
    rows = []
    pid = p["project_id"]
    for item in items:
        _, state, _ = present_task_status(item)
        title = f' · {_esc(item["title"])}' if item.get("title") else ""
        deps = "、".join(_link(pid, tid) for tid in item.get("depends_on", []))
        wait = f'（等待前置: {deps}）' if deps else ""
        reason = f' · {_esc(item["blocked_reason"])}' if item.get("blocked_reason") else ""
        rows.append(f'<li>{_link(pid, item["task_id"])}{title} {_badge(state)}{wait}{reason}</li>')
    holders = f'<ul>{"".join(rows)}</ul>' if rows else ""
    return f'<div class="compound-queue-banner"><strong>{notice}</strong>{holders}</div>'


def _guide(p):
    steps = (("① 采集信号", "定时记录返工和完成情况，无需调用大模型"), ("② 复盘蒸馏", "先复盘近期返工，再定期整理共性问题"),
             ("③ 自动落护栏", "新增测试经过自动检查和审查，经验卡供后续任务查阅"), ("④ A/B 验真", "比较使用经验卡与对照组近 30 天的一次通过率"))
    flow = "".join(f'<li><strong>{label}</strong><span>{detail}</span></li>' for label, detail in steps)
    if _auto_governance(p):
        note = "全自动模式：提案会按治理配额自动派给 Worker 并经 CI 与独立审查合入，你无需逐条读懂代码审批；平时只需关注『实证效果』和『健康告警』。"
    elif p.get("enabled"):
        note = "半自动模式：系统自动采集与蒸馏提案，由你按需点选『采纳建单』或『忽略』。"
    else:
        cmd = f'dcp compound toggle --project {p["project_id"]} --enable --collect on --distill on --inject-author on'
        note = f'此项目尚未启用知识沉淀。<code>{_esc(cmd)}</code>'
    return ('<section class="card compound-guide"><h2>知识沉淀飞轮</h2>'
            f'<ol class="compound-flow">{flow}</ol><p class="compound-role-note">{note}</p>{_queue_banner(p)}</section>')


def _project_pulse_strip(p, pending_count):
    health = p.get("card_health", {})
    broken = _broken_count(p)
    roi = p.get("roi_summary") or {}
    mode_lbl = "全自动建单" if _auto_governance(p) else ("半自动采纳" if p.get("enabled") else "未启用")
    inj_rate = _pass_rate(roi.get("injected_first_pass_rate"))
    hold_rate = _pass_rate(roi.get("holdout_first_pass_rate"))
    roi_sub = f"对照 {hold_rate} · 已完 {roi.get('injected_done_30d', 0)} 项" if roi else "30 天样本积累中"
    if roi.get("prevention"):
        groups = roi["prevention"]["cohorts"]
        inj_rate = _pass_rate(groups["injected"]["first_pass_rate"])
        hold_rate = _pass_rate(groups["holdout"]["first_pass_rate"])
        roi_sub = f'对照 {hold_rate} · 注入组已完成 {groups["injected"]["completed"]} 个任务族'
    health_val = f"失锚 {broken}" if broken else "健康"
    return (
        '<div class="compound-pulse-grid" aria-label="知识沉淀关键指标">'
        + _metric("活跃经验卡", health.get("active", 0), f'过期 {health.get("expired", 0)} · 无效 {health.get("invalid", 0)}')
        + _metric("待采纳提案", pending_count, mode_lbl)
        + _metric("30 日注入通过率", inj_rate, roi_sub)
        + _metric("卡片锚点健康", health_val, _trigger_label(p), warn=broken > 0)
        + "</div>"
    )


def _lean_guide(p):
    directory = _solutions_dir(p)
    steps = (
        ("① 开工扫目录", "上下文自动附带精确命中卡与全库活跃 1 行目录（空路径也下发），Agent 按需读全文"),
        ("② 审查核雷区", "预审与合入后审查携带 <solution_catalog>，按真实 diff 核验历史雷区并坚持实证"),
        ("③ 返工同单沉淀", f"审查打回后同单补齐回归测试；跨模块契约坑或 ≥2 轮返工顺手更新 {directory}/ 随单合入"),
    )
    flow = "".join(f'<li><strong>{label}</strong><span>{_esc(detail)}</span></li>' for label, detail in steps)
    settings_url = f"/ui/projects/{quote(p['project_id'], safe='')}?view=settings&section=patrol"
    note = (
        "极简双端注入模式（零后台蒸馏 · 零人工事前审批）：不再创建低优治理单，失锚或过期卡片自动移出实时目录。"
        f'可在 <a href="{_esc(settings_url)}">项目设置 · 巡检与知识沉淀</a> 调整开关。'
    )
    return ('<section class="card compound-guide"><h2>极简知识沉淀闭环</h2>'
            f'<ol class="compound-flow">{flow}</ol><p class="compound-role-note">{note}</p></section>')


def _lean_project_panel(p, now):
    pid = p["project_id"]
    health = p.get("card_health", {})
    broken = _broken_count(p)
    catalog_lines = _catalog_entries(p)
    pulse = (
        '<div class="compound-pulse-grid" aria-label="知识沉淀关键指标">'
        + _metric("活跃目录卡片", len(catalog_lines),
                  f'总计 {health.get("total", len(p.get("cards", [])))} · 过期 {health.get("expired", 0)} · 无效 {health.get("invalid", 0)}')
        + _metric("双端注入", _injection_scope_label(p), "空路径 / 未命中也下发目录")
        + _metric("卡片锚点健康", f"失锚 {broken}" if broken else "全部有效",
                  "失锚卡片自动移出目录", warn=broken > 0)
        + _metric("沉淀方式", "返工同单自沉淀", "随复审合入 · 零后台治理单")
        + "</div>"
    )
    drift_top = _drift_notice(p.get("card_drift", {}).get("broken_anchor_cards", []))
    cards = p.get("cards", [])
    telemetry = _card_telemetry(p)
    directory = _solutions_dir(p)
    card_html = (
        _catalog_preview(p)
        + f'<div class="compound-card-grid">{"".join(_card(item, False, *telemetry, directory, lean=True) for item in cards)}</div>'
        if cards
        else _empty("目前无法读取项目的方案卡片索引。" if health.get("error") else "当前项目尚无已索引的方案卡片。")
    )
    invalid = p.get("invalid_cards", [])
    if invalid:
        problems = "".join(f'<li><code>{_esc(c.get("path"))}</code> · {_esc("；".join(c.get("errors", [])))}</li>' for c in invalid)
        card_html += f'<div class="compound-notice"><strong>卡片解析失败</strong><ul>{problems}</ul></div>'
    flags = {**p.get("effective", {}), "enabled": p.get("enabled", False), "auto_create_governance_tasks": _auto_governance(p)}
    switches = "".join(_badge(f'{label} · {"开" if flags.get(key) else "关"}', flags.get(key), title=tip)
                       for key, label, tip in _SWITCHES)
    status_section = _section(
        "当前开关状态",
        f'<div class="compound-meta">{switches}</div>',
        subtitle="极简模式默认仅开启作者注入与复审注入，后台采集、蒸馏与治理单均保持关闭。",
    )
    _, history, _ = _proposal_queue(p.get("pending_proposals", []), False, {pid: False}, now)
    runs = p.get("recent_runs", [])
    legacy_runs = ""
    if runs:
        run_items = "".join(_run(item, False, now) for item in runs[:4])
        legacy_runs = f'<details class="compound-older-runs"><summary>旧版蒸馏历史记录 · {len(runs)}</summary>{run_items}</details>'
    return "".join((
        pulse,
        drift_top,
        _section(
            f"已沉淀方案卡片 · {directory}/",
            card_html,
            count=len(cards),
            subtitle="已自动过滤过期与失锚卡，作为 1 行目录提供给执行 Agent（compound_mount.catalog）与审查器（<solution_catalog>）按需查阅；点击卡片查看详情。",
            filters=_filters("project-cards", statuses=True, cards=cards) if cards else "",
        ),
        '<details class="compound-secondary"><summary class="collapsible-summary"><span class="collapsible-title">运作方式、开关与历史归档</span></summary><div class="collapsible-body">',
        _lean_guide(p),
        status_section,
        history,
        legacy_runs,
        "</div></details>",
    ))


def _project_panel(p, now):
    if _is_lean_mode(p):
        return _lean_project_panel(p, now)
    pid = p["project_id"]
    velocity, health, triggers = p.get("velocity", {}), p.get("card_health", {}), p.get("triggers", {})
    flags = {**p.get("effective", {}), "enabled": p.get("enabled", False), "auto_create_governance_tasks": _auto_governance(p)}
    switches = "".join(_badge(f'{label} · {"开" if flags.get(key) else "关"}', flags.get(key), title=tip)
                       for key, label, tip in _SWITCHES)
    if p.get("last_curate_task_id"):
        switches += f'<span>最近整理单 · {_link(pid, p["last_curate_task_id"])}</span>'
    fast = triggers.get("fast", {})
    threshold = fast.get("dynamic_fast_done_threshold", 4)
    reasons = dict.fromkeys([*triggers.get("reasons", []), *fast.get("blocked_reasons", []),
                             *triggers.get("slow", {}).get("hygiene_reasons", [])])
    reason_text = " · ".join(_TRIGGER_REASONS.get(reason, reason) for reason in reasons)
    broken_count = _broken_count(p)
    items = p.get("open_governance_items", [])
    metrics = "".join((
        _metric("14 日完成任务", velocity.get("done_14d", 0),
                f'每活跃日 {velocity.get("done_per_active_day_14d", 0)} 项 · 快循环阈值 N = {threshold}'),
        _metric("活跃方案卡片", health.get("active", 0), f'过期 {health.get("expired", 0)} · 无效 {health.get("invalid", 0)}'),
        _metric("失锚卡片", broken_count, warn=broken_count > 0),
        _metric("双循环触发状态", _trigger_label(p), reason_text),
        _metric("治理任务占用 / 上限", f'{p.get("open_governance_tasks", len(items))} / {p.get("max_open_governance_tasks", "—")}',
                links=[_link(pid, item["task_id"]) for item in items]),
    ))
    loops = []
    for mode, label in (("fast", "快循环"), ("slow", "慢循环")):
        cadence = triggers.get(mode, {})
        due = p.get("enabled") and cadence.get("due")
        state = "待触发" if due else "等待" if p.get("enabled") else "关闭"
        loops.append(_badge(f"{label} · {state}", due))
    times = " · ".join(f'{label} {_fmt_age(p.get(key), now)}' for key, label in (
        ("last_collect_at", "最近采集"), ("last_fast_run_at", "快循环蒸馏"), ("last_slow_run_at", "慢循环蒸馏")))
    status = (f'<div class="compound-meta">{switches}</div><div class="compound-kpi-grid">{metrics}</div>'
              f'<div class="compound-meta">{"".join(loops)}<span class="muted">{_esc(times)}</span></div>')
    status += _drift_notice(p.get("card_drift", {}).get("broken_anchor_cards", []))
    runs = p.get("recent_runs", [])
    proposal_html, history, pending_count = _proposal_queue(
        p.get("pending_proposals", []), False, {pid: flags["auto_create_governance_tasks"]}, now)
    if not pending_count:
        reason = (runs[0].get("no_action_reason") or runs[0].get("summary")) if runs else None
        command = (f"dcp compound distill --project {pid} --mode auto" if p.get("enabled") else
                   f"dcp compound toggle --project {pid} --enable --collect on --distill on --inject-author on")
        proposal_html = (
            _empty(reason or "暂无待采纳提案。")
            + f'<details class="compound-cli-hint"><summary>CLI 手动触发命令</summary><code>{_esc(command)}</code></details>'
        )
    run_html = "".join(_run(item, False, now) for item in runs[:2]) or _empty("尚无蒸馏运行记录。")
    if len(runs) > 2:
        older = "".join(_run(item, False, now) for item in runs[2:])
        run_html += (f'<details class="compound-older-runs"><summary>查看更早的 {len(runs) - 2} 条运行记录</summary>'
                     f'{older}</details>')
    cards = p.get("cards", [])
    telemetry = _card_telemetry(p)
    directory = _solutions_dir(p)
    card_html = f'<div class="compound-card-grid">{"".join(_card(item, False, *telemetry, directory) for item in cards)}</div>'
    if not cards:
        card_html = _empty("目前无法读取项目的方案卡片索引。" if health.get("error") else "当前项目尚无已索引的方案卡片。")
    invalid = p.get("invalid_cards", [])
    if invalid:
        problems = "".join(f'<li><code>{_esc(c.get("path"))}</code> · {_esc("；".join(c.get("errors", [])))}</li>' for c in invalid)
        card_html += f'<div class="compound-notice"><strong>卡片解析失败</strong><ul>{problems}</ul></div>'
    drift_top = _drift_notice(p.get("card_drift", {}).get("broken_anchor_cards", []))
    return "".join((
        _project_pulse_strip(p, pending_count),
        drift_top,
        _section("待采纳提案", proposal_html, count=pending_count,
                 filters=_filters("project-proposals", kinds=True) if pending_count else "",
                 subtitle="查看来源任务和提案摘要，决定是否建单。",
                 extra_cls="" if pending_count else "is-compact"),
        _section(f"已沉淀方案卡片 · {directory}/", card_html, count=len(cards),
                 subtitle="按任务路径自动挂载给执行 Agent，点击卡片可查看检查要点、代码锚点与命中统计。",
                 filters=_filters("project-cards", statuses=True, cards=cards) if cards else ""),
        '<details class="compound-secondary"><summary class="collapsible-summary"><span class="collapsible-title">流程、配置与运行数据</span></summary><div class="collapsible-body">',
        history,
        _guide(p),
        _roi_panel(p.get("roi_summary", {})),
        _section("飞轮运行状态与双循环", status, subtitle="查看经验采集是否启用、下次何时复盘、哪些卡片引用的代码已失效，以及还能创建多少项改进任务。"),
        _section("近期蒸馏运行记录", run_html, count=len(runs), subtitle="展开记录，查看每次快速复盘或定期整理发现了什么。"),
        "</div></details>",
    ))


def _project_table(projects, now):
    rows = []
    headings = ("项目", "开关状态", "自动建治理单", "14 日活跃日均 / 阈值 N", "活跃 / 过期卡片", "失锚卡片",
                "待落地提案", "近期运行", "触发状态", "最近采集")
    for p in projects:
        pid = p["project_id"]
        health = p.get("card_health", {})
        average = p.get("velocity", {}).get("done_per_active_day_14d", 0)
        threshold = p.get("triggers", {}).get("fast", {}).get("dynamic_fast_done_threshold", 4)
        columns = ("已启用" if p.get("enabled") else "未启用", "开" if _auto_governance(p) else "关", f"{average} / {threshold}",
                   f'{health.get("active", 0)} / {health.get("expired", 0)}', _broken_count(p), _pending_count(p),
                   len(p.get("recent_runs", [])), _trigger_label(p), _fmt_age(p.get("last_collect_at"), now))
        cells = "".join(f'<td data-label="{_esc(label)}">{_esc(value)}</td>'
                        for label, value in zip(headings[1:], columns, strict=True))
        rows.append(f'<tr><th scope="row">{_link(pid)}</th>{cells}</tr>')
    header = "".join(f'<th scope="col">{_esc(title)}</th>' for title in headings)
    return (f'<div class="compound-table-wrap" tabindex="0" role="region" aria-label="各项目 Compound 总览">'
            f'<table class="data-table"><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def _lean_project_table(projects):
    rows = []
    headings = ("项目", "运行模式", "双端注入", "活跃 / 过期卡片", "失锚卡片")
    for p in projects:
        pid = p["project_id"]
        health = p.get("card_health", {})
        mode = "极简双端" if _is_lean_mode(p) else ("后台飞轮" if p.get("enabled") else "未启用")
        columns = (mode, _injection_scope_label(p), f'{health.get("active", 0)} / {health.get("expired", 0)}', _broken_count(p))
        cells = "".join(f'<td data-label="{_esc(label)}">{_esc(value)}</td>'
                        for label, value in zip(headings[1:], columns, strict=True))
        rows.append(f'<tr><th scope="row">{_link(pid)}</th>{cells}</tr>')
    header = "".join(f'<th scope="col">{_esc(title)}</th>' for title in headings)
    return (f'<div class="compound-table-wrap" tabindex="0" role="region" aria-label="各项目 Compound 总览">'
            f'<table class="data-table"><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def _global_panel(overview, now):
    s = overview.get("summary", {})
    projects = overview.get("projects", [])
    broken_count = s.get("total_broken_anchors", 0)
    due = s.get("projects_due", [])
    auto_by_project = {p["project_id"]: _auto_governance(p) for p in projects}
    proj_by_id = {p["project_id"]: p for p in projects}
    telemetry = {p["project_id"]: (*_card_telemetry(p), _solutions_dir(p)) for p in projects}
    pids = list(auto_by_project)
    proposals, runs, cards = (overview.get(k, []) for k in ("global_proposals", "global_runs", "global_cards"))
    proposal_html, history, pending_count = _proposal_queue(proposals, True, auto_by_project, now)
    all_lean = (
        bool(projects)
        and any(_is_lean_mode(p) for p in projects)
        and all(_is_lean_mode(p) or not p.get("enabled") for p in projects)
        and pending_count == 0
    )
    if all_lean:
        lean_cards = "".join(
            _card(c, True, *telemetry[c["project_id"]], lean=_is_lean_mode(proj_by_id.get(c["project_id"], {})))
            for c in cards
        )
        legacy_runs = (
            f'<details class="compound-older-runs"><summary>旧版跨项目蒸馏历史 · {len(runs)}</summary>'
            f'{"".join(_run(r, True, now) for r in runs[:4])}</details>'
            if runs else ""
        )
        return "".join((
            _section(
                "全局方案卡片索引",
                f'<div class="compound-card-grid">{lean_cards}</div>' if cards else _empty("暂无已索引的方案卡片。"),
                subtitle="跨项目浏览活跃方案卡片，核对代码锚点与检查要点。",
                count=len(cards),
                filters=_filters("global-cards", projects=pids, cards=cards, statuses=True) if cards else "",
            ),
            '<details class="compound-secondary"><summary class="collapsible-summary"><span class="collapsible-title">各项目状态与历史归档</span></summary><div class="collapsible-body">',
            _section("各项目 Compound 总览", _lean_project_table(projects), subtitle="查看各项目运行模式、双端注入状态与卡片健康。"),
            history,
            legacy_runs,
            "</div></details>",
        ))
    metrics = "".join((
        _metric("已启用 / 总项目", f'{s.get("enabled_projects", 0)} / {s.get("total_projects", 0)}'),
        _metric("自动建单项目数", sum(_auto_governance(p) for p in projects)),
        _metric("失锚卡片", broken_count, warn=broken_count > 0),
        _metric("活跃方案卡片", s.get("total_active_cards", 0),
                f'过期 {s.get("total_expired_cards", 0)} · 无效 {s.get("total_invalid_cards", 0)}'),
        _metric("待落地提案", s.get("total_pending_proposals", 0)),
        _metric("近期蒸馏运行", s.get("total_recent_runs", 0), f'{len(due)} 个项目待触发蒸馏'),
    ))
    due_links = " · ".join(f'{_link(p["project_id"])}（{_esc(p["recommended_mode"])}）' for p in due)
    kpis = f'<div class="compound-kpi-grid">{metrics}</div>'
    if due_links:
        kpis += f'<p class="compound-notice">待触发蒸馏 · {due_links}</p>'
    return "".join((
        _section("跨项目蒸馏提案", proposal_html or _empty("暂无待落地提案。"),
                 subtitle="按项目和类型筛选复盘提案，查看摘要与派单进度。",
                 count=pending_count, filters=_filters("global-proposals", projects=pids, kinds=True) if pending_count else ""),
        _section("全局方案卡片索引", f'<div class="compound-card-grid">{"".join(_card(c, True, *telemetry[c["project_id"]]) for c in cards)}</div>' if cards else _empty("暂无已索引的方案卡片。"),
                 subtitle="跨项目查找经验卡，核对命中效果与触发路径。",
                 count=len(cards), filters=_filters("global-cards", projects=pids, cards=cards, statuses=True) if cards else ""),
        '<details class="compound-secondary"><summary class="collapsible-summary"><span class="collapsible-title">项目统计与运行记录</span></summary><div class="collapsible-body">',
        history,
        _section("全局汇总", kpis, subtitle="查看哪些项目需要复盘，哪些经验卡引用的代码已失效。"),
        _section("各项目 Compound 总览", _project_table(projects, now), subtitle="比较各项目的运行节奏，点选项目查看实证效果。"),
        _section("跨项目蒸馏运行与退休建议", "".join(_run(r, True, now) for r in runs) or _empty("暂无蒸馏运行记录。"),
                 count=len(runs), subtitle="排障时按时间回看复盘结果，展开查看卡片整理建议。"),
        "</div></details>",
    ))


def render_compound_inner_html(overview: dict[str, Any] | None, *, active_pid: str, ts_now: float) -> str:
    project = _project(overview, active_pid)
    disabled = "" if project.get("effective", {}).get("collect") else " disabled"
    curate_disabled = "" if _can_curate(project) else ' disabled title="当前项目暂无待整理事项"'
    total = (overview or {}).get("summary", {}).get("total_projects", 0)
    project_actions = ""
    if project and _is_lean_mode(project):
        settings_url = f"/ui/projects/{quote(active_pid, safe='')}?view=settings&section=patrol"
        project_actions = (
            '<div class="compound-project-bar">'
            f'<span class="compound-project-bar-label">当前项目 · <strong>{_esc(active_pid)}</strong> '
            f'{_badge("极简模式 · 双端目录 + 返工自沉淀", True)}</span>'
            '<div class="compound-actions">'
            f'<a class="btn btn-ghost btn-xs" href="{_esc(settings_url)}">调整设置</a>'
            '</div></div>'
        )
    elif project:
        project_actions = (
            '<div class="compound-project-bar">'
            f'<span class="compound-project-bar-label">当前项目操作 · <strong>{_esc(active_pid)}</strong></span>'
            '<div class="compound-actions">'
            f'<button type="button" class="btn btn-ghost btn-xs js-compound-collect" title="为 {_esc(active_pid)} 采集近期完成与返工信号，不调用大模型" data-project="{_esc(active_pid)}"{disabled}>立即采集信号</button>'
            f'<button type="button" class="btn btn-ghost btn-xs js-compound-curate" data-project="{_esc(active_pid)}"{curate_disabled}>一键发起整理单</button>'
            '</div></div>'
        )
    body = f"{project_actions}{_project_panel(project, ts_now)}" if project else _empty("没有可显示的项目数据。")
    global_body = _global_panel(overview, ts_now) if overview is not None else _empty("尚未加载全局总览。")
    return f"""<div class="compound-head">
    <div class="compound-scope-switch" role="tablist" aria-label="知识沉淀范围">
      <button type="button" class="compound-scope-btn is-active" data-compound-scope-tab="project" role="tab" aria-selected="true" aria-controls="compound-project" id="compound-project-tab">当前项目 · {_esc(active_pid)}</button>
      <button type="button" class="compound-scope-btn" data-compound-scope-tab="global" role="tab" aria-selected="false" aria-controls="compound-global" id="compound-global-tab" tabindex="-1">全局总览 · {_esc(total)} 项目</button>
    </div>
    <div class="compound-actions">
      <button type="button" class="btn btn-subtle btn-xs js-compound-refresh">刷新</button>
    </div>
  </div>
  <div data-compound-scope-panel="project" role="tabpanel" id="compound-project" aria-labelledby="compound-project-tab">{body}</div>
  <div data-compound-scope-panel="global" role="tabpanel" id="compound-global" aria-labelledby="compound-global-tab" hidden>{global_body}</div>
  {_solution_card_modal()}"""


def render_compound_panel(overview: dict[str, Any] | None, *, active_pid: str, ts_now: float) -> str:
    body = render_compound_inner_html(overview, active_pid=active_pid, ts_now=ts_now)
    return f"""<div class="view-slot slot-compound" data-views="compound" id="compound-view">
<section class="compound-shell" id="compound-panel" data-compound-scope="project" data-active-project="{_esc(active_pid)}">
  <div id="compound-panel-body">{body}</div>
</section></div>"""
