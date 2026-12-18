"""Goal-bound progress closure, no-goal task inventory panel, and visual Milestone editor modal."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from typing import Any

from ...pipeline.goal_catalog import resolve_catalog_item_bindings
from ...pipeline.milestone_views import build_dependency_graph, parse_milestone_views
from .common import (
    _clean_display_title,
    _esc,
    _local_short_id,
    _priority_badge,
)


@dataclass(frozen=True)
class GoalClosureStats:
    """Task-level DAG prerequisite closure statistics for a non-scored goal_catalog."""

    total: int
    done: int
    awaiting: int
    active: int
    ready: int
    pending: int
    blocked_esc: int
    outside_open: int
    outside_total: int
    seed_count: int
    fallback_nodes_accepted: int = 0
    fallback_nodes_total: int = 0

    @property
    def pct(self) -> float:
        if self.total > 0:
            return round((self.done / self.total) * 100.0, 1)
        if self.fallback_nodes_total > 0:
            return round((self.fallback_nodes_accepted / self.fallback_nodes_total) * 100.0, 1)
        return 0.0


def compute_goal_catalog_closure(
    goal_cat: dict[str, Any],
    tasks: list[dict[str, Any]],
    tasks_by_id: dict[str, dict[str, Any]],
    tasks_by_issue_num: dict[int, Any],
) -> GoalClosureStats:
    """Compute the upstream DAG prerequisite closure of all non-baseline goal_catalog nodes.

    Strictly excludes `cancelled` tasks from both the closure and outside counts so progress
    reflects only real tasks needed to reach the project's acceptance gate.
    """
    non_cancelled: dict[str, dict[str, Any]] = {
        str(t.get("task_id") or "").strip(): t
        for t in tasks
        if str(t.get("task_id") or "").strip() and str(t.get("state") or "") != "cancelled"
    }

    seed_ids: set[str] = set()
    nodes_total = 0
    nodes_accepted = 0
    for grp in goal_cat.get("groups") or []:
        if not isinstance(grp, dict):
            continue
        for node in grp.get("nodes") or []:
            if not isinstance(node, dict) or node.get("kind") == "baseline":
                continue
            nodes_total += 1
            if node.get("accepted"):
                nodes_accepted += 1
            bindings = resolve_catalog_item_bindings(
                node.get("issues"),
                node.get("tasks"),
                tasks_by_id,
                tasks_by_issue_num,
            )
            for _key, bt in bindings:
                if bt is None:
                    continue
                bt_tid = str(bt.get("task_id") or "").strip()
                if bt_tid in non_cancelled:
                    seed_ids.add(bt_tid)

    # Supplement task-level goal_alignment links if catalog node lists are sparse.
    for tid, t in non_cancelled.items():
        al = (t.get("context") or {}).get("goal_alignment")
        if not isinstance(al, dict):
            continue
        if al.get("all_bound_ids") or al.get("unaccepted_items") or str(al.get("track") or "").lower() == "goal":
            seed_ids.add(tid)

    # Cycle-safe upstream BFS along depends_on edges (non-cancelled only).
    closure_ids: set[str] = set(seed_ids)
    queue: deque[str] = deque(seed_ids)
    while queue:
        cur = queue.popleft()
        cur_task = non_cancelled.get(cur)
        if cur_task is None:
            continue
        for raw_dep in cur_task.get("depends_on") or ():
            dep = str(raw_dep or "").strip()
            if dep and dep in non_cancelled and dep not in closure_ids:
                closure_ids.add(dep)
                queue.append(dep)

    done = awaiting = active = ready = pending = blocked_esc = 0
    for tid in closure_ids:
        st = str(non_cancelled[tid].get("state") or "")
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
            blocked_esc += 1

    outside_total = 0
    outside_open = 0
    for tid, t in non_cancelled.items():
        if tid in closure_ids:
            continue
        outside_total += 1
        if str(t.get("state") or "") != "done":
            outside_open += 1

    return GoalClosureStats(
        total=len(closure_ids),
        done=done,
        awaiting=awaiting,
        active=active,
        ready=ready,
        pending=pending,
        blocked_esc=blocked_esc,
        outside_open=outside_open,
        outside_total=outside_total,
        seed_count=len(seed_ids),
        fallback_nodes_accepted=nodes_accepted,
        fallback_nodes_total=nodes_total,
    )


def render_no_goal_inventory_panel(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]],
) -> tuple[str, str, str]:
    """Render a goal-free task inventory card without a misleading `%` progress bar.

    Returns `(panel_html, sidebar_progress_sub, sidebar_progress_title)`.
    """
    done = awaiting = active = ready = pending = blocked_esc = cancelled = 0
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
            blocked_esc += 1
        elif st == "cancelled":
            cancelled += 1

    open_cnt = awaiting + active + ready + pending + blocked_esc

    status_chips: list[str] = []
    if open_cnt == 0:
        status_chips.append('<span class="inv-pill inv-pill-ok">当前无在途任务</span>')
    else:
        for cnt, cls, lbl in (
            (blocked_esc, "inv-pill-esc", "阻塞/决策"),
            (awaiting, "inv-pill-awaiting", "待验收"),
            (active, "inv-pill-active", "进行中"),
            (ready, "inv-pill-ready", "待开发"),
            (pending, "inv-pill-muted", "等待依赖"),
        ):
            if cnt > 0:
                status_chips.append(f'<span class="inv-pill {cls}">{lbl} <b>{cnt}</b></span>')

    cancelled_html = (
        f'<span class="inv-cancelled-note">另有 {cancelled} 项已取消（不计入统计）</span>'
        if cancelled > 0
        else ""
    )

    panel_html = f"""
    <section class="card progress-panel progress-panel-no-goal" aria-label="目标进度">
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h1 class="panel-title">目标进度</h1>
          <span class="badge st-pending">未设定目标</span>
        </div>
        <div class="panel-head-actions">
          <button type="button" class="btn btn-primary btn-xs js-open-milestone-modal" data-project="{_esc(active_pid)}">+ 设定目标</button>
        </div>
      </div>
      <div class="no-goal-inventory">
        <div class="no-goal-pills">{"".join(status_chips)}</div>
        <div class="no-goal-delivered">
          <span class="inv-delivered-stat">累计已完成 <b>{done}</b> 项</span>
          {cancelled_html}
        </div>
      </div>
      <p class="no-goal-hint">进度条仅伴随明确目标（如里程碑或上线门禁）及其 DAG 前置依赖自动计算。选定终局锚点任务后，系统将自动追踪目标达成进度。</p>
    </section>"""

    sidebar_sub = f"{open_cnt} 在途" if open_cnt > 0 else "未设目标"
    cancel_tip = f"（另有 {cancelled} 项已取消）" if cancelled > 0 else ""
    sidebar_title = f"尚未设定目标 · 当前在途 {open_cnt} 项 · 累计已完成 {done} 项{cancel_tip}"
    return panel_html, sidebar_sub, sidebar_title


def _extract_highlight_label(task: dict[str, Any]) -> str:
    ctx = task.get("context") or {}
    for raw_lbl in list(task.get("labels") or ()) + list(ctx.get("labels") or ()):
        if not isinstance(raw_lbl, str):
            continue
        s = raw_lbl.strip()
        cf = s.casefold()
        if cf == "dag:highlight":
            return "关键节点"
        if cf.startswith("dag:highlight:"):
            return s[len("dag:highlight:") :].strip() or "关键节点"
    return ""


def build_milestone_anchor_candidates(
    tasks: list[dict[str, Any]],
    dep_graph: dict[str, dict[str, list[str]]] | None = None,
) -> list[dict[str, Any]]:
    """Build a secret-free, UI-ready list of non-cancelled candidate anchor tasks with DAG edges."""
    non_cancelled = [t for t in tasks if str(t.get("state") or "") != "cancelled"]
    valid_ids = {str(t.get("task_id") or "").strip() for t in non_cancelled if str(t.get("task_id") or "").strip()}
    graph = dep_graph if isinstance(dep_graph, dict) else build_dependency_graph(non_cancelled)
    depends_on_map = graph.get("depends_on") or {}
    blocks_map = graph.get("blocks") or {}

    task_items: list[dict[str, Any]] = []
    for t in non_cancelled:
        tid = str(t.get("task_id") or "").strip()
        if not tid:
            continue
        ctx = t.get("context") or {}
        prio_lbl, _ = _priority_badge(int(t.get("priority", 100)))
        title = _clean_display_title(
            str(t.get("title") or tid),
            issue_number=ctx.get("issue_number"),
            priority_label=prio_lbl,
        )
        if len(title) > 84:
            title = title[:83].rstrip() + "…"
        deps = [d for d in (depends_on_map.get(tid) or ()) if d in valid_ids]
        active_blocks = [b for b in (blocks_map.get(tid) or ()) if b in valid_ids]
        hl = _extract_highlight_label(t)
        is_sink = bool(deps) and not active_blocks
        task_items.append(
            {
                "id": tid,
                "disp": _local_short_id(t) or tid,
                "title": title,
                "state": str(t.get("state") or ""),
                "deps": deps,
                "hl": hl,
                "sink": is_sink,
            }
        )

    task_items.sort(
        key=lambda x: (
            0 if x["hl"] else 1,
            0 if (x["sink"] and x["state"] != "done") else (1 if x["state"] != "done" else (2 if x["sink"] else 3)),
            x["id"],
        )
    )
    return task_items


def render_milestone_editor_modal(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]] = (),  # type: ignore[assignment]
    dep_graph: dict[str, dict[str, list[str]]] | None = None,
    milestone_views_cfg: Any = None,
    candidates: list[dict[str, Any]] | None = None,
) -> str:
    """Render the strict-CSP `<dialog id="dlg-milestones">` Milestone/Goal editor modal."""
    task_items = (
        list(candidates)
        if isinstance(candidates, list)
        else build_milestone_anchor_candidates(list(tasks), dep_graph=dep_graph)
    )

    views_cfg = [v.to_dict() for v in parse_milestone_views({"milestone_views": milestone_views_cfg})]
    seed_json = json.dumps(
        {"project_id": active_pid, "views": views_cfg, "tasks": task_items},
        ensure_ascii=False,
        separators=(",", ":"),
    )

    return f"""
<dialog class="modal ms-modal" id="dlg-milestones" aria-labelledby="dlg-milestones-title">
  <div class="modal-body ms-modal-body">
    <div class="ms-modal-head">
      <div>
        <h2 id="dlg-milestones-title">管理里程碑目标</h2>
        <p class="muted ms-modal-sub">为项目定义明确目标并勾选终局锚点任务，系统自动沿 DAG 前置依赖计算完成进度（不含已取消任务）。</p>
      </div>
      <button type="button" class="icon-btn js-close-dialog" aria-label="关闭目标编辑器" title="关闭">✕</button>
    </div>

    <textarea class="hidden" id="milestone-editor-seed" readonly>{_esc(seed_json)}</textarea>

    <div class="ms-editor-grid">
      <div class="ms-list-pane">
        <div class="ms-pane-head">
          <span class="ms-pane-title">已定义目标</span>
          <button type="button" class="btn btn-subtle btn-xs" id="ms-add-new">+ 新增目标</button>
        </div>
        <div class="ms-list" id="ms-list"></div>
      </div>

      <form class="ms-form-pane" id="form-milestone-edit">
        <div class="ms-form-row">
          <label class="field">
            <span>目标名称 *</span>
            <input type="text" id="ms-name" class="text-input" placeholder="例如：v1.0 发布 或 生产准入" required>
          </label>
          <label class="field">
            <span>目标标识（可选）</span>
            <input type="text" id="ms-id" class="text-input" placeholder="自动按名称生成，如 release-v1">
          </label>
        </div>
        <label class="field">
          <span>目标说明（可选）</span>
          <input type="text" id="ms-desc" class="text-input" placeholder="一句话描述达成此目标的验收范围">
        </label>

        <div class="ms-anchor-section">
          <div class="ms-anchor-head">
            <span>终局锚点任务（自动向上追踪全部前置依赖）</span>
            <span class="muted" id="ms-anchor-count">已选 0 项</span>
          </div>
          <div class="ms-anchor-chips" id="ms-anchor-selected"></div>
          <input type="search" id="ms-anchor-search" class="text-input" placeholder="搜索任务 ID 或标题，勾选作为目标终局锚点…">
          <div class="ms-anchor-list" id="ms-anchor-candidates" role="listbox" aria-label="可选锚点任务"></div>
        </div>

        <div class="ms-closure-preview" id="ms-closure-preview" role="status">
          勾选至少一个锚点任务（或配置标签范围）后，将在此实时预览覆盖的前置任务数与完成率。
        </div>

        <details class="ms-advanced">
          <summary>高级选项（默认目标与补充标签范围）</summary>
          <div class="ms-advanced-body">
            <label class="field field-checkbox">
              <input type="checkbox" id="ms-is-default">
              <span>设为项目默认目标</span>
            </label>
            <label class="field">
              <span>补充包含标签（逗号分隔，可选）</span>
              <input type="text" id="ms-inc-labels" class="text-input" placeholder="例如：release:v1, milestone:ga">
            </label>
            <label class="field">
              <span>排除标签（逗号分隔，仅作用于标签匹配，不排除锚点前置依赖）</span>
              <input type="text" id="ms-exc-labels" class="text-input" placeholder="例如：roadmap, chore">
            </label>
          </div>
        </details>

        <div class="ms-form-actions">
          <button type="submit" class="btn btn-ghost btn-sm" id="ms-commit-item">更新到目标列表</button>
          <button type="button" class="btn btn-subtle btn-sm" id="ms-reset-item">清空当前表单</button>
        </div>
      </form>
    </div>

    <div class="ms-toml-box hidden" id="ms-toml-box">
      <div class="ms-toml-head">
        <span>此项目由仓库 <code>project.toml</code> 托管，请复制以下配置合并到目标分支：</span>
        <button type="button" class="btn btn-ghost btn-xs" id="ms-copy-toml">复制 TOML</button>
      </div>
      <textarea id="ms-toml-text" class="text-input" rows="5" readonly></textarea>
    </div>

    <p class="ms-status-line" id="ms-status" role="status" aria-live="polite"></p>
    <div class="actions-row ms-modal-foot">
      <button type="button" class="btn btn-ghost js-close-dialog">关闭</button>
      <button type="button" class="btn btn-primary" id="ms-save-all">保存并应用目标</button>
    </div>
  </div>
</dialog>"""


def render_milestone_health_summary(diagnostics: dict[str, Any] | None) -> str:
    """Render a concise, read-only health summary aligned with `diagnostics.summary`."""
    if not isinstance(diagnostics, dict):
        return ""
    summary = diagnostics.get("summary")
    if not isinstance(summary, dict) or "healthy" not in summary:
        return ""

    healthy = bool(summary.get("healthy", True))
    health_status = str(summary.get("health_status") or ("healthy" if healthy else "unhealthy"))
    missing_anchors = int(summary.get("missing_anchor_count", 0))
    high_refs = int(summary.get("high_missing_link_count", 0))
    review_refs = int(summary.get("review_missing_link_count", 0))
    trace_refs = int(summary.get("trace_missing_link_count", 0))
    omitted = int(summary.get("omitted_task_count", 0))
    other_ms = int(summary.get("assigned_other_milestone_count", 0))
    broken_hard = int(summary.get("broken_hard_count", 0))
    hard_cycles = int(summary.get("hard_cycle_count", 0))

    details: list[str] = []
    if not healthy:
        if missing_anchors > 0:
            details.append(f"缺失锚点 {missing_anchors}")
        if broken_hard > 0:
            details.append(f"硬边异常 {broken_hard}")
        if hard_cycles > 0:
            details.append(f"循环依赖 {hard_cycles}")
        if high_refs > 0:
            details.append(f"疑似漏前置 {high_refs}")
        label = "依赖图告警：" + "、".join(details) if details else "依赖图告警"
        cls = "milestone-health is-unhealthy"
        status_attr = "unhealthy"
    elif health_status == "attention":
        if review_refs > 0:
            details.append(f"待复查引用 {review_refs}")
        if omitted > 0:
            details.append(f"未绑定任务 {omitted}")
        label = "依赖图待复查：" + "、".join(details) if details else "依赖图待复查"
        cls = "milestone-health is-attention"
        status_attr = "attention"
    else:
        label = "依赖图健康"
        cls = "milestone-health is-healthy"
        status_attr = "healthy"

    tip_parts: list[str] = []
    if trace_refs > 0:
        tip_parts.append(f"可追溯背景/下游/可选引用 {trace_refs} 条")
    if other_ms > 0:
        tip_parts.append(f"已归属其他里程碑 {other_ms} 项")
    tip_attr = f' title="{_esc("；".join(tip_parts))}"' if tip_parts else ""
    return f'<span class="{cls}" data-health-status="{status_attr}"{tip_attr}>{_esc(label)}</span>'
