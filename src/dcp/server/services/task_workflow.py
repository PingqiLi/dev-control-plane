from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import Any

from dcp.core import ConflictError, TaskBoard, TaskRecord, ValidationError
from dcp.core.acceptance_runs import completion_alignment
from dcp.core.schema import check_finite_number, check_safe_relpath
from dcp.core.tasks import can_transition, evaluate_task_completion
from dcp.pipeline import (
    GoalCatalog,
    compute_goal_alignment,
    reconcile_goal_alignment,
    sync_task_completion_best_effort,
)
from dcp.pipeline.goal_catalog import catalog_write
from dcp.pipeline.issue_sync import resolve_github_sync_policy
from dcp.server.services.patrol_service import record_patrol_event
from dcp.server.services.task_notifications import suppress_task_operator_notifications


class _TransactionDB:
    """Run TaskBoard operations in a caller-supplied transaction scope."""

    def __init__(self, db, transaction):
        self.db = db
        self.read = self.write = transaction

    def __getattr__(self, name):
        return getattr(self.db, name)


def parse_strict_bool(body: dict[str, Any], key: str, default: bool) -> bool:
    if key not in body:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValidationError(f"{key} must be a boolean")
    return val


def refresh_goal_alignment_best_effort(app, pid: str) -> None:
    try:
        reconcile_goal_alignment(app.projects, app.tasks, pid, promote_accepted=False)
    except Exception:
        logging.getLogger(__name__).exception("Could not refresh goal alignment for %s", pid)


def project_prefix_rules(app, pid: str) -> list[dict[str, Any]]:
    proj = app.projects.get(pid)
    raw = proj.spec.config.get("task_display_prefixes")
    if not isinstance(raw, list):
        return []
    return [r for r in raw if isinstance(r, dict)]


def transaction_tasks(app, conn):
    return TaskBoard(_TransactionDB(app.db, lambda: nullcontext(conn)))


def has_operator_protected_gate(ctx: Mapping[str, Any] | None) -> bool:
    if not isinstance(ctx, Mapping):
        return False
    return bool(
        isinstance(ctx.get("human_signoff_pending"), Mapping)
        or isinstance(ctx.get("rework_arbitration_meta"), Mapping)
        or isinstance(ctx.get("patrol_decision_meta"), Mapping)
        or bool(ctx.get("locked_rework_findings"))
    )


def requeue_task_impl(
    app,
    pid: str,
    tid: str,
    body: dict[str, Any],
    *,
    actor: str,
    require_operator: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    expected_ct = str(body.get("claim_token") or "").strip() or None
    reset_failures = parse_strict_bool(body, "reset_failures", True)
    force_code_rework = parse_strict_bool(body, "force_code_rework", False)
    allow_bypass_arbitration = parse_strict_bool(body, "allow_bypass_arbitration", False)
    preserve_locked_findings = parse_strict_bool(body, "preserve_locked_findings", True)
    needs_operator = allow_bypass_arbitration or (not preserve_locked_findings) or force_code_rework
    if needs_operator and require_operator is not None:
        require_operator()
    cur_task = app.tasks.get(pid, tid)
    if not needs_operator and require_operator is not None and has_operator_protected_gate(cur_task.context):
        require_operator()
    app.tasks.requeue_task(
        pid,
        tid,
        actor=actor,
        note=body.get("note"),
        reset_failures=reset_failures,
        expected_claim_token=expected_ct,
        force_code_rework=force_code_rework,
        allow_bypass_arbitration=allow_bypass_arbitration,
        preserve_locked_findings=preserve_locked_findings,
    )
    refresh_goal_alignment_best_effort(app, pid)
    record_patrol_event(app, pid, reason="task_requeue")
    suppress_task_operator_notifications(app, pid, tid, reason="task_requeued")
    return {"task": app.tasks.get(pid, tid).to_dict()}


def complete_task_impl(
    app, pid: str, tid: str, body: dict[str, Any], *, actor: str = "local", require_operator: Callable[[], Any],
    from_decision: bool = False,
) -> dict[str, Any]:
    expected_ct = str(body.get("claim_token") or "").strip() or None
    raw_did = body.get("decision_id")
    expected_decision_id = str(raw_did).strip() if isinstance(raw_did, str) and raw_did.strip() else None
    raw_exp_upd = body.get("expected_updated_at")
    expected_updated_at: float | None = (
        check_finite_number(raw_exp_upd, "expected_updated_at") if raw_exp_upd is not None else None
    )
    want_close = parse_strict_bool(body, "close_issue", True)
    bypass_acceptance = parse_strict_bool(body, "bypass_acceptance", False)
    with catalog_write(app.projects, pid, bypass_catalog=bypass_acceptance) as (conn, catalog_snapshot):
        proj = catalog_snapshot.project
        gh_policy = resolve_github_sync_policy(proj.spec)
        req_sync_gh = gh_policy["auto_close_on_complete"]
        if body.get("sync_github") is not None:
            req_sync_gh = parse_strict_bool(body, "sync_github", False)
        auto_sync = gh_policy["enabled"] and req_sync_gh
        skipped = {"synced": False, "reason": "github_sync_disabled"} if req_sync_gh and not auto_sync else None
        task = app.tasks.get(pid, tid, conn=conn)
        if from_decision and not can_transition("submit_decision", task.state):
            raise ConflictError(f"cannot submit decision for {tid} in state '{task.state}'; requeue first")
        # A caller-supplied summary may contain useful notes, but it cannot
        # attest Git changes or inherit a previous worker's settlement identity.
        supplied = body.get("summary")
        prior = task.context.get("last_settled_operation_id")
        if supplied is None and prior and task.state in ("ready", "claimed", "verifying"):
            supplied = {}
        if isinstance(supplied, dict) and (
            prior or {"path_operation_id", "changed_files", "changed_files_complete", "base_sha"} & supplied.keys()
        ):
            supplied = {**supplied, "path_operation_id": None, "changed_files_complete": False}
        decision = evaluate_task_completion(
            conn, app.tasks, pid, tid, resolve=catalog_snapshot.resolver(app.plugins),
            decision_id=expected_decision_id, source="task" if from_decision else "manual_complete",
        ) if not bypass_acceptance and task.state != "done" else None
        awaiting = task.state in ("awaiting_acceptance", "escalated")
        if decision and awaiting and (
            decision.blockers or decision.review_scope == "all" or decision.requirements.rule.get("requires_acceptance")
            or "goal_catalog" in proj.spec.config
        ):
            require_operator()
            operator_signed_rule = (
                not from_decision and task.state == "awaiting_acceptance" and decision.blockers == ["acceptance_rule"]
            )
            if decision.blockers and not operator_signed_rule:
                reasons = ", ".join([*decision.blockers, *decision.requirements.unaccepted])
                raise ConflictError(f"task {tid} awaits acceptance ({reasons}); explicit bypass_acceptance requires projects:write")
        if decision and decision.blockers and not awaiting:
            rec = app.tasks.mark_awaiting_acceptance(
                pid, tid, summary={**(supplied if isinstance(supplied, dict) else {}), **decision.summary()},
                expected_claim_token=expected_ct, conn=conn,
                sync_github_on_complete=(
                    bool(auto_sync and want_close) if "sync_github" in body or not want_close else None
                ),
            )
            unblocked = []
        else:
            rec, unblocked = app.tasks.complete_task(
                pid, tid, actor=actor, summary=supplied, expected_claim_token=expected_ct,
                expected_decision_id=expected_decision_id, expected_updated_at=expected_updated_at,
                queue_github_close=(want_close if auto_sync else None),
                github_sync_explicit=body.get("sync_github") is True, conn=conn,
            )
    if rec.state == "awaiting_acceptance":
        refresh_goal_alignment_best_effort(app, pid)
        return {
            "task": app.tasks.get(pid, tid).to_dict(), "unblocked": [], "github_sync": skipped,
            "awaiting_acceptance": True,
            **({"acceptance_rule": decision.requirements.rule} if decision.requirements.rule.get("requires_acceptance") else {}),
            **({"awaiting_goal_items": decision.requirements.unaccepted} if decision.requirements.unaccepted else {}),
            **(
                {"unsatisfied_acceptance_dependencies": decision.requirements.unsatisfied_acceptance_deps}
                if decision.requirements.unsatisfied_acceptance_deps
                else {}
            ),
            **(
                {"unsatisfied_conditional_dependencies": decision.requirements.unsatisfied_conditional_deps}
                if decision.requirements.unsatisfied_conditional_deps
                else {}
            ),
        }
    gh_sync = skipped
    if auto_sync and proj.spec.provider == "github":
        gh_sync = sync_task_completion_best_effort(
            app.projects,
            app.tasks,
            app.github,
            pid,
            tid,
            close_issue=want_close,
            expected_generation=int(rec.context.get("completion_gen") or 1),
        )
    refresh_goal_alignment_best_effort(app, pid)
    rec = app.tasks.get(pid, tid)
    suppress_task_operator_notifications(app, pid, tid, reason="task_completed")
    return {"task": rec.to_dict(), "unblocked": unblocked, "github_sync": gh_sync}


def parse_optional_defer_until(body: dict[str, Any]) -> float | None:
    defer_until: float | None = None
    for key in ("defer_until", "defer_seconds"):
        raw = body.get(key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValidationError(f"{key} must be a finite number") from exc
        if isinstance(raw, bool) or not math.isfinite(value):
            raise ValidationError(f"{key} must be a finite number")
        if key == "defer_seconds" and value <= 0:
            raise ValidationError("defer_seconds must be > 0")
        if defer_until is None:
            defer_until = value if key == "defer_until" else time.time() + value
    return defer_until
_SAFE_INHERIT_LABEL_PREFIXES = ("domain:", "area:", "module:", "component:")
_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?(?:-\d+)?$")


def normalize_review_finding_item(
    item: Any,
    *,
    default_scope: str | None = None,
) -> dict[str, Any] | None:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        return {
            "severity": "major",
            "file": "",
            "line": None,
            "location": "",
            "title": text[:120],
            "summary": text[:240],
            "detail": text[:300],
            "evidence": "",
            "scope": default_scope or "previous_finding",
        }
    if not isinstance(item, dict):
        return None
    file_val = str(item.get("file") or item.get("path") or "").strip().strip("`'\"")
    line_val: int | str | None = item.get("line")
    raw_loc = str(item.get("location") or "").strip().strip("`'\"")
    if raw_loc and (not file_val or line_val is None):
        parsed_file = raw_loc
        parsed_line: int | str | None = None
        if ":" in raw_loc:
            head, tail = raw_loc.rsplit(":", 1)
            tail_clean = tail.strip()
            if head.strip() and tail_clean and tail_clean[0].isdigit():
                parsed_file = head.strip()
                parsed_line = int(tail_clean) if tail_clean.isdigit() else tail_clean[:24]
        if not file_val:
            file_val = parsed_file
        if line_val is None and parsed_line is not None:
            line_val = parsed_line
    if file_val:
        file_val = file_val.replace("\\", "/")
        file_val = _LINE_SUFFIX_RE.sub("", file_val).strip()
        if " (" in file_val and file_val.endswith(")"):
            file_val = file_val.split(" (", 1)[0].strip()
        while file_val.startswith("./"):
            file_val = file_val[2:]
        file_val = file_val.lstrip("/").rstrip("/")

    loc_val = raw_loc
    if not loc_val and file_val:
        loc_val = f"{file_val}:{line_val}" if line_val is not None else file_val

    raw_detail = str(item.get("detail") or "").strip()
    raw_summary = str(item.get("summary") or raw_detail or "").strip()
    raw_title = str(item.get("title") or "").strip()
    title_val = (raw_title or (raw_summary.splitlines()[0] if raw_summary else "") or loc_val)[:120]
    summary_val = (raw_summary or raw_title or loc_val)[:240]
    detail_val = (raw_detail or raw_summary or raw_title or loc_val)[:300]
    evidence_val = str(item.get("evidence") or item.get("evidence_quote") or "").strip()[:240]
    severity_val = str(item.get("severity") or "major").strip().lower()[:24] or "major"
    scope_val = (
        default_scope
        if default_scope is not None
        else (str(item.get("scope") or "previous_finding").strip().lower() or "previous_finding")
    )
    if not (file_val or loc_val or title_val or summary_val or detail_val or evidence_val):
        return None
    return {
        **{k: item[k] for k in ("finding_id", "ac", "ac_ref", "acceptance_criterion", "recheck_hint") if item.get(k)},
        "severity": severity_val,
        "file": file_val[:120],
        "line": line_val,
        "location": loc_val[:160],
        "title": title_val,
        "summary": summary_val,
        "detail": detail_val,
        "evidence": evidence_val,
        "scope": scope_val,
    }


def extract_task_review_findings(
    task_ctx: dict[str, Any],
    body: dict[str, Any] | None = None,
    *,
    default_scope: str | None = None,
) -> list[dict[str, Any]]:
    sources: list[Any] = []
    if isinstance(body, dict) and isinstance(body.get("findings"), list) and body["findings"]:
        sources = list(body["findings"])
    else:
        last_rev = (
            task_ctx.get("last_acceptance_review")
            if isinstance(task_ctx.get("last_acceptance_review"), dict)
            else None
        )
        rev_fb = (
            task_ctx.get("review_feedback")
            if isinstance(task_ctx.get("review_feedback"), dict)
            else None
        )
        last_findings = list(last_rev["findings"]) if (last_rev and isinstance(last_rev.get("findings"), list)) else []
        fb_findings = list(rev_fb["findings"]) if (rev_fb and isinstance(rev_fb.get("findings"), list)) else []
        last_at = float(last_rev.get("at") or 0.0) if (last_rev and not last_rev.get("infra_retryable")) else 0.0
        fb_at = float(rev_fb.get("at") or 0.0) if (rev_fb and not rev_fb.get("infra_retryable")) else 0.0
        prefer_fb = bool(fb_findings) and (
            not last_findings
            or bool(last_rev and last_rev.get("infra_retryable"))
            or fb_at > last_at
            or (
                rev_fb is not None
                and last_rev is not None
                and rev_fb.get("commit_sha")
                and rev_fb.get("commit_sha") != last_rev.get("commit_sha")
                and fb_at >= last_at
            )
        )
        if prefer_fb:
            sources = fb_findings
        elif last_findings:
            sources = last_findings
        elif fb_findings:
            sources = fb_findings
        elif isinstance(task_ctx.get("locked_rework_findings"), list) and task_ctx["locked_rework_findings"]:
            sources = list(task_ctx["locked_rework_findings"])
    out: list[dict[str, Any]] = []
    for raw in sources[:20]:
        norm = normalize_review_finding_item(raw, default_scope=default_scope)
        if norm is not None:
            out.append(norm)
    return out


def extract_safe_finding_paths(findings: list[dict[str, Any]]) -> tuple[str, ...]:
    seen: set[str] = set()
    paths: list[str] = []
    for f in findings:
        cand = str(f.get("file") or "").strip()
        if not cand or any(ch.isspace() for ch in cand):
            continue
        try:
            safe = check_safe_relpath(cand, "owned_path")
        except ValidationError:
            continue
        if safe and safe != "." and safe not in seen:
            seen.add(safe)
            paths.append(safe)
    return tuple(paths[:12])


def inherit_followup_labels(
    parent_ctx: dict[str, Any],
    prefix_rules: list[dict[str, Any]],
    project_config: dict[str, Any],
    excluded_labels: set[str],
) -> tuple[str, ...]:
    prefixes = list(_SAFE_INHERIT_LABEL_PREFIXES)
    for section in ("tasks", "goal_catalog"):
        config = project_config.get(section)
        extra = config.get("followup_inherit_label_prefixes") if isinstance(config, dict) else None
        if isinstance(extra, (list, tuple)):
            prefixes.extend(p.strip().lower() for p in extra if isinstance(p, str) and p.strip())
    inherit_prefixes = tuple(prefixes)
    rule_labels = {
        str(r.get("label") or "").strip().lower()
        for r in prefix_rules
        if isinstance(r, dict) and str(r.get("label") or "").strip()
    }
    inherited: list[str] = []
    seen: set[str] = set()
    for raw_lbl in parent_ctx.get("labels") or ():
        if not isinstance(raw_lbl, str):
            continue
        lbl = raw_lbl.strip()
        low = lbl.lower()
        if not lbl or low in seen:
            continue
        if low.startswith(("priority:", "priority/")) or low in ("p0", "p1", "p2", "p3"):
            continue
        if low in excluded_labels or low in rule_labels or low.startswith(inherit_prefixes):
            seen.add(low)
            inherited.append(lbl)
    for extra in ("review:followup", "priority:P2"):
        if extra.lower() not in seen:
            seen.add(extra.lower())
            inherited.append(extra)
    return tuple(inherited)


def live_completion_alignment(app, pid: str, task: TaskRecord, catalog: GoalCatalog) -> dict[str, Any]:
    records = app.tasks.list_tasks(pid)
    alignments = compute_goal_alignment(catalog, records)["task_alignment"]
    return completion_alignment(task, {t.task_id: t for t in records}, alignments)
