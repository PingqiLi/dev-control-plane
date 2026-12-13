"""Browser projection and presentation of task correspondence."""
from ...core.coordination import runtime_is_fresh
from .common import _esc, _fmt_age

KINDS = {
    "note": "协作留言", "handoff": "任务交接", "review": "评审意见", "review_request": "评审请求",
    "question": "提问求助", "answer": "问题回复", "request": "协作请求", "reply": "协作回复",
    "release_request": "资源释放请求", "path_release_request": "路径释放请求", "paths_released": "路径已释放",
    "alert": "告警通知", "commitment": "时间窗口承诺", "reject": "已拒绝请求",
}
WAKE = {
    "pending": "待唤醒投递", "delivering": "唤醒投递中", "delivered": "已送达会话",
    "failed": "唤醒未送达（邮箱仍可读）", "uncertain": "投递结果未明（需人工核实）",
    "suppressed": "已静默", "expired": "已过期", "hook_only": "等待会话下次读取",
    "start_unconfirmed": "尚未确认会话已启动", "wake_enqueued": "唤醒请求已入队",
}
MAIL = {"pending": "待签收", "acknowledged": "已签收", "expired": "已过期", "suppressed": "已停止投递"}


def browser_message(message, task_id=None):
    result = {key: message.get(key) for key in (
        "message_id", "kind", "from_task_id", "from_harness", "from_model", "target_task_id",
        "target_harness", "target_model", "target_host_id", "delivery_attempts", "acknowledged_by",
        "acknowledged_at", "created_at", "updated_at",
    )}
    if task_id is not None:
        result["direction"] = "inbound" if message["target_task_id"] == task_id else "outbound"
    state = message["state"]
    result["state"] = {"acked": "acknowledged", "delivered": "pending"}.get(state, state)
    wake = message["delivery_state"]
    result["delivery_state"] = {"unclaimed": "pending", "turn_started": "delivered"}.get(wake, wake)
    if wake == "wake_enqueued" and (state == "delivered" or message.get("delivery_confirmed")):
        result["delivery_state"] = "delivered"
    # Relay diagnostics and user-authored subjects may contain arbitrary private text.
    result["subject"] = KINDS.get(message["kind"], "协作消息")
    error = (message.get("last_delivery_error") or "").lower()
    summary = None
    if error:
        if "timeout" in error or "timed out" in error:
            summary = "等待目标会话响应超时"
        elif "permission" in error or "denied" in error:
            summary = "唤醒请求被拒绝"
        elif error == "人工确认未送达":
            summary = "人工确认未送达"
        else:
            summary = "中继已记录投递详情，可在消息回执中核对"
    result["last_delivery_error"] = summary
    return result


def _entry(message, now):
    def endpoint(side):
        harness = message.get(side + "_harness") or "未指定工具"
        model = message.get(side + "_model") or "未指定模型"
        task = message.get(side + "_task_id")
        return _esc(f"{harness} / {model}" + (f"（{task}）" if task else ""))

    wake = message.get("delivery_state")
    inbound = message.get("direction") == "inbound"
    meta = [f'尝试 {_esc(message.get("delivery_attempts") or 0)} 次']
    for key, label in (("target_host_id", "目标主机"), ("acknowledged_by", "签收方"),
                       ("last_delivery_error", "投递说明")):
        if message.get(key):
            meta.append(f'{label}：{_esc(message[key])}')
    if message.get("acknowledged_at"):
        meta.append("签收于 " + _esc(_fmt_age(message["acknowledged_at"], now)))
    actions = ""
    if wake == "uncertain":
        actions = (
            '<p>请先向目标会话核实，再记录结果。</p>'
            '<div class="actions-row">'
            '<button type="button" class="btn btn-sm" data-a2a-reconcile="delivered">确认已送达</button>'
            '<button type="button" class="btn btn-sm" data-a2a-reconcile="failed">标记未送达（保留邮箱可读）</button></div>'
        )
    state_cls = f"a2a-state-{_esc(wake)}" if wake else "a2a-state-unknown"
    return (
        f'<li class="a2a-entry {state_cls}" data-message="{_esc(message.get("message_id"))}">'
        f'<div class="a2a-entry-head">'
        f'<span class="badge">{"收到协作" if inbound else "发出协作"}</span> '
        f'<strong>{KINDS.get(message.get("kind"), "协作消息")}</strong> '
        f'<small>{_esc(_fmt_age(message.get("created_at"), now))}</small>'
        f'</div>'
        f'<p class="a2a-route">{endpoint("from")} → {endpoint("target")}</p>'
        f'<p class="a2a-status">{WAKE.get(wake, "唤醒进度未知")} · {MAIL.get(message.get("state"), "签收状态未知")}</p>'
        f'<small class="a2a-meta">{" · ".join(meta)}</small>{actions}</li>'
    )


def _owner_badges(endpoint, now):
    if not endpoint:
        return ""
    fresh = runtime_is_fresh(endpoint, now)
    state = endpoint.get("runtime_state") if fresh else "unknown"
    count = endpoint.get("active_subagents", 0) if fresh else 0
    labels = {"working": "处理中", "idle": "空闲", "waiting_permission": "等待人工授权",
              "subagent_active": "子代理运行中", "unknown": "状态未知"}
    if not isinstance(state, str) or state not in labels:
        state = "unknown"
    badges = []
    if state == "waiting_permission":
        badges.append(f'<span class="badge badge-warning" data-runtime-state="waiting_permission">{labels[state]}</span>')
    if state == "subagent_active" or (type(count) is int and count > 0):
        suffix = f" × {_esc(count)}" if type(count) is int and count > 0 else ""
        badges.append(f'<span class="badge" data-runtime-state="subagent_active">子代理运行中{suffix}</span>')
    if not badges:
        badges.append(f'<span class="badge" data-runtime-state="{_esc(state)}">{labels[state]}</span>')
    return " · 负责会话 " + " ".join(badges)


def render_timeline(messages, project_id, task_id, now, owner_runtime=None):
    warnings = sum(m.get("delivery_state") in ("failed", "uncertain") for m in messages)
    badge = f' <span class="badge badge-warning">{warnings} 条投递异常</span>' if warnings else ""
    entries = ('<ol>' + "".join(_entry(m, now) for m in messages) + '</ol>' if messages
               else '<p class="muted">暂无 Agent 协作或唤醒记录</p>')
    return (
        f'<details class="detail-a2a-card" data-project="{_esc(project_id)}" data-task="{_esc(task_id)}"'
        f'{" open" if warnings else ""}><summary>Agent 协作与唤醒记录 '
        f'<span class="badge">最近 {len(messages)} 条</span>{badge}{_owner_badges(owner_runtime, now)}</summary>'
        '<p>这里记录本任务收发的协作消息、跨机唤醒进度及签收情况。'
        '唤醒失败时，目标会话仍可手动读取邮箱。</p>'
        f'{entries}</details>'
    )
