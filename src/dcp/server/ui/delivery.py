"""AI review queue status panel and verification/delivery operations panel."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any
from urllib.parse import quote

from ...core.verification_evidence import verification_summary
from .path_progress import progress_files, progress_text
from .common import (
    _clean_display_title,
    _esc,
    _fmt_age,
    _fmt_duration_compact,
    _fmt_duration_minutes,
    _format_harness_label,
    _humanize_op_error,
    _humanize_op_stage,
    _truncate_text,
)


@dataclass(frozen=True)
class StatusReviewPanelResult:
    status_panel_html: str
    review_panel_html: str
    sidebar_review_html: str


def _pre_land_row(
    record: dict[str, Any], label: str, badge_class: str, *, worker: str | None,
    timestamp: float | None, now: float, findings: int = 0, shadow_block: bool = False,
) -> str:
    badges = f'<span class="badge {badge_class}">{_esc(label)}</span>'
    if shadow_block:
        badges += '<span class="badge st-escalated">拟拦截</span>'

    details = []
    if findings > 0:
        details.append(f'<span>{findings} 项问题</span>')
    if record.get("commit_sha"):
        sha = str(record["commit_sha"])[:8]
        details.append(f'<span>提交 <code>{_esc(sha)}</code></span>')
    if worker:
        details.append(f'<span>执行槽 <code>{_esc(worker)}</code></span>')
    if timestamp:
        details.append(f'<span>{_fmt_age(timestamp, now)}</span>')

    meta = f'<div class="pre-land-row-meta">{"".join(details)}</div>' if details else ""
    return (
        '<li><div class="pre-land-row-main">'
        f'<code class="tid">{_esc(record.get("task_id"))}</code>{badges}</div>{meta}</li>'
    )


def _pre_land_window_line(window: dict[str, Any]) -> str:
    hours = float(window["window_hours"])
    label = f"{hours * 60:g} 分钟" if hours < 1 else f"{hours:g} 小时"
    total = window["total_reviews"]
    if not total:
        return f"近 {label}：暂无预审记录"
    counts = window["verdict_counts"]
    errors = counts.get("error", 0) + counts.get("infra_error", 0)
    percent = round((window.get("timeout_rate") or 0.0) * 100, 1)
    line = (f"近 {label}：{total} 次（通过 {counts.get('pass', 0)} / 打回 {counts.get('reject', 0)}"
            f" / 异常 {errors}，超时率 {percent:g}%）")
    if window.get("multi_reject_tasks"):
        line += f" · 多次打回 {len(window['multi_reject_tasks'])} 项"
    return line


def render_status_and_review_panel(
    *,
    active_pid: str,
    tasks: list[dict[str, Any]],
    acceptance_status: dict[str, Any] | None,
    pre_land_status: dict[str, Any] | None = None,
    acc_pol: dict[str, Any],
    acc_trg: dict[str, Any],
    acc_ip: dict[str, Any] | None,
    run_state_reported: bool,
    trigger_reported: bool,
    last_rep: dict[str, Any] | None,
    reviewing_cnt: int,
    queued_cnt: int,
    manual_cnt: int,
    ts_now: float,
) -> StatusReviewPanelResult:
    """Render the Status & AI Code Review Panel (6-state priority table + manual entry)."""
    manual_entry_html = ""
    if manual_cnt > 0:
        manual_entry_html = f"""
      <button type="button" class="status-shortcut js-jump-status" data-target-status="manual_acceptance">
        <span class="shortcut-main">
          <span class="shortcut-title">待实跑或人工验收</span>
          <span class="shortcut-note">需要实际运行记录或人工检查，代码复审无法提供所需证据</span>
        </span>
        <span class="shortcut-count">{manual_cnt} 个任务 ›</span>
      </button>"""

    pre_land_mode = str((pre_land_status or {}).get("mode") or "off").strip().lower()
    pre_land_exec = str((pre_land_status or {}).get("executor") or "local").strip()
    pre_land_qcounts = (pre_land_status or {}).get("queue_counts") if isinstance(pre_land_status, dict) else None
    pre_land_qcounts = pre_land_qcounts if isinstance(pre_land_qcounts, dict) else {}
    pl_pending = int(pre_land_qcounts.get("pending") or 0)
    pl_claimed = int(pre_land_qcounts.get("claimed") or 0)
    pl_completed = int(pre_land_qcounts.get("completed") or 0)
    pl_failed = int(pre_land_qcounts.get("failed") or 0)
    pre_land_summary = (pre_land_status or {}).get("summary") if isinstance(pre_land_status, dict) else None
    pre_land_summary = pre_land_summary if isinstance(pre_land_summary, dict) else {}
    pre_land_total = int(pre_land_summary.get("total_reviews") or 0)
    has_pre_land_panel = isinstance(pre_land_status, dict) and (
        pre_land_mode != "off" or pl_pending > 0 or pl_claimed > 0 or pre_land_total > 0
    )

    review_panel_html = ""
    sidebar_review_html = ""
    if isinstance(acceptance_status, dict) or reviewing_cnt > 0 or queued_cnt > 0 or has_pre_land_panel:
        b_sz = int(acc_trg.get("batch_size", acc_pol.get("batch_size", 4)))
        m_hrs = float(acc_trg.get("max_wait_hours", acc_pol.get("max_wait_hours", 6.0)))
        p_cnt = int(acc_trg.get("pending_count", queued_cnt)) if trigger_reported else queued_cnt
        oldest_hrs = float(acc_trg.get("oldest_wait_hours", 0.0))
        auto_route = bool(acc_pol.get("auto_route_by_author", True))
        allow_partial = bool(acc_pol.get("allow_partial_pass", True))
        disabled_revs = [str(x) for x in (acc_pol.get("disabled_reviewers") or []) if str(x).strip()]
        profiles_map = acc_pol.get("profiles") if isinstance(acc_pol.get("profiles"), dict) else {}
        def_revs = [str(x) for x in (acc_pol.get("default_reviewers") or []) if str(x) in profiles_map]

        if auto_route:
            route_desc = "复审方式：按开发模型自动选择其他模型复审"
            if disabled_revs:
                route_desc += f"（已暂停：{', '.join(disabled_revs)}）"
            elif allow_partial:
                route_desc += "（单路异常时支持降级通过）"
        else:
            revs_txt = " + ".join(str(profiles_map[r].get("model", r)) for r in def_revs) or "默认模型"
            route_desc = f"复审方式：使用指定模型复审（{revs_txt}）"

        # 6-state priority evaluation matching consensus spec
        run_detail_html = ""
        force_attr = "1"
        if acc_ip is not None and not acc_ip.get("stale"):
            awaiting_tids = {str(t["task_id"]) for t in tasks if t.get("state") == "awaiting_acceptance"}
            ip_tids = [str(x) for x in (acc_ip.get("task_ids") or []) if str(x).strip() and str(x).strip() in awaiting_tids]
            ip_n = len(ip_tids) or reviewing_cnt
            elapsed_s = float(acc_ip.get("elapsed_sec") or 0.0)
            if elapsed_s <= 0 and acc_ip.get("started_at"):
                elapsed_s = max(0.0, ts_now - float(acc_ip["started_at"]))
            elapsed_tail = f" · 已运行 {_fmt_duration_minutes(elapsed_s)}" if acc_ip.get("started_at") else ""
            rev_badge_cls = "st-claimed"
            rev_badge_txt = "AI 正在复审"
            rev_summary_txt = f"本批 {ip_n} 个任务{elapsed_tail}"
            force_attr = "0"
            ip_runner = f" · 执行端：{acc_ip.get('runner')}" if acc_ip.get("runner") else ""
            ip_chips = " ".join(f'<code class="tid">{_esc(x)}</code>' for x in ip_tids)
            run_detail_html = (
                f'<div class="detail-block"><h4>当前运行批次{_esc(ip_runner)}</h4>'
                f'<div class="chip-row">{ip_chips}</div></div>'
            )
        elif acc_ip is not None and acc_ip.get("stale"):
            rev_badge_cls = "st-escalated"
            rev_badge_txt = "运行状态待确认"
            rev_summary_txt = "上次运行记录已过期，等待下次上报确认"
            run_detail_html = '<p class="muted">上次登记的复审批次已超过有效期，若未收到结果可手动复查或重新触发。</p>'
        elif not run_state_reported:
            rev_badge_cls = "st-awaiting" if p_cnt > 0 else "st-pending"
            rev_badge_txt = "AI 代码复审"
            if not trigger_reported:
                rev_summary_txt = "队列状态未上报"
                run_detail_html = '<p class="muted">运行状态未上报；队列状态未上报。</p>'
            else:
                rev_summary_txt = f"已有 {p_cnt} 个任务排队" if p_cnt > 0 else "当前没有排队任务"
                run_detail_html = '<p class="muted">运行状态未上报。</p>'
        elif acc_pol.get("enabled") is False:
            rev_badge_cls = "st-pending"
            rev_badge_txt = "已禁用"
            rev_summary_txt = "项目已禁用合入后复审"
        elif p_cnt >= b_sz:
            rev_badge_cls = "st-done"
            rev_badge_txt = "可启动复审"
            rev_summary_txt = f"已有 {p_cnt} 个任务，达到批量门槛"
            force_attr = "0"
        elif p_cnt > 0 and oldest_hrs >= m_hrs:
            rev_badge_cls = "st-done"
            rev_badge_txt = "可启动复审"
            rev_summary_txt = f"{p_cnt} 个任务，最早一项已等 {oldest_hrs:.1f} 小时"
            force_attr = "0"
        elif p_cnt > 0:
            rev_badge_cls = "st-awaiting"
            rev_badge_txt = "等待凑批"
            wait = f"{round(m_hrs * 60)} 分钟" if m_hrs < 1 else f"{m_hrs:g} 小时"
            rev_summary_txt = f"已有 {p_cnt} 个任务，满 {b_sz} 个或最早一项等满 {wait}可启动"
        else:
            if pl_claimed > 0:
                rev_badge_cls = "st-claimed"
                rev_badge_txt = "合入前复审中"
                rev_summary_txt = f"合入前复审 {pl_claimed} 项进行中" + (f" · {pl_pending} 项排队" if pl_pending else "")
            elif pl_pending > 0:
                rev_badge_cls = "st-awaiting"
                rev_badge_txt = "合入前待复审"
                rev_summary_txt = f"合入前复审 {pl_pending} 项排队中"
            else:
                rev_badge_cls = "st-pending"
                rev_badge_txt = "AI 复审空闲"
                rev_summary_txt = "当前没有排队任务"

        pre_land_block_html = ""
        if has_pre_land_panel:
            mode_labels = {
                "shadow": "影子观察（不阻断合入）",
                "gated": "门禁拦截（复审未通过会阻止合入）",
                "enforce": "门禁拦截（复审未通过会阻止合入）",
                "off": "未启用",
            }
            mode_txt = mode_labels.get(pre_land_mode, pre_land_mode)
            exec_txt = "远程拉取" if pre_land_exec == "remote_pull" else "本地执行"
            verdict_counts = pre_land_summary.get("verdict_counts") if isinstance(pre_land_summary.get("verdict_counts"), dict) else {}
            v_pass = int(verdict_counts.get("pass") or 0)
            v_reject = int(verdict_counts.get("reject") or 0)
            v_human = int(verdict_counts.get("needs_human") or 0)
            v_error = int(verdict_counts.get("error") or 0) + int(verdict_counts.get("infra_error") or 0)
            v_uncertain = int(verdict_counts.get("uncertain") or 0)
            breakdown = [f"通过 {v_pass}", f"打回 {v_reject}"]
            if v_human:
                breakdown.append(f"需人工 {v_human}")
            breakdown.extend([f"异常/超时 {v_error}", f"结果待定 {v_uncertain}"])
            other = pre_land_total - (v_pass + v_reject + v_human + v_error + v_uncertain)
            if other > 0:
                breakdown.append(f"其他 {other}")
            stat_txt = f"累计 {pre_land_total} 次（{' / '.join(breakdown)}）"
            shadow = pre_land_mode == "shadow"
            would_block = int(pre_land_summary.get("would_block_count") or 0)
            if shadow and would_block:
                stat_txt += f" · 拟拦截 {would_block} 次"

            claimed_rows, pending_rows = [], []
            for job in pre_land_status.get("queue") or []:
                if not isinstance(job, dict):
                    continue
                status = str(job.get("status")).lower()
                if status == "claimed":
                    rows, label, badge_class = claimed_rows, "评审中", "st-claimed"
                elif status == "pending":
                    rows, label, badge_class = pending_rows, "排队中", "st-awaiting"
                else:
                    continue
                rows.append(_pre_land_row(
                    job, label, badge_class,
                    worker=job.get("claimed_by"), timestamp=job.get("updated_at") or job.get("created_at"),
                    now=ts_now,
                ))

            verdict_labels = {
                "pass": ("通过", "st-done"),
                "reject": ("打回", "st-escalated"),
                "needs_human": ("需人工", "st-escalated"),
                "uncertain": ("结果待定", "st-blocked"),
            }
            recent_rows = []
            for rev in (pre_land_status.get("reviews") or [])[:5]:
                if not isinstance(rev, dict):
                    continue
                verdict = str(rev.get("verdict") or "").lower()
                if verdict in ("error", "infra_error"):
                    label = "等待超时" if rev.get("infra_reason") == "timeout" else "预审异常"
                    badge_class = "st-blocked"
                else:
                    label, badge_class = verdict_labels.get(verdict, (verdict or "未知", "st-pending"))
                recent_rows.append(_pre_land_row(
                    rev, label, badge_class, worker=rev.get("worker_id"),
                    timestamp=rev.get("recorded_at"), now=ts_now,
                    findings=int(rev.get("findings_count") or 0),
                    shadow_block=shadow and bool(rev.get("would_block")),
                ))

            queue_summary = f"评审中 {pl_claimed} · 排队 {pl_pending} · 已完成 {pl_completed} · 失败 {pl_failed}"
            active_rows = claimed_rows + pending_rows
            active_html = f'<ul class="pre-land-list">{"".join(active_rows)}</ul>' if active_rows else ""
            if not active_rows and not (pl_claimed or pl_pending):
                active_html = '<p class="pre-land-meta">当前无排队或进行中的预审</p>'
            recent_html = (
                f'<ul class="pre-land-list">{"".join(recent_rows)}</ul>'
                if recent_rows else '<p class="pre-land-meta">暂无预审记录</p>'
            )
            window = pre_land_status.get("recent_window")
            window_html = (f'<p class="pre-land-meta">{_esc(_pre_land_window_line(window))}</p>'
                           if isinstance(window, dict) else "")
            pre_land_block_html = (
                '<div class="detail-block pre-land-block" id="pre-land-review-panel">'
                '<h4>合入前预审（Pre-land Review）</h4>'
                f'<p class="pre-land-meta">模式：{_esc(mode_txt)} · 执行：{exec_txt}</p>'
                '<section aria-labelledby="pre-land-queue-title">'
                '<h5 id="pre-land-queue-title">当前预审队列</h5>'
                f'<p class="pre-land-meta">{queue_summary}</p>{active_html}</section>'
                '<section aria-labelledby="pre-land-history-title">'
                '<h5 id="pre-land-history-title">最近预审记录</h5>'
                f'{window_html}'
                f'<p class="pre-land-meta">{stat_txt}</p>{recent_html}</section>'
                '</div>'
            )

        last_rep_body = ""
        if last_rep is not None:
            revs_ok: list[str] = []
            revs_failed: list[str] = []
            for r in last_rep.get("reviewers") or []:
                if not isinstance(r, dict):
                    continue
                tag = f"{r.get('model', r.get('id'))}:{r.get('effort', '')}"
                if r.get("ok") is False:
                    revs_failed.append(tag)
                else:
                    revs_ok.append(tag)
            settle_map = last_rep.get("settlements") if isinstance(last_rep.get("settlements"), dict) else {}
            settle_labels = {
                "accepted": ("已验收通过", "st-done"),
                "awaiting_human_signoff": ("AI 复审已通过，等你确认", "st-awaiting"),
                "requeued_for_rework": ("打回返工", "st-ready"),
                "escalated_max_rejects": ("多次打回 · 需你决策", "st-escalated"),
                "escalated_needs_human": ("需你决策", "st-escalated"),
            }
            s_rows = []
            for st_tid, st_info in settle_map.items():
                act = str((st_info or {}).get("action") or "") if isinstance(st_info, dict) else str(st_info)
                albl, acls = settle_labels.get(act, (act, "st-pending"))
                s_rows.append(f'<li><code class="tid">{_esc(st_tid)}</code> <span class="badge {acls}">{_esc(albl)}</span></li>')
            oos_items = [p for p in (last_rep.get("out_of_scope_proposals") or []) if isinstance(p, dict)]
            auto_enq = [str(x) for x in (last_rep.get("auto_enqueued_proposals") or []) if str(x).strip()]
            oos_block = ""
            if oos_items:
                oos_parts = []
                for p in oos_items[:10]:
                    det_s = f' — {_esc(p.get("detail"))}' if p.get("detail") else ""
                    oos_parts.append(
                        f'<li><span class="badge st-awaiting">{_esc(p.get("severity", "P1"))}</span> '
                        f'<strong>{_esc(p.get("title"))}</strong> '
                        f'<span class="muted">[{_esc(p.get("source"))}]</span>{det_s}</li>'
                    )
                enq_tail = f" · 已自动入队 {len(auto_enq)} 条" if auto_enq else ""
                oos_block = (
                    f'<div class="oos-box">'
                    f"<h4>范围外发现建议（P0/P1 自动入队，P2 仅作参考 · {len(oos_items)} 条{enq_tail}）</h4>"
                    f'<ul class="ac-list">{"".join(oos_parts)}</ul>'
                    f"</div>"
                )
            if revs_ok and revs_failed:
                fail_tag = "降级单路" if len(revs_ok) == 1 else f"部分失败（{len(revs_ok)} 路通过）"
                rev_meta = f"{' + '.join(revs_ok)}（{fail_tag}；失败：{'、'.join(revs_failed)}）"
            elif revs_ok:
                rev_meta = " + ".join(revs_ok)
            elif revs_failed:
                rev_meta = f"全部失败：{'、'.join(revs_failed)}"
            else:
                rev_meta = "AI 复审"
            last_rep_body = (
                f'<div class="detail-block"><h4>最近一次复审报告（{_fmt_age(last_rep.get("applied_at"), ts_now)} · {_esc(rev_meta)}）</h4>'
                f'<ul class="ac-list settle-list">{"".join(s_rows) or "<li class=muted>无结算记录</li>"}</ul>'
                f"{oos_block}</div>"
            )

        queued_jump_btn = (
            f'<button type="button" class="btn btn-sm btn-ghost js-jump-status" data-target-status="review_queued">查看排队任务 ({queued_cnt})</button>'
            if queued_cnt > 0
            else ""
        )
        review_panel_html = f"""
      <details class="collapsible-card review-details" aria-label="AI 代码复审">
        <summary class="collapsible-summary review-summary">
          <div class="review-summary-body">
            <div class="review-summary-left">
              <span class="review-label">AI 代码复审</span>
              <span class="badge {rev_badge_cls}">{_esc(rev_badge_txt)}</span>
            </div>
            <span class="review-summary-text">{_esc(rev_summary_txt)}</span>
          </div>
        </summary>
        <div class="collapsible-body">
          <p class="muted review-route-desc">{_esc(route_desc)}</p>
          {run_detail_html}
          {pre_land_block_html}
          {last_rep_body}
          <div class="actions-row">
            {queued_jump_btn}
            <button type="button" class="btn btn-sm btn-ghost" id="btn-copy-acceptance-cmd" data-project="{_esc(active_pid)}" data-force="{force_attr}">复制手动触发命令</button>
          </div>
        </div>
      </details>"""
        sidebar_review_html = f"""
      <button type="button" class="mini-pulse js-nav-view" data-nav-view="review">
        <span class="mini-pulse-head">
          <span class="mini-pulse-title">AI 复审</span>
          <span class="badge {rev_badge_cls}">{_esc(rev_badge_txt)}</span>
        </span>
        <span class="mini-pulse-sub">{_esc(_truncate_text(rev_summary_txt, 34))}</span>
      </button>"""

    status_panel_html = ""
    if manual_entry_html or review_panel_html:
        status_panel_html = f"""
    <section class="card status-panel" aria-label="验收与复审状态">
      <h2 class="panel-title">验收与复审</h2>
      {manual_entry_html}
      {review_panel_html}
    </section>"""

    return StatusReviewPanelResult(
        status_panel_html=status_panel_html,
        review_panel_html=review_panel_html,
        sidebar_review_html=sidebar_review_html,
    )


def _op_detail(o: dict[str, Any], *, omit_commit_subject: bool = False) -> str:
    parts: list[str] = []
    has_error = False
    res = o.get("result")
    if isinstance(res, dict):
        if res.get("ci_mode") == "skip_ci_authorized":
            att = res.get("skip_ci_attestation") if isinstance(res.get("skip_ci_attestation"), dict) else {}
            pv = att.get("prior_verify") if isinstance(att.get("prior_verify"), dict) else {}
            pv_st = str(pv.get("status") or "")
            pv_txt = f"（verify:{pv_st}）" if pv_st else ""
            count = res.get("local_check_count", len(att.get("local_checks") or []))
            evidence = f"申报本地检查 {count} 项" if count else "未附本地检查记录"
            parts.append(f'<span class="badge st-awaiting">skip-CI{_esc(pv_txt)}</span> {_esc(evidence)}')
        gov = res.get("catalog_governance")
        if isinstance(gov, dict) and gov.get("authorized"):
            gov_r = _truncate_text(str(gov.get("reason") or ""), 80)
            gov_tail = f"：{gov_r}" if gov_r else ""
            parts.append(f'<span class="badge st-claimed">目录治理</span>{_esc(gov_tail)}')
        merge = res.get("merge")
        if not omit_commit_subject and isinstance(merge, dict) and merge.get("commit_subject"):
            parts.append(f'<span class="delivery-commit-msg">{_esc(_truncate_text(str(merge["commit_subject"]), 110))}</span>')
    raw_err = str(o.get("error") or "").strip()
    if raw_err:
        has_error = True
        err_human = _humanize_op_error(raw_err)
        parts.append(f'<span class="delivery-error-msg">失败原因：{_esc(err_human)}</span>')
    if not parts:
        return ""
    err_cls = " is-error" if has_error else ""
    return f'<div class="op-sub delivery-summary{err_cls}">{" ".join(parts)}</div>'


def _norm_prefixes(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    items = (raw,) if isinstance(raw, str) else raw
    if not isinstance(items, (list, tuple, set, frozenset)):
        return ()
    seen: list[str] = []
    for item in items:
        cleaned = str(item).strip().rstrip("/")
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


def _is_serialized_lock(lock_key: Any) -> bool:
    key = str(lock_key or "").strip()
    return bool(key) and not key.startswith("branch:")


def _is_migration_lock(lock_key: str) -> bool:
    return "migration" in lock_key.split(":", 1)[0].lower()


def _render_delivery_overview_strip(
    *,
    active_ops: list[dict[str, Any]],
    leases: list[dict[str, Any]],
    recent_history_ops: list[dict[str, Any]],
    held_locks: int,
    has_serial_cfg: bool,
) -> str:
    recent = [o for o in recent_history_ops if o.get("kind") in ("deliver", "verify")
              and o.get("state") in ("succeeded", "failed")]
    ok_cnt = sum(o["state"] == "succeeded" for o in recent)
    fail_cnt = len(recent) - ok_cnt
    queue_val = f"{len(active_ops)} 项进行中" if active_ops else "空闲"
    queue_cls = " is-accent" if active_ops else ""
    lock_val = f"{held_locks} 项占用" if held_locks else ("全部空闲" if has_serial_cfg else "无串行锁")
    lock_cls = " is-warn" if held_locks else ""
    hist_val = f"{ok_cnt} 成功 / {fail_cnt} 失败" if recent else "暂无记录"
    hist_cls = " is-warn" if fail_cnt > 0 and ok_cnt == 0 else ""
    return (
        '<div class="delivery-overview-grid" aria-label="交付流水线概览">'
        f'<div class="delivery-stat{queue_cls}"><span class="delivery-stat-lbl">实时验证与合入队列</span>'
        f'<strong>{_esc(queue_val)}</strong><small class="muted">正在跑 CI 检查或排队合入主干的任务</small></div>'
        f'<div class="delivery-stat"><span class="delivery-stat-lbl">活跃代码路径锁</span>'
        f'<strong>{len(leases)} 条</strong><small class="muted">进行中任务占用的目录，防止多执行者冲突</small></div>'
        f'<div class="delivery-stat{lock_cls}"><span class="delivery-stat-lbl">串行保护资源</span>'
        f'<strong>{_esc(lock_val)}</strong><small class="muted">数据库迁移等须按序串行合入的关键资源</small></div>'
        f'<div class="delivery-stat{hist_cls}"><span class="delivery-stat-lbl">近期交付回执</span>'
        f'<strong>{_esc(hist_val)}</strong><small class="muted">近期 {len(recent)} 次验证与合入操作，含跳过和复用</small></div>'
        "</div>"
    )


def render_delivery_panel(
    *,
    active_project: dict[str, Any],
    spec: dict[str, Any],
    proj_cfg: dict[str, Any],
    tasks: list[dict[str, Any]],
    operations: list[dict[str, Any]],
    active_ops: list[dict[str, Any]],
    recent_history_ops: list[dict[str, Any]],
    leases: list[dict[str, Any]],
    ts_now: float,
) -> str:
    """Render the collapsible Operations, Serialized Resource Locks, and Path Leases panel."""
    tasks_by_id = {t["task_id"]: t for t in tasks}
    holders = {op["lock_key"]: op for op in active_ops if op.get("lock_key") and op["state"] != "queued"}
    merge_cfg = proj_cfg.get("merge") if isinstance(proj_cfg.get("merge"), dict) else {}
    verify_cfg = proj_cfg.get("verify") if isinstance(proj_cfg.get("verify"), dict) else {}
    raw_mig_prefixes = merge_cfg.get("migration_prefixes")
    if raw_mig_prefixes is None:
        raw_mig_prefixes = verify_cfg.get("migration_prefixes")
    migration_prefixes = _norm_prefixes(raw_mig_prefixes)
    frozen_prefixes = _norm_prefixes(merge_cfg.get("frozen_migration_prefixes"))
    serialized_prefixes = _norm_prefixes(merge_cfg.get("serialized_path_prefixes"))
    all_configured_prefixes = tuple(dict.fromkeys((*migration_prefixes, *frozen_prefixes, *serialized_prefixes)))
    has_migration_cfg = bool(migration_prefixes or frozen_prefixes)
    has_serialized_cfg = bool(serialized_prefixes)
    default_branch = (
        merge_cfg.get("target_branch")
        or active_project.get("default_branch")
        or spec.get("default_branch")
        or "main"
    )

    def task_heading(tid: str, fallback: str) -> str:
        task = tasks_by_id.get(tid)
        if not task:
            return _esc(fallback)
        issue = (task.get("context") or {}).get("issue_number")
        title = _clean_display_title(task.get("title") or tid, issue_number=issue)
        label = f"#{issue} {title}" if issue and not title.startswith(f"#{issue}") else title
        return f'<a href="?view=tasks&amp;task={quote(tid, safe="")}">{_esc(label)}</a>'

    def session_line(tid: str, lease_owner: str = "") -> str:
        task = tasks_by_id.get(tid) or {}
        ctx = task.get("context") or {}
        thread = str(lease_owner or task.get("owner_thread") or ctx.get("last_owner_thread") or "").strip()
        raw_harness = (
            ctx.get("last_owner_harness")
            if (not thread or ctx.get("last_owner_thread") == thread)
            else None
        )
        harness = _format_harness_label(raw_harness)
        if not thread and not harness:
            return ""
        label = "当前认领会话" if lease_owner else ("关联任务当前会话" if task.get("owner_thread") else "关联任务最近认领会话")
        if harness and thread:
            return f'<div class="delivery-meta">{label}　{_esc(harness)} · <code>{_esc(thread)}</code></div>'
        if thread:
            return f'<div class="delivery-meta">{label}　<code>{_esc(thread)}</code></div>'
        return f'<div class="delivery-meta">{label}　{_esc(harness)}</div>'

    def op_task(op: dict[str, Any]) -> str:
        payload = op.get("payload") or {}
        if isinstance(payload, dict) and payload.get("task_id"):
            return str(payload["task_id"])
        aggregate = str(op.get("aggregate_key") or "")
        return aggregate[5:] if aggregate.startswith("task:") else ""

    def op_row(op: dict[str, Any], *, expanded: bool = False) -> str:
        kind, state = op["kind"], op["state"]
        action = {"deliver": "合入", "verify": "验证"}.get(kind, kind)
        res = op.get("result") if isinstance(op.get("result"), dict) else {}
        ci_mode = str(res.get("ci_mode") or "")
        lock = op.get("lock_key") or ""
        waiting_on_lock = bool(state == "queued" and lock in holders)
        evidence = res if "verification_kind" in res else verification_summary(op)
        status, stage_note = _humanize_op_stage(kind, state, ci_mode=ci_mode, waiting_on_lock=waiting_on_lock,
                                                verification_kind=evidence.get("verification_kind", "unknown"))
        tid = op_task(op)
        payload = op.get("payload") if isinstance(op.get("payload"), dict) else {}
        commit = str(payload.get("commit_sha") or "")
        merge_info = res.get("merge") if isinstance(res.get("merge"), dict) else {}
        merge_subj = str(merge_info.get("commit_subject") or "").strip()
        fallback_heading = (
            tid
            or str(payload.get("commit_message") or "").strip()
            or merge_subj
            or f"{action} {commit[:12] or op['aggregate_key']}"
        )
        heading = task_heading(tid, fallback_heading)
        used_merge_subj_as_heading = (
            (tid not in tasks_by_id)
            and (not tid)
            and (not str(payload.get("commit_message") or "").strip())
            and bool(merge_subj)
        )
        worker = op.get("worker_id") or op.get("attempt_worker")
        when = op.get("updated_at")
        timing = "更新"
        if state == "queued":
            when, timing = op.get("created_at"), "入队"
        elif state in ("running", "cancel_requested", "uncertain") and op.get("attempt_started"):
            when, timing = op["attempt_started"], "开始执行"
        meta_parts = [f'{_fmt_age(when, ts_now)}{timing}']
        started_ts = op.get("attempt_started")
        if isinstance(started_ts, (int, float)) and started_ts > 0:
            if state in ("succeeded", "failed", "cancelled") and isinstance(op.get("updated_at"), (int, float)):
                dur = max(0.0, float(op["updated_at"]) - float(started_ts))
                meta_parts.append(f'耗时 {_fmt_duration_compact(dur)}')
            elif state in ("running", "cancel_requested", "uncertain"):
                dur = max(0.0, ts_now - float(started_ts))
                meta_parts.append(f'已运行 {_fmt_duration_compact(dur)}')
        if wait := evidence.get("max_queue_wait_seconds"):
            meta_parts.append(f'步骤最长排队 {_fmt_duration_compact(wait)}')
        if worker and state != "queued":
            meta_parts.append(f'执行 worker：{_esc(worker)}')
        if waiting_on_lock:
            other = holders[lock]
            meta_parts.append(f'同一资源由 {task_heading(op_task(other), other["operation_id"])} 占用')
        progress = op.get("path_progress") or {}
        label, action = progress_text(progress, ts_now)
        if label:
            status, stage_note = label, action
            affected = progress_files(progress, link=lambda holder: task_heading(holder, holder))
            if affected:
                meta_parts.append(affected)
        meta = " · ".join(meta_parts)
        raw_files = [str(f) for f in (payload.get("changed_files") or []) if str(f)]
        if all_configured_prefixes:
            matched_files = [
                f for f in raw_files
                if any(f == p or f.startswith(p + "/") for p in all_configured_prefixes)
            ]
            files = matched_files if matched_files else (raw_files if _is_serialized_lock(lock) else [])
        elif _is_serialized_lock(lock):
            files = raw_files
        else:
            files = []
        details = f'<div>操作　<code>{_esc(op["operation_id"])}</code></div>'
        if commit:
            details += f'<div>提交　<code>{_esc(commit)}</code></div>'
        if source := evidence.get("reused_from_run_id"):
            details += f'<div>复用验证　<code>{_esc(source)}</code></div>'
        if lock:
            details += f'<div>调度资源　<code>{_esc(lock)}</code></div>'
        file_label = (
            "迁移文件"
            if (_is_migration_lock(lock) or (not lock and has_migration_cfg and not has_serialized_cfg))
            else "串行资源文件"
        )
        for filename in files:
            details += f'<div>{file_label}　<code>{_esc(filename)}</code></div>'
        if op.get("attempt_started"):
            started_utc = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(op["attempt_started"]))
            details += f'<div>开始执行　{started_utc}</div>'
        snapshot = (op.get("authority") or {}).get("task_session_at_submit")
        if isinstance(snapshot, dict):
            label = "入队时认领会话" if snapshot.get("current") else "入队时最近认领会话"
            snap_harness = _format_harness_label(snapshot.get("harness"))
            snap_thread = str(snapshot.get("thread") or "").strip()
            if snap_harness and snap_thread:
                owner_html = f'<div class="delivery-meta">{label}　{_esc(snap_harness)} · <code>{_esc(snap_thread)}</code></div>'
            elif snap_thread:
                owner_html = f'<div class="delivery-meta">{label}　<code>{_esc(snap_thread)}</code></div>'
            elif snap_harness:
                owner_html = f'<div class="delivery-meta">{label}　{_esc(snap_harness)}</div>'
            else:
                owner_html = ""
                details += '<div>执行会话　入队时未记录</div>'
        else:
            owner_html = session_line(tid) if tid in tasks_by_id else ""
            details += '<div>入队会话　未记录</div>'
        raw_err = str(op.get("error") or "").strip()
        if raw_err:
            details += f'<div class="delivery-raw-err"><div>原始错误信息</div><pre class="detail-pre">{_esc(raw_err)}</pre></div>'
        stage_html = f'<span class="delivery-stage">{_esc(stage_note)}</span>' if stage_note else ""
        anchor = link = ""
        if state == "uncertain":
            oid = str(op["operation_id"])
            anchor = f' id="delivery-operation-{_esc(oid)}"'
            project_path = quote(active_project["project_id"], safe="")
            link = f'<a href="/ui/projects/{project_path}?view=inbox&amp;operation_id={quote(oid, safe="")}">查看核实依据</a>'
        return (
            f'<article class="delivery-row"{anchor}><div class="delivery-title"><span class="badge st-op-{_esc(state)}">'
            f'{_esc(status)}</span><strong>{heading}</strong>{stage_html}</div><div class="delivery-meta">{meta}</div>'
            f'{link}{owner_html}{_op_detail(op, omit_commit_subject=used_merge_subj_as_heading)}<details class="delivery-evidence"{" open" if expanded else ""}>'
            f'<summary>操作与提交详情</summary>{details}</details></article>'
        )

    serialized_resources: dict[str, list[dict[str, Any]]] = {}
    for op in operations:
        lkey = str(op.get("lock_key") or "").strip()
        if _is_serialized_lock(lkey):
            serialized_resources.setdefault(lkey, []).append(op)

    resource_blocks: list[str] = []

    def _render_resource_card(
        *,
        title: str,
        scope_label: str,
        entries: list[dict[str, Any]],
        holder: dict[str, Any] | None,
        empty_message: str,
    ) -> str:
        waiting = sorted((o for o in entries if o["state"] == "queued"), key=lambda o: o.get("created_at", 0))
        last = max(
            (o for o in entries if o.get("attempt_started") and o["state"] in ("succeeded", "failed", "cancelled")),
            key=lambda o: o["attempt_started"],
            default=None,
        )
        if holder:
            state = {"uncertain": "结果待核实 · 继续持锁", "cancel_requested": "正在取消 · 继续持锁"}.get(
                holder["state"], "占用中"
            )
            content = op_row(holder)
            idle_attr = ""
        elif waiting:
            state, content, idle_attr = "已排队 · 尚未占用", "", ""
        else:
            state, content, idle_attr = "空闲", f'<p class="muted">{empty_message}</p>', ' data-idle="1"'
        content += "".join(op_row(op) for op in waiting)
        if last and not holder:
            content += f'<details class="delivery-evidence"><summary>查看上次占用</summary>{op_row(last)}</details>'
        return (
            f'<section class="delivery-resource"><div class="section-head"{idle_attr}><h3>{_esc(title)}</h3>'
            f'<span class="badge{" st-claimed" if holder else ""}">{state}</span></div><div class="delivery-meta"><code>{_esc(scope_label)}</code>'
            f' · {len(waiting)} 项排队</div>{content}</section>'
        )

    for key, entries in serialized_resources.items():
        is_mig_card = _is_migration_lock(key)
        title = "数据库迁移合入" if is_mig_card else "串行合入资源锁"
        empty_msg = (
            "当前没有迁移合入，也没有迁移排队。"
            if is_mig_card
            else "当前没有串行资源合入，也没有排队任务。"
        )
        scope_label = key.split(":", 1)[1] if ":" in key else key
        resource_blocks.append(
            _render_resource_card(
                title=title,
                scope_label=scope_label,
                entries=entries,
                holder=holders.get(key),
                empty_message=empty_msg,
            )
        )

    if not serialized_resources and all_configured_prefixes:
        if has_migration_cfg:
            resource_blocks.append(
                _render_resource_card(
                    title="数据库迁移合入",
                    scope_label=str(default_branch),
                    entries=[],
                    holder=None,
                    empty_message="当前没有迁移合入，也没有迁移排队。",
                )
            )
        if has_serialized_cfg:
            resource_blocks.append(
                _render_resource_card(
                    title="串行合入资源锁",
                    scope_label=str(default_branch),
                    entries=[],
                    holder=None,
                    empty_message="当前没有串行资源合入，也没有排队任务。",
                )
            )

    other_ops = [o for o in active_ops if str(o.get("lock_key") or "").strip() not in serialized_resources]
    held_locks = sum(1 for k in serialized_resources if k in holders)
    overview_html = _render_delivery_overview_strip(
        active_ops=active_ops,
        leases=leases,
        recent_history_ops=recent_history_ops,
        held_locks=held_locks,
        has_serial_cfg=bool(resource_blocks),
    )
    work_rows = (
        "".join(op_row(op) for op in other_ops)
        or '<p class="delivery-idle-banner">✓ 当前没有正在执行或排队的验证与合入任务，流水线空闲。</p>'
    )
    path_rows = "".join(
        f'<article class="delivery-row delivery-lease-row"><div class="delivery-lease-head"><code>{_esc(l["path_prefix"])}</code>'
        f'<span class="delivery-lease-task">{task_heading(l["task_id"], l["task_id"])}</span></div>'
        f'{session_line(l["task_id"], l["owner_thread"])}</article>'
        for l in leases
    ) or '<p class="muted">当前没有任务持有排他路径租约。</p>'
    result_rows = "".join(op_row(op) for op in recent_history_ops) or '<p class="muted">暂无已结束的操作。</p>'
    resources_html = (
        f'<div class="delivery-resources-group">{"".join(resource_blocks)}</div>'
        if resource_blocks
        else ""
    )

    return f"""
          <div class="view-slot slot-infra" data-views="infra">
            <details class="card collapsible-card infra-drawer" open>
              <summary class="collapsible-summary"><span class="collapsible-title"><h2>验证与合入</h2>
                <span class="muted">{len(active_ops)} 项进行中 · {len(leases)} 条路径占用 · 近 {len(recent_history_ops)} 条交付记录</span></span></summary>
              <div class="collapsible-body delivery-board">
                {overview_html}
                {resources_html}
                <section class="delivery-section"><h3>其他正在验证或合入的任务</h3>{work_rows}</section>
                <section class="delivery-section"><h3>排他占用的代码路径</h3><p class="muted">这里只显示当前持有排他租约的路径。其他任务的改动涉及这些路径时，合入前需等待释放。</p>{path_rows}</section>
                <section class="delivery-section delivery-results"><h3>最近结果（{len(recent_history_ops)}）</h3>{result_rows}</section>
              </div>
            </details>
          </div>"""
