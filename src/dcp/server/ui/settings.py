"""Settings pages use the same public projections as the JSON API."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import quote

from .chrome import DCP_MARK_SVG, render_head_assets, render_theme_toggle_button
from .common import _esc, _fmt_bytes, _fmt_duration_compact
from .goal_views import render_milestone_editor_modal
from .static import asset_url

SECTIONS = {
    "overview": "概览与配置来源", "tasks": "任务分类与目标", "verify": "验证、缓存与合入",
    "review": "复审与签收", "execution": "执行器、协作与调度", "integrations": "集成与通知",
    "patrol": "巡检与知识沉淀",
}
SYSTEM = {"service": "服务与后台执行容量", "storage": "存储与备份", "security": "访问控制"}
LEADS = {
    "overview": "查看项目使用的 Git 仓库和目标分支。暂停项目会停止接收新交付，仍可浏览和规划任务。",
    "tasks": "设置任务分类标签与编号前缀，查看必填标签、目标归属和多个执行者可以同时修改的文件范围。",
    "verify": "查看合入前会运行哪些检查、代码如何进入目标分支，也可以输入改动文件预览匹配的规则。",
    "review": "查看合入前由谁预审、合入后由谁独立验收，以及哪些改动需要换用其他模型家族复审或由人工签收。",
    "execution": "查看项目可用的执行工具、需要协调使用的共享资源，以及已启用的定时任务。",
    "integrations": "查看 GitHub 议题如何同步、Git 备份是否成功，以及需要人工决策时通知是否送达。",
    "patrol": "巡检会在看板上标出阻塞任务，无需调用大模型。知识沉淀通过活跃经验卡目录服务执行者与复审者，并在返工时同单沉淀经验。",
    "service": "查看控制面已运行多久、有多少后台进程在处理任务，以及主机还可提供多少计算资源。",
    "storage": "查看主数据库和归档文件各占用多少空间，以及最近的清理和备份结果。",
    "security": "查看谁可以访问控制面、哪些请求可以经过代理，以及系统如何校验浏览器请求的来源。",
}
SOURCES = {
    "Core": "来自控制面注册配置", "core_registry": "来自控制面注册配置", "Git": "来自 Git 仓库",
    "repo_manifest": "来自仓库 project.toml", "default": "系统默认值", "默认策略": "系统默认值",
    "runtime": "实时运行观测", "protected": "受保护配置，仅限配置文件或命令行修改",
}
ENUMS = {
    "local_main": "直接合入本地目标分支", "github_pr": "通过 GitHub 拉取请求合入",
    "local_sandbox": "在本地隔离环境验证", "docker_host": "在 Docker 主机验证", "github_actions": "通过 GitHub Actions 验证",
    "squash": "合并为一次提交", "ff_only": "仅允许快进合入", "rebase": "变基后合入",
    "shadow": "仅记录复审意见，允许继续合入", "gated": "复审未通过会阻止合入", "off": "已关闭",
    "advisory": "提示占用，由执行者协调", "fenced": "通过占用凭证校验访问", "shared": "可共享", "exclusive": "独占",
    "active": "运行中", "paused": "已暂停", "ok": "正常", "degraded": "部分功能异常",
    "disabled": "已停用", "attention": "需要检查", "pull_relay": "由中继拉取并投递通知",
    "local": "本地", "github": "GitHub", "dcp": "DCP 任务看板", "remote_pull": "由远端执行器领取",
    "optional": "可选复审", "strict": "严格复审", "strict_single_gen": "仅接受一轮独立复审",
    "github_approval": "需要 GitHub 审批", "none": "无需复审", "goal_only": "仅准入目标任务", "all": "所有任务",
    "code_strict": "严格审查代码", "artifact_integrity": "检查交付文件的完整性", "exempt": "免审",
    "serial_lock": "改动由串行合入锁保护", "outside_review_route": "未命中合入前复审规则",
    "policy_exempt": "命中项目免审规则", "targeted": "按改动选择检查", "commands": "按配置的命令验证",
    "queued": "排队中", "running": "执行中", "succeeded": "成功", "failed": "失败",
    "skipped_disabled": "已停用备份", "not_configured": "尚未配置", "up_to_date": "备份已是最新",
    "missing_credentials": "缺少备份凭证", "non_fast_forward": "备份分支有其他更改，无法快进",
    "auth_failed": "身份验证失败", "push_failed": "推送失败", "pushed": "已推送备份", "timeout": "超时",
    "cancel_requested": "正在取消", "cancelled": "已取消", "uncertain": "结果待核实",
    "task_escalated": "任务需要决策", "goal_critical_path_blocked": "目标关键路径受阻",
    "uncertain_operation": "操作结果待核实", "manual_acceptance": "需要人工验收",
    "verify": "定时代码验证", "patrol": "看板阻塞巡检", "observe_pr": "观察拉取请求状态",
    "flush_wakes": "推送待发唤醒通知", "git_backup": "定时 Git 备份", "github_sync": "同步 GitHub 议题",
    "compound": "知识沉淀整理",
}
ENUM_FIELDS = {"state", "status", "last_status", "delivery_mode", "mode", "review.mode", "executor", "strategy",
               "review_scope", "transport", "guarantee", "default_mode", "provider", "task_authority", "events", "kind"}
LABELS = {
    "project_id": "项目编号", "provider": "提供方", "host": "主机", "repository_slug": "仓库",
    "default_branch": "默认分支", "adapter": "适配器", "delivery_mode": "交付模式", "state": "项目状态",
    "summary_language": "人读摘要语言（BCP-47）", "summary_language_override": "知识沉淀专属语言覆盖",
    "updated_at": "配置更新时间", "manifest_linked": "目标分支根目录含 project.toml", "task_display_prefixes": "分类前缀",
    "milestone_views": "里程碑目标", "anchor_tasks": "终局锚点任务", "include_labels": "补充包含标签",
    "exclude_labels": "排除标签", "include_cancelled": "计入已取消任务", "default": "设为默认目标",
    "description": "目标说明", "id": "目标标识",
    "required_labels": "必需标签", "tasks": "修改路径与新文件", "goal_catalog": "目标目录",
    "verify": "验证策略", "protected_paths": "受保护路径", "merge": "合入策略", "review.mode": "复审模式",
    "review.pre_land": "合入前复审", "review.post_land": "合入后复审", "review.signoff": "签收规则",
    "harnesses": "执行器", "resources": "共享资源", "schedules": "已启用调度", "github_sync": "GitHub 同步",
    "git_backup": "Git 备份", "operator_notify": "操作员通知", "relay": "中继与投递回执", "patrol": "巡检",
    "compound": "知识沉淀", "uptime_seconds": "已连续运行", "writer_epoch": "主写入序号（防止多个主进程同时写入）",
    "worker_count": "内置后台执行进程数", "standalone_worker": "独立后台执行进程在线", "active_runners": "持有有效租约的运行器",
    "active_ops": "尚未结算的操作", "operation_counts": "各状态操作数", "capacity": "主机容量",
    "sqlite_bytes": "主数据库体积（SQLite 热数据）", "wal_bytes": "待合并写入日志（SQLite WAL）", "cas_logical_bytes": "冷存储正文与日志（归档文件大小）",
    "cas_allocated_bytes": "冷存储正文与日志（实际占盘）", "cas_objects": "冷存储归档对象数", "last_prune": "最近裁剪",
    "core_snapshot": "控制面快照备份结果", "git_backups": "项目 Git 备份", "auth_enabled": "接口身份验证已启用",
    "trusted_proxy_enabled": "可信代理已启用", "loopback_required": "要求从本机连接", "origin_policy": "浏览器来源校验",
    "collect": "后台信号采集（旧版）", "distill": "后台蒸馏提案（旧版）",
    "inject_author": "作者注入（目录与返工自沉淀）", "inject_review": "复审注入（审查目录）",
    "solutions_dir": "经验卡目录",
    "enabled": "启用", "status": "状态", "commands": "验证命令", "paths": "匹配路径", "timeout_seconds": "超时（秒）",
    "label": "分类标签", "prefix": "编号前缀", "name": "名称", "mode": "模式", "strategy": "策略",
    "allow_new_sibling_splits": "允许拆分出同目录模块", "allow_new_test_files": "允许新增独立测试文件",
    "new_test_prefixes": "新测试文件的路径前缀", "shared_non_exclusive_paths": "可同时修改的共享路径",
    "require_track_label": "必须标注目标归属", "require_category_label": "必须标注任务分类",
    "executor": "执行位置", "cwd": "工作目录", "target_branch": "目标分支", "auto_merge": "自动合入",
    "local_only": "仅在本地合入", "shared_cache_key": "共享缓存标识", "default_shared_cache_key": "默认缓存标识",
    "full_timeout_seconds": "全量验证超时（秒）", "review_scope": "复审范围", "reviewers": "复审者配置",
    "auto_route_by_author": "按作者模型家族选择复审者", "default_author_family": "默认作者模型家族",
    "default_reviewers": "首选复审者", "fallback_reviewers": "备用复审者", "high_risk_paths": "高风险路径",
    "allow_same_family_failover": "允许同家族模型接替", "human_signoff_items": "需人工签收的事项",
    "default_requires_acceptance": "默认需要验收", "require_acceptance_max_priority": "要求验收的优先级数值上限",
    "require_acceptance_labels": "要求验收的标签", "exempt_labels": "豁免标签", "human_signoff_labels": "人工签收标签",
    "human_signoff_paths": "人工签收路径", "human_signoff_anchors": "里程碑锚点需要人工签收",
    "auto_accept_when_goal_awarded": "目标达成后自动验收", "model": "模型", "family": "模型家族",
    "cli": "命令行工具", "harness": "执行工具", "aliases": "其他名称", "hook_format": "回调格式",
    "timeout_sec": "执行超时（秒）", "physical_id": "实际资源标识", "guarantee": "占用保护方式",
    "default_mode": "默认使用方式", "default_ttl_seconds": "默认占用时长（秒）",
    "schedule_id": "定时任务编号", "kind": "任务类型", "interval_seconds": "执行间隔（秒）", "next_run_at": "下次执行",
    "task_authority": "任务记录以此为准", "auto_pull": "自动拉取议题", "poll_interval_seconds": "检查间隔（秒）",
    "auto_close_on_complete": "任务完成后关闭议题", "min_rate_limit_remaining": "保留的接口请求次数",
    "remote_url": "备份地址", "branch": "来源分支", "remote_branch": "备份分支", "credential_configured": "已配置凭证",
    "last_status": "最近结果", "last_attempt_at": "最近尝试", "last_success_at": "最近成功", "last_failure_at": "最近失败",
    "consecutive_failures": "连续失败次数", "transport": "投递方式", "events": "触发通知的事项",
    "cooldown_seconds": "重复通知间隔（秒）", "max_per_24h": "每日通知上限", "quiet_hours": "免打扰时段",
    "timezone_offset_hours": "与协调世界时的时差（小时）", "taskboard_base_url": "看板地址",
    "relay_stale_seconds": "中继离线判定时长（秒）", "relay_last_seen_at": "最近一次中继连接",
    "relay_ok": "中继正常", "sending_enabled": "允许投递", "pending_count": "待投递", "delivering_count": "投递中",
    "uncertain_count": "结果待核实", "failed_24h_count": "近 24 小时失败", "submitted_24h_count": "近 24 小时已提交",
    "stale_acceptance_seconds": "验收等待告警阈值（秒）", "debounce_seconds": "重复告警间隔（秒）",
    "active_leases": "有效资源占用数", "used_cpu_cores": "已用处理器核数", "max_cpu_cores": "处理器核数上限",
    "used_memory_mb": "已用内存（MB）", "max_memory_mb": "内存上限（MB）", "duration_seconds": "耗时（秒）",
    "counts": "清理数量", "pruned_operations": "已清理的操作", "pruned_attempts": "已清理的执行记录",
    "pruned_audit_logs": "已清理的审计记录", "pruned_verification_runs": "已清理的验证记录",
    "pruned_publication_pins": "已清理的发布保留标记", "pruned_task_messages": "已清理的任务消息",
    "pruned_resource_leases": "已清理的资源占用记录", "pruned_events": "已清理的事件",
    "pruned_event_dedup": "已清理的事件去重记录", "pruned_wakes": "已清理的唤醒通知",
    "pruned_operator_notifications": "已清理的操作员通知", "pruned_lane_cache": "已清理的验证缓存",
    "pruned_patrol_receipts": "已清理的巡检回执", "pruned_pre_land_jobs": "已清理的预审任务",
    "pruned_pre_land_reports": "已清理的预审报告", "pruned_pre_land_attempts": "已清理的预审执行记录",
    "removed_objects": "已清理的归档对象", "removed_bytes": "释放的空间", "remaining_bytes": "剩余归档占用",
    "pruned_merge_intents": "已清理的合入请求", "auto_create_governance_tasks": "自动为改进提案建单",
    "max_injected_cards": "每次提供的经验卡上限", "max_injected_bytes": "经验卡内容大小上限",
    "card_review_days": "经验卡复查间隔（天）", "holdout_pct": "对照组占比（%）",
    "fast_min_independent_families": "触发快速复盘所需的独立返工案例组数", "fast_coalesce_seconds": "合并复盘信号的时长（秒）",
    "fast_cooldown_seconds": "快速复盘间隔（秒）", "fast_max_runs_per_24h": "每日快速复盘上限",
    "fast_done_ratio": "触发快速复盘的完成比例", "slow_done_threshold": "定期整理所需完成任务数",
    "slow_min_interval_seconds": "最短整理间隔（秒）", "slow_max_interval_seconds": "最长整理间隔（秒）",
    "max_cases_per_batch": "每批复盘案例上限", "max_open_governance_tasks": "同时推进的改进任务上限",
    "governance_priority": "改进任务优先级", "max_overflow_pointers": "额外经验卡引用上限",
    "max_overflow_bytes": "额外引用大小上限", "slow_max_active_cards": "有效经验卡数量参考值",
    "slow_max_cards_per_dir": "每个目录的经验卡数量提示值", "slow_pending_proposals_threshold": "待采纳提案整理阈值",
    "slow_expired_cards_threshold": "过期经验卡整理阈值",
    "min_evidence_tasks_for_proposal": "提案最少跨任务证据数",
    "allow_guard_test_proposals": "允许自动生成补测提案",
    "pause_distill_on_backlog": "治理积压时暂停蒸馏",
}


def _value(value, key=""):
    if key == "summary_language_override" and (value is None or (isinstance(value, str) and not value.strip())):
        return "继承项目语言"
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, dict):
        rows = []
        for k, v in value.items():
            if key in {"harnesses", "resources", "reviewers", "git_backups"}:
                label, child = k, ""
            elif key == "operation_counts":
                label, child = ENUMS.get(k, k), ""
            else:
                label, child = LABELS.get(k, k), k
            if k == "summary_language_override" and (v is None or (isinstance(v, str) and not v.strip())):
                effective = str(value.get("summary_language") or "").strip()
                rendered = f"继承项目语言（当前为 {_esc(effective)}）" if effective else "继承项目语言"
            else:
                rendered = _value(v, child)
            rows.append(f'<dt>{_esc(label)}</dt><dd>{rendered}</dd>')
        return '<dl class="setting-values">' + "".join(rows) + "</dl>" if rows else "无"
    if isinstance(value, (list, tuple)):
        return "<ul>" + "".join(f"<li>{_value(v, key)}</li>" for v in value) + "</ul>" if value else "无"
    if isinstance(value, (float, int)):
        if key.endswith("_bytes"):
            return _fmt_bytes(value)
        if key == "uptime_seconds":
            return _esc(_fmt_duration_compact(value)) if value else "0 秒"
        if key.endswith("_at"):
            return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if key in ENUM_FIELDS and value in ENUMS:
        return f'{_esc(ENUMS[value])} <span class="setting-code">({_esc(value)})</span>'
    return _esc(str(value))


def _row(key, value, source=""):
    badge = f'<small class="setting-source">{_esc(SOURCES.get(source, source))}</small>' if source else ""
    return (f'<div class="setting-row"><dt>{_esc(LABELS.get(key, key))}{badge}</dt>'
            f'<dd>{_value(value, key)}</dd></div>')


def _heading(section, title):
    parts = [f'<h2>{_esc(title)}</h2><p class="settings-lead">{LEADS[section]}</p>']
    if section in {"verify", "security", "execution"}:
        parts.append('<p class="settings-readonly"><strong>受保护设置只读</strong>　'
                     '为防止网页请求改变执行环境，验证命令、源仓库路径、本地执行器与密钥只能通过配置文件或命令行维护。</p>')
    return "".join(parts)


def _page(title, back, back_label, nav, main, attrs=""):
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{_esc(title)} · DCP</title>
{render_head_assets()}
<script defer src="{asset_url('settings.js')}"></script></head><body class="settings-page" {attrs}>
<header><div class="settings-header-inner"><div class="settings-header-left"><a class="settings-back-link" href="{_esc(back)}">{DCP_MARK_SVG}<span>‹ {_esc(back_label)}</span></a><span class="settings-crumb-sep" aria-hidden="true">/</span><span class="settings-crumb-curr">{_esc(title)}</span></div>{render_theme_toggle_button("btn btn-sm")}</div></header>
<main><div class="settings-title-bar"><h1>{_esc(title)}</h1></div><div class="settings-layout"><nav aria-label="{_esc(title)}">{nav}</nav>
<div class="settings-content">{main}<p role="status" id="settings-status" aria-live="polite"></p></div></div></main>
</body></html>"""


def _tools(section, data, permissions):
    values = data["sections"][section]
    manage = permissions["manage"]
    html = ""
    if section == "overview" and manage:
        paused = values["state"]["value"] == "paused"
        action, label = ("resume", "恢复项目") if paused else ("pause", "暂停项目")
        effect = "恢复后可以提交新的交付。" if paused else "暂停后将停止接受新的交付。"
        html += f'''<button class="btn" data-dialog="state-confirm">{label}</button>
        <dialog class="modal" id="state-confirm" aria-labelledby="state-title"><form method="dialog" class="modal-body">
        <h2 id="state-title">{label}</h2><p>{effect}</p><div class="actions-row"><button class="btn" autofocus>取消</button>
        <button type="button" class="btn btn-primary" data-operation="{action}">确认{label}</button></div></form></dialog>'''
    if section == "verify":
        policy_labels = _esc(json.dumps(ENUMS, ensure_ascii=False))
        html += f'''<form id="settings-explain" class="settings-tool" data-policy-labels="{policy_labels}"><h3>预览变更策略</h3>
        <label>改动文件（每行一个）<textarea class="text-input" name="files" rows="3" required></textarea></label>
        <label>标签（每行一个）<textarea class="text-input" name="labels" rows="2"></textarea></label>
        <button class="btn">预览匹配规则</button><div id="explain-result"></div></form>'''
    if section == "integrations" and manage:
        html += '''<div class="actions-row"><button class="btn" data-operation="preview">预览测试通知</button>
        <button class="btn" data-operation="test">测试通知入队</button></div>'''
    if section == "patrol":
        html += '<p><a href="?view=compound">查看知识沉淀</a></p>'
        if permissions["patrol"] and values["patrol"]["value"]["enabled"]:
            html += (
                '<div class="patrol-run-row">'
                '<button type="button" class="btn" data-operation="run">运行一次巡检</button>'
                '<div id="patrol-run-status" class="patrol-run-status" role="status" aria-live="polite" hidden></div>'
                '</div>'
            )
    if section == "tasks" and permissions["preview"]:
        pid = data["project_id"]
        mv_list = values.get("milestone_views", {}).get("value") or []
        modal_html = render_milestone_editor_modal(
            active_pid=pid,
            milestone_views_cfg=mv_list,
            candidates=data.get("milestone_anchor_candidates") or [],
        )
        html += (
            '<div class="settings-tool ms-settings-bar">'
            '<h3>里程碑目标（按 DAG 前置依赖计算进度）</h3>'
            '<p class="muted">进度条伴随明确目标（如版本发布、上线门禁）。勾选终局锚点任务后，系统将自动向上追踪全部前置依赖并排除已取消任务。</p>'
            f'<button type="button" class="btn btn-primary btn-sm js-open-milestone-modal" data-project="{_esc(pid)}">管理里程碑目标…</button>'
            '</div>'
            f'{modal_html}'
        )
    if permissions["preview"] and section in ("tasks", "integrations", "patrol"):
        inputs = []
        if section == "tasks":
            rows = "\n".join(f'{r.get("label", "")}={r.get("prefix", "")}' for r in values["task_display_prefixes"]["value"])
            inputs.append('<label for="settings-prefixes">任务编号前缀</label>'
                          '<span class="field-help" id="prefix-format">每行一个「标签=前缀」，例如 area:ui=UI。'
                          '也可以粘贴原有 JSON 数组。</span>'
                          '<textarea class="text-input" id="settings-prefixes" name="task_display_prefixes" '
                          f'aria-describedby="prefix-format" rows="5" spellcheck="false">{_esc(rows)}</textarea>')
        else:
            if section == "integrations":
                checked = " checked" if values["operator_notify"]["value"]["enabled"] else ""
                inputs.append(f'<label><input type="checkbox" name="operator_notify.enabled"{checked}> 启用{LABELS["operator_notify"]}</label>')
            else:
                patrol_checked = " checked" if values["patrol"]["value"]["enabled"] else ""
                inputs.append(f'<label><input type="checkbox" name="patrol.enabled"{patrol_checked}> 启用{LABELS["patrol"]}</label>')
                comp_vals = values["compound"]["value"]
                for field in ("enabled", "inject_author", "inject_review"):
                    label = "启用" + LABELS["compound"] if field == "enabled" else LABELS[field]
                    checked = " checked" if comp_vals.get(field) else ""
                    inputs.append(f'<label><input type="checkbox" name="compound.{field}"{checked}> {label}</label>')
                legacy_open = " open" if (comp_vals.get("collect") or comp_vals.get("distill")) else ""
                legacy_boxes = []
                for field in ("collect", "distill"):
                    checked = " checked" if comp_vals.get(field) else ""
                    legacy_boxes.append(f'<label><input type="checkbox" name="compound.{field}"{checked}> {LABELS[field]}</label>')
                inputs.append(
                    f'<details class="settings-advanced"{legacy_open}>'
                    '<summary>旧版后台采集与蒸馏开关（极简模式保持关闭）</summary>'
                    f'<div class="settings-advanced-body">{"".join(legacy_boxes)}</div>'
                    '</details>'
                )
            if section == "patrol":
                proj_lang_val = data["sections"]["overview"].get("summary_language", {}).get("value") or "en"
                comp_override = values["compound"]["value"].get("summary_language_override") or ""
                comp_effective = values["compound"]["value"].get("summary_language") or proj_lang_val
                presets = "".join(
                    f'<option value="{code}"></option>'
                    for code in ("en", "zh-CN", "zh-TW", "ja", "ko", "de", "fr", "es")
                )
                comp_help = (
                    f"留空则继承项目语言（项目语言为 {_esc(proj_lang_val)}，当前生效：{_esc(comp_effective)}）。"
                    if comp_override
                    else f"留空则继承项目语言（当前为 {_esc(comp_effective)}）。"
                )
                inputs.append(
                    f'<datalist id="summary-lang-presets">{presets}</datalist>'
                    '<div class="settings-lang-field">'
                    '<label for="settings-summary-lang">项目人读摘要语言（BCP-47）</label>'
                    f'<input type="text" class="text-input settings-lang-input" id="settings-summary-lang" name="summary_language" '
                    f'list="summary-lang-presets" value="{_esc(proj_lang_val)}" placeholder="en 或 zh-CN" '
                    'aria-describedby="summary-lang-help" spellcheck="false">'
                    '<span class="field-help" id="summary-lang-help">填写有效 BCP-47 语言标签（如 en、zh-CN、ja）；留空恢复默认 en。</span>'
                    '<span class="field-error" id="error-summary-language" data-error-for="summary_language" role="alert" hidden></span>'
                    '</div>'
                    '<div class="settings-lang-field">'
                    '<label for="settings-compound-lang">知识沉淀专属语言覆盖</label>'
                    f'<input type="text" class="text-input settings-lang-input" id="settings-compound-lang" name="compound.summary_language" '
                    f'list="summary-lang-presets" value="{_esc(comp_override)}" placeholder="例如 ja 或 zh-CN" '
                    'aria-describedby="compound-lang-help" spellcheck="false">'
                    f'<span class="field-help" id="compound-lang-help">{comp_help}</span>'
                    '<span class="field-error" id="error-compound-summary-language" data-error-for="compound.summary_language" role="alert" hidden></span>'
                    '</div>'
                )
        apply_button = ('<button type="button" class="btn" id="apply-settings" hidden>应用已预览变更</button>'
                        if data["can_apply_directly"] and manage else "")
        html += f'''<form class="settings-tool" id="settings-draft"><h3>配置变更草稿</h3>{"".join(inputs)}
        <p>预览显示所选配置项的差异。将修改项合并到 project.toml，或在仅在控制面注册配置的项目中直接应用。</p>
        <button class="btn">预览配置变更</button><div id="draft-result" hidden>
        <div id="draft-remove-notice" class="settings-remove-notice" hidden></div>
        <label id="draft-toml-wrap">project.toml 修改项<textarea id="draft-toml" class="text-input" readonly></textarea></label>
        <div class="actions-row settings-draft-actions"><button type="button" class="btn" id="copy-toml">复制 TOML</button>
        <button type="button" class="btn" id="copy-diff" hidden>复制差异</button>{apply_button}</div>
        <pre id="draft-diff"></pre></div></form>'''
    return html


def render_settings(data, section, permissions):
    section = section if section in SECTIONS else "overview"
    pid = data["project_id"]
    nav = "".join(f'<a href="?view=settings&amp;section={key}"' +
                  (' aria-current="page"' if key == section else '') + f'>{label}</a>' for key, label in SECTIONS.items())
    rows = "".join(_row(k, field["value"], field["source"]) for k, field in data["sections"][section].items())
    observed = next(iter(data["sections"][section].values()))["observed_at"]
    stamp = datetime.fromtimestamp(observed, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    content = (f'<section>{_heading(section, SECTIONS[section])}<p class="muted">读取于 {stamp}</p>'
               f'<dl>{rows}</dl>{_tools(section, data, permissions)}</section>')
    return _page("项目设置", "/ui/projects/" + quote(pid, safe=""), pid + " 任务看板", nav, content,
                 f'data-settings-project="{_esc(pid)}" data-version="{data["expected_updated_at"]}"')


def render_system(data):
    nav = "".join(
        f'<a href="#{key}"' + (' aria-current="page"' if idx == 0 else "") + f'>{label}</a>'
        for idx, (key, label) in enumerate(SYSTEM.items())
    )
    panels = []
    for section, title in SYSTEM.items():
        rows = "".join(_row(k, v) for k, v in data[section].items())
        panels.append(f'<section id="{section}">{_heading(section, title)}<dl>{rows}</dl></section>')
    return _page("系统运行", "/", "任务看板", nav, "".join(panels))

