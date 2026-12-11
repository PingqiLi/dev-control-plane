"""Page chrome components: portal topbar, desktop sidebar, cross-project inbox, modals, and error page."""

from __future__ import annotations

from ...core.policy import delivery_mode_for

import time
from typing import Any
from urllib.parse import quote

from .common import (
    inbox_count,
    _clean_inline_markdown,
    _esc,
    _fmt_age,
    _fmt_bytes,
    _truncate_text,
)

from .static import asset_url


DCP_MARK_SVG = (
    '<svg class="dcp-brand-svg" xmlns="http://www.w3.org/2000/svg" width="20" height="20" '
    'viewBox="0 0 128 128" aria-hidden="true">'
    '<rect x="2" y="2" width="124" height="124" rx="28" fill="#111317" stroke="rgba(255,255,255,0.12)" stroke-width="2"/>'
    '<path d="M30 42 H54 C66 42 68 64 82 64 H96" fill="none" stroke="#E4E6EB" stroke-width="8.5" stroke-linecap="round"/>'
    '<path d="M30 86 H54 C66 86 68 64 82 64 H96" fill="none" stroke="#2DD4BF" stroke-width="8.5" stroke-linecap="round"/>'
    '<line x1="74" y1="45" x2="74" y2="83" stroke="#FFFFFF" stroke-opacity="0.32" stroke-width="3.5" stroke-linecap="round"/>'
    '<circle cx="30" cy="42" r="8" fill="#FFFFFF"/>'
    '<circle cx="30" cy="86" r="8" fill="#2DD4BF"/>'
    '<circle cx="98" cy="64" r="11.5" fill="#22C55E"/>'
    '<circle cx="98" cy="64" r="4.5" fill="#111317"/>'
    '</svg>'
)

_NAV_ICONS: dict[str, str] = {
    "inbox": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M2.5 9.5h3l1 1.5h3l1-1.5h3"/>'
        '<path d="M3.3 3.5h9.4l1.3 6v3a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-3l1.3-6Z"/></svg>'
    ),
    "tasks": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round">'
        '<rect x="2.2" y="2.5" width="3.2" height="11" rx="0.8"/>'
        '<rect x="6.4" y="2.5" width="3.2" height="7.5" rx="0.8"/>'
        '<rect x="10.6" y="2.5" width="3.2" height="9.2" rx="0.8"/></svg>'
    ),
    "goal": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">'
        '<circle cx="8" cy="8" r="5.6"/><circle cx="8" cy="8" r="2.2"/></svg>'
    ),
    "review": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M8 2.2 9.6 6.4 13.8 8 9.6 9.6 8 13.8 6.4 9.6 2.2 8 6.4 6.4 8 2.2Z"/></svg>'
    ),
    "scorecard": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M2.5 12.8h11"/><path d="M4.2 10.2V7.8"/><path d="M8 10.2V4.5"/><path d="M11.8 10.2V6.2"/></svg>'
    ),
    "infra": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M8 2 13 4v4c0 3.2-2.1 5.3-5 6-2.9-.7-5-2.8-5-6V4l5-2Z"/>'
        '<path d="m5.8 8.1 1.5 1.5 3-3.1"/></svg>'
    ),
    "compound": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 4.2A1.7 1.7 0 0 1 4.7 2.5H13v10.5H4.7A1.7 1.7 0 0 0 3 14.5V4.2Z"/>'
        '<path d="M3 12.2A1.7 1.7 0 0 1 4.7 10.5H13"/></svg>'
    ),
    "settings": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round">'
        '<circle cx="8" cy="8" r="2.2"/>'
        '<path d="M8 2.2v1.6M8 12.2v1.6M2.2 8h1.6M12.2 8h1.6M3.9 3.9l1.1 1.1M11 11l1.1 1.1M12.1 3.9 11 5M5 11l-1.1 1.1"/></svg>'
    ),
    "system": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="2.2" y="3" width="11.6" height="4" rx="1"/>'
        '<rect x="2.2" y="9" width="11.6" height="4" rx="1"/>'
        '<circle cx="4.6" cy="5" r=".5" fill="currentColor"/><circle cx="4.6" cy="11" r=".5" fill="currentColor"/></svg>'
    ),
}

_FOOTER_ICONS: dict[str, str] = {
    "prompt": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="1.8" y="2.6" width="12.4" height="10.8" rx="2"/>'
        '<path d="m4.8 6.4 2.2 1.8-2.2 1.8M8.4 10h2.8"/></svg>'
    ),
    "sync": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M3 5.5h10M10.4 3 13 5.5 10.4 8"/>'
        '<path d="M13 10.5H3M5.6 8 3 10.5 5.6 13"/></svg>'
    ),
    "refresh": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M13.2 8a5.2 5.2 0 1 1-1.4-3.6"/><path d="M13.2 2.8v2.8h-2.8"/></svg>'
    ),
    "info": (
        '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="8" cy="8" r="5.8"/><path d="M8 7.3v3.5"/>'
        '<circle cx="8" cy="5.1" r=".4" fill="currentColor"/></svg>'
    ),
}


def build_worker_prompt(
    active_pid: str,
    *,
    default_branch: str = "main",
    delivery_mode: str = "local_main",
    has_compound: bool = False,
    has_goal_catalog: bool = False,
    has_pre_land_review: bool = False,
    task_id: str | None = None,
) -> str:
    """Build a crisp, project-aware DCP v1.0 execution prompt for short-lived Worker agents."""
    pid = str(active_pid or "").strip()
    branch = str(default_branch or "main").strip() or "main"
    dmode = str(delivery_mode or "local_main").strip().lower()
    tid = str(task_id or "").strip()
    target_id = tid or "<TASK_ID>"
    if tid:
        step1_head = f"1. 读取项目契约并认领指定任务 `{tid}`"
        next_line = ""
    else:
        step1_head = "1. 读取项目契约并自动领单"
        next_line = f"   - 获取下一个无冲突任务：`dcp task next --project {pid} --limit 1`（若队列为空直接说明并退出）。\n"
    compound_line = (
        "\n   - 若上下文返回 `compound_lessons`，动手前先逐条阅读 `mechanism`/`check`，提交前核对落实。"
        if has_compound else ""
    )
    catalog_line = (
        "\n   - 严禁在特性提交中修改目标验收目录（目录治理变更必须单独通过 `--catalog-governance-reason` 提交）。"
        if has_goal_catalog else ""
    )
    preland_line = (
        "\n   - 若合入前预审返回返工意见，先在同一分支修复、复测后再执行 `dcp land --wait`。"
        if has_pre_land_review else ""
    )
    if dmode == "github_pr":
        land_line = (
            f"   - 推送分支并创建/更新 PR 后，在任务工作树内执行："
            f"`dcp land --project {pid} --pr <PR_NUMBER> --task {target_id} --commit HEAD --wait`"
        )
    else:
        land_line = (
            f"   - 本地 `dcp-local` 检出可直接执行；远端权威库先推送候选提交到分支或 `refs/staging/{target_id}`，"
            f"再在任务工作树内执行：`dcp land --project {pid} --task {target_id} --commit HEAD --wait`"
        )
    return (
        f"你是 `{pid}` 项目的短生命周期执行 Worker。请严格按以下步骤完成 1 项任务后汇报结果并立即退出：\n\n"
        f"{step1_head}\n"
        f"   - 先执行 `dcp guide --project {pid}` 确认项目验证、合入与治理规则。\n"
        f"{next_line}"
        f"   - 在独立工作树认领（Codex / Antigravity 自动识别会话 ID；Claude Code 自动读取 `CLAUDE_CODE_SESSION_ID`；"
        f"其他工具补 `--owner <SESSION_ID>`；已配 `DCP_HARNESS` 可省略 `--harness`）：\n"
        f"     `dcp task claim --project {pid} --id {target_id} --worktree --harness <HARNESS>`\n"
        f"   - 进入返回的 `worktree_path` 目录（`cd <worktree_path>`），再读取完整上下文（严禁在主检出目录改代码）：\n"
        f"     `dcp task context --project {pid} --id {target_id}`\n\n"
        f"2. 按契约实现与本地自测\n"
        f"   - 仅在 `owned_paths` 范围内改动，确保新模块真实接入生产运行时入口并逐条满足验收标准（AC）。"
        f"{compound_line}{catalog_line}\n"
        f"   - 在任务工作树内运行针对性自测通过后再提交 commit（严禁直接推送 `{branch}`）。\n\n"
        f"3. 交付合入并确认回执\n"
        f"{land_line}\n"
        f"   - 确认 `operation.state == \"succeeded\"` 且任务流转为 `done` 或 `awaiting_acceptance`。{preland_line}\n\n"
        f"4. 遇阻规范上报（禁止猜测需求或越界修改）\n"
        f"   - 需求歧义、方案取舍或重试仍失败：执行 `dcp task escalate --project {pid} --id {target_id} --reason \"<原因>\" --question \"<问题>\"`。\n"
        f"   - 外部条件未就绪：执行 `dcp task block --project {pid} --id {target_id} --reason \"<阻塞与恢复条件>\"` 挂起并释放路径锁。"
    )

_THEME_ICONS_HTML = (
    '<svg class="theme-icon theme-icon-system" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.8" width="12" height="8.2" rx="1.4"/><path d="M5.5 13.5h5M8 11v2.5"/></svg>'
    '<svg class="theme-icon theme-icon-light" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="8" cy="8" r="2.8"/>'
    '<path d="M8 1.8v1.4M8 12.8v1.4M1.8 8h1.4M12.8 8h1.4M3.6 3.6l1 1M11.4 11.4l1 1M12.4 3.6l-1 1M4.6 11.4l-1 1"/></svg>'
    '<svg class="theme-icon theme-icon-dark" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M13 9.7A5.2 5.2 0 0 1 6.3 3a5.2 5.2 0 1 0 6.7 6.7Z"/></svg>'
)


def render_theme_toggle_button(cls: str, *, show_label: bool = False) -> str:
    """Render an accessible SVG icon theme toggle button (system / light / dark)."""
    label_html = '<span class="theme-label">跟随系统</span>' if show_label else ""
    icon_cls = cls if show_label else f"{cls} theme-icon-btn"
    return (
        f'<button type="button" class="{_esc(icon_cls)} js-toggle-theme" '
        f'aria-label="切换浅色/深色主题" title="切换浅色/深色主题">{_THEME_ICONS_HTML}{label_html}</button>'
    )


def _safe_project_logo_url(project: dict[str, Any] | None) -> str:
    if not isinstance(project, dict):
        return ""
    raw = str(project.get("ui_logo_url") or "").strip()
    return raw if raw.startswith("/ui/assets/projects/") else ""


def _render_project_avatar(pid: str, project: dict[str, Any] | None) -> str:
    logo_url = _safe_project_logo_url(project)
    if logo_url:
        return (
            f'<span class="sb-proj-avatar has-logo" aria-hidden="true">'
            f'<img class="sb-proj-logo" src="{_esc(logo_url)}" alt="" width="18" height="18" decoding="async">'
            f"</span>"
        )
    swatch_idx = sum(ord(ch) for ch in pid) % 5
    initial = pid[:1].upper() if pid else "P"
    return f'<span class="sb-proj-avatar swatch-{swatch_idx}" aria-hidden="true">{_esc(initial)}</span>'


def _render_project_inline_logo(project: dict[str, Any] | None, *, cls: str, size: int = 16) -> str:
    logo_url = _safe_project_logo_url(project)
    if not logo_url:
        return ""
    return (
        f'<img class="{_esc(cls)}" src="{_esc(logo_url)}" alt="" '
        f'aria-hidden="true" width="{size}" height="{size}" decoding="async">'
    )


def _portal_link(url: str | None, label: str, css_class: str = "portal-back-link") -> str:
    if not url:
        return ""
    return f'<a class="{css_class}" href="{_esc(url)}">← {_esc(label)}</a>'


def _render_portal_nav_bar(
    *,
    portal_url: str | None,
    portal_label: str = "Portal",
    projects: list[dict[str, Any]],
    active_pid: str | None,
    active_project: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
    user_login: str | None = None,
    sync_status: dict[str, Any] | None = None,
    ts_now: float | None = None,
    show_compound: bool = True,
    show_goal: bool = False,
    show_review: bool = False,
    extra_cls: str = "",
) -> str:
    now = time.time() if ts_now is None else ts_now
    back_html = _portal_link(portal_url, portal_label)
    if back_html:
        back_html += '<span class="topbar-sep" aria-hidden="true"></span>'
    brand_text = active_pid if active_pid else "DCP TaskBoard"

    # Build secondary menu items inside "更多" drawer (available on mobile & fallback topbar)
    menu_blocks: list[str] = []
    project = active_project or {}
    is_github = (project.get("spec") or project).get("provider") == "github"
    if active_pid:
        sync_button = (
            f'<button type="button" class="menu-btn js-trigger-sync" data-project="{_esc(active_pid)}">同步 GitHub Issues</button>'
            if is_github else ""
        )
        sections = [("scorecard", "进度概览"), ("infra", "验证与合入")]
        if show_goal:
            sections.append(("goal", "准入必做"))
        if show_review:
            sections.append(("review", "AI 复审"))
        view_links = "".join(f'<a class="menu-btn" href="?view={key}">{label}</a>' for key, label in sections)
        compound_link = '<button type="button" class="menu-btn js-nav-view" data-nav-view="compound">知识沉淀</button>' if show_compound else ""
        menu_blocks.append(
            f'<div class="menu-actions">'
            f'<button type="button" class="menu-btn js-trigger-refresh">刷新看板</button>'
            f'<button type="button" class="menu-btn js-nav-view compound-return" data-nav-view="tasks">返回任务看板</button>'
            f'{view_links}{compound_link}<a class="menu-btn" href="/ui/projects/{quote(active_pid, safe="")}?view=settings&amp;section=overview">⚙ 设置</a>'
            '<a class="menu-btn" href="/ui/system">系统运行</a>'
            f"{sync_button}"
            f'<button type="button" class="menu-btn js-trigger-new-task">+ 新建任务</button>'
            f'<button type="button" class="menu-btn js-trigger-prompt">Worker 执行指令</button>'
            f'{render_theme_toggle_button("menu-btn", show_label=True)}'
            f"</div>"
        )
    if len(projects) > 1:
        p_links = []
        for p in projects:
            pid = str(p["project_id"])
            cls = "menu-link active" if pid == active_pid else "menu-link"
            state_dot = "paused" if p.get("state") == "paused" else "active"
            menu_icon = _render_project_inline_logo(p, cls="proj-tab-logo", size=15) or f'<span class="dot dot-{state_dot}"></span>'
            p_links.append(
                f'<a class="{cls}" href="/ui/projects/{quote(pid, safe="")}">'
                f"{menu_icon}{_esc(pid)}</a>"
            )
        menu_blocks.append(f'<div class="menu-section"><div class="menu-label">切换项目</div>{"".join(p_links)}</div>')

    meta_lines: list[str] = []
    if active_project:
        spec = active_project.get("spec") or {}
        proj_cfg = active_project.get("config") or spec.get("config") or {}
        repo_slug = active_project.get("repository_slug") or spec.get("repository_slug") or ""
        adapter_name = active_project.get("adapter") or spec.get("adapter") or "generic"
        provider = active_project.get("provider") or spec.get("provider")
        if provider is None:
            provider = next((p.get("provider") for p in projects if p["project_id"] == active_pid), None)
        policy = active_project.get("effective_policy") or proj_cfg
        delivery_mode = delivery_mode_for(provider, policy)
        if repo_slug:
            meta_lines.append(f"仓库：<code>{_esc(repo_slug)}</code>")
        meta_lines.append(f"适配器：{_esc(adapter_name)} · 模式：{_esc(delivery_mode)}")
    if isinstance(sync_status, dict):
        rl = sync_status.get("rate_limit") or (health or {}).get("github_rate_limit") or {}
        rem = rl.get("remaining")
        lim = rl.get("limit")
        quota_txt = f" · 配额 {rem}/{lim}" if isinstance(rem, int) and isinstance(lim, int) else ""
        if sync_status.get("ok"):
            mode_txt = " · 内容无变化，未消耗配额" if sync_status.get("not_modified") else ""
            meta_lines.append(
                f"GitHub 同步：{_fmt_age(sync_status.get('synced_at'), now)}{_esc(mode_txt)}{_esc(quota_txt)}"
            )
        elif sync_status.get("error"):
            meta_lines.append(f"GitHub 同步异常（{_fmt_age(sync_status.get('synced_at'), now)}）")
    if health:
        st = health.get("storage") or {}
        db_s = _fmt_bytes(st.get("sqlite_bytes"))
        cas_s = _fmt_bytes(st.get("cas_allocated_bytes"))
        epoch = health.get("writer_epoch", 0)
        meta_lines.append(f"主写入序号 {_esc(epoch)} · 主数据库 {db_s} · 归档占盘 {cas_s}")
    if user_login:
        meta_lines.append(f"账号：{_esc(user_login)}")
    if meta_lines:
        meta_html = "".join(f'<div class="menu-meta-line">{line}</div>' for line in meta_lines)
        menu_blocks.append(f'<div class="menu-section">{meta_html}</div>')

    more_menu_html = ""
    if menu_blocks:
        more_menu_html = f"""
      <details class="topbar-menu" id="topbar-menu">
        <summary class="btn btn-subtle btn-sm menu-trigger" aria-label="更多操作与项目信息">更多</summary>
        <div class="menu-popover">{"".join(menu_blocks)}</div>
      </details>"""

    desktop_quick_html = ""
    if active_pid:
        desktop_sync = (
            f'<button type="button" class="btn btn-ghost btn-sm desktop-only js-trigger-sync" '
            f'data-project="{_esc(active_pid)}">同步 Issues</button>'
            if is_github else ""
        )
        desktop_quick_html = (
            f"{desktop_sync}"
            f'<button type="button" class="btn btn-primary btn-sm desktop-only js-trigger-new-task">+ 新建</button>'
        )

    tabs_nav_html = ""
    if len(projects) > 1:
        tabs = []
        for proj_idx, p in enumerate(projects, start=1):
            pid = str(p["project_id"])
            cls = "proj-tab active" if pid == active_pid else "proj-tab"
            state_dot = "paused" if p.get("state") == "paused" else "active"
            ui_sum = p.get("ui_summary") if isinstance(p.get("ui_summary"), dict) else None
            p_esc = int(ui_sum.get("escalated", 0)) if ui_sum else 0
            p_unc = int(ui_sum.get("uncertain", 0)) if ui_sum else 0
            p_heads = int(ui_sum.get("goal_blocked_heads_count", 0)) if ui_sum else 0
            p_attn = (ui_sum or {}).get("inbox", p_esc + p_unc + p_heads)
            live = f' data-project-count="{p_attn}" data-open-count="{(ui_sum or {}).get("open", 0)}"' if pid == active_pid else ""
            if p_attn > 0:
                if p_esc > 0 and p_esc == p_attn:
                    alert_lbl = f"{p_esc} 决策"
                elif p_heads > 0 and p_heads == p_attn:
                    alert_lbl = f"{p_heads} 主线阻塞"
                else:
                    alert_lbl = f"{p_attn} 待办"
                tail_html = f'<span class="sb-proj-alert"{live}>{_esc(alert_lbl)}</span>'
            elif ui_sum is not None:
                tail_html = f'<span class="proj-tab-cnt"{live}>{int(ui_sum["open"])}</span>'
            else:
                tail_html = ""
            tab_title_attr = f' title="{_esc(pid)} (⌘{proj_idx})"' if proj_idx <= 9 else ""
            tab_icon = _render_project_inline_logo(p, cls="proj-tab-logo", size=15) or f'<span class="dot dot-{state_dot}"></span>'
            tabs.append(
                f'<a class="{cls}" href="/ui/projects/{quote(pid, safe="")}" '
                f'data-project-index="{proj_idx}" data-project-id="{_esc(pid)}"{tab_title_attr}>'
                f'{tab_icon}<span>{_esc(pid)}</span>{tail_html}</a>'
            )
        tabs_nav_html = f'<nav class="proj-tabs" aria-label="切换项目">{"".join(tabs)}</nav>'

    theme_btn_html = render_theme_toggle_button("btn mobile-theme-btn")

    brand_logo_html = _render_project_inline_logo(active_project, cls="brand-proj-logo", size=18)
    hdr_cls = f"topbar {extra_cls}".strip()
    return f"""
<header class="{_esc(hdr_cls)}" role="banner">
  <div class="topbar-row">
    <div class="topbar-left">
      {back_html}
      <a class="brand" href="/">{brand_logo_html}{_esc(brand_text)}</a>
    </div>
    <div class="topbar-right">
      <button type="button" class="btn btn-subtle btn-sm" id="btn-refresh">刷新</button>
      {desktop_quick_html}
      {theme_btn_html}
      {'<button class="btn compact-nav js-nav-view" data-nav-view="tasks">任务</button><button class="btn compact-nav js-nav-view" data-nav-view="inbox">待办</button>' if active_pid else ''}
      {more_menu_html}
    </div>
  </div>
  {tabs_nav_html}
</header>
"""


def render_error_page(
    *,
    status: int,
    title: str,
    message: str,
    portal_url: str | None = None,
    portal_label: str = "Portal",
) -> str:
    """Render an accessible HTML error page with optional portal navigation."""
    back_html = _portal_link(portal_url, portal_label)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <link rel="manifest" href="/app.webmanifest" crossorigin="use-credentials">
  <meta name="apple-mobile-web-app-title" content="TaskBoard">
  <title>{_esc(status)} · {_esc(title)} · DCP TaskBoard</title>
  <link rel="icon" type="image/png" sizes="128x128" href="{asset_url('favicon.png')}">
  <link rel="apple-touch-icon" type="image/png" sizes="180x180" href="{asset_url('apple-touch-icon.png')}">
  <link rel="stylesheet" href="{asset_url('app.css')}">
</head>
<body>
  <a class="skip-link" href="#main-content">跳至主要内容</a>
  <header class="topbar" role="banner">
    <div class="topbar-row">
      <div class="topbar-left">
        {back_html}
        <a class="brand" href="/">DCP TaskBoard</a>
      </div>
    </div>
  </header>
  <main class="container" id="main-content" tabindex="-1">
    <section class="card error-card">
      <div class="error-code">{_esc(status)}</div>
      <h1>{_esc(title)}</h1>
      <p class="muted">{_esc(message)}</p>
      <div class="actions-row">
        <a class="btn btn-primary" href="/">回到看板首页</a>
        {_portal_link(portal_url, portal_label, "btn btn-ghost")}
      </div>
    </section>
  </main>
</body>
</html>
"""


def render_sidebar_and_cross_project(
    *,
    projects: list[dict[str, Any]],
    active_pid: str,
    active_project: dict[str, Any],
    spec: dict[str, Any],
    health: dict[str, Any],
    portal_url: str | None,
    portal_label: str = "Portal",
    user_login: str | None,
    sync_status: dict[str, Any] | None,
    goal_cat: dict[str, Any] | None,
    review_panel_html: str,
    tasks: list[dict[str, Any]],
    escalated_tasks: list[dict[str, Any]],
    uncertain_ops: list[dict[str, Any]],
    active_ops: list[dict[str, Any]],
    patrol_count: int,
    sidebar_progress_sub: str,
    total: int,
    active_cnt: int,
    manual_cnt: int,
    goal_open_cnt: int,
    review_queue_total: int,
    ts_now: float,
    goal_blocked_heads: list[dict[str, Any]] | None = None,
    show_compound: bool = True,
    compound_badge_text: str = "",
    compound_badge_accent: bool = False,
    scored_catalog: bool = True,
    sidebar_progress_title: str = "",
    sidebar_has_goal: bool = True,
) -> tuple[str, str, str, int]:
    """Render sidebar, cross-project inbox panel, and desktop inbox nudge bar."""
    st_health = health.get("storage") or {}
    heads_cnt = len(goal_blocked_heads or ())
    inbox_cnt = inbox_count(len(escalated_tasks), len(uncertain_ops), heads_cnt, manual_cnt)
    sidebar_sync = f'<button type="button" class="sb-util-btn sb-icon-btn js-trigger-sync" data-project="{_esc(active_pid)}" aria-label="同步 GitHub Issues" title="同步 GitHub Issues">{_FOOTER_ICONS["sync"]}</button>' if spec.get("provider") == "github" else ""
    active_open_cnt = sum(1 for t in tasks if t.get("state") not in ("done", "cancelled"))
    scorecard_nav_label = "准入计分卡" if (goal_cat is not None and scored_catalog) else "进度概览"
    sb_back_html = _portal_link(portal_url, portal_label, "portal-back-link sidebar-back") or (
        f'<span class="sidebar-brand-tag">{DCP_MARK_SVG}<span>DCP</span></span>'
    )

    # Multi-project list (first-class workspace switcher, always visible & project-agnostic)
    sb_p_items: list[str] = []
    other_attention_rows: list[str] = []
    other_attn_total = 0
    first_other_attn_pid: str | None = None
    first_other_attn_tid: str | None = None
    for proj_idx, p in enumerate(projects, start=1):
        pid = str(p["project_id"])
        is_curr = pid == active_pid
        cls = "sb-proj-item is-active" if is_curr else "sb-proj-item"
        ui_sum = p.get("ui_summary") if isinstance(p.get("ui_summary"), dict) else None
        if ui_sum is not None:
            p_open = int(ui_sum.get("open", 0))
            p_esc = int(ui_sum.get("escalated", 0))
            p_unc = int(ui_sum.get("uncertain", 0))
            p_heads = int(ui_sum.get("goal_blocked_heads_count", 0))
            p_act = int(ui_sum.get("active", 0))
            p_esc_items = [it for it in (ui_sum.get("escalated_items") or []) if isinstance(it, dict)]
            p_head_items = [it for it in (ui_sum.get("goal_blocked_heads") or []) if isinstance(it, dict)]
            has_counts = True
        elif is_curr:
            p_open = active_open_cnt
            p_esc = len(escalated_tasks)
            p_unc = len(uncertain_ops)
            p_heads = heads_cnt
            p_act = active_cnt
            p_esc_items = []
            p_head_items = list(goal_blocked_heads or ())
            has_counts = True
        else:
            p_open = 0
            p_esc = 0
            p_unc = 0
            p_heads = 0
            p_act = 0
            p_esc_items = []
            p_head_items = []
            has_counts = False
        p_attn = inbox_cnt if is_curr else (ui_sum or {}).get("inbox", p_esc + p_unc + p_heads)
        p_paused = p.get("state") == "paused"

        live = f' data-project-count="{p_attn}" data-open-count="{p_open}"' if is_curr else ""
        status_parts: list[str] = []
        if p_paused:
            status_parts.append('<span class="sb-proj-paused" title="项目已暂停">暂停</span>')
        if p_act > 0:
            status_parts.append(f'<span class="sb-proj-dot sb-proj-dot-act" title="{p_act} 项执行中"></span>')
        if p_attn > 0:
            title_parts = []
            if (ui_sum or {}).get("manual"):
                title_parts.append(f'{ui_sum["manual"]} 项待实跑/人工验收')
            if p_esc > 0:
                title_parts.append(f"{p_esc} 项需决策")
            if p_unc > 0:
                title_parts.append(f"{p_unc} 项需核实")
            if p_heads > 0:
                title_parts.append(f"{p_heads} 条主线阻塞")
            alert_title = f"{'，'.join(title_parts)} · 共 {p_open} 项未完成"
            if p_esc > 0 and p_esc == p_attn:
                alert_label = f"{p_esc} 决策"
            elif p_unc > 0 and p_unc == p_attn:
                alert_label = f"{p_unc} 核实"
            elif p_heads > 0 and p_heads == p_attn:
                alert_label = f"{p_heads} 阻塞"
            else:
                alert_label = f"{p_attn} 待办"
            status_parts.append(f'<span class="sb-proj-alert"{live} title="{_esc(alert_title)}">{_esc(alert_label)}</span>')
        elif has_counts:
            status_parts.append(f'<span class="sb-badge"{live} title="{p_open} 项未完成">{p_open}</span>')

        link_title = f"{pid}（{p_open} 项未完成）" if has_counts else pid
        shortcut_kbd_html = ""
        if len(projects) > 1 and proj_idx <= 9:
            link_title = f"{link_title} (⌘{proj_idx})"
            shortcut_kbd_html = f'<kbd class="sb-proj-kbd" aria-hidden="true">⌘{proj_idx}</kbd>'
        avatar_html = _render_project_avatar(pid, p)
        sb_p_items.append(
            f'<a class="{cls}" href="/ui/projects/{quote(pid, safe="")}" '
            f'data-project-index="{proj_idx}" data-project-id="{_esc(pid)}" '
            f'title="{_esc(link_title)}" aria-current="{"page" if is_curr else "false"}">'
            f"{avatar_html}"
            f'<span class="sb-nav-text">{_esc(pid)}</span>'
            f'{"".join(status_parts)}{shortcut_kbd_html}</a>'
        )

        if not is_curr and p_attn > 0:
            other_attn_total += p_attn
            first_tid = (
                str(p_esc_items[0].get("task_id") or "")
                if p_esc_items
                else (str(p_head_items[0].get("task_id") or "") if p_head_items else "")
            )
            if first_other_attn_pid is None:
                first_other_attn_pid = pid
                first_other_attn_tid = first_tid or None
            jump_href = f"/ui/projects/{quote(pid, safe='')}?view=inbox"
            if first_tid:
                jump_href += f"&task={quote(first_tid, safe='')}"
            preview_links: list[str] = []
            for it in p_esc_items[:3]:
                it_tid = str(it.get("task_id") or "")
                it_title = _truncate_text(_clean_inline_markdown(str(it.get("title") or it_tid)), 64)
                it_href = f"/ui/projects/{quote(pid, safe='')}?view=inbox&task={quote(it_tid, safe='')}"
                preview_links.append(
                    f'<a class="cross-proj-task-link" href="{_esc(it_href)}">'
                    f'<code>{_esc(it_tid)}</code> <span>{_esc(it_title)}</span></a>'
                )
            for h_it in p_head_items[:2]:
                h_tid = str(h_it.get("task_id") or "")
                h_title = _truncate_text(_clean_inline_markdown(str(h_it.get("title") or h_tid)), 64)
                h_href = f"/ui/projects/{quote(pid, safe='')}?view=inbox&task={quote(h_tid, safe='')}"
                preview_links.append(
                    f'<a class="cross-proj-task-link" href="{_esc(h_href)}">'
                    f'<span class="badge st-blocked">主线阻塞</span> <code>{_esc(h_tid)}</code> <span>{_esc(h_title)}</span></a>'
                )
            if p_unc > 0:
                preview_links.append(f'<span class="muted">另有 {p_unc} 项结果待核实操作</span>')
            preview_html = f'<div class="cross-proj-preview">{"".join(preview_links)}</div>' if preview_links else ""
            other_attention_rows.append(
                f'<div class="cross-proj-row">'
                f'<div class="cross-proj-main">'
                f'<div class="cross-proj-head">'
                f"{avatar_html}"
                f'<strong>{_esc(pid)}</strong>'
                f'<span class="badge st-escalated">{p_attn} 项待处理</span>'
                f"</div>"
                f"{preview_html}"
                f"</div>"
                f'<a class="btn btn-ghost btn-xs" href="{_esc(jump_href)}">前往处理 →</a>'
                f"</div>"
            )

    cross_project_inbox_html = ""
    if other_attention_rows:
        cross_project_inbox_html = (
            f'<section class="card cross-project-inbox" aria-label="其他项目待你处理">'
            f'<div class="section-head">'
            f'<h3>其他项目待你处理（{other_attn_total}）</h3>'
            f'<span class="muted">跨项目聚合提醒，点击直达对应决策卡片</span>'
            f"</div>"
            f'<div class="cross-proj-list">{"".join(other_attention_rows)}</div>'
            f"</section>"
        )

    inbox_nudge_html = ""
    if inbox_cnt > 0 or other_attn_total > 0 or patrol_count:
        nudge_parts: list[str] = []
        if inbox_cnt > 0:
            detail_bits: list[str] = []
            if len(escalated_tasks) > 0:
                detail_bits.append(f"{len(escalated_tasks)} 项需决策")
            if len(uncertain_ops) > 0:
                detail_bits.append(f"{len(uncertain_ops)} 项需核实")
            if heads_cnt > 0:
                detail_bits.append(f"{heads_cnt} 条主线阻塞")
            if manual_cnt > 0:
                detail_bits.append(f"{manual_cnt} 项待实跑/人工验收")
            bits_txt = f"（{' · '.join(detail_bits)}）" if detail_bits else ""
            nudge_parts.append(
                f'<span class="nudge-item" id="nudge-local-wrap">'
                f'<span class="nudge-dot" aria-hidden="true"></span>'
                f'<span>本项目有 <strong id="nudge-inbox-count">{inbox_cnt}</strong> 项待你处理'
                f'<span class="muted">{_esc(bits_txt)}</span></span>'
                f'<button type="button" class="link-btn js-nav-view" data-nav-view="inbox">前往处理 →</button>'
                f"</span>"
            )
        if patrol_count:
            nudge_parts.append(f'<button class="link-btn js-nav-view" data-nav-view="inbox">查看 {patrol_count} 项巡检发现 →</button>')
        if other_attn_total > 0 and first_other_attn_pid:
            other_href = f"/ui/projects/{quote(first_other_attn_pid, safe='')}?view=inbox"
            if first_other_attn_tid:
                other_href += f"&task={quote(first_other_attn_tid, safe='')}"
            nudge_parts.append(
                f'<span class="nudge-item nudge-other">'
                f'<span>其他项目（{_esc(first_other_attn_pid)} 等）另有 <strong>{other_attn_total}</strong> 项待处理</span>'
                f'<a class="link-btn" href="{_esc(other_href)}">前往查看 →</a>'
                f"</span>"
            )
        inbox_nudge_html = f'<div class="inbox-nudge desktop-only" id="inbox-nudge" data-patrol-count="{patrol_count}" role="status">{"".join(nudge_parts)}</div>'

    sb_projects_section = (
        f'<div class="sb-projects-section">'
        f'<div class="sb-group-head">'
        f'<span class="sb-group-label">项目</span><span class="sb-group-num">{len(projects)}</span>'
        f"</div>"
        f'<div class="sb-proj-list">{"".join(sb_p_items)}</div>'
        f"</div>"
    )

    sb_goal_nav = (
        f'<button type="button" class="sb-nav-item js-nav-view" data-nav-view="goal">'
        f'<span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["goal"]}</span><span class="sb-nav-text">准入必做</span>'
        f'<span class="sb-badge">{goal_open_cnt}</span></button>'
        if goal_cat is not None
        else ""
    )
    sb_review_nav = (
        f'<button type="button" class="sb-nav-item js-nav-view" data-nav-view="review">'
        f'<span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["review"]}</span><span class="sb-nav-text">AI 复审</span>'
        f'<span class="sb-badge{" sb-badge-accent" if review_queue_total > 0 else ""}">{review_queue_total}</span></button>'
        if review_panel_html
        else ""
    )
    sb_meta_lines: list[str] = []
    sb_repo_slug = active_project.get("repository_slug") or spec.get("repository_slug") or ""
    if sb_repo_slug:
        sb_meta_lines.append(f"仓库：<code>{_esc(sb_repo_slug)}</code>")
    if isinstance(sync_status, dict) and sync_status.get("ok"):
        sb_meta_lines.append(f"同步：{_fmt_age(sync_status.get('synced_at'), ts_now)}")
    sb_meta_lines.append(
        f"主写入序号 {_esc(health.get('writer_epoch', 0))} · 主数据库 {_fmt_bytes(st_health.get('sqlite_bytes'))} · 归档占盘 {_fmt_bytes(st_health.get('cas_allocated_bytes'))}"
    )
    if user_login:
        sb_meta_lines.append(f"账号：{_esc(user_login)}")
    sb_meta_html = "".join(f'<div class="menu-meta-line">{line}</div>' for line in sb_meta_lines)

    compound_nav = f"""      <button type="button" class="sb-nav-item js-nav-view" data-nav-view="compound" title="查看本项目及其他项目的经验卡和改进提案">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["compound"]}</span>
        <span class="sb-nav-text">知识沉淀</span>
        <span class="sb-badge{" sb-badge-accent" if compound_badge_accent else ""}">{_esc(compound_badge_text)}</span>
      </button>
""" if show_compound else ""
    sidebar_html = f"""
  <aside class="app-sidebar" aria-label="工作区导航">
    <div class="sb-top">
      {sb_back_html}
      {render_theme_toggle_button("sb-util-btn")}
    </div>

    {sb_projects_section}

    <nav class="sb-nav" aria-label="当前项目视图">
      <div class="sb-group-head">
        <span class="sb-group-label">{_esc(active_pid)}</span><a href="/ui/projects/{quote(active_pid, safe="")}?view=settings&amp;section=overview">{_NAV_ICONS["settings"]}设置</a>
      </div>
      <button type="button" class="sb-nav-item js-nav-view" data-nav-view="inbox">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["inbox"]}</span>
        <span class="sb-nav-text">待我处理</span>
        <span class="sb-badge{" sb-badge-warn" if inbox_cnt > 0 else ""}" id="sidebar-inbox-count">{inbox_cnt}</span>
      </button>
      <button type="button" class="sb-nav-item js-nav-view is-active" data-nav-view="tasks">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["tasks"]}</span>
        <span class="sb-nav-text">全部任务</span>
        <span class="sb-badge">{total}</span>
      </button>
      {sb_goal_nav}
      {sb_review_nav}

      <div class="sb-nav-divider" aria-hidden="true"></div>
      <button type="button" class="sb-nav-item js-nav-view" data-nav-view="scorecard" data-view-label="{_esc(scorecard_nav_label)}" title="{_esc(sidebar_progress_title or sidebar_progress_sub)}">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["scorecard"]}</span>
        <span class="sb-nav-text">{_esc(scorecard_nav_label)}</span>
        <span class="sb-badge{" sb-badge-done" if sidebar_has_goal else ""}" title="{_esc(sidebar_progress_title or sidebar_progress_sub)}">{_esc(sidebar_progress_sub)}</span>
      </button>
      <button type="button" class="sb-nav-item js-nav-view" data-nav-view="infra" title="查看实时验证与合入流水线（在途 {len(active_ops)} 项）">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["infra"]}</span>
        <span class="sb-nav-text">验证与合入</span>
        <span class="sb-badge{" sb-badge-accent" if active_ops else ""}">{len(active_ops)}</span>
      </button>
      {compound_nav}
    </nav>

    <div class="sb-system-section">
      <a class="sb-nav-item sb-system-link" href="/ui/system" title="查看全局服务状态、主机容量与存储运行情况">
        <span class="sb-nav-icon" aria-hidden="true">{_NAV_ICONS["system"]}</span>
        <span class="sb-nav-text">系统运行</span>
        <span class="sb-ext-arrow" aria-hidden="true">↗</span>
      </a>
    </div>

    <div class="sb-footer">
      <div class="sb-utility-row">
        <button type="button" class="sb-prompt-btn js-trigger-prompt" title="打开并复制 Worker 执行指令">{_FOOTER_ICONS["prompt"]}<span>Worker 指令</span></button>
        <div class="sb-footer-icons">
          {sidebar_sync}
          <button type="button" class="sb-util-btn sb-icon-btn js-trigger-refresh" aria-label="刷新看板" title="刷新看板">{_FOOTER_ICONS["refresh"]}</button>
          <details class="sb-more-menu" id="sb-more-menu">
            <summary class="sb-util-btn sb-icon-btn" aria-label="项目与运行信息" title="项目与运行信息">{_FOOTER_ICONS["info"]}</summary>
            <div class="sb-more-popover">{sb_meta_html}</div>
          </details>
        </div>
      </div>
    </div>
  </aside>"""

    return sidebar_html, cross_project_inbox_html, inbox_nudge_html, other_attn_total


def render_modals(
    *,
    active_pid: str,
    new_task_category_html: str,
    edit_task_category_html: str,
    worker_prompt_template: str,
    targeted_worker_prompt_template: str = "",
    new_task_track_html: str = "",
    is_github_provider: bool = False,
    auto_close_on_complete: bool = False,
) -> str:
    """Render the New Task, Edit Task, Complete Confirmation, and Worker Prompt `<dialog>` modals."""
    gh_complete_wrap_cls = "field field-checkbox" if is_github_provider else "field field-checkbox hidden"
    gh_checked_attr = " checked" if (is_github_provider and auto_close_on_complete) else ""
    gh_default_flag = "1" if (is_github_provider and auto_close_on_complete) else "0"
    gh_provider_flag = "1" if is_github_provider else "0"
    return f"""
  <datalist id="priority-presets"><option value="10">P0</option><option value="30">P1</option><option value="60">P2</option><option value="100">P3</option></datalist>
  <dialog id="dlg-requeue-task" class="modal" aria-labelledby="requeue-task-heading">
    <form method="dialog" class="modal-body"><h2 id="requeue-task-heading">强制打回返工</h2>
      <p>任务 <code></code> 将退出验收队列，释放当前路径锁，重新进入开发流程。</p>
      <button class="btn" value="cancel" autofocus>保留当前状态</button>
      <button class="btn" value="confirm">确认打回返工</button></form>
  </dialog>
  <dialog id="dlg-new-task" class="modal" aria-labelledby="new-task-heading">
    <form method="dialog" id="form-new-task" data-github-provider="{gh_provider_flag}" class="modal-body" data-project="{_esc(active_pid)}">
      <div class="modal-head">
        <h2 id="new-task-heading">新建任务</h2>
        <button type="button" class="btn btn-ghost btn-sm js-close-dialog">关闭</button>
      </div>
      <div class="modal-error hidden" id="new-task-error" role="alert"></div>
      <label class="field"><span>标题</span><input required name="title" class="text-input" placeholder="实现缓存自动裁剪"></label>
      <label class="field"><span>需求说明（支持多行 Markdown，离线存入本地）</span><textarea name="description" class="text-input" rows="4" placeholder="背景、设计约束、接口约定等"></textarea></label>
      <label class="field"><span>验收标准（每行一条，可选）</span><textarea name="acceptance" class="text-input" rows="3" placeholder="pytest 通过&#10;无新增告警"></textarea></label>
      {new_task_category_html}
      {new_task_track_html}
      <label class="field"><span>优先级（可选预设或输入数值）</span><input type="number" min="0" max="10000" required list="priority-presets" name="priority" class="text-input" value="60"></label>
      <details class="new-task-advanced"><summary>高级设置</summary>
        <label class="field"><span>任务 ID（可选，留空自动按分类分配 &lt;PREFIX&gt;-N 或 T-N）</span><input name="task_id" class="text-input" placeholder="留空自动按分类生成，或填自定义 ID"></label>
        <label class="field"><span>其他标签（逗号分隔，可选，如 env:local）</span><input name="labels" class="text-input" placeholder="env:local"></label>
        <label class="field"><span>自动重试上限</span><input name="max_auto_retries" type="number" min="0" max="50" class="text-input"></label>
        <label class="field"><span>外部阻塞原因（可选）</span><input name="blocked_reason" maxlength="500" class="text-input"></label>
        <label class="field"><span>阻塞类型（填写阻塞原因时生效）</span><select name="block_kind" class="select-input"><option value="external_wait">等待外部条件（受巡检与主线预警跟踪）</option><option value="parked">远期搁置（默认静默折叠）</option></select></label>
        <label class="field"><span>延后小时数（可选）</span><input name="defer_hours" type="number" min="0" step="any" class="text-input"></label>
        <label class="{gh_complete_wrap_cls}"><input type="checkbox" name="sync_github"> 同步 GitHub Issue</label>
        <label class="field"><span>前置依赖任务 ID（逗号分隔，可选）</span><input name="depends_on" class="text-input" placeholder="T-1, gh-101"></label>
        <label class="field"><span>允许修改路径（每行一条）</span><textarea name="owned_paths" class="text-input" rows="3"></textarea></label>
        <label class="field"><span>探索性关注项（每行一条，可选 · 非阻断但须给结论）</span><textarea name="exploratory_acceptance" class="text-input" rows="2" placeholder="可选：记录附带观察/验证点，允许给出负结论或留待后续单"></textarea></label>
      </details>
      <div class="actions-row">
        <button type="submit" class="btn btn-primary">创建任务</button>
        <button type="button" class="btn btn-ghost js-close-dialog">取消</button>
      </div>
    </form>
  </dialog>

  <dialog id="dlg-edit-task" class="modal" aria-labelledby="edit-task-heading">
    <form method="dialog" id="form-edit-task" data-github-provider="{gh_provider_flag}" class="modal-body" data-project="{_esc(active_pid)}">
      <div class="modal-head">
        <h2 id="edit-task-heading">编辑任务</h2>
        <button type="button" class="btn btn-ghost btn-sm js-close-dialog">关闭</button>
      </div>
      <div class="modal-error hidden" id="edit-task-error" role="alert"></div>
      <div class="edit-task-meta muted">任务编号：<code id="edit-task-id-label"></code></div>
      <input type="hidden" name="task_id" id="edit-task-id">
      <div class="detail-drift-warn hidden" id="edit-task-desc-warn">
        <span class="badge st-escalated">正文快照不可用</span>
        <span class="muted">留空保存将保留原正文引用；仅在输入新内容时覆盖。</span>
      </div>
      <label class="field"><span>标题</span><input required name="title" id="edit-task-title" class="text-input"></label>
      <label class="field"><span>优先级（可选预设或输入数值）</span><input type="number" min="0" max="10000" required list="priority-presets" name="priority" id="edit-task-priority" class="text-input"></label>
      {edit_task_category_html}
      <label class="field"><span>其他标签（逗号分隔，留空则清空其他标签）</span><input name="labels" id="edit-task-labels" class="text-input" placeholder="domain:ops, env:local"></label>
      <label class="field"><span>需求说明（支持多行 Markdown）</span><textarea name="description" id="edit-task-description" class="text-input" rows="5"></textarea></label>
      <label class="field"><span>验收标准（每行一条）</span><textarea name="acceptance" id="edit-task-acceptance" class="text-input" rows="4"></textarea></label>
      <details><summary>高级设置</summary>
      <label class="field"><span>自动重试上限</span><input name="max_auto_retries" type="number" required min="0" max="50" class="text-input"></label>
      <label class="field"><span>前置依赖任务 ID（逗号分隔，留空则清空依赖）</span><input name="depends_on" id="edit-task-depends" class="text-input" placeholder="T-1, gh-101"></label>
      <label class="field"><span>允许修改路径（每行一条）</span><textarea name="owned_paths" id="edit-task-paths" class="text-input" rows="3"></textarea></label>
      <label class="field"><span>探索性关注项（每行一条，可选 · 非阻断但须给结论）</span><textarea name="exploratory_acceptance" id="edit-task-exploratory-acceptance" class="text-input" rows="3"></textarea></label>
      <label class="field"><span>变更理由（写入审计日志，可选）</span><input name="reason" id="edit-task-reason" class="text-input" placeholder="例如：拆分观察窗后更新验收口径"></label>
      </details>
      <div class="field field-checkbox hidden" id="edit-task-gh-wrap">
        <label class="checkbox-row">
          <input type="checkbox" name="sync_github" id="edit-task-sync-gh">
          <span id="edit-task-gh-label">同步回写 GitHub Issue</span>
        </label>
      </div>
      <div class="actions-row">
        <button type="submit" class="btn btn-primary">保存变更</button>
        <button type="button" class="btn btn-ghost js-close-dialog">取消</button>
      </div>
    </form>
  </dialog>

  <dialog id="dlg-block-task" class="modal" aria-labelledby="block-task-heading">
    <form method="dialog" id="form-block-task" class="modal-body" data-project="{_esc(active_pid)}">
      <h2 id="block-task-heading">标记外部阻塞 <code class="dialog-target"></code></h2>
      <div class="modal-error hidden" id="block-task-error" role="alert"></div>
      <label class="field"><span>阻塞类型</span><select name="block_kind" class="select-input"><option value="external_wait">等待外部条件（阻塞主线时会触发预警）</option><option value="parked">远期搁置（默认静默折叠，不触发主线预警）</option></select></label>
      <label class="field">阻塞原因及解除条件<input name="reason" required maxlength="500" class="text-input"></label>
      <label class="field"><span>延后小时数（可选）</span><input name="defer_hours" type="number" min="0" step="any" class="text-input"></label>
      <div class="actions-row"><button type="submit" class="btn btn-primary">确认标记阻塞</button>
      <button type="button" class="btn btn-ghost js-close-dialog">取消</button></div>
    </form>
  </dialog>

  <dialog id="dlg-unblock-task" class="modal" aria-labelledby="unblock-task-heading">
    <form method="dialog" id="form-unblock-task" class="modal-body" data-project="{_esc(active_pid)}">
      <h2 id="unblock-task-heading">解除阻塞 <code class="dialog-target"></code></h2>
      <div class="modal-error hidden" id="unblock-task-error" role="alert"></div>
      <p class="muted">解除后任务将按上游依赖恢复为「待开发」或「等待依赖」，且保留历史失败计数。</p>
      <label class="field"><span>授权批注 / 解除说明（可选，将记入任务指导记录）</span><textarea name="note" rows="3" maxlength="2000" class="text-input" placeholder="例如：已授权在隔离克隆库另起 Dev 运行，请继续推进"></textarea></label>
      <div class="actions-row"><button type="submit" class="btn btn-primary">确认解除阻塞</button>
      <button type="button" class="btn btn-ghost js-close-dialog">取消</button></div>
    </form>
  </dialog>

  <dialog id="dlg-escalate-task" class="modal" aria-labelledby="escalate-task-heading">
    <form method="dialog" id="form-escalate-task" class="modal-body" data-project="{_esc(active_pid)}">
      <h2 id="escalate-task-heading">请求人工决策 <code class="dialog-target"></code></h2>
      <div class="modal-error hidden" id="escalate-task-error" role="alert"></div>
      <p class="muted">上报后任务将进入「需你决策」收件箱；若项目已启用操作员通知，将自动入队提醒操作员。</p>
      <label class="field"><span>升级原因（必填）</span><input name="reason" required maxlength="500" class="text-input" placeholder="例如：原故障输入无法复领，需确认是否授权新起独立运行"></label>
      <label class="field"><span>决策类型</span><select name="escalation_kind" class="select-input"><option value="human_decision">需要人工业务 / 方案决策</option><option value="retry_exhausted">重试耗尽需人工介入</option></select></label>
      <label class="field"><span>具体决策问题（可选）</span><input name="question" maxlength="500" class="text-input" placeholder="例如：是否批准放弃旧输入并解锁下游执行？"></label>
      <label class="field"><span>推荐选项标题（可选）</span><input name="option_label" maxlength="120" class="text-input" placeholder="例如：批准并解除阻塞"></label>
      <label class="field"><span>推荐选项动作（填写选项标题时生效）</span><select name="option_action" class="select-input"><option value="approve_and_unblock">批准并解除阻塞 (approve_and_unblock)</option><option value="requeue">放回待开发 (requeue)</option><option value="block_and_release_lease">挂起并释放路径锁 (block_and_release_lease)</option><option value="cancel_task">放弃并取消任务 (cancel_task)</option></select></label>
      <div class="actions-row"><button type="submit" class="btn btn-primary">提交上报</button>
      <button type="button" class="btn btn-ghost js-close-dialog">取消</button></div>
    </form>
  </dialog>

  <dialog id="dlg-award-node" class="modal" aria-labelledby="award-node-heading">
    <form method="dialog" id="form-award-node" class="modal-body" data-project="{_esc(active_pid)}">
      <h2 id="award-node-heading">核销能力节点 <code class="dialog-target"></code></h2>
      <div class="modal-error hidden" id="award-node-error" role="alert"></div>
      <label class="field">验收证据路径或摘要<textarea name="evidence" required class="text-input"></textarea></label>
      <label class="{gh_complete_wrap_cls}"><input type="checkbox" name="sync_github"> 同步 GitHub Issue</label>
      <div class="actions-row"><button type="submit" class="btn btn-primary">核销能力节点</button>
      <button type="button" class="btn btn-ghost js-close-dialog">取消</button></div>
    </form>
  </dialog>

  <dialog id="dlg-cancel-task" class="modal" aria-labelledby="cancel-task-heading">
    <form method="dialog" id="form-cancel-task" class="modal-body">
      <h2 id="cancel-task-heading">取消任务 <code id="cancel-task-id-label"></code></h2>
      <div class="modal-error hidden" id="cancel-task-error" role="alert"></div>
      <p>确认后将取消任务并释放路径锁。</p>
      <label class="field"><span>取消原因（可选）</span><textarea name="reason" maxlength="500" class="text-input"></textarea></label>
      <div class="actions-row"><button type="submit" class="btn btn-primary">确认取消任务</button>
      <button type="button" class="btn btn-ghost js-close-dialog">返回</button></div>
    </form>
  </dialog>

  <dialog id="dlg-complete-task" class="modal" aria-labelledby="complete-task-heading">
    <form method="dialog" id="form-complete-task" class="modal-body" data-project="{_esc(active_pid)}" data-github-provider="{gh_provider_flag}" data-auto-close="{gh_default_flag}">
      <div class="modal-head">
        <h2 id="complete-task-heading">确认标记任务完成</h2>
        <button type="button" class="btn btn-ghost btn-sm js-close-dialog">关闭</button>
      </div>
      <div class="modal-error hidden" id="complete-task-error" role="alert"></div>
      <input type="hidden" name="task_id" id="complete-task-id">
      <p class="edit-task-meta">任务：<code id="complete-task-id-label"></code></p>
      <p class="muted" id="complete-task-note">若任务受验收策略或未核销能力目录项约束，提交后将自动转入「待验收」队列，不会绕过独立验收。</p>
      <div class="{gh_complete_wrap_cls}" id="complete-task-gh-wrap">
        <label class="checkbox-row">
          <input type="checkbox" name="sync_github" id="complete-task-sync-gh"{gh_checked_attr}>
          <span>完成后同步评论并关闭关联 GitHub Issue（默认遵循项目的议题自动关闭设置）</span>
        </label>
      </div>
      <div class="actions-row">
        <button type="submit" class="btn btn-primary" id="btn-confirm-complete">确认提交</button>
        <button type="button" class="btn btn-ghost js-close-dialog">取消</button>
      </div>
    </form>
  </dialog>

  <dialog id="dlg-worker-prompt" class="modal" aria-labelledby="worker-prompt-heading">
    <div class="modal-body">
      <div class="modal-head">
        <h2 id="worker-prompt-heading">任务执行者（Worker）指令</h2>
        <button type="button" class="btn btn-ghost btn-sm js-close-dialog">关闭</button>
      </div>
      <p class="muted">新开任意干净会话直接粘贴，自动领取无冲突任务或指定单号按契约执行合入：</p>
      <label class="worker-prompt-toolbar">
        <span>指定任务 ID（可选）</span>
        <input type="text" id="worker-prompt-task-id" class="text-input" placeholder="留空自动领单，例如 CORE-12" autocomplete="off">
      </label>
      <pre class="code-box worker-prompt-box" id="worker-prompt-text" data-auto-template="{_esc(worker_prompt_template)}" data-targeted-template="{_esc(targeted_worker_prompt_template or worker_prompt_template)}">{_esc(worker_prompt_template)}</pre>
      <div class="actions-row">
        <button type="button" class="btn btn-primary" id="btn-copy-prompt">复制提示词</button>
        <button type="button" class="btn btn-ghost js-close-dialog">关闭</button>
      </div>
    </div>
  </dialog>"""
