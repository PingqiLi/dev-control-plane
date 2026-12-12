"""Display only states attested by Core. Never infer authorization from the path plan."""
from .common import _esc, _fmt_duration_compact


def progress_text(info, now=None):
    status = info.get("status")
    if status == "waiting":
        text = "释放后自动重试"
        started = info.get("started_at")
        if now and isinstance(started, (int, float)):
            text = f"已等 {_fmt_duration_compact(max(0, now - started))} · " + text
        return "等待路径释放", text
    if status in ("ready", "retrying"):
        return "重新核对路径", "DCP 将核对最新主干和占用情况"
    if status == "merge_conflict":
        return "等待作者解决冲突", "请在原工作树整合双方改动，复测后重新提交"
    if status == "requires_rebase":
        return "需要同步主干", "请在原工作树同步最新主干，复测后重新提交"
    if status == "path_wait_timeout":
        return "等待已超时", "请确认路径已释放，再次提交合入"
    return "", ""


def progress_files(info, *, link):
    holder = info.get("holder")
    if info.get("status") == "waiting" and holder:
        path = f'<code>{_esc(info["path"])}</code>' if info.get("path") else "所需路径"
        if str(holder).startswith("operation:"):
            return f'{path} 由交付操作 <code>{_esc(str(holder).removeprefix("operation:"))}</code> 占用'
        return f'{path} 由 {link(str(holder))} 占用'
    files = info.get("files") or []
    if not files:
        return ""
    return "、".join(f'<code>{_esc(item)}</code>' for item in files[:3]) + (" 等" if len(files) > 3 else "")
