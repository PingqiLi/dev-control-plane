"""Prompt templates and modal renderer for parallel Worker & closed-loop Goal execution."""

from __future__ import annotations

from collections.abc import Sequence
import json
import shlex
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


def _path_instruction(capabilities):
    from ...core.tasks.path_guidance import path_instruction

    caps = capabilities or {}
    # The deployed renderer may differ from Core. Prefer the live server's
    # instruction, with the same resolver for older envelopes and local use.
    return caps.get("instruction") or path_instruction(caps)


def _recovery_instruction(pid):
    return (
        f"查看 `dcp status --project {pid} --operation <OP_ID>`。等待超时或排队时跟踪原操作，勿重复提交。"
        "结果未明（`uncertain`）先核实外部效果，再按原回执处理。\n"
        "   - 主干推进后先看自动复查结果。遇到并行合并冲突或组合验证失败时，先读取回执或任务上下文中附带的对端任务契约"
        "（`conflict_context` / `delivery_conflict`），在原工作树结合双方规约整合改动、复测后提交新版本；若双方规约存在真实矛盾，带双方契约发起 `escalate`。"
        "可复现的返工按问题清单修复，复测后提交新版本。\n"
        "   - 基础设施故障先排查，恢复后按预算重试。相同错误且无新证据时停止重试，记录恢复点，继续其他可做任务。"
        "仅需求矛盾、缺少授权或必须人工签收时请求决策。已有仲裁沿用原决策单。"
    )


def _read_only_prompt(pid, capabilities, task_id=""):
    target = (f"dcp task context --project {pid} --id {task_id}" if task_id
              else f"dcp task next --project {pid} --limit 4")
    return (_path_instruction(capabilities) +
            f"请执行 `dcp guide --project {pid}` 和 `{target}`，核查目标和验收依据，报告发现及缺失的证据。")


def build_worker_prompt(
    active_pid: str,
    *,
    default_branch: str = "main",
    delivery_mode: str = "local_main",
    has_compound: bool = False,
    has_goal_catalog: bool = False,
    has_pre_land_review: bool = False,
    path_capabilities: dict | None = None,
    task_id: str | None = None,
) -> str:
    """Build a concise, copy-paste-ready DCP execution prompt (default parallel `--limit 4`)."""
    pid = str(active_pid or "").strip()
    branch = str(default_branch or "main").strip() or "main"
    dmode = str(delivery_mode or "local_main").strip().lower()
    tid = str(task_id or "").strip()
    target_id = tid or "<TASK_ID>"
    if (path_capabilities or {}).get("mode") == "read_only":
        return _read_only_prompt(pid, path_capabilities, tid)

    if tid:
        intro = f"你是 `{pid}` 项目的执行 Worker。按契约完成指定任务 `{tid}` 后汇报结果并退出："
        step1_head = f"1. 读契约与认领 `{tid}`"
        queue_lines = (
            f"   - 在独立 worktree 认领（已配 `DCP_HARNESS` / `DCP_AUTHOR_MODEL` 可省对应参数）：\n"
            f"     `dcp task claim --project {pid} --id {tid} --worktree --harness <HARNESS> --author-model <MODEL>`\n"
        )
    else:
        intro = f"你是 `{pid}` 项目的并行执行 Worker。按契约完成最多 4 项就绪任务后汇总结果并退出："
        step1_head = "1. 读契约与并行领单"
        queue_lines = (
            f"   - 获取待执行队列：`dcp task next --project {pid} --limit 4`（为空直接说明并退出；DAG 中 Gate 上游前置任务会自动继承高优先级，彼此无依赖的顶层 `ready` 任务可直接并行）。\n"
            f"   - 队列中有多项无依赖顶层就绪任务时，并行派发子代理/Worker 各自在独立 worktree 认领执行（无需因文件可能重叠而串行等待或切碎任务）；单代理环境则逐项串行：\n"
            f"     `dcp task claim --project {pid} --id <TASK_ID> --worktree --harness <HARNESS> --author-model <MODEL>`\n"
        )

    compound_line = (
        "\n   - 动手前核对 `compound_lessons` 并扫一眼 `compound_mount.catalog`（相关卡直接读对应文档）；"
        "若审查打回返工，同单补齐回归测试，跨模块契约坑或 >=2 轮返工顺手更新/新增经验卡。"
        if has_compound
        else ""
    )
    catalog_line = (
        "\n   - 严禁在特性提交中修改目标验收目录（目录治理变更须单独通过 `--catalog-governance-reason` 提交）。"
        if has_goal_catalog
        else ""
    )
    preland_line = (
        "\n   - 合入前预审返回返工意见时，先核对当前认领和冻结问题。"
        if has_pre_land_review
        else ""
    )
    if dmode == "github_pr":
        land_line = (
            f"   - 推送分支并创建/更新 PR 后，在任务 worktree 内执行："
            f"`dcp land --project {pid} --pr <PR_NUMBER> --task {target_id} --commit HEAD --wait --claim-token <CLAIM_TOKEN>`"
        )
    else:
        land_line = (
            f"   - 在任务 worktree 内执行：`dcp land --project {pid} --task {target_id} --commit HEAD --wait --claim-token <CLAIM_TOKEN>`"
            f"（远端权威库需先 `git push <remote> HEAD:refs/staging/{target_id}`；本地已绑定 worktree 也可自动读取 `claim_token`）。"
        )

    return (
        f"{intro}\n\n"
        f"{step1_head}\n"
        f"   - 先执行 `dcp guide --project {pid}`。复制的提示可能过时，路径规则以实时指南和当前回执为准。\n"
        f"{queue_lines}"
        f"   - 进入 `cd <worktree_path>` 后读取任务上下文（严禁在主检出目录改代码）：\n"
        f"     `dcp task context --project {pid} --id {target_id}`\n\n"
        f"2. 按全局规约与业务契约实现并自测\n"
        f"   - {_path_instruction(path_capabilities)}核对 `global_conventions`、DAG 上下游契约（`upstream_dependencies` / `downstream_dependents`）、真实运行入口和验收标准（AC）。"
        f"{compound_line}{catalog_line}\n"
        f"   - 在任务 worktree 内通过针对性自测再提交 commit（严禁直接推送 `{branch}`）。\n\n"
        f"3. 交付合入与确认回执\n"
        f"   - 先按硬验收项复现失败并核对入口，检查候选差异：`dcp project explain --project {pid} --task {target_id} --base <BASE_SHA> --commit HEAD`，按变化补测。\n"
        f"{land_line}\n"
        f"   - 确认 `operation.state == \"succeeded\"` 且任务流转为 `done` 或 `awaiting_acceptance`。{preland_line}\n\n"
        f"4. 遇阻规范上报（禁止猜测需求或越界修改；操作已领取任务时必须携带本 Worker `task claim` 回执中的 `task.claim_token`，防止陈旧会话误伤其他 Worker 接管的任务）\n"
        f"   - {_recovery_instruction(pid)}\n"
        f"   - 需要新决策时执行 `dcp task escalate --project {pid} --id {target_id} --claim-token <CLAIM_TOKEN> --reason \"<原因>\" --question \"<问题>\" --option \"选项A::apply_guidance_and_requeue\"`。\n"
        f"   - 外部前置未就绪：`dcp task block --project {pid} --id {target_id} --claim-token <CLAIM_TOKEN> --reason \"<阻塞与恢复条件>\"` 挂起并释放当前认领。"
    )


def _format_goal_scope_clauses(
    *,
    milestone_id: str,
    anchors: Sequence[str],
    labels: Sequence[str],
    excludes: Sequence[str],
) -> list[str]:
    clauses: list[str] = []
    if milestone_id:
        clauses.append(f"里程碑 ID：`{milestone_id}`")
    if anchors:
        clauses.append(f"锚点：`{', '.join(anchors)}`")
    if labels:
        label_kind = "补充标签" if anchors else "标签范围"
        clauses.append(f"{label_kind}：`{', '.join(labels)}`")
    if excludes:
        clauses.append(f"排除标签：`{', '.join(excludes)}`")
    return clauses


def _goal_selection(pid, mid, anchors, labels, excludes):
    args = ["dcp", "task", "next", "--project", pid, "--limit", "4"]
    if mid:
        args.extend(("--milestone", mid))
    else:
        if anchors:
            value = "__TARGET_ARG__" if anchors == ["__TARGET_ID__"] else ",".join(anchors)
            args.extend(("--anchor", value))
        if labels:
            args.extend(("--scope-label", ",".join(labels)))
            if excludes:
                args.extend(("--scope-exclude-label", ",".join(excludes)))
    return shlex.join(args)


def build_goal_prompt(
    active_pid: str,
    *,
    goal_name: str = "",
    milestone_id: str = "",
    anchor_task_ids: Sequence[str] = (),
    goal_description: str = "",
    include_labels: Sequence[str] = (),
    exclude_labels: Sequence[str] = (),
    default_branch: str = "main",
    delivery_mode: str = "local_main",
    has_compound: bool = False,
    has_goal_catalog: bool = False,
    has_pre_land_review: bool = False,
    path_capabilities: dict | None = None,
) -> str:
    """Build a 5-part Closed-Loop Control-Theory Goal Prompt with Multi-Agent parallelism."""
    pid = str(active_pid or "").strip()
    branch = str(default_branch or "main").strip() or "main"
    dmode = str(delivery_mode or "local_main").strip().lower()
    gname = str(goal_name or "").strip()
    if (path_capabilities or {}).get("mode") == "read_only":
        return _read_only_prompt(pid, path_capabilities, next(iter(anchor_task_ids), ""))
    mid = str(milestone_id or "").strip()
    gdesc = str(goal_description or "").strip()
    anchors = [str(a).strip() for a in (anchor_task_ids or ()) if str(a).strip()]
    labels = [str(lbl).strip() for lbl in (include_labels or ()) if str(lbl).strip()]
    excludes = [str(lbl).strip() for lbl in (exclude_labels or ()) if str(lbl).strip()]

    if not mid and not anchors and not labels:
        return "请先填写目标任务 ID（多个用逗号分隔，例如 REL-9），填写后即可生成可复制的 Goal 闭环指令。"

    clauses = _format_goal_scope_clauses(
        milestone_id=mid,
        anchors=anchors,
        labels=labels,
        excludes=excludes,
    )
    next_command = _goal_selection(pid, mid, anchors, labels, excludes)
    clauses_text = "；".join(clauses)
    anchors_str = ", ".join(anchors)
    labels_str = ", ".join(labels)
    excludes_str = ", ".join(excludes)

    if mid:
        goal_subject = f"里程碑「{gname}」（{clauses_text}）" if gname else f"里程碑 `{mid}`（{clauses_text}）"
        if anchors and labels:
            excl_note = (
                f"（其中 `exclude_labels` `{excludes_str}` 仅排除标签匹配侧，绝不移除锚点 DAG 依赖闭包内的任务）"
                if excludes
                else ""
            )
            scope_line = (
                f"\n- 范围口径：里程碑视图 `{mid}` 由锚点 `{anchors_str}` 的直接与传递 DAG 依赖闭包"
                f"与补充标签 `{labels_str}` 匹配任务的并集构成{excl_note}；"
                f"每轮以 `dcp task progress --project {pid}` 返回的 `milestone_views.views` 中 `id == \"{mid}\"` 的 `task_ids` 为唯一权威范围。"
            )
        elif anchors:
            excl_note = f"（声明了排除标签 `{excludes_str}`，仅作用于标签匹配，不排除锚点依赖闭包）" if excludes else ""
            scope_line = (
                f"\n- 范围口径：里程碑视图 `{mid}` 以锚点 `{anchors_str}` 的直接与传递 DAG 依赖闭包为准{excl_note}；"
                f"每轮以 `dcp task progress --project {pid}` 返回的 `milestone_views.views` 中 `id == \"{mid}\"` 的 `task_ids` 为唯一权威范围。"
            )
        elif labels:
            excl_note = f"（并排除标签 `{excludes_str}`）" if excludes else ""
            scope_line = (
                f"\n- 范围口径：里程碑视图 `{mid}` 覆盖标签 `{labels_str}` 匹配的任务{excl_note}；"
                f"每轮以 `dcp task progress --project {pid}` 返回的 `milestone_views.views` 中 `id == \"{mid}\"` 的 `task_ids` 为唯一权威范围。"
            )
        else:
            scope_line = (
                f"\n- 范围口径：每轮以 `dcp task progress --project {pid}` 返回的 `milestone_views.views` "
                f"中 `id == \"{mid}\"` 的 `task_ids` 为唯一权威范围。"
            )
        ref_state_line = (
            f"- 期望终态：里程碑视图 `{mid}` 的权威 `task_ids` 中全部任务均达到经验证的 `done`"
            "（含必需的验收证据与签收），而非仅代码合并或停留于 `awaiting_acceptance`。"
        )
        progress_obs_line = (
            f"  - `dcp task progress --project {pid}`（读取 `milestone_views.views` 中 `id == \"{mid}\"` 的视图及其权威 `task_ids`，"
            "同时作为本轮调度边界与终止核对依据）"
        )
        next_obs_line = (
            f"  - `{next_command}`（仅调度属于该里程碑 `task_ids` 的 `ready` 任务，"
            "禁止认领全项目队列中不属于 `task_ids` 的范围外任务）"
        )
        controller_scope_line = (
            f"- 仅在里程碑 `{mid}` 视图的权威 `task_ids` 内调度并认领 `ready` 任务"
            "（优先解除关键路径上的前置依赖与高扇出阻塞点），切勿无过滤认领全项目 `task next` 的范围外任务。"
        )
        fanout_scope = f"里程碑 `{mid}` 的 `task_ids` 内"
        term_a = (
            f"- (a) `dcp task progress --project {pid}` 中 `milestone_views.views`（`id == \"{mid}\"`）"
            "的权威 `task_ids` 全部验证为 `done`（含必需证据与签收，无遗留 `awaiting_acceptance`）；"
        )
        term_b = (
            f"- (b) 该里程碑 `task_ids` 中其余所有未完成任务均为已确认的纯人工门禁/决策"
            "（均已带证据、所需动作与恢复点完成 `escalate`），且 `task_ids` 内零可并行推进任务剩余；"
        )
        term_tail = f"只要里程碑 `{mid}` 的 `task_ids` 内仍有在途验证/验收运行中，或存在可并行 `ready` 任务，禁止提前停止。"
    elif anchors and labels:
        goal_subject = f"里程碑「{gname}」（{clauses_text}）" if gname else f"复合目标（{clauses_text}）"
        excl_note = f"（标签匹配侧排除 `{excludes_str}`，不排除锚点依赖闭包）" if excludes else ""
        scope_line = (
            f"\n- 范围口径：锚点 `{anchors_str}` 的直接与传递 DAG 依赖闭包与补充标签 `{labels_str}` 匹配任务的并集{excl_note}。"
        )
        target_ref = f"锚点 `{anchors_str}` 依赖闭包及补充标签 `{labels_str}` 覆盖的全部任务"
        ref_state_line = (
            f"- 期望终态：{target_ref}均达到经验证的 `done`（含必需的验收证据与签收），"
            "而非仅代码合并或停留于 `awaiting_acceptance`。"
        )
        progress_obs_line = f"  - `dcp task progress --project {pid}`"
        next_obs_line = f"  - `{next_command}`（仅筛选并调度上述目标范围内的 `ready` 任务）"
        controller_scope_line = f"- 优先解除通往{target_ref}关键路径上的前置依赖与高扇出阻塞点，仅认领目标范围内的 `ready` 任务。"
        fanout_scope = "目标范围内"
        term_a = f"- (a) {target_ref}全部验证为 `done`，证据与签收齐全；"
        term_b = "- (b) 范围内其余所有未完成任务均为已确认的纯人工门禁/决策（均已带证据、所需动作与恢复点完成 `escalate`），且零可并行推进任务剩余；"
        term_tail = "只要目标范围内仍有在途验证/验收运行中，或队列中存在可并行就绪任务，禁止提前停止。"
    elif anchors:
        goal_subject = f"里程碑「{gname}」（锚点：`{anchors_str}`）" if gname else f"目标锚点任务 `{anchors_str}`"
        target_ref = f"目标锚点 `{anchors_str}`"
        scope_line = ""
        ref_state_line = (
            f"- 期望终态：{target_ref} 及其全部直接与传递 DAG 前置依赖均达到经验证的 `done`"
            "（含必需的验收证据与签收），而非仅代码合并或停留于 `awaiting_acceptance`。"
        )
        progress_obs_line = f"  - `dcp task progress --project {pid}`"
        next_obs_line = f"  - `{next_command}`（仅调度属于 {target_ref} 及其 DAG 前置闭包的 `ready` 任务）"
        controller_scope_line = f"- 优先解除通往 {target_ref} 关键路径上的前置依赖与高扇出阻塞点。"
        fanout_scope = f"{target_ref} 的 DAG 前置闭包内"
        term_a = f"- (a) {target_ref} 及其 DAG 前置闭包全部验证为 `done`，证据与签收齐全；"
        term_b = "- (b) 其余所有未完成任务均为已确认的纯人工门禁/决策（均已带证据、所需动作与恢复点完成 `escalate`），且零可并行推进任务剩余；"
        term_tail = "只要仍有在途验证/验收运行中，或队列中存在可并行就绪任务，禁止提前停止。"
    else:
        goal_subject = f"里程碑「{gname}」（{clauses_text}）" if gname else f"标签范围 `{labels_str}`"
        excl_note = f"（排除标签 `{excludes_str}`）" if excludes else ""
        target_ref = f"目标范围（标签 `{labels_str}`{excl_note}）"
        scope_line = ""
        ref_state_line = (
            f"- 期望终态：{target_ref} 内全部任务均达到经验证的 `done`"
            "（含必需的验收证据与签收），而非仅代码合并或停留于 `awaiting_acceptance`。"
        )
        progress_obs_line = f"  - `dcp task progress --project {pid}`"
        next_obs_line = f"  - `{next_command}`（仅调度属于 {target_ref} 的 `ready` 任务）"
        controller_scope_line = f"- 优先解除 {target_ref} 关键路径上的前置依赖与高扇出阻塞点。"
        fanout_scope = f"{target_ref} 内"
        term_a = f"- (a) {target_ref} 内全部任务验证为 `done`，证据与签收齐全；"
        term_b = "- (b) 其余所有未完成任务均为已确认的纯人工门禁/决策（均已带证据、所需动作与恢复点完成 `escalate`），且零可并行推进任务剩余；"
        term_tail = "只要仍有在途验证/验收运行中，或队列中存在可并行就绪任务，禁止提前停止。"

    desc_line = f"\n- 目标范围说明：{gdesc}" if gdesc else ""
    if dmode == "github_pr":
        land_cmd = f"dcp land --project {pid} --pr <PR_NUMBER> --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>"
        delivery_line = (
            f"- 将候选提交推送到 PR 分支并创建/更新 PR 后，在任务 worktree 内通过 `{land_cmd}` 合入，跟踪验证和独立验收至 `done`。"
        )
    else:
        land_cmd = f"dcp land --project {pid} --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>"
        delivery_line = (
            f"- 远端权威库先 `git push <remote> HEAD:refs/staging/<TASK_ID>`，再通过 `{land_cmd}` 合入后，跟踪验证和独立验收至 `done`。"
        )

    compound_line = (
        "\n- 知识沉淀：实施前核对 `compound_lessons` 并扫读 `compound_mount.catalog` 按需查阅文档；"
        "审查打回返工时同单补齐回归测试，跨模块契约坑或 >=2 轮返工顺手沉淀经验卡。"
        if has_compound
        else ""
    )
    catalog_line = (
        "\n- 目录治理：严禁在特性提交中修改目标验收目录（目录治理变更须单独通过 `--catalog-governance-reason` 提交）。"
        if has_goal_catalog
        else ""
    )
    preland_line = (
        "\n- 合入前预审返回返工意见时，先核对当前认领和冻结问题。"
        if has_pre_land_review
        else ""
    )

    return (
        f"你是 `{pid}` 项目的目标闭环协调者（Autonomous Goal Controller）。按闭环控制原则自主调度多代理并行推进，直到目标终态经权威验证达成，严禁中途空等或以“已合并”替代“已完成”。\n\n"
        f"## 1. Goal（期望终态 / Reference State）\n"
        f"- 项目：`{pid}` · 目标：{goal_subject}{desc_line}{scope_line}\n"
        f"{ref_state_line}\n\n"
        f"## 2. Evaluation（闭环观测 / Feedback）\n"
        f"- 启动、上下文恢复、任务合入或任意状态变更后，必须从 DCP 重新观测权威状态，禁止凭记忆假设：\n"
        f"{progress_obs_line}\n"
        f"{next_obs_line}\n"
        f"  - `dcp status --project {pid}`\n"
        f"- 接管疑似陈旧认领或重排队前，先核查原会话活性、未推送提交及在途操作（`dcp status --project {pid} --operation <OP_ID>`），避免抢单或覆盖未合入进展。\n\n"
        f"## 3. Controller（调度与 Multi-Agent 并行执行）\n"
        f"{controller_scope_line}\n"
        f"- 只要{fanout_scope}存在多项无依赖的顶层 `ready` 任务（可结合 `dcp task orchestrate --project {pid}` 识别并行前沿；Gate 上游前置已自动继承高优），并行扇出 2–4 个子代理/Worker（各自在独立 `--worktree` 执行 `dcp task claim --project {pid} --id <TASK_ID> --worktree --harness <HARNESS> --author-model <MODEL>` 并 `cd <worktree_path>`），遵守共享资源锁（`dcp res`）与执行配额。不要为了规避文件重叠而人为把业务闭环按文件切碎；并行提交若触发冲突，由提交作者带着双方任务契约整合合入。\n"
        f"{delivery_line}\n"
        f"- {_recovery_instruction(pid)}\n\n"
        f"## 4. Constraints（运行约束）\n"
        f"- 遵循 `dcp guide --project {pid}` 与仓库 `AGENTS.md`。路径规则以实时指南和当前回执为准。{_path_instruction(path_capabilities)}严禁直接推送受保护分支 `{branch}`。"
        f"{compound_line}{catalog_line}{preland_line}\n"
        f"- 先确认真实入口与失败复现，提交前核对 `dcp project explain --project {pid} --task <TASK_ID> --base <BASE_SHA> --commit HEAD`，补测发生变化的契约和恢复路径。\n"
        f"- 上报与阻塞（严格区分已领取任务与未领取协调升级，避免陈旧会话误伤其他 Worker 接管的任务）：\n"
        f"  - **已领取任务（claimed）**：须由持有该任务的 Worker 携带其 `task claim` 回执中的 `task.claim_token` 执行：\n"
        f"    - 升级决策：`dcp task escalate --project {pid} --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason \"<原因>\" --question \"<问题>\" --option \"选项A::apply_guidance_and_requeue\"`\n"
        f"    - 外部阻塞：`dcp task block --project {pid} --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason \"<阻塞与恢复条件>\"`\n"
        f"  - **未领取任务的协调升级（unclaimed）**：仅在需求矛盾、授权缺失或人工签收需要新决策时，才可不带 `--claim-token` 执行 `dcp task escalate --project {pid} --id <TASK_ID> --reason \"<原因>\" --question \"<问题>\" --option \"选项A::apply_guidance_and_requeue\"`（附证据、所需动作与恢复点），同时继续推进其他无阻塞并行任务。\n\n"
        f"## 5. Termination（终止条件）\n"
        f"仅在以下任一可验证条件满足时停止并输出终态报告：\n"
        f"{term_a}\n"
        f"{term_b}\n"
        f"- (c) 触发显式停止指令或预算上限，并给出有证据支撑的负向报告。\n"
        f"{term_tail}"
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
            exclude_labels = [
                str(lbl).strip()
                for lbl in (view.get("exclude_labels") or ())
                if isinstance(lbl, str) and str(lbl).strip()
            ]
            if not anchors and not include_labels:
                continue
            covered_anchor_ids.update(anchors)
            target_id = f"milestone:{vid}"
            if target_id in used_target_ids:
                target_id = f"{target_id}:{idx}"
            used_target_ids.add(target_id)
            if anchors and include_labels:
                suffix = f"{_format_anchor_preview(anchors)} + {_format_anchor_preview(include_labels, limit=2)}"
                option_label = f"{name} ({suffix})"
            elif anchors:
                suffix = _format_anchor_preview(anchors)
                option_label = f"{name} ({suffix})"
            else:
                option_label = f"{name} ({', '.join(include_labels[:2])})"
            targets.append(
                {
                    "id": target_id,
                    "milestone_id": vid,
                    "kind": "milestone",
                    "name": name,
                    "description": desc,
                    "anchor_task_ids": anchors,
                    "include_labels": include_labels,
                    "exclude_labels": exclude_labels,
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
                    "milestone_id": "",
                    "kind": "highlight",
                    "name": goal_name,
                    "description": desc,
                    "anchor_task_ids": [tid],
                    "include_labels": [],
                    "exclude_labels": [],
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
        exc_labels = [str(lbl).strip() for lbl in (t.get("exclude_labels") or ()) if str(lbl).strip()]
        opt_label = str(t.get("option_label") or (f"{name} ({_format_anchor_preview(anchors)})" if anchors else name))
        kind = str(t.get("kind") or "milestone")
        mid = str(t.get("milestone_id") or "").strip()
        if not mid and kind == "milestone" and tid.startswith("milestone:"):
            mid = tid[len("milestone:") :].strip()
        prompt_text = build_goal_prompt(
            active_pid,
            goal_name=name,
            milestone_id=mid if kind == "milestone" else "",
            anchor_task_ids=anchors,
            goal_description=desc,
            include_labels=inc_labels,
            exclude_labels=exc_labels,
            **pkw,
        )
        rendered_targets.append(
            {
                "id": tid,
                "milestone_id": mid if kind == "milestone" else "",
                "kind": kind,
                "name": name,
                "label": opt_label,
                "description": desc,
                "anchor_task_ids": anchors,
                "include_labels": inc_labels,
                "exclude_labels": exc_labels,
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
        <p class="muted prompt-mode-desc">新开会话直接粘贴，自动领取最多 4 项就绪任务并行执行，或指定单号按契约交付：</p>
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
          <div class="prompt-goal-custom-field">
            <label class="worker-prompt-toolbar">
              <span>自定义目标 ID</span>
              <input type="text" id="worker-prompt-goal-task-id" class="text-input" placeholder="直接输入目标任务 ID（多个用逗号分隔），例如 REL-9" autocomplete="off" aria-describedby="worker-prompt-goal-error">
            </label>
            <p class="prompt-goal-error hidden" id="worker-prompt-goal-error" role="alert">请先填写目标任务 ID</p>
          </div>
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
