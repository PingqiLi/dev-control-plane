"""Task context packets and progress summaries."""
from __future__ import annotations

import time
from typing import Any
from ..conflict_context import latest_delivery_conflict
from ..review_policy import review_post_land_cfg
from ..projects import ProjectRegistry
from ..schema import loads_strict_json
from .review_feedback import cleared, open_items, select_feedback
from .interface_contracts import interface_view
from .path_guidance import author_path_guidance
from .fsm import get_blocked_since, get_effective_block_kind, get_escalation_kind, get_escalation_source
from .models import (TASK_CONTEXT_TEXT_LIMIT, TaskRecord, build_spec_status, spec_thin_warning,
                     acceptance_contract_sha256, get_task_spec_rev, remaining_claim_paths)


_SYMMETRY_REWORK_PROMPT = (
    "禁止只针对字面报错做局部 if 补丁；动手前必须先列出同一状态机/边界的对称情形真值表"
    "（如调入 vs 调出、单缺 vs 全缺、有/无配置源、前序拒绝 vs 后续独立校验），"
    "一次性成套实现并补齐对称回归测试收口。"
)
_LOCKED_SCOPE_REWORK_PROMPT = (
    "仅修复锁定清单（locked_rework_findings）中仍开放的问题，核对真实入口并补齐定向回归测试。"
    "清单只限定问题范围，路径处理遵循本次任务的 path_guidance。"
)
_MAX_REWORK_FINDINGS = 10
_MAX_PRIOR_REJECT_SUMMARIES = 4


def _review_reject_count(ctx: dict[str, Any]) -> int:
    try:
        return max(0, int(ctx.get("review_reject_count") or 0))
    except (TypeError, ValueError):
        return 0


def _review_verdicts(ctx: dict[str, Any]) -> set[str]:
    return {
        str(review.get("verdict") or "").strip().lower()
        for review in (ctx.get("review_feedback"), ctx.get("last_acceptance_review"))
        if isinstance(review, dict) and not review.get("infra_retryable")
    }


def _is_rework_task(ctx: dict[str, Any]) -> bool:
    return (
        _review_reject_count(ctx) >= 1
        or bool(ctx.get("locked_rework_findings"))
        or "reject" in _review_verdicts(ctx)
    )


def _expanded_paths_after_reject(ctx: dict[str, Any], first_reject_at: float) -> bool:
    for edit in ctx.get("edit_history") or ():
        if not isinstance(edit, dict):
            continue
        at = edit.get("at")
        if not isinstance(at, (int, float)) or at <= first_reject_at:
            continue
        diff = edit.get("diff")
        change = diff.get("owned_paths") if isinstance(diff, dict) else None
        if not isinstance(change, dict):
            continue
        before, after = change.get("before"), change.get("after")
        if isinstance(before, list) and isinstance(after, list) and any(
            not any(path == old or path.startswith(old + "/") or old == "." for old in before)
            for path in after
        ):
            return True
    return False


def _compact_rework_finding(item: Any) -> dict[str, Any] | str | None:
    """Normalize and bound a single acceptance finding for compact rework_guidance output."""
    if isinstance(item, str):
        s = item.strip()
        return s[:200] if s else None
    if not isinstance(item, dict):
        return None
    file_val = str(item.get("file") or item.get("path") or "").strip()
    raw_line = item.get("line")
    line_val: int | str | None = None
    if isinstance(raw_line, int) and not isinstance(raw_line, bool):
        line_val = raw_line
    elif isinstance(raw_line, str) and raw_line.strip():
        s_line = raw_line.strip()[:24]
        line_val = int(s_line) if s_line.isdigit() else s_line

    loc = str(item.get("location") or "").strip()
    if loc and (not file_val or line_val is None):
        parsed_file = loc
        parsed_line: int | str | None = None
        if ":" in loc:
            head, tail = loc.rsplit(":", 1)
            tail_clean = tail.strip()
            if head.strip() and tail_clean and tail_clean[0].isdigit():
                parsed_file = head.strip()
                parsed_line = int(tail_clean) if tail_clean.isdigit() else tail_clean[:24]
        if not file_val:
            file_val = parsed_file
        if line_val is None and parsed_line is not None:
            line_val = parsed_line

    raw_title = str(item.get("title") or "").strip()
    raw_summary = str(item.get("summary") or item.get("detail") or "").strip()
    title_val = (raw_title or (raw_summary.splitlines()[0] if raw_summary else ""))[:120]
    summary_val = (raw_summary or raw_title)[:180]
    evidence_val = str(item.get("evidence") or item.get("evidence_quote") or "").strip()[:160]
    severity_val = str(item.get("severity") or "major").strip().lower()[:24]

    if not (file_val or title_val or summary_val or evidence_val):
        return None
    return {
        "severity": severity_val,
        "file": file_val[:120],
        "line": line_val,
        "title": title_val,
        "summary": summary_val,
        "evidence": evidence_val,
    }


def _matched_path_rubrics(config: dict[str, Any], paths: tuple[str, ...]) -> list[dict[str, Any]]:
    rubrics = review_post_land_cfg(config).get("path_rubrics")
    if isinstance(rubrics, dict):
        rubrics = [{"path_prefix": prefix, "rubric": note} for prefix, notes in rubrics.items()
                   for note in (notes if isinstance(notes, list) else [notes])]
    if not isinstance(rubrics, list):
        return []
    matched = []
    for rule in rubrics:
        if not isinstance(rule, dict):
            continue
        prefix = rule.get("path_prefix") or rule.get("prefix") or rule.get("path")
        if isinstance(prefix, str) and prefix.strip("/"):
            prefix = prefix.rstrip("/")
            if any(prefix == "." or p == prefix or p.startswith(prefix + "/") for p in paths):
                matched.append(rule)
                if len(matched) == 2:
                    break
    return matched


def _author_open_findings(task: TaskRecord) -> list[dict[str, Any]]:
    ctx = task.context
    review = select_feedback(ctx)
    if cleared(review):
        return []
    locked = ctx.get("locked_rework_findings") or []
    ids = review.get("open_finding_ids")
    if locked and not isinstance(ids, list):
        # Historical operator-frozen checklists predate open-ID receipts.
        items = open_items({**review, "findings": locked})
    else:
        items = open_items(review, locked=locked)
    status = {}
    for check in review.get("locked_finding_statuses") or ():
        if isinstance(check, dict) and isinstance(fid := check.get("finding_id"), str):
            if check.get("status") in ("reproducible", "insufficient_evidence"):
                if status.get(fid) != "reproducible":
                    status[fid] = check["status"]
    result = []
    for item in items:
        if not locked and ids is None and item.get("severity") == "minor":
            continue
        fid = item["finding_id"]
        detail = item.get("detail") or item.get("summary") or item.get("title") or ""
        location = str(item.get("location") or item.get("file") or item.get("path") or "")
        if not item.get("location") and item.get("line"):
            location += ":" + str(item["line"])
        entry = {"finding_id": fid, "summary": str(detail)[:300], "location": location[:160]}
        for key in ("ac", "ac_ref", "acceptance_criterion", "recheck_hint", "evidence_quote"):
            if item.get(key):
                entry[key] = str(item[key])[:240]
        if fid in status:
            entry["status"] = status[fid]
        result.append(entry)
    return sorted(result, key=lambda f: f.get("status") == "insufficient_evidence")


def _active_diagnosis(task: TaskRecord, open_findings: list[dict]) -> dict | None:
    ctx = task.context
    feedback = select_feedback(ctx)
    dx = feedback.get("diagnosis") if isinstance(feedback, dict) else None
    if not isinstance(dx, dict) or feedback.get("verdict") != "reject" or feedback.get("infra_retryable"):
        return None
    if (dx.get("commit_sha") != feedback.get("commit_sha") or dx.get("spec_rev") != get_task_spec_rev(ctx)
            or dx.get("reject_count") != _review_reject_count(ctx)
            or dx.get("acceptance_sha256") != acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance)
            or dx.get("finding_id") not in {f["finding_id"] for f in open_findings}):
        return None
    landed = (ctx.get("completion_summary") or {}).get("commit_sha")
    if task.state == "awaiting_acceptance" and landed != dx.get("commit_sha"):
        return None
    return dx


def _collect_prior_reject_summaries(
    ctx: dict[str, Any],
    last_rev: dict[str, Any] | None,
    rev_fb: dict[str, Any] | None,
) -> list[str]:
    """Collect up to `_MAX_PRIOR_REJECT_SUMMARIES` compact deduplicated rejection summaries."""
    collected: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        txt = " ".join(raw.strip().split())
        if not txt:
            return
        clipped = txt[:200]
        if clipped not in seen:
            seen.add(clipped)
            collected.append(clipped)

    for key in ("previous_reject_summaries", "reject_summaries", "reject_history"):
        raw_hist = ctx.get(key)
        if isinstance(raw_hist, list):
            for entry in raw_hist:
                if isinstance(entry, str):
                    _add(entry)
                elif isinstance(entry, dict):
                    _add(entry.get("summary") or entry.get("note") or entry.get("reason"))

    human_notes = ctx.get("human_notes")
    if isinstance(human_notes, list):
        for entry in human_notes:
            note_txt = entry.get("note") if isinstance(entry, dict) else (entry if isinstance(entry, str) else "")
            if isinstance(note_txt, str):
                low = note_txt.lower()
                if "独立验收打回" in note_txt or "reject" in low or "打回" in note_txt:
                    _add(note_txt)

    for rev in (rev_fb, last_rev):
        if isinstance(rev, dict) and str(rev.get("verdict") or "").strip().lower() == "reject":
            for s in rev.get("summaries") or ():
                _add(s)

    return collected[-_MAX_PRIOR_REJECT_SUMMARIES:]


def _build_rework_guidance(ctx: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Build bounded rework guidance & deep-refactor routing flag when `review_reject_count >= 1`."""
    reject_count = _review_reject_count(ctx)

    last_rev = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else None
    rev_fb = ctx.get("review_feedback") if isinstance(ctx.get("review_feedback"), dict) else None

    if reject_count == 0 and "reject" in _review_verdicts(ctx):
        reject_count = 1

    if reject_count < 1:
        return None, False

    chosen = select_feedback(ctx)
    if cleared(chosen) or (not chosen and (last_rev or rev_fb) and not ctx.get("locked_rework_findings")):
        return None, False
    raw_latest = open_items(chosen)

    latest_findings: list[Any] = []
    for item in raw_latest:
        comp = _compact_rework_finding(item)
        if comp is not None:
            latest_findings.append(comp)
            if len(latest_findings) >= _MAX_REWORK_FINDINGS:
                break

    locked_findings: list[Any] = []
    raw_locked = ctx.get("locked_rework_findings")
    if isinstance(raw_locked, list):
        ids = chosen.get("open_finding_ids")
        if isinstance(ids, list) and raw_locked:
            current = open_items(chosen, locked=raw_locked)
            frozen = {item["finding_id"] for item in open_items({}, locked=raw_locked)}
            raw_locked = [item for item in current if item["finding_id"] in frozen]
        for item in raw_locked:
            comp = _compact_rework_finding(item)
            if comp is not None:
                locked_findings.append(comp)
                if len(locked_findings) >= _MAX_REWORK_FINDINGS:
                    break

    requires_deep_refactor = bool(reject_count >= 2 and not chosen.get("diagnosis"))
    try:
        lock_rounds = max(0, int(ctx.get("lock_rework_rounds") or 0))
    except (TypeError, ValueError):
        lock_rounds = 0
    try:
        chain_depth = max(0, int(ctx.get("rework_chain_depth") or 0))
    except (TypeError, ValueError):
        chain_depth = 0
    guidance: dict[str, Any] = {
        "review_reject_count": reject_count,
        "locked_rework_findings": locked_findings,
        "latest_findings": latest_findings,
        "previous_reject_summaries": _collect_prior_reject_summaries(ctx, last_rev, rev_fb),
        "symmetry_checklist_required": True,
        "symmetry_prompt": _SYMMETRY_REWORK_PROMPT,
        "minimal_scope_lock_required": bool(locked_findings),
        **({"scope_lock_prompt": _LOCKED_SCOPE_REWORK_PROMPT} if locked_findings else {}),
        "lock_rework_rounds": lock_rounds,
        "requires_deep_refactor": requires_deep_refactor,
        "recommended_reasoning_tier": "high" if requires_deep_refactor else "standard",
    }
    if chain_depth > 0:
        guidance["rework_chain_depth"] = chain_depth
    root_tid = str(ctx.get("root_task_id") or "").strip()
    if root_tid:
        guidance["root_task_id"] = root_tid
    return guidance, requires_deep_refactor


class TaskBoardViewsMixin:
    """Read-only projections over tasks and their stored contracts."""

    def build_task_context(
        self,
        project_id: str,
        task_id: str,
        *,
        require_review_on_land: bool = False,
        author_view: bool = False,
        full: bool = False,
    ) -> dict[str, Any]:
        """Produce a focused context packet with the full task contract for a worker thread."""
        task = self.get(project_id, task_id)
        dep_summaries: dict[str, Any] = {}
        delivery_conflict = None
        with self.db.read() as conn:
            interfaces = interface_view(conn, task) if author_view else None
            if author_view or full:
                delivery_conflict = latest_delivery_conflict(conn, self.db, project_id, task)
            for dep_id in task.depends_on:
                drow = conn.execute(
                    "SELECT state, title, context_json FROM tasks WHERE project_id = ? AND task_id = ?",
                    (project_id, dep_id),
                ).fetchone()
                if drow is not None:
                    dctx = loads_strict_json(drow["context_json"])
                    dep_summaries[dep_id] = {
                        "title": drow["title"],
                        "state": drow["state"],
                        "summary": dctx.get("completion_summary") if drow["state"] == "done" else None,
                    }
        goal_al = task.context.get("goal_alignment") if isinstance(task.context.get("goal_alignment"), dict) else None
        goal_packet = None
        if goal_al is not None:
            if goal_al.get("track") == "goal":
                comp_rule = (
                    "HARD GUARD: Do NOT edit the versioned acceptance catalog in a feature/code commit — "
                    "`dcp land` mechanically rejects self-grading. Wire all new modules into real production "
                    "runtime entrypoints (non-test importers >= 1). Landing transitions goal-track tasks to "
                    "`awaiting_acceptance` (leases released, score unchanged); independent verified runtime "
                    "evidence updates the catalog separately to earn score and close the task."
                )
            elif require_review_on_land:
                comp_rule = (
                    "Landing transitions this task to `awaiting_acceptance` (leases released) for independent "
                    "multi-model acceptance review before marking done."
                )
            else:
                comp_rule = "Standard backlog task: landing with verification completes the task."
            goal_packet = {
                "track": goal_al.get("track"),
                "remaining_weight": goal_al.get("remaining_weight", 0),
                "unaccepted_items": goal_al.get("unaccepted_items", []),
                "blocks_goal_tasks": goal_al.get("blocks_goal_tasks", []),
                "completion_rule": comp_rule,
            }
        spec_status = build_spec_status(task.context, state=task.state)
        packet: dict[str, Any] = {
            "project_id": project_id,
            "task_id": task.task_id,
            "local_number": task.local_number,
            "title": task.title,
            "priority": task.priority,
            "state": task.state,
            "spec_rev": spec_status["spec_rev"],
            "acked_spec_rev": spec_status["acked_spec_rev"],
            "spec_changed": spec_status["spec_changed"],
            "last_spec_change": spec_status["last_spec_change"],
            "blocked_reason": task.blocked_reason,
            "block_kind": get_effective_block_kind(task.context) if task.state == "blocked" else None,
            "blocked_since": get_blocked_since(task) if task.state == "blocked" else None,
            "defer_until": task.defer_until,
            "escalation_reason": task.escalation_reason,
            "escalation_kind": (
                get_escalation_kind(task.context, escalation_reason=task.escalation_reason)
                if task.state == "escalated"
                else None
            ),
            "escalation_source": (
                get_escalation_source(task.context, escalation_reason=task.escalation_reason)
                if task.state == "escalated"
                else None
            ),
            "decision_id": task.context.get("decision_id") if task.state == "escalated" else None,
            "decision_questions": (
                list(task.context.get("decision_questions") or []) if task.state == "escalated" else []
            ),
            "claim_token": task.claim_token,
            "claim_lease_until": task.claim_lease_until,
            "claimed_at": task.context.get("claimed_at"),
            "owner_thread": task.owner_thread,
            "rework_priority": self._is_effective_rework_priority(task.context),
            "owned_paths": list(task.owned_paths),
            "delivery_scope": list(task.delivery_scope) if task.delivery_scope else None,
            "reserved_paths": list(task.reserved_paths),
            "acceptance_criteria": list(task.acceptance),
            "exploratory_criteria": list(task.exploratory_acceptance),
            **(
                {
                    "exploratory_criteria_policy": (
                        "Exploratory / discovery items (non-blocking): evaluate during main work and record "
                        "evidence-backed conclusions (or a concrete negative/no-action/deferred rationale). "
                        "Do not inflate scope; open follow-up tasks if substantial engineering is warranted."
                    )
                }
                if task.exploratory_acceptance
                else {}
            ),
            "goal_alignment": goal_packet,
            "human_decisions": list(task.context.get("human_decisions") or []),
            "upstream_dependencies": dep_summaries,
            "active_other_leases": [
                l for l in self.active_leases(project_id) if l["task_id"] != task_id
            ],
        }
        config = ProjectRegistry(self.db).get(project_id).spec.config
        packet["path_guidance"] = author_path_guidance(config, task)
        if task._holds_claim and task.context.get("claim_exclusive_paths"):
            # Do not expose internal delivery fences as user-requested leases.
            if exclusive := remaining_claim_paths(task.planned_paths, task.context):
                packet["exclusive_paths"] = list(exclusive)
        if interfaces is not None:
            packet["interface_contracts"] = interfaces
        if delivery_conflict is not None:
            packet["delivery_conflict"] = delivery_conflict
        if self.land_checklist is not None:
            packet["land_checklist"] = self.land_checklist(task)
        if full or not author_view:
            desc_info = self.read_task_text(project_id, task_id, "description", max_chars=TASK_CONTEXT_TEXT_LIMIT)
            body_info = self.read_task_text(project_id, task_id, "issue_body", max_chars=TASK_CONTEXT_TEXT_LIMIT)
            rework_guidance, requires_deep_refactor = _build_rework_guidance(task.context)
            packet.update({
                "requires_deep_refactor": requires_deep_refactor,
                "description": desc_info["text"],
                "description_status": desc_info["status"],
                "description_truncated": desc_info["status"] == "truncated",
                "description_cas_sha256": desc_info["cas_sha256"],
                "issue_body": body_info["text"],
                "issue_body_status": body_info["status"],
                "issue_body_truncated": body_info["status"] == "truncated",
                "issue_body_cas_sha256": body_info["cas_sha256"],
                "review_feedback": select_feedback(task.context) or None,
                "notes": task.context,
            })
            if desc_info["status"] in ("truncated", "missing_cas") or body_info["status"] in ("truncated", "missing_cas"):
                packet["full_contract_hint"] = f"dcp task show --project {project_id} --id {task_id}"
            if rework_guidance is not None:
                packet["rework_guidance"] = rework_guidance
        if author_view:
            slot = "description" if task.context.get("description_cas_sha256") else "issue_body"
            if full:
                contract = desc_info if slot == "description" else body_info
                packet["description_cas_sha256"] = contract["cas_sha256"]
            else:
                contract = self.read_task_text(project_id, task_id, slot, max_chars=TASK_CONTEXT_TEXT_LIMIT)
            packet["description"] = contract["text"]
            packet["description_status"] = contract["status"]
            packet["description_truncated"] = contract["status"] == "truncated"
            if contract["status"] in ("truncated", "missing_cas"):
                packet["full_contract_hint"] = f"dcp task show --project {project_id} --id {task_id}"
            matched = _matched_path_rubrics(config, task.planned_paths)
            if matched:
                packet["matched_rubrics"] = matched
            warning = spec_thin_warning(task)
            if warning:
                packet["spec_thin_warning"] = warning
            if task.state in ("awaiting_acceptance", "done") and task.context.get("evidence_wait"):
                packet["evidence_wait"] = task.context["evidence_wait"]
            if task.state not in ("done", "cancelled") and _is_rework_task(task.context):
                findings = _author_open_findings(task)
                if findings:
                    packet["open_findings"] = findings
                    if diagnosis := _active_diagnosis(task, findings):
                        packet["rework_diagnosis"] = diagnosis
                    packet["rebuttal_endpoint"] = f"POST /v1/projects/{project_id}/tasks/{task_id}/rebuttals"
                    packet["recheck_hint"] = ("Reproduce each open defect at its entry point, fix it and rerun the "
                                              "affected checks against the acceptance criteria on the revised candidate.")
        return packet

    def project_state_counts(self) -> dict[str, dict[str, int]]:
        """Return lightweight per-project task counts grouped by state in one query."""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT project_id, state, COUNT(*) AS cnt FROM tasks GROUP BY project_id, state"
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for row in rows:
            pid = str(row["project_id"])
            out.setdefault(pid, {})[str(row["state"])] = int(row["cnt"])
        return out

    def escalated_preview_by_project(self, *, limit_per_project: int = 5) -> dict[str, list[dict[str, str]]]:
        """Return compact escalated task previews grouped by project for cross-project attention routing."""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT project_id, task_id, title, escalation_reason FROM tasks "
                "WHERE state = 'escalated' ORDER BY priority ASC, updated_at DESC"
            ).fetchall()
        out: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            pid = str(row["project_id"])
            bucket = out.setdefault(pid, [])
            if len(bucket) < limit_per_project:
                bucket.append(
                    {
                        "task_id": str(row["task_id"]),
                        "title": str(row["title"] or ""),
                        "reason": str(row["escalation_reason"] or ""),
                    }
                )
        return out

    @staticmethod
    def _compute_rework_window_metrics(
        items: list[tuple[TaskRecord, int, int, bool, int]],
    ) -> dict[str, Any]:
        reviewed = reviewed_first_pass = rejected = strict_expansions = 0
        for task, reject_count, _, _, _ in items:
            ctx = task.context
            verdicts = _review_verdicts(ctx)
            first_reject_at = ctx.get("first_reject_at")
            has_reject_time = type(first_reject_at) in (int, float)
            if reject_count or "reject" in verdicts or has_reject_time:
                reviewed += 1
                rejected += 1
                if has_reject_time and _expanded_paths_after_reject(ctx, first_reject_at):
                    strict_expansions += 1
            elif "pass" in verdicts or (task.state == "done" and "needs_human" not in verdicts):
                reviewed += 1
                reviewed_first_pass += 1
            elif "needs_human" in verdicts:
                reviewed += 1

        # The original metrics use only tasks with a landed commit or a rejection counter.
        items = [item for item in items if item[1] or item[2]]
        n = len(items)
        first_pass = sum(1 for _, rrc, _, _, _ in items if rrc == 0)
        r2 = sum(1 for _, rrc, _, _, _ in items if rrc >= 2)
        r3 = sum(1 for _, rrc, _, _, _ in items if rrc >= 3)
        reworked = sum(1 for _, rrc, _, _, _ in items if rrc >= 1)
        path_exp = sum(1 for _, rrc, _, expanded, _ in items if rrc >= 1 and expanded)
        max_depth = max((depth for _, _, _, _, depth in items), default=0)
        return {
            "active_tasks": n,
            "first_pass_count": first_pass,
            "first_pass_rate": round((first_pass / n) * 100.0, 1) if n else 0.0,
            "avg_reject_count": round(sum(rrc for _, rrc, _, _, _ in items) / n, 2) if n else 0.0,
            "avg_commits": round(sum(cmts for _, _, cmts, _, _ in items) / n, 2) if n else 0.0,
            "multi_reject_2plus_count": r2,
            "multi_reject_2plus_rate": round((r2 / n) * 100.0, 1) if n else 0.0,
            "high_reject_3plus_count": r3,
            "high_reject_3plus_rate": round((r3 / n) * 100.0, 1) if n else 0.0,
            "reworked_tasks": reworked,
            "rework_path_expansion_count": path_exp,
            "rework_path_expansion_rate": round((path_exp / reworked) * 100.0, 1) if reworked else 0.0,
            "max_rework_chain_depth": max_depth,
            "reviewed_tasks": reviewed,
            "reviewed_first_pass_count": reviewed_first_pass,
            "reviewed_first_pass_rate": round(100.0 * reviewed_first_pass / reviewed, 1) if reviewed else 0.0,
            "strict_post_reject_path_expansion_count": strict_expansions,
            "strict_post_reject_path_expansion_rate": round(100.0 * strict_expansions / rejected, 1) if rejected else 0.0,
        }

    def _compute_rework_metrics(self, tasks: list[TaskRecord], *, now: float) -> dict[str, Any]:
        cutoff_7d = now - 7.0 * 86400.0
        all_items: list[tuple[TaskRecord, int, int, bool, int]] = []
        recent_items: list[tuple[TaskRecord, int, int, bool, int]] = []
        for t in tasks:
            ctx = t.context if isinstance(t.context, dict) else {}
            rrc = _review_reject_count(ctx)
            commits = ctx.get("recent_commits") if isinstance(ctx.get("recent_commits"), list) else []
            nc = len(commits)
            edit_hist = ctx.get("edit_history") if isinstance(ctx.get("edit_history"), list) else []
            expanded_paths = any(
                isinstance(ev, dict) and "owned_paths" in (ev.get("changed_fields") or ())
                for ev in edit_hist
            )
            try:
                chain_depth = max(0, int(ctx.get("rework_chain_depth") or 0))
            except (TypeError, ValueError):
                chain_depth = 0
            entry = (t, rrc, nc, expanded_paths, chain_depth)
            all_items.append(entry)
            last_cmt = max(
                (float(c.get("landed_at") or 0.0) for c in commits if isinstance(c, dict)),
                default=0.0,
            )
            lr = ctx.get("last_acceptance_review") if isinstance(ctx.get("last_acceptance_review"), dict) else {}
            raw_rev_at = lr.get("at")
            rev_at = float(raw_rev_at) if isinstance(raw_rev_at, (int, float)) else 0.0
            act_at = max(last_cmt, rev_at) or float(t.updated_at or 0.0)
            if act_at >= cutoff_7d:
                recent_items.append(entry)
        return {
            "all_time": self._compute_rework_window_metrics(all_items),
            "last_7d": self._compute_rework_window_metrics(recent_items),
        }

    def progress_summary(self, project_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Auto-generated read-only progress projection replacing manual Markdown tables."""
        ts = time.time() if now is None else now
        tasks = self.list_tasks(project_id)
        counts: dict[str, int] = {}
        escalations: list[dict[str, Any]] = []
        for t in tasks:
            counts[t.state] = counts.get(t.state, 0) + 1
            if t.state == "escalated":
                escalations.append(
                    {"task_id": t.task_id, "title": t.title, "reason": t.escalation_reason}
                )
        cancelled = counts.get("cancelled", 0)
        total = len(tasks) - cancelled
        done = counts.get("done", 0)
        return {
            "project_id": project_id,
            "total": total,
            "done": done,
            "cancelled": cancelled,
            "completion_pct": round((done / total) * 100.0, 1) if total else 0.0,
            "counts": counts,
            "active_leases": self.active_leases(project_id),
            "escalations": escalations,
            "rework_metrics": self._compute_rework_metrics(tasks, now=ts),
        }
