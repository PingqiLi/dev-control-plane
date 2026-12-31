"""Common constants, escaping, formatting, and ID/prefix helpers for DCP TaskBoard Web UI."""

from __future__ import annotations

import html
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ...core.tasks import (
    format_escalation_source_text,
    get_effective_block_kind,
    get_escalation_source,
    parse_semantic_local_task_id,
    resolve_prefix_for_labels,
)
from ...core.tasks.fsm import ACTIVE_TASK_STATES, REWORK_DISPLAY_STATES, TERMINAL_TASK_STATES

_ACTIVE_REWORK_STATES = REWORK_DISPLAY_STATES

UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

UI_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": UI_CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _safe_http_url(url: Any) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        p = urlsplit(url.strip())
        hostname = p.hostname
        _ = p.port  # urllib validates malformed and out-of-range ports on access.
    except ValueError:
        return None
    if p.scheme in ("http", "https") and hostname:
        return url.strip()
    return None


def _fmt_bytes(n: int | float | None) -> str:
    if n is None:
        return "待统计"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} GB"


def _fmt_age(ts: float | None, now: float) -> str:
    if not ts:
        return "-"
    delta = max(0, int(now - float(ts)))
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def _fmt_duration_minutes(sec: float | int) -> str:
    mins = max(1, int(round(float(sec) / 60.0)))
    if mins < 60:
        return f"{mins} 分钟"
    hrs, rem = divmod(mins, 60)
    return f"{hrs} 小时 {rem} 分钟" if rem else f"{hrs} 小时"


def _fmt_duration_compact(sec: float | int) -> str:
    val = max(0.0, float(sec))
    if val < 1.0:
        return "< 1 秒"
    total_s = int(round(val))
    if total_s < 60:
        return f"{total_s} 秒"
    if total_s < 3600:
        mins, rem_s = divmod(total_s, 60)
        return f"{mins} 分 {rem_s} 秒" if rem_s else f"{mins} 分钟"
    hrs, rem = divmod(total_s, 3600)
    mins = rem // 60
    return f"{hrs} 小时 {mins} 分钟" if mins else f"{hrs} 小时"


def _fmt_elapsed_short(sec: float | int) -> str:
    """Format an elapsed work duration in compact minute-level units (`<1m`, `25m`, `2h`, `1h 30m`, `1d 4h`)."""
    if isinstance(sec, bool) or not isinstance(sec, (int, float)):
        return ""
    val = float(sec)
    if not math.isfinite(val):
        return ""
    total_mins = int(max(0.0, val) // 60)
    if total_mins < 1:
        return "<1m"
    if total_mins < 60:
        return f"{total_mins}m"
    if total_mins < 1440:
        hrs, rem_m = divmod(total_mins, 60)
        return f"{hrs}h {rem_m}m" if rem_m else f"{hrs}h"
    days, rem_total_m = divmod(total_mins, 1440)
    hrs = rem_total_m // 60
    return f"{days}d {hrs}h" if hrs else f"{days}d"


def _positive_finite_ts(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if math.isfinite(f) and f > 0:
            return f
    return None


def _build_lease_acquired_map(leases: Any) -> dict[str, float]:
    """Build `{task_id: earliest_acquired_at}` from active path leases for legacy claimed-task fallback."""
    out: dict[str, float] = {}
    if not isinstance(leases, (list, tuple)):
        return out
    for item in leases:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("task_id") or "").strip()
        ts = _positive_finite_ts(item.get("acquired_at"))
        if not tid or ts is None:
            continue
        prev = out.get(tid)
        if prev is None or ts < prev:
            out[tid] = ts
    return out


def _resolve_active_claimed_at(
    task: dict[str, Any],
    *,
    lease_acquired_by_tid: dict[str, float] | None = None,
) -> tuple[float | None, bool]:
    """Return `(claimed_at_ts, is_approx)` strictly for active (`claimed` / `verifying`) tasks.

    Uses authoritative `context.claimed_at` when present; for legacy active rows created prior
    to `claimed_at` persistence, falls back to earliest active `path_leases.acquired_at`, then
    `updated_at` (flagged `is_approx=True`). Non-active tasks always return `(None, False)`.
    """
    st = str(task.get("state") or "")
    if st not in ("claimed", "verifying"):
        return None, False
    ctx = task.get("context") or {}
    exact = _positive_finite_ts(ctx.get("claimed_at"))
    if exact is not None:
        return exact, False
    tid = str(task.get("task_id") or "").strip()
    if tid and lease_acquired_by_tid:
        lease_ts = _positive_finite_ts(lease_acquired_by_tid.get(tid))
        if lease_ts is not None:
            return lease_ts, True
    fallback = _positive_finite_ts(task.get("updated_at"))
    if fallback is not None:
        return fallback, True
    return None, False


_HARNESS_DISPLAY_LABELS: dict[str, str] = {
    "codex": "Codex",
    "antigravity": "Antigravity",
    "claude-code": "Claude Code",
    "cursor": "Cursor",
    "human": "Human",
}


def _format_harness_label(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    return _HARNESS_DISPLAY_LABELS.get(s.casefold(), s)


def _session_target(body: str, harness: Any, session_id: Any) -> str:
    """Mark already-escaped content for client-side enhancement without parsing display text."""
    if not harness or not session_id:
        return body
    return (f'<span data-session-harness="{_esc(harness)}" data-session-id="{_esc(session_id)}">'
            f'{body}</span>')


def _render_escalation_source_html(
    ctx: Mapping[str, Any] | None,
    *,
    escalation_reason: str | None = None,
) -> str:
    """Render an explicit, copy-friendly provenance strip for an escalated decision."""
    src = get_escalation_source(ctx, escalation_reason=escalation_reason)
    if not src:
        return ""
    kind = str(src.get("source_kind") or "").strip().lower()
    harness = _format_harness_label(src.get("harness"))
    sid = str(src.get("session_id") or "").strip()
    slabel = str(src.get("session_label") or "").strip()
    actor = str(src.get("actor") or "").strip()
    prof = str(src.get("profile_id") or "").strip()
    rule = str(src.get("rule") or "").strip()
    revs = [str(r).strip() for r in (src.get("reviewers") or ()) if str(r).strip()]
    run_id = str(src.get("run_id") or "").strip()

    bits: list[str] = ['<span class="attention-source-label">抛出源</span>']
    if kind == "session":
        pill = f"{harness} 会话" if harness else "Agent 会话"
        bits.append(f'<span class="meta-pill attention-source-pill is-session">{_esc(pill)}</span>')
        if slabel:
            bits.append(f'<span class="attention-source-text">{_esc(slabel)}</span>')
        if sid:
            bits.append(f'<code class="attention-session-id" title="{_esc(sid)}">{_esc(sid)}</code>')
        else:
            if actor:
                bits.append(f'<code class="attention-session-id">{_esc(actor)}</code>')
            bits.append('<span class="muted">（未提供会话 ID）</span>')
    elif kind == "acceptance":
        bits.append('<span class="meta-pill attention-source-pill is-acceptance">独立验收</span>')
        if revs:
            bits.append(f'<code class="attention-session-id">{_esc(", ".join(revs[:4]))}</code>')
        elif run_id:
            bits.append(f'<code class="attention-session-id">{_esc(run_id)}</code>')
    elif kind == "ui":
        bits.append('<span class="meta-pill attention-source-pill is-ui">Web 看板</span>')
        if actor:
            bits.append(f'<code class="attention-session-id">{_esc(actor)}</code>')
        if slabel:
            bits.append(f'<span class="attention-source-text">{_esc(slabel)}</span>')
    elif kind == "system":
        bits.append('<span class="meta-pill attention-source-pill is-system">系统自动升级</span>')
        if sid:
            sess_txt = f"{harness} · {sid}" if harness else sid
            bits.append('<span class="muted">关联会话</span>')
            bits.append(f'<code class="attention-session-id" title="{_esc(sid)}">{_esc(sess_txt)}</code>')
    else:
        bits.append('<span class="meta-pill attention-source-pill is-api">CLI / API</span>')
        if actor:
            bits.append(f'<code class="attention-session-id">{_esc(actor)}</code>')
        bits.append('<span class="muted">（未附带会话 ID）</span>')

    if kind in ("session", "system") and harness and sid:
        start = 1 if kind == "session" else len(bits) - 1
        bits[start:] = [_session_target("".join(bits[start:]), harness, sid)]
    return (
        f'<div class="attention-source" data-escalation-source-kind="{_esc(kind or "api")}">'
        f'{"".join(bits)}</div>'
    )


def _escalation_source_chip_parts(
    ctx: Mapping[str, Any] | None,
    *,
    escalation_reason: str | None = None,
) -> tuple[str, str, str] | None:
    """Return `(tooltip, short_chip_label, search_tokens)` for escalated task cards."""
    src = get_escalation_source(ctx, escalation_reason=escalation_reason)
    if not src:
        return None
    kind = str(src.get("source_kind") or "").strip().lower()
    harness = _format_harness_label(src.get("harness"))
    sid = str(src.get("session_id") or "").strip()
    slabel = str(src.get("session_label") or "").strip()
    actor = str(src.get("actor") or "").strip()
    prof = str(src.get("profile_id") or "").strip()
    revs = [str(r).strip() for r in (src.get("reviewers") or ()) if str(r).strip()]
    tip = f"抛出源：{format_escalation_source_text(src)}"

    if kind == "session":
        short_sid = sid[:8] if len(sid) > 12 else sid
        if harness and short_sid:
            label = f"{harness} · {short_sid}"
        elif short_sid:
            label = f"会话 · {short_sid}"
        elif harness and slabel:
            label = f"{harness} · {slabel[:14]}"
        else:
            label = f"{harness} 会话" if harness else (slabel[:18] or "Agent 会话")
    elif kind == "acceptance":
        label = "独立验收"
    elif kind == "ui":
        label = "看板升级"
    elif kind == "system":
        label = "系统升级"
    else:
        label = f"API · {actor[:14]}" if actor else "CLI / API"

    search_tokens = " ".join(
        tok
        for tok in (kind, str(src.get("harness") or ""), harness, sid, slabel, actor, prof, *revs)
        if tok
    )
    return tip, label, search_tokens


def _resolve_active_assignee(
    task: dict[str, Any],
    ts_now: float,
) -> tuple[str, str, str, bool]:
    """Return `(owner_thread, harness_label, display_label, lease_expired)` strictly for active states.

    Only `claimed` and `verifying` tasks carry an active assignee; tasks in any other state
    return empty strings so stale `last_owner_harness` / `owner_thread` are never misrepresented
    as currently working. Lease expiry is flagged strictly on `claimed` snapshots whose
    `claim_lease_until` is already in the past, without inferring release client-side.
    """
    st = str(task.get("state") or "")
    if st not in ("claimed", "verifying"):
        return "", "", "", False
    ctx = task.get("context") or {}
    owner = str(task.get("owner_thread") or "").strip()
    harness = _format_harness_label(ctx.get("last_owner_harness"))
    if harness and owner:
        display = f"{harness} · {owner}"
    else:
        display = owner or harness
    lease_expired = False
    if st == "claimed":
        lease_until = task.get("claim_lease_until")
        if (
            isinstance(lease_until, (int, float))
            and not isinstance(lease_until, bool)
            and float(lease_until) < ts_now
        ):
            lease_expired = True
    return owner, harness, display, lease_expired


def _priority_badge(priority: int) -> tuple[str, str]:
    if priority <= 15:
        return "P0", "prio-p0"
    if priority <= 40:
        return "P1", "prio-p1"
    if priority <= 75:
        return "P2", "prio-p2"
    return ("P3" if priority == 100 else f"P{priority}"), "prio-p3"


_STAGE_TONE_CLASSES: dict[str, str] = {
    "ready": "stage-tone-ready",
    "goal": "stage-tone-goal",
    "neutral": "stage-custom",
}
_RESERVED_STAGE_CLASSES: frozenset[str] = frozenset({
    "stage-post-gate",
    "stage-custom",
    "stage-tone-ready",
    "stage-tone-goal",
})
_SAFE_STAGE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _safe_stage_slug_class(key: str) -> str:
    """Return a CSS-safe `stage-<slug>` class token restricted to `[a-z0-9-]`, or `""` for unsafe keys."""
    if not _SAFE_STAGE_KEY_RE.fullmatch(key):
        return ""
    slug = re.sub(r"[^a-z0-9-]+", "-", key.replace("_", "-")).strip("-")
    if not slug:
        return ""
    cls = f"stage-{slug}"
    if cls in _RESERVED_STAGE_CLASSES:
        return ""
    return cls


def _post_gate_stage_badge(
    stage: Any,
    *,
    stage_labels: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Return `(stage_key, display_label, css_class, tooltip)` for a post-gate gap stage.

    Built-in defaults contain only domain-neutral `post_gate`. Custom stage labels/tooltips/tones
    are supplied declaratively via `stage_labels` (catalog JSON or project `goal_catalog.stage_labels`),
    with CSS-safe slug classes and neutral fallback for unconfigured stages.
    """
    raw = str(stage or "").strip()
    key = raw.lower() if raw else "post_gate"
    slug_cls = _safe_stage_slug_class(key)

    configured: Any = None
    if isinstance(stage_labels, dict):
        for cfg_k, cfg_v in stage_labels.items():
            if str(cfg_k or "").strip().lower() == key:
                configured = cfg_v
                break

    if isinstance(configured, str) and configured.strip():
        lbl = configured.strip()
        base_cls = "stage-post-gate" if key == "post_gate" else "stage-custom"
        cls = f"{base_cls} {slug_cls}" if slug_cls else base_cls
        tip = f"{lbl}（{raw}）" if raw and lbl != raw else f"阶段：{lbl}"
        return key, lbl, cls, tip

    if isinstance(configured, dict):
        lbl = str(configured.get("label") or "").strip()
        tip = str(configured.get("tooltip") or "").strip()
        tone = str(configured.get("tone") or "").strip().lower()
        if lbl or tip or tone in _STAGE_TONE_CLASSES:
            default_lbl = "后续改进" if key == "post_gate" else raw
            eff_lbl = lbl or default_lbl
            eff_tip = tip or (
                "单独跟踪的后续事项"
                if key == "post_gate" and not lbl
                else (f"{eff_lbl}（{raw}）" if raw and eff_lbl != raw else f"阶段：{eff_lbl}")
            )
            if tone in _STAGE_TONE_CLASSES:
                base_cls = _STAGE_TONE_CLASSES[tone]
            else:
                base_cls = "stage-post-gate" if key == "post_gate" else "stage-custom"
            cls = f"{base_cls} {slug_cls}" if slug_cls else base_cls
            return key, eff_lbl, cls, eff_tip

    if key == "post_gate":
        return "post_gate", "后续改进", "stage-post-gate", "单独跟踪的后续事项"

    fallback_cls = f"stage-custom {slug_cls}" if slug_cls else "stage-custom"
    return key, raw, fallback_cls, f"阶段：{raw}"


def _clean_display_title(
    raw_title: str,
    *,
    issue_number: int | str | None = None,
    priority_label: str | None = None,
) -> str:
    """Clean redundant leading `#<issue>`, `Roadmap:`, and matching `[P0]` prefixes for display only.

    Peels prefixes sequentially from the start and stops immediately upon reaching body text.
    Never strips mismatched issue numbers, mismatched priorities, or meaningful brackets.
    Falls back to the raw title if stripping would yield an empty string.
    """
    orig = str(raw_title or "").strip()
    if not orig:
        return ""
    s = orig
    issue_num_str: str | None = None
    if issue_number is not None and str(issue_number).strip().isdigit():
        issue_num_str = str(int(str(issue_number).strip()))
    prio_str = str(priority_label or "").strip().upper()
    if prio_str not in ("P0", "P1", "P2", "P3"):
        prio_str = ""

    while True:
        changed = False
        if issue_num_str:
            m = re.match(rf"^#{re.escape(issue_num_str)}(?:(?:\s*[:：\-—]\s*)|\s+|$)(.*)$", s)
            if m:
                s = m.group(1).strip()
                changed = True
                continue
        m_rm = re.match(r"^roadmap\s*[:：]\s*(.*)$", s, re.IGNORECASE)
        if m_rm:
            s = m_rm.group(1).strip()
            changed = True
            continue
        if prio_str:
            m_pr = re.match(rf"^[\[\(【]{re.escape(prio_str)}[\]\)】]\s*(.*)$", s, re.IGNORECASE)
            if m_pr:
                s = m_pr.group(1).strip()
                changed = True
                continue
        if not changed:
            break
    return s or orig


def _dedupe_notes(notes: list[Any]) -> list[dict[str, Any]]:
    """Merge identical consecutive or repeated note texts while preserving count and timestamps."""
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in notes:
        if not isinstance(item, dict):
            continue
        text = str(item.get("note") or "").strip()
        if not text:
            continue
        at = item.get("at")
        if text not in grouped:
            grouped[text] = {"note": text, "latest_at": at, "count": 1, "timestamps": [at]}
            order.append(text)
        else:
            rec = grouped[text]
            rec["count"] += 1
            rec["timestamps"].append(at)
            if isinstance(at, (int, float)) and (
                not isinstance(rec["latest_at"], (int, float)) or at > rec["latest_at"]
            ):
                rec["latest_at"] = at
    return [grouped[k] for k in order]


def _is_consolidated_task(task: dict[str, Any]) -> bool:
    ctx = task.get("context")
    if isinstance(ctx, dict) and ctx.get("consolidated_into"):
        return True
    return str(task.get("blocked_reason") or "").strip().startswith("consolidated_into:")


def _classify_task_bucket(
    task: dict[str, Any],
    *,
    reviewing_ids: set[str],
    queued_ids: set[str],
    manual_ids: set[str],
) -> tuple[str, str, str]:
    """Return `(bucket_key, display_label, badge_css_class)` using one unified taxonomy."""
    st = str(task.get("state") or "")
    tid = str(task.get("task_id") or "")
    if st == "rework":
        return "active", "返工中", "st-claimed"
    if st == "escalated":
        return "escalated", "需你决策", "st-escalated"
    if st in ACTIVE_TASK_STATES:
        return "active", "验证中" if st == "verifying" else "执行中", "st-claimed"
    if st == "awaiting_acceptance":
        if tid in reviewing_ids:
            return "reviewing", "AI 正在复审", "st-claimed"
        ctx = task.get("context")
        evidence = ctx.get("evidence_wait") if isinstance(ctx, dict) else None
        if task.get("waiting_for_evidence") is True or (isinstance(evidence, dict) and evidence):
            return "evidence_wait", "等待运行期证据", "st-awaiting"
        if tid in manual_ids:
            return "manual_acceptance", "待实跑或人工验收", "st-awaiting"
        if tid in queued_ids:
            return "review_queued", "待 AI 代码复审", "st-awaiting"
        return "awaiting_unknown", "验收状态待确认", "st-pending"
    if st == "ready":
        return "ready", "待开发", "st-ready"
    if st == "blocked":
        if _is_consolidated_task(task):
            return "parked", "已归拢", "st-pending"
        if get_effective_block_kind(task.get("context")) == "parked":
            return "parked", "远期搁置", "st-pending"
        return "blocked", "等待外部条件", "st-blocked"
    if st == "pending":
        return "pending", "等待依赖", "st-pending"
    if st == "done":
        return "done", "任务已完成", "st-done"
    if st == "cancelled":
        return "cancelled", "已取消", "st-pending"
    return st or "pending", st or "等待依赖", "st-pending"


def present_task_status(task: dict[str, Any]) -> tuple[str, str, str]:
    """Use the board's live review classification when available."""
    return task.get("ui_status") or _classify_task_bucket(task, reviewing_ids=set(), queued_ids=set(), manual_ids=set())


@dataclass(frozen=True)
class TaskUIProjection:
    bucket: str
    bucket_label: str
    badge_cls: str
    is_terminal: bool
    is_rework: bool


def _project_task_ui(task: dict[str, Any], classified_bucket: tuple[str, str, str]) -> TaskUIProjection:
    state = task.get("state")
    context = task.get("context") or {}
    return TaskUIProjection(
        *classified_bucket,
        is_terminal=state in TERMINAL_TASK_STATES,
        is_rework=state in REWORK_DISPLAY_STATES and bool(context.get("rework_priority")),
    )


def _clean_inline_markdown(text: str) -> str:
    """Strip common inline Markdown syntax (`**bold**`, `__bold__`, `` `code` ``) for clean single-line previews."""
    s = str(text or "")
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+)__", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _truncate_text(text: str, limit: int) -> str:
    """Truncate text cleanly with an ellipsis without splitting ASCII words mid-token."""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    if limit > 12 and re.match(r"[A-Za-z0-9_-]", s[limit - 1]) and re.match(r"[A-Za-z0-9_-]", s[limit]):
        m = re.search(r"[\s，。、；：,.;:()（）/\\-][^\s，。、；：,.;:()（）/\\-]*$", cut)
        if m and m.start() >= int(limit * 0.6):
            cut = cut[: m.start()]
    cut = cut.rstrip(" \t\r\n，、；：,:;-—·/")
    return f"{cut}…"


_TECH_NOISE_QUOTA_RE = re.compile(
    r"resource_exhausted|individual\s+quota\s+reached|quota\s+(?:reached|exceeded|exhausted)"
    r"|too\s+many\s+requests|rate[\s_-]?limit|\b(?:http|code|status)\s*[:=]?\s*429\b|\"code\"\s*:\s*429",
    re.IGNORECASE,
)
_TECH_NOISE_SESSION_RE = re.compile(
    r"failed\s+to\s+start\s+conversation|empty\s+conversation\s+id"
    r"|conversation\s+id\s+(?:missing|empty)|session\s+failed\s+to\s+start",
    re.IGNORECASE,
)
_TECH_NOISE_AUTH_RE = re.compile(
    r"unauthenticated|permission_denied|invalid[\s_-]?api[\s_-]?key|unauthorized|token\s+expired|login\s+required",
    re.IGNORECASE,
)
_TECH_NOISE_TIMEOUT_RE = re.compile(
    r"deadline_exceeded|connection\s+refused|econnreset|\b(?:502|503|504)\b"
    r"|(?:service\s+unavailable|unavailable).*(?:agy_error|rpc|grpc|quota|retry)"
    r"|(?:agy_error|reviewer|裁判|grpc|rpc).*(?:timed\s*out|timeout|unavailable)",
    re.IGNORECASE,
)
_TECH_NOISE_RAW_RE = re.compile(
    r"agy_error\s*:|traceback\s*\(most\s+recent\s+call\s+last\)"
    r"|\{\s*\"(?:short_error|error|code|status|message|detail)\"\s*:"
    r"|全部裁判执行失败|\[dcp\s*合并器\]",
    re.IGNORECASE,
)
_JSON_BLOB_RE = re.compile(r"\{[^{}]{32,}\}?|\{\s*\"[^\"]+\"\s*:.*$", re.DOTALL)
_TRACEBACK_TAIL_RE = re.compile(r"traceback\s*\(most\s+recent\s+call\s+last\).*$", re.IGNORECASE | re.DOTALL)
_AGY_ERROR_TAIL_RE = re.compile(r"agy_error\s*:.*$", re.IGNORECASE | re.DOTALL)


def _has_raw_tech_noise(raw_text: str) -> bool:
    """Return True when raw text contains CLI/API error payloads, quota logs, or stack traces."""
    s = str(raw_text or "").strip()
    if not s:
        return False
    return bool(
        _TECH_NOISE_QUOTA_RE.search(s)
        or _TECH_NOISE_SESSION_RE.search(s)
        or _TECH_NOISE_AUTH_RE.search(s)
        or _TECH_NOISE_TIMEOUT_RE.search(s)
        or _TECH_NOISE_RAW_RE.search(s)
        or _JSON_BLOB_RE.search(s)
    )


def _humanize_task_hint(raw_text: str, *, limit: int = 120) -> str:
    """Sanitize raw CLI/API quota errors, JSON blobs, and tracebacks into concise Chinese card hints."""
    raw = str(raw_text or "").strip()
    if not raw:
        return ""
    if _TECH_NOISE_QUOTA_RE.search(raw):
        return "AI 裁判额度已用尽，建议切换备用裁判重试复审"
    if _TECH_NOISE_SESSION_RE.search(raw):
        return "AI 裁判会话启动失败，建议重试复审"
    if _TECH_NOISE_AUTH_RE.search(raw):
        return "AI 裁判鉴权异常，请检查登录或凭据后重试"
    if _TECH_NOISE_TIMEOUT_RE.search(raw):
        return "AI 裁判调用超时或服务暂不可用，建议重试复审"
    if _TECH_NOISE_RAW_RE.search(raw) or _JSON_BLOB_RE.search(raw):
        if "裁判" in raw or "agy_error" in raw.lower() or "合并器" in raw:
            return "AI 裁判执行异常，请展开详情查看原始日志并重试复审"
        cleaned = _AGY_ERROR_TAIL_RE.sub("", raw)
        cleaned = _TRACEBACK_TAIL_RE.sub("", cleaned)
        cleaned = _JSON_BLOB_RE.sub("", cleaned)
        cleaned = _clean_inline_markdown(cleaned).strip(" ：:;；-—·")
        if cleaned and len(cleaned) >= 4:
            return _truncate_text(cleaned, limit)
        return "执行出现技术异常，请展开详情查看原始日志"
    return _truncate_text(_clean_inline_markdown(raw), limit)


def _humanize_op_error(raw_error: str) -> str:
    """Translate raw delivery/verification operation errors into a 1-sentence human Chinese summary."""
    raw = str(raw_error or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if "base branch moved" in low or "atomic update-ref cas failed" in low or "expected_base" in low:
        return "主干已有新提交，基线过期需重新合入"
    if "merge conflict" in low or "not fast-forward" in low or "non-fast-forward" in low:
        return "与主干存在合并冲突，需先同步基线并解决冲突"
    if "oom/postgres" in low:
        return "验证数据库容器内存不足（OOM）"
    if "oom/" in low or "oomkilled" in low:
        return "验证容器内存不足（OOM）"
    m_to = re.search(r"timeout:([a-z0-9_.-]+)", low)
    if m_to:
        step = m_to.group(1)
        step_map = {
            "integration": "集成测试超时",
            "unit": "单元测试超时",
            "governance": "治理检查超时",
            "lint": "代码规范检查超时",
            "typecheck": "类型检查超时",
        }
        return step_map.get(step, f"验证步骤（{step}）超时")
    if "verification_failed:" in low:
        tail = raw.split(":", 1)[1].strip() if ":" in raw else ""
        # Keep only concise step names if short and clean (skip generic 'step' fallback)
        step_part = tail.split("(", 1)[0].split("\n", 1)[0].strip()
        if step_part and step_part.lower() != "step" and len(step_part) <= 36 and re.fullmatch(r"[A-Za-z0-9_,./ -]+", step_part):
            return f"自动验证未通过（失败步骤：{step_part}）"
        return "自动验证未通过（详见失败步骤）"
    if "self-grading blocked" in low:
        return "拒绝合入：特性提交禁止修改能力验收目录"
    if "unresolved_blocking_findings" in low or "review_blocked" in low:
        return "存在未解决的阻断性复审问题，无法合入"
    if "staleclaimerror" in low or "stale claim" in low or "claim_token" in low:
        return "任务认领令牌已过期，请重新认领后再提交"
    if "unknown revision" in low or "bad object" in low or ("commit" in low and "not found" in low):
        return "目标提交在远程仓库中未找到（请先推送到 staging）"
    if "timeout" in low or "timed out" in low or "lease expired" in low:
        return "执行超时或结果未及时回传，请核实后处理"
    if "cancel" in low:
        return "操作已取消"
    return _humanize_task_hint(raw, limit=110)


def _humanize_op_stage(kind: str, state: str, *, ci_mode="", waiting_on_lock=False,
                       verification_kind="unknown") -> tuple[str, str]:
    """Separate successful operations from checks that actually executed."""
    if kind == "deliver":
        if state == "queued":
            return "等待合并排队", ("排队等待同一资源锁释放" if waiting_on_lock else "已加入合入队列，等待执行")
        if state == "succeeded":
            if ci_mode == "skip_ci_authorized":
                return "已合入", "已授权跳过 CI 并合入主干"
            if verification_kind in ("reused", "partial_reuse"):
                return "已合入", "复用了全部或部分验证结果"
            return "已合入", "自动验证通过并已合入主干" if verification_kind == "verified" else "未记录验证方式"
    if kind == "verify" and state == "succeeded":
        return {
            "verified": ("验证通过", "所选校验已全部通过"),
            "skipped": ("已跳过", "本次未运行验证"),
            "precheck": ("预检通过", "仅供预检，不作为正式交付依据"),
            "targeted_rerun": ("定向复测通过", "仅运行指定用例"),
            "non_authoritative": ("检查完成", "不作为正式交付依据"),
            "reused": ("复用通过", "沿用已有验证结果"),
            "partial_reuse": ("验证通过", "部分步骤复用了已有结果"),
        }.get(verification_kind, ("验证已结束", "未记录验证结果"))
    if kind in ("deliver", "verify"):
        land = kind == "deliver"
        return {
            "queued": ("等待验证排队", "已加入沙箱验证队列"),
            "running": ("正在沙箱验证", "正在执行自动验证并准备合入主干" if land else "正在沙箱中运行自动校验"),
            "failed": ("合入失败", "验证或合入步骤未通过") if land else ("验证失败", "沙箱验证未通过"),
            "uncertain": ("结果待核实", "外部合入状态未知，请核实后结算" if land else "验证状态未知，请核实后结算"),
            "cancel_requested": ("正在取消", "已发起取消，等待当前步骤退出"),
            "cancelled": ("已取消", "合入操作已取消" if land else "沙箱验证已取消"),
        }.get(state, (state, ""))
    return {
        "queued": f"等待{kind}", "running": f"正在{kind}", "succeeded": "已完成",
        "failed": f"{kind}失败", "uncertain": "结果待核实", "cancel_requested": "正在取消",
        "cancelled": "已取消",
    }.get(state, state), ""


_INLINE_MD_TOKEN_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")
_CHECKLIST_ITEM_RE = re.compile(r"^(?:-\s*)?\[([ xX])\]\s*(.*)$")


_MD_RICH_INLINE_RE = re.compile(
    r"`([^`\n]+)`"
    r"|\[([^\]\n]+)\]\(([^)\s]+)\)"
    r"|\*\*([^*\n]+)\*\*"
    r"|~~([^~\n]+)~~"
    r"|(?<!\*)\*([^*\n]+)\*(?!\*)"
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_MD_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_MD_OL_RE = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")


def _render_safe_inline_md_rich(text: str) -> str:
    """HTML-escape text while safely rendering inline code, links, bold, italic, and strikethrough."""
    raw = str(text or "")
    if not raw:
        return ""
    out: list[str] = []
    pos = 0
    for m in _MD_RICH_INLINE_RE.finditer(raw):
        if m.start() > pos:
            out.append(_esc(raw[pos : m.start()]))
        code_txt, link_lbl, link_url, bold_txt, strike_txt, italic_txt = m.groups()
        if code_txt is not None:
            out.append(f"<code>{_esc(code_txt)}</code>")
        elif link_lbl is not None and link_url is not None:
            safe_url = _safe_http_url(link_url)
            if safe_url:
                out.append(
                    f'<a href="{_esc(safe_url)}" target="_blank" rel="noopener noreferrer">{_esc(link_lbl)}</a>'
                )
            else:
                out.append(_esc(m.group(0)))
        elif bold_txt is not None:
            out.append(f"<strong>{_esc(bold_txt)}</strong>")
        elif strike_txt is not None:
            out.append(f"<del>{_esc(strike_txt)}</del>")
        elif italic_txt is not None:
            out.append(f"<em>{_esc(italic_txt)}</em>")
        else:
            out.append(_esc(m.group(0)))
        pos = m.end()
    if pos < len(raw):
        out.append(_esc(raw[pos:]))
    return "".join(out)


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _render_safe_markdown(text: str, *, _depth: int = 0, _max_depth: int = 12) -> str:
    """Render block-level Markdown into clean, 100% XSS-safe HTML (zero external deps)."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not raw.strip():
        return ""

    lines = raw.split("\n")
    blocks: list[str] = []
    i = 0
    n = len(lines)

    def _is_block_start(idx: int) -> bool:
        ln = lines[idx]
        if not ln.strip():
            return True
        if _MD_FENCE_RE.match(ln) or _MD_HEADING_RE.match(ln) or _MD_HR_RE.match(ln):
            return True
        if ln.lstrip().startswith(">"):
            return True
        if _MD_UL_RE.match(ln) or _MD_OL_RE.match(ln):
            return True
        if "|" in ln and idx + 1 < n and _MD_TABLE_SEP_RE.match(lines[idx + 1]):
            return True
        return False

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        # 1. Fenced code block
        m_fence = _MD_FENCE_RE.match(line)
        if m_fence:
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            lang = re.sub(r"[^a-zA-Z0-9_+-]+", "", m_fence.group(2).strip().split()[0]) if m_fence.group(2).strip() else ""
            code_lines: list[str] = []
            i += 1
            while i < n:
                end_m = _MD_FENCE_RE.match(lines[i])
                if end_m and end_m.group(1)[0] == fence_char and len(end_m.group(1)) >= fence_len and not end_m.group(2).strip():
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            lang_cls = f' class="lang-{_esc(lang.lower())}"' if lang else ""
            blocks.append(f'<pre class="md-code-block"><code{lang_cls}>{_esc(chr(10).join(code_lines))}</code></pre>')
            continue

        # 2. ATX Heading
        m_head = _MD_HEADING_RE.match(line)
        if m_head:
            level = len(m_head.group(1))
            content = m_head.group(2).strip().rstrip("#").strip()
            blocks.append(f'<div class="md-h md-h{level}" role="heading" aria-level="{min(6, level + 2)}">{_render_safe_inline_md_rich(content)}</div>')
            i += 1
            continue

        # 3. Horizontal rule
        if _MD_HR_RE.match(line):
            blocks.append('<hr class="md-hr">')
            i += 1
            continue

        # 4. Blockquote
        if line.lstrip().startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]) if _depth < _max_depth else lines[i].strip())
                i += 1
            if _depth >= _max_depth:
                blocks.append(f'<p>{"<br>".join(_esc(ql) for ql in q_lines)}</p>')
            else:
                inner = _render_safe_markdown("\n".join(q_lines), _depth=_depth + 1, _max_depth=_max_depth)
                blocks.append(f'<blockquote class="md-quote">{inner}</blockquote>')
            continue

        # 5. GFM Table
        if "|" in line and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_md_table_row(line)
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                body_rows.append(_split_md_table_row(lines[i]))
                i += 1
            th_html = "".join(f"<th>{_render_safe_inline_md_rich(c)}</th>" for c in headers)
            tr_parts: list[str] = []
            for row in body_rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(f"<td>{_render_safe_inline_md_rich(c)}</td>" for c in padded[: len(headers)])
                tr_parts.append(f"<tr>{tds}</tr>")
            tbody_html = f'<tbody>{"".join(tr_parts)}</tbody>' if tr_parts else ""
            blocks.append(
                f'<div class="md-table-wrap"><table class="md-table"><thead><tr>{th_html}</tr></thead>{tbody_html}</table></div>'
            )
            continue

        # 6. Unordered / Checklist
        if _MD_UL_RE.match(line):
            items: list[str] = []
            has_chk = False
            while i < n:
                m_ul = _MD_UL_RE.match(lines[i])
                if not m_ul:
                    break
                item_lines = [m_ul.group(2).strip()]
                i += 1
                while i < n and lines[i].strip() and not _is_block_start(i):
                    item_lines.append(lines[i].strip())
                    i += 1
                item_raw = " ".join(item_lines)
                m_chk = _CHECKLIST_ITEM_RE.match(item_raw)
                if m_chk:
                    has_chk = True
                    checked = m_chk.group(1).lower() == "x"
                    mark = "✓" if checked else ""
                    cls = "md-check is-checked" if checked else "md-check"
                    items.append(
                        f'<li class="{cls}"><span class="ac-box" aria-hidden="true">{mark}</span>'
                        f'<span>{_render_safe_inline_md_rich(m_chk.group(2))}</span></li>'
                    )
                else:
                    items.append(f"<li>{_render_safe_inline_md_rich(item_raw)}</li>")
            ul_cls = "md-list md-checklist" if has_chk else "md-list"
            blocks.append(f'<ul class="{ul_cls}">{"".join(items)}</ul>')
            continue

        # 7. Ordered list
        if _MD_OL_RE.match(line):
            items = []
            while i < n:
                m_ol = _MD_OL_RE.match(lines[i])
                if not m_ol:
                    break
                item_lines = [m_ol.group(2).strip()]
                i += 1
                while i < n and lines[i].strip() and not _is_block_start(i):
                    item_lines.append(lines[i].strip())
                    i += 1
                items.append(f"<li>{_render_safe_inline_md_rich(' '.join(item_lines))}</li>")
            blocks.append(f'<ol class="md-list md-olist">{"".join(items)}</ol>')
            continue

        # 8. Paragraph
        para_lines: list[str] = []
        while i < n and not _is_block_start(i):
            para_lines.append(lines[i].strip())
            i += 1
        if para_lines:
            blocks.append(f'<p>{"<br>".join(_render_safe_inline_md_rich(pl) for pl in para_lines)}</p>')
        else:
            blocks.append(f"<p>{_render_safe_inline_md_rich(line.strip())}</p>")
            i += 1

    return "".join(blocks)


def _render_safe_inline_md(text: str) -> str:
    """HTML-escape text while safely rendering inline `` `code` `` and `**bold**` spans (100% XSS-safe)."""
    raw = str(text or "")
    if not raw:
        return ""
    out: list[str] = []
    pos = 0
    for m in _INLINE_MD_TOKEN_RE.finditer(raw):
        if m.start() > pos:
            out.append(_esc(raw[pos : m.start()]))
        tok = m.group(0)
        if tok.startswith("`") and tok.endswith("`") and len(tok) >= 3:
            out.append(f"<code>{_esc(tok[1:-1])}</code>")
        elif tok.startswith("**") and tok.endswith("**") and len(tok) >= 5:
            out.append(f"<strong>{_esc(tok[2:-2])}</strong>")
        else:
            out.append(_esc(tok))
        pos = m.end()
    if pos < len(raw):
        out.append(_esc(raw[pos:]))
    return "".join(out)


def _extract_manual_hint(task: dict[str, Any]) -> str:
    """Derive a concise 1-line next-step hint for a manual/field-run acceptance task."""
    ctx = task.get("context") or {}
    for item in task.get("acceptance") or []:
        raw = str(item or "").strip()
        if raw.startswith(("[ ]", "- [ ]")):
            cleaned = re.sub(r"^(?:-\s*)?\[\s*\]\s*", "", raw).strip()
            cleaned = _clean_inline_markdown(cleaned)
            if cleaned:
                return f"需人工验证：{_truncate_text(cleaned, 130)}"
    goal_al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else None
    if goal_al:
        for it in goal_al.get("unaccepted_items") or []:
            if isinstance(it, dict) and str(it.get("outcome") or "").strip():
                cleaned = _clean_inline_markdown(str(it["outcome"]))
                return f"需人工验证：{_truncate_text(cleaned, 130)}"
    return "需实际运行记录或人工检查，代码复审无法提供所需证据"


_PREFIX_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,11}$")
_TITLE_CODE_PREFIX_RE = re.compile(r"^(?:[\[\(【]\s*)?([A-Za-z][A-Za-z0-9]{1,11})[-_]\d+\b")
_TID_CODE_PREFIX_RE = re.compile(r"^([A-Za-z]{2,12})[-_]?\d+(?:[-_]|$)")


def _extract_catalog_prefixes(goal_cat: dict[str, Any] | None) -> set[str]:
    """Dynamically collect uppercase semantic prefixes from the active project's GoalCatalog."""
    prefixes: set[str] = set()
    if not isinstance(goal_cat, dict):
        return prefixes

    def _add_from_code(raw: Any) -> None:
        s = str(raw or "").strip()
        if not s:
            return
        head = s.split("-", 1)[0].strip().upper()
        if head and _PREFIX_TOKEN_RE.match(head):
            prefixes.add(head)

    for grp in goal_cat.get("groups") or []:
        if not isinstance(grp, dict):
            continue
        _add_from_code(grp.get("code"))
        for node in grp.get("nodes") or []:
            if isinstance(node, dict):
                _add_from_code(node.get("code"))
    for gap in goal_cat.get("post_gate_gaps") or []:
        if isinstance(gap, dict):
            _add_from_code(gap.get("code"))
    return prefixes


def _local_short_id(task: dict[str, Any]) -> str | None:
    """Return canonical display short ID (`<PREFIX>-<N>` or `T-<N>`) for local tasks."""
    tid = str(task.get("task_id") or "").strip()
    if tid and parse_semantic_local_task_id(tid) is not None:
        return tid
    ctx = task.get("context") or {}
    raw = task.get("local_number")
    if raw is None:
        raw = ctx.get("local_number")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw > 0:
        return f"T-{raw}"
    return None


def _resolve_task_prefix(
    task: dict[str, Any],
    label_prefix_rules: list[dict[str, Any]] | None = None,
    *,
    catalog_prefixes: set[str] | None = None,
) -> str:
    """Resolve an optional semantic domain prefix for display only (100% project-agnostic).

    Precedence:
      1. `context.goal_alignment.domain_prefix` (derived from catalog node/gap `code`).
      2. Optional project-configured `task_display_prefixes` label rules (`[{"label": "...", "prefix": "..."}]`).
      3. Explicit task metadata: `context.domain_prefix` or `domain:<X>` / `area:<X>` label.
      4. Dynamic catalog prefix match at start of `title` (`<PREFIX>-<N>`) or `task_id` (`<prefix><N>-...`).
      5. Semantic local task ID prefix (`<PREFIX>-<N>`).
      6. Core acceptance review proposals (`source == "acceptance_proposal"` or `review:out-of-scope` label) -> `REVIEW`.
    """
    ctx = task.get("context") or {}
    goal_al = ctx.get("goal_alignment") if isinstance(ctx.get("goal_alignment"), dict) else None
    if goal_al:
        dp = str(goal_al.get("domain_prefix") or "").strip()
        if dp:
            return dp

    raw_labels = [str(lbl).strip() for lbl in (ctx.get("labels") or []) if isinstance(lbl, str) and str(lbl).strip()]
    task_labels_cf = {lbl.casefold() for lbl in raw_labels}
    if label_prefix_rules and raw_labels:
        matched_rule_prefix = resolve_prefix_for_labels(raw_labels, label_prefix_rules)
        if matched_rule_prefix:
            return matched_rule_prefix

    explicit_dp = str(ctx.get("domain_prefix") or "").strip().upper()
    if explicit_dp and _PREFIX_TOKEN_RE.match(explicit_dp):
        return explicit_dp
    for lbl in raw_labels:
        low = lbl.casefold()
        if low.startswith(("domain:", "area:")):
            cand = lbl.split(":", 1)[1].strip().upper()
            if cand and _PREFIX_TOKEN_RE.match(cand):
                return cand

    if catalog_prefixes:
        raw_title = str(task.get("title") or "").strip()
        m_title = _TITLE_CODE_PREFIX_RE.match(raw_title)
        if m_title:
            cand = m_title.group(1).upper()
            if cand in catalog_prefixes:
                return cand
        tid = str(task.get("task_id") or "").strip()
        m_tid = _TID_CODE_PREFIX_RE.match(tid)
        if m_tid:
            cand = m_tid.group(1).upper()
            if cand in catalog_prefixes:
                return cand

    sem_id = parse_semantic_local_task_id(str(task.get("task_id") or "").strip())
    if sem_id is not None:
        return sem_id[0]

    if str(ctx.get("source") or "").strip() == "acceptance_proposal" or "review:out-of-scope" in task_labels_cf:
        return "REVIEW"
    return ""


def _id_already_has_prefix(display_id: str, prefix: str = "") -> bool:
    """Return True when `display_id` already embeds a semantic `<PREFIX>-<N>` prefix (avoid `CORE·CORE-1`)."""
    clean = str(display_id or "").strip()
    if not clean:
        return False
    if parse_semantic_local_task_id(clean) is not None:
        return True
    if prefix and clean.upper().startswith(f"{prefix.strip().upper()}-"):
        return True
    return False


def _plain_task_display_id(task: dict[str, Any], *, prefix: str = "") -> str:
    """Return plain-text compact identifier for data attributes, Kanban cards, and inspector header."""
    tid = str(task.get("task_id") or "")
    ctx = task.get("context") or {}
    issue_num = ctx.get("issue_number")
    if issue_num:
        core = f"#{issue_num}"
        return f"{prefix}·{core}" if prefix else core
    core = _local_short_id(task) or tid
    if not prefix or _id_already_has_prefix(core, prefix):
        return core
    return f"{prefix}·{core}"


def _render_single_id(task: dict[str, Any], *, prefix: str = "") -> str:
    """Render one primary identifier: `PREFIX·#2251 ↗` for GitHub tasks, `<PREFIX>-N` or `PREFIX·T-N` for local tasks."""
    tid = str(task.get("task_id") or "")
    ctx = task.get("context") or {}
    issue_num = ctx.get("issue_number")
    issue_url = _safe_http_url(ctx.get("issue_url"))
    pre_html = f'<span class="id-prefix">{_esc(prefix)}</span><span class="id-sep">·</span>' if prefix else ""
    title_attr = f' title="内部编号：{_esc(tid)}"' if tid else ""
    if issue_num and issue_url:
        return (
            f'<a class="id-link" href="{_esc(issue_url)}" target="_blank" rel="noopener"{title_attr}>'
            f"{pre_html}#{_esc(issue_num)} ↗</a>"
        )
    if issue_num:
        return f'<span class="id-pill"{title_attr}>{pre_html}#{_esc(issue_num)}</span>'
    short_id = _local_short_id(task)
    if short_id:
        eff_pre = "" if _id_already_has_prefix(short_id, prefix) else pre_html
        return f'<span class="id-pill id-local"{title_attr}>{eff_pre}{_esc(short_id)}</span>'
    eff_pre = "" if _id_already_has_prefix(tid, prefix) else pre_html
    return f'<code class="tid"{title_attr}>{eff_pre}{_esc(tid)}</code>'



def inbox_count(escalated, uncertain, blocked_heads, manual):
    return escalated + uncertain + blocked_heads + manual
