"""Prompt templates and modal renderer for parallel Worker & closed-loop Goal execution."""

from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any

from .common import _clean_display_title, _esc, _priority_badge, _truncate_text

_HIGHLIGHT_TAG = "dag:highlight"
_HIGHLIGHT_PREFIX = "dag:highlight:"


def _extract_highlight_info(task: dict[str, Any]) -> tuple[bool, str]:
    """Return `(is_highlighted, badge_label)` from task labels (`dag:highlight` / `dag:highlight:<label>`)."""
    ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
    raw_labels = list(task.get("labels") or ()) + list(ctx.get("labels") or ())
    matched = False
    badge = ""
    for raw in raw_labels:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        cf = s.casefold()
        if cf == _HIGHLIGHT_TAG:
            matched = True
        elif cf.startswith(_HIGHLIGHT_PREFIX):
            matched = True
            suffix = s[len(_HIGHLIGHT_PREFIX) :].strip()
            if suffix and not badge:
                badge = suffix
    return matched, badge


def _format_anchor_preview(anchors: Sequence[str], *, limit: int = 3) -> str:
    clean = [str(a).strip() for a in anchors if str(a).strip()]
    if not clean:
        return ""
    if len(clean) <= limit:
        return ", ".join(clean)
    return f"{', '.join(clean[:limit])} +{len(clean) - limit}"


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
    """Build a concise, copy-paste-ready DCP execution prompt (default parallel `--limit 4`)."""
    pid = str(active_pid or "").strip()
    branch = str(default_branch or "main").strip() or "main"
    dmode = str(delivery_mode or "local_main").strip().lower()
    tid = str(task_id or "").strip()
    target_id = tid or "<TASK_ID>"

    if tid:
        intro = f"你是 `{pid}` 项目的执行 Worker。按契约完成指定任务 `{tid}` 后汇报结果并退出："
        step1_head = f"1. 读契约与认领 `{tid}`"
        queue_lines = (
            f"   - 在独立 worktree 认领（已配 `DCP_HARNESS` 可省 `--harness`）：\n"
            f"     `dcp task claim --project {pid} --id {tid} --worktree --harness <HARNESS>`\n"
        )
    else:
        intro = f"你是 `{pid}` 项目的并行执行 Worker。按契约完成最多 4 项无冲突任务后汇总结果并退出："
        step1_head = "1. 读契约与并行领单"
        queue_lines = (
            f"   - 获取待执行队列：`dcp task next --project {pid} --limit 4`（为空直接说明并退出）。\n"
            f"   - 存在多项 `owned_paths` 互不重叠的就绪任务时，并行派发子代理/Worker 各自在独立 worktree 认领执行；单代理环境则逐项串行：\n"
            f"     `dcp task claim --project {pid} --id <TASK_ID> --worktree --harness <HARNESS>`\n"
        )

    compound_line = (
        "\n   - 上下文含 `compound_lessons` 时，动手前核对 `mechanism`/`check` 并在提交前逐条落实。"
        if has_compound
        else ""
    )
    catalog_line = (
        "\n   - 严禁在特性提交中修改目标验收目录（目录治理变更须单独通过 `--catalog-governance-reason` 提交）。"
        if has_goal_catalog
        else ""
    )
    preland_line = (
        "\n   - 若合入前预审返回返工意见，先在同分支修复、复测后再执行 `dcp land --wait`。"
        if has_pre_land_review
        else ""
    )
    if dmode == "github_pr":
        land_line = (
            f"   - 推送分支并创建/更新 PR 后，在任务 worktree 内执行："
            f"`dcp land --project {pid} --pr <PR_NUMBER> --task {target_id} --commit HEAD --wait`"
        )
    else:
        land_line = (
            f"   - 在任务 worktree 内执行：`dcp land --project {pid} --task {target_id} --commit HEAD --wait`"
            f"（远端权威库先推送至分支或 `refs/staging/{target_id}`）。"
        )

    return (
        f"{intro}\n\n"
        f"{step1_head}\n"
        f"   - 先执行 `dcp guide --project {pid}` 确认验证、合入与治理规则。\n"
        f"{queue_lines}"
        f"   - 进入 `cd <worktree_path>` 后读取任务上下文（严禁在主检出目录改代码）：\n"
        f"     `dcp task context --project {pid} --id {target_id}`\n\n"
        f"2. 按契约实现与本地自测\n"
        f"   - 仅在 `owned_paths` 内改动，确保真实接入运行时入口并逐条满足验收标准（AC）。"
        f"{compound_line}{catalog_line}\n"
        f"   - 在任务 worktree 内通过针对性自测再提交 commit（严禁直接推送 `{branch}`）。\n\n"
        f"3. 交付合入与确认回执\n"
        f"{land_line}\n"
        f"   - 确认 `operation.state == \"succeeded\"` 且任务流转为 `done` 或 `awaiting_acceptance`。{preland_line}\n\n"
        f"4. 遇阻规范上报（禁止猜测需求或越界修改）\n"
        f"   - 歧义/方案取舍/重试仍失败：`dcp task escalate --project {pid} --id {target_id} --reason \"<原因>\" --question \"<问题>\"`。\n"
        f"   - 外部前置未就绪：`dcp task block --project {pid} --id {target_id} --reason \"<阻塞与恢复条件>\"` 挂起并释放路径锁。"
    )


def build_goal_prompt(
    active_pid: str,
    *,
    goal_name: str = "",
    anchor_task_ids: Sequence[str] = (),
    goal_description: str = "",
    include_labels: Sequence[str] = (),
    default_branch: str = "main",
    delivery_mode: str = "local_main",
    has_compound: bool = False,
    has_goal_catalog: bool = False,
    has_pre_land_review: bool = False,
) -> str:
    """Build a 5-part Closed-Loop Control-Theory Goal Prompt with Multi-Agent parallelism."""
    pid = str(active_pid or "").strip()
    branch = str(default_branch or "main").strip() or "main"
    dmode = str(delivery_mode or "local_main").strip().lower()
    gname = str(goal_name or "").strip()
    gdesc = str(goal_description or "").strip()
    anchors = [str(a).strip() for a in (anchor_task_ids or ()) if str(a).strip()]
    labels = [str(lbl).strip() for lbl in (include_labels or ()) if str(lbl).strip()]

    if anchors:
        target_ids = ", ".join(anchors)
        goal_subject = f"里程碑「{gname}」（锚点：`{target_ids}`）" if gname else f"目标锚点任务 `{target_ids}`"
        target_ref = f"目标锚点 `{target_ids}`"
    elif labels:
        label_str = ", ".join(labels)
        goal_subject = f"里程碑「{gname}」（标签范围：`{label_str}`）" if gname else f"标签范围 `{label_str}`"
        target_ref = f"目标范围（标签 `{label_str}`）"
    else:
        target_ids = "<TARGET_TASK_ID>"
        goal_subject = f"里程碑「{gname}」（锚点：`{target_ids}`）" if gname else f"目标锚点任务 `{target_ids}`"
        target_ref = f"目标锚点 `{target_ids}`"

    desc_line = f"\n- 目标范围说明：{gdesc}" if gdesc else ""
    if dmode == "github_pr":
        land_cmd = f"dcp land --project {pid} --pr <PR_NUMBER> --task <TASK_ID> --commit HEAD --wait"
    else:
        land_cmd = f"dcp land --project {pid} --task <TASK_ID> --commit HEAD --wait"

    compound_line = (
        "\n- 知识沉淀：上下文含 `compound_lessons` 时，实施前核对 `mechanism`/`check` 并在提交前落实。"
        if has_compound
        else ""
    )
    catalog_line = (
        "\n- 目录治理：严禁在特性提交中修改目标验收目录（目录治理变更须单独通过 `--catalog-governance-reason` 提交）。"
        if has_goal_catalog
        else ""
    )
    preland_line = (
        "\n- 预审返工：若合入前预审返回返工意见，先在同分支修复复测再重新执行 `dcp land --wait`。"
        if has_pre_land_review
        else ""
    )

    return (
        f"你是 `{pid}` 项目的目标闭环协调者（Autonomous Goal Controller）。按闭环控制原则自主调度多代理并行推进，直到目标终态经权威验证达成，严禁中途空等或以“已合并”替代“已完成”。\n\n"
        f"## 1. Goal（期望终态 / Reference State）\n"
        f"- 项目：`{pid}` · 目标：{goal_subject}{desc_line}\n"
        f"- 期望终态：{target_ref} 及其全部直接与传递 DAG 前置依赖均达到经验证的 `done`（含必需的验收证据与签收），而非仅代码合并或停留于 `awaiting_acceptance`。\n\n"
        f"## 2. Evaluation（闭环观测 / Feedback）\n"
        f"- 启动、上下文恢复、任务合入或任意状态变更后，必须从 DCP 重新观测权威状态，禁止凭记忆假设：\n"
        f"  - `dcp task progress --project {pid}`\n"
        f"  - `dcp task next --project {pid} --limit 4`\n"
        f"  - `dcp status --project {pid}`\n"
        f"- 接管疑似陈旧认领或重排队前，先核查原会话活性、未推送提交及在途操作（`dcp status --project {pid} --operation <OP_ID>`），避免抢单或覆盖未合入进展。\n\n"
        f"## 3. Controller（调度与 Multi-Agent 并行执行）\n"
        f"- 优先解除通往 {target_ref} 关键路径上的前置依赖与高扇出阻塞点。\n"
        f"- 只要存在多项 `owned_paths` 互不重叠的就绪任务，并行扇出 2–4 个子代理/Worker（各自在独立 `--worktree` 执行 `dcp task claim --project {pid} --id <TASK_ID> --worktree` 并 `cd <worktree_path>`），遵守共享资源锁（`dcp res`）与执行配额。\n"
        f"- 每次通过 `{land_cmd}` 合入后，持续追踪直至验证与独立验收全部流转为 `done`；若出现打回或失败立即归因修复，形成闭环。\n\n"
        f"## 4. Constraints（运行约束）\n"
        f"- 严格遵循 `dcp guide --project {pid}` 与仓库 `AGENTS.md`；仅在隔离 worktree 的 `owned_paths` 内改动，严禁直接推送受保护分支 `{branch}`。"
        f"{compound_line}{catalog_line}{preland_line}\n"
        f"- 遇需求歧义、方案取舍或人工签收门禁，尽早通过 `dcp task escalate --project {pid} --id <TASK_ID> --reason \"<原因>\" --question \"<问题>\"` 上报（附证据、所需动作与恢复点），同时继续推进其他无阻塞并行任务。\n\n"
        f"## 5. Termination（终止条件）\n"
        f"仅在以下任一可验证条件满足时停止并输出终态报告：\n"
        f"- (a) {target_ref} 及其 DAG 前置闭包全部验证为 `done`，证据与签收齐全；\n"
        f"- (b) 其余所有未完成任务均为已确认的纯人工门禁/决策（均已带证据、所需动作与恢复点完成 `escalate`），且零可并行推进任务剩余；\n"
        f"- (c) 触发显式停止指令或预算上限，并给出有证据支撑的负向报告。\n"
        f"只要仍有在途验证/验收运行中，或队列中存在可并行就绪任务，禁止提前停止。"
    )


def collect_goal_prompt_targets(
    tasks: Sequence[dict[str, Any]],
    milestone_views_data: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Extract secret-free Goal Prompt targets from `milestone_views` and `dag:highlight*` tasks."""
    targets: list[dict[str, Any]] = []
    covered_anchor_ids: set[str] = set()
    used_target_ids: set[str] = set()

    raw_views = milestone_views_data.get("views") if isinstance(milestone_views_data, dict) else None
    if isinstance(raw_views, list):
        ordered_views = sorted(
            [v for v in raw_views if isinstance(v, dict)],
            key=lambda v: (0 if v.get("default") else 1),
        )
        for idx, view in enumerate(ordered_views, start=1):
            vid = str(view.get("id") or f"milestone-{idx}").strip()
            name = str(view.get("name") or vid).strip()
            desc = str(view.get("description") or "").strip()
            anchors = [
                str(a).strip()
                for a in (view.get("anchor_tasks") or ())
                if isinstance(a, str) and str(a).strip()
            ]
            include_labels = [
                str(lbl).strip()
                for lbl in (view.get("include_labels") or ())
                if isinstance(lbl, str) and str(lbl).strip()
            ]
            if not anchors and not include_labels:
                continue
            covered_anchor_ids.update(anchors)
            target_id = f"milestone:{vid}"
            if target_id in used_target_ids:
                target_id = f"{target_id}:{idx}"
            used_target_ids.add(target_id)
            if anchors:
                suffix = _format_anchor_preview(anchors)
                option_label = f"{name} ({suffix})"
            else:
                option_label = f"{name} ({', '.join(include_labels[:2])})"
            targets.append(
                {
                    "id": target_id,
                    "kind": "milestone",
                    "name": name,
                    "description": desc,
                    "anchor_task_ids": anchors,
                    "include_labels": include_labels,
                    "option_label": option_label,
                    "is_default": bool(view.get("default")),
                }
            )

    highlighted_entries: list[tuple[int, str, dict[str, Any]]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        state = str(task.get("state") or "").strip().lower()
        if state == "cancelled":
            continue
        tid = str(task.get("task_id") or "").strip()
        if not tid or tid in covered_anchor_ids:
            continue
        matched, badge = _extract_highlight_info(task)
        if not matched:
            continue
        ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
        try:
            prio = int(task.get("priority", 100))
        except (TypeError, ValueError):
            prio = 100
        prio_lbl, _ = _priority_badge(prio)
        clean_title = _clean_display_title(
            str(task.get("title") or tid),
            issue_number=ctx.get("issue_number"),
            priority_label=prio_lbl,
        )
        short_title = _truncate_text(clean_title, 56)
        goal_name = f"{badge} · {short_title}" if badge else short_title
        option_label = f"{tid} · {badge} — {short_title}" if badge else f"{tid} · {short_title}"
        desc = clean_title if clean_title and clean_title != short_title else ""
        target_id = f"highlight:{tid}"
        if target_id in used_target_ids:
            continue
        used_target_ids.add(target_id)
        done_rank = 1 if state == "done" else 0
        highlighted_entries.append(
            (
                done_rank,
                tid,
                {
                    "id": target_id,
                    "kind": "highlight",
                    "name": goal_name,
                    "description": desc,
                    "anchor_task_ids": [tid],
                    "include_labels": [],
                    "option_label": option_label,
                    "is_default": False,
                },
            )
        )

    highlighted_entries.sort(key=lambda item: (item[0], item[1]))
    for _, _, entry in highlighted_entries:
        targets.append(entry)

    return targets


def render_worker_prompt_modal(
    *,
    active_pid: str,
    worker_prompt_template: str = "",
    targeted_worker_prompt_template: str = "",
    goal_prompt_targets: Sequence[dict[str, Any]] | None = None,
    prompt_kw: dict[str, Any] | None = None,
) -> str:
    """Render the strict-CSP dual-mode `<dialog id="dlg-worker-prompt">` modal."""
    pkw = dict(prompt_kw or {})
    auto_tpl = worker_prompt_template or build_worker_prompt(active_pid, **pkw)
    if targeted_worker_prompt_template:
        targeted_tpl = targeted_worker_prompt_template
    elif prompt_kw is not None or not worker_prompt_template:
        targeted_tpl = build_worker_prompt(active_pid, task_id="__TASK_ID__", **pkw)
    else:
        targeted_tpl = auto_tpl

    targets_in = [dict(t) for t in (goal_prompt_targets or ()) if isinstance(t, dict)]
    rendered_targets: list[dict[str, Any]] = []
    goal_options: list[str] = []
    for t in targets_in:
        tid = str(t.get("id") or "").strip()
        if not tid:
            continue
        name = str(t.get("name") or tid).strip()
        desc = str(t.get("description") or "").strip()
        anchors = [str(a).strip() for a in (t.get("anchor_task_ids") or ()) if str(a).strip()]
        inc_labels = [str(lbl).strip() for lbl in (t.get("include_labels") or ()) if str(lbl).strip()]
        opt_label = str(t.get("option_label") or (f"{name} ({_format_anchor_preview(anchors)})" if anchors else name))
        kind = str(t.get("kind") or "milestone")
        prompt_text = build_goal_prompt(
            active_pid,
            goal_name=name,
            anchor_task_ids=anchors,
            goal_description=desc,
            include_labels=inc_labels,
            **pkw,
        )
        rendered_targets.append(
            {
                "id": tid,
                "kind": kind,
                "name": name,
                "label": opt_label,
                "description": desc,
                "anchor_task_ids": anchors,
                "prompt": prompt_text,
            }
        )
        prefix = "里程碑 · " if kind == "milestone" else "高亮锚点 · "
        goal_options.append(f'<option value="{_esc(tid)}">{_esc(prefix + opt_label)}</option>')

    custom_label = "自定义目标任务 ID…" if rendered_targets else "自定义目标任务 ID（项目暂未配置里程碑目标）"
    goal_options.append(f'<option value="__custom__">{_esc(custom_label)}</option>')

    goal_custom_template = build_goal_prompt(active_pid, anchor_task_ids=("__TARGET_ID__",), **pkw)
    default_goal_id = rendered_targets[0]["id"] if rendered_targets else "__custom__"
    goal_badge = f'<span class="prompt-mode-badge">{len(rendered_targets)}</span>' if rendered_targets else ""

    config_payload = {
        "project_id": active_pid,
        "default_mode": "worker",
        "worker": {
            "auto": auto_tpl,
            "targeted": targeted_tpl,
        },
        "goal": {
            "default_target_id": default_goal_id,
            "custom_template": goal_custom_template,
            "targets": rendered_targets,
        },
    }
    config_json = json.dumps(config_payload, ensure_ascii=False, separators=(",", ":"))

    return f"""
  <dialog id="dlg-worker-prompt" class="modal prompt-modal" aria-labelledby="worker-prompt-heading" data-prompt-mode="worker">
    <div class="modal-body prompt-modal-body">
      <div class="modal-head">
        <h2 id="worker-prompt-heading">任务执行指令</h2>
        <button type="button" class="btn btn-ghost btn-sm js-close-dialog">关闭</button>
      </div>
      <div class="prompt-mode-switch" role="tablist" aria-label="指令模式">
        <button type="button" class="prompt-mode-tab is-active" id="prompt-tab-worker" role="tab" aria-selected="true" aria-controls="prompt-panel-worker" data-prompt-mode="worker">常规并行 Worker</button>
        <button type="button" class="prompt-mode-tab" id="prompt-tab-goal" role="tab" aria-selected="false" aria-controls="prompt-panel-goal" data-prompt-mode="goal">目标闭环 Goal Prompt{goal_badge}</button>
      </div>
      <textarea class="hidden" id="worker-prompt-config" readonly>{_esc(config_json)}</textarea>
      <div class="prompt-mode-panel" id="prompt-panel-worker" role="tabpanel" aria-labelledby="prompt-tab-worker">
        <p class="muted prompt-mode-desc">新开会话直接粘贴，自动领取最多 4 项无冲突任务并行执行，或指定单号按契约交付：</p>
        <label class="worker-prompt-toolbar">
          <span>指定任务 ID（可选）</span>
          <input type="text" id="worker-prompt-task-id" class="text-input" placeholder="留空自动领单（--limit 4），例如 CORE-12" autocomplete="off">
        </label>
      </div>
      <div class="prompt-mode-panel hidden" id="prompt-panel-goal" role="tabpanel" aria-labelledby="prompt-tab-goal">
        <p class="muted prompt-mode-desc">闭环控制模式：以里程碑或目标锚点为期望终态，持续观测 DCP 并扇出 2–4 个子代理并行推进直至全部验证 <code>done</code>：</p>
        <div class="goal-prompt-controls">
          <label class="worker-prompt-toolbar">
            <span>选择目标</span>
            <select id="worker-prompt-goal-select" class="select-input">{"".join(goal_options)}</select>
          </label>
          <label class="worker-prompt-toolbar">
            <span>自定义目标 ID</span>
            <input type="text" id="worker-prompt-goal-task-id" class="text-input" placeholder="可选：直接输入目标任务 ID（多个用逗号分隔），例如 REL-9" autocomplete="off">
          </label>
          <p class="prompt-goal-meta hidden" id="worker-prompt-goal-meta"></p>
        </div>
      </div>
      <pre class="code-box worker-prompt-box" id="worker-prompt-text" data-auto-template="{_esc(auto_tpl)}" data-targeted-template="{_esc(targeted_tpl)}">{_esc(auto_tpl)}</pre>
      <div class="actions-row">
        <button type="button" class="btn btn-primary" id="btn-copy-prompt">复制提示词</button>
        <button type="button" class="btn btn-ghost js-close-dialog">关闭</button>
      </div>
    </div>
  </dialog>"""
