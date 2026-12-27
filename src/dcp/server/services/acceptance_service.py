from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import replace
from typing import Any

from dcp.core import NotFoundError, OperationRecord, ProjectSpec, TaskRecord
from dcp.core.acceptance_runs import active_child_ids
from dcp.core.db import PRE_LAND_QUEUE
from dcp.core.review_policy import (
    _ROUTING_FIELDS,
    candidate_reviewer_config,
    review_post_land_cfg,
    review_pre_land_cfg,
    review_signoff_cfg,
)
from dcp.core.schema import check_git_sha, check_sha256, loads_strict_json, sha256_json
from dcp.core.tasks import TERMINAL_TASK_STATES, get_task_spec_rev, has_active_delivery_fence
from dcp.executors import acceptance_batch_policy
from dcp.executors.rework_diagnosis import attach_diagnosis, review_findings
from dcp.executors.review_delta import review_delta_evidence
from dcp.executors.acceptance_reviewer import (
    blocking_finding_reason,
    classify_reviewer_error,
    closed_finding_ids,
    extract_task_rereview_meta,
    finding_fingerprint,
    is_manual_acceptance_task,
    is_scope_locked,
    parse_quota_reset_seconds,
)
from dcp.pipeline import GoalCatalog
from dcp.pipeline.compound import compound_review_config
from dcp.pipeline.rework_policy import decide_rework
from dcp.pipeline.goal_catalog import build_task_lookup_maps, resolve_catalog_item_bindings
from dcp.pipeline.milestone_views import evaluate_task_acceptance_rule, has_acceptance_rules
from dcp.pipeline.review_policy import (
    PreLandCI,
    _candidate_profile,
    _candidate_route,
    pre_land_config,
    pre_land_repo_path,
)
from dcp.pipeline.review_paths import candidate_evidence, review_inputs
from dcp.pipeline.wake import build_rework_wake_event
from dcp.server.services.repair_budget import consume_repair, repair_inputs
from dcp.server.services.task_notifications import enqueue_task_operator_notification


def _review_infra_reason(review: dict[str, Any]) -> str | None:
    if review["verdict"] not in ("needs_human", "error"):
        return None
    if review.get("infra_reason") in ("timeout", "quota_exhausted", "rate_limited", "all_reviewers_in_cooldown"):
        return review["infra_reason"]
    errors = review.get("infra_errors") or []
    if review.get("infra_retryable") is True or (errors and not review.get("reviewer_verdicts")):
        return next((e["category"] for e in errors if e.get("category")), "infra_retryable")
    return None


CANDIDATE_FIELDS = ("target_branch", "authoritative_base_sha", "commit_sha", "candidate_tree_oid")


REVIEWER_COOLDOWNS_NS = "reviewer_cooldowns"


def _candidate_authors(task, op):
    identities = (op.authority.get("principal"), task.owner_thread, task.context.get("last_owner_thread"),
                  task.context.get("author_principal"))
    return sorted({name for name in identities if isinstance(name, str) and name})


def _pre_land_fingerprint(
    spec: ProjectSpec, task: TaskRecord, op: OperationRecord, *, base_sha_override: str | None = None,
) -> str:
    snapshot = op.payload
    ctx = task.context
    # Task text slots already carry the SHA-256 of the complete cold body.
    contract = {
        slot: ctx.get(f"{slot}_cas_sha256") or sha256_json(ctx.get(slot) or "")
        for slot in ("description", "issue_body")
    }
    contract_payload: dict[str, Any] = {**contract, "acceptance": task.acceptance}
    if task.exploratory_acceptance:
        contract_payload["exploratory_acceptance"] = task.exploratory_acceptance
    review_cfg = review_pre_land_cfg(spec.config)
    profile, profile_spec, _ = _candidate_route(review_cfg, snapshot, task)
    return sha256_json({
        "project_id": spec.project_id, "task_id": task.task_id,
        **{key: snapshot[key] for key in CANDIDATE_FIELDS},
        **({"authoritative_base_sha": base_sha_override} if base_sha_override is not None else {}),
        "contract_sha256": sha256_json(contract_payload),
        "claim_generation": sha256_json(task.claim_token),
        "locked_rework_version": ctx.get("locked_rework_version", 0),
        "review_context": {key: ctx.get(key) for key in (
            "locked_rework_findings", "rework_rebuttals", "review_reject_count", "review_feedback",
            "last_acceptance_review", "previous_findings", "human_decisions", "human_notes", "goal_alignment", "author_model",
            "human_signoff_pending", "requires_human_signoff",
        )},
        "author_harness": ctx.get("author_harness") or ctx.get("last_owner_harness"),
        "harnesses": spec.config.get("harnesses", {}),
        "spec_rev": ctx.get("spec_rev", 1), "labels": ctx.get("labels"),
        "task_scope": [task.title, task.owned_paths, task.depends_on, task.priority],
        # Remote approvals created before scoped leases and evidence validation must be reviewed again.
        **({"remote_review_authors": _candidate_authors(task, op)} if review_cfg.get("executor") == "remote_pull" else {}),
        "review_profile": profile,
        **({"review_profile_spec": profile_spec} if profile_spec is not None else {}),
        "policy_version": [6, review_cfg, review_post_land_cfg(spec.config)],
        # Exact base, head and tree above bind the change set. Disjoint reuse
        # deliberately compares an earlier base whose diff may be a superset.
        "path_input": [snapshot.get("changed_files_verified"), snapshot.get("changed_files_complete", True)],
        **({"delivery_contract": [spec.adapter, spec.default_branch, spec.config.get("merge"),
                                  spec.config.get("verify"), review_signoff_cfg(spec.config)]}
           if review_cfg.get("mode") == "gated" else {}),
    })


def _reviewer_cooldowns(db, conn, pid):
    key = (pid, REVIEWER_COOLDOWNS_NS, "profiles")
    row = db.kv_get_in_tx(conn, *key) if conn is not None else db.kv_get(*key)
    return row[1] if row else {}


def active_reviewer_cooldowns(db, pid, *, conn=None, now=None) -> dict[str, dict[str, Any]]:
    now = time.time() if now is None else now
    return {rid: entry for rid, entry in _reviewer_cooldowns(db, conn, pid).items()
            if float(entry.get("until", 0)) > now}


def record_reviewer_cooldowns_from_runs(db, conn, pid, runs, policy, *, source, now=None) -> dict[str, dict[str, Any]]:
    """Merge and prune quota observations in the caller's write transaction."""
    now = time.time() if now is None else now
    default_ttl = float(policy.get("quota_cooldown_sec", 1800))
    max_ttl = float(policy.get("quota_cooldown_max_sec", 43200))
    previous = _reviewer_cooldowns(db, conn, pid)
    updated = {rid: entry for rid, entry in previous.items() if float(entry.get("until", 0)) > now}
    if default_ttl <= 0:
        return updated
    if not isinstance(runs, list):
        runs = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        profile = run.get("profile")
        rid = run.get("profile_id") or (profile.get("id") if isinstance(profile, dict) else None)
        if not isinstance(rid, str) or not rid:
            continue
        if run.get("ok") is True:
            updated.pop(rid, None)
        elif not run.get("ok", True):
            error = str(run.get("error") or run.get("stderr") or run.get("reason") or "")
            info = run.get("error_info") or {}
            category = run.get("error_category") or (info.get("category") if isinstance(info, dict) else None)
            if category == "quota_exhausted" or classify_reviewer_error(error)["category"] == "quota_exhausted":
                ttl = parse_quota_reset_seconds(error, default_ttl_sec=default_ttl, max_ttl_sec=max_ttl)
                updated[rid] = {
                    "until": max(float(updated.get(rid, {}).get("until", 0)), now + ttl),
                    "recorded_at": now, "reason": error[:160], "source": source,
                }
    if updated != previous:
        db.kv_cas_put_in_tx(conn, pid, REVIEWER_COOLDOWNS_NS, "profiles", updated)
    return updated


def _acceptance_cooldown_runs(body, merged):
    # Older clients can submit just the merged report or a list of exhausted profiles.
    exhausted = body.get("quota_exhausted_profiles")
    runs = [{"profile_id": rid, "ok": False, "error_category": "quota_exhausted"}
            for rid in exhausted] if isinstance(exhausted, list) else []
    if isinstance(body.get("reviewer_runs"), list):
        return runs + body["reviewer_runs"]
    for err in body.get("reviewer_errors") or merged.get("reviewer_errors") or []:
        if isinstance(err, dict):
            runs.append({**err, "profile_id": err.get("profile_id") or err.get("reviewer_id"),
                         "ok": False, "error_category": err.get("error_category") or err.get("category")})
    runs.extend({**r, "profile_id": r.get("id")} for r in merged.get("reviewers") or [] if isinstance(r, dict))
    return runs


def update_pre_land_ref(spec: ProjectSpec, fp: str, head: str, *, delete: bool = False, suffix: str = "") -> None:
    ref = f"refs/dcp/pre-land/{check_sha256(fp, 'fingerprint')[:16]}{suffix}"
    check_git_sha(head, "commit_sha")
    repo = pre_land_repo_path(spec)
    if not repo:
        logging.getLogger(__name__).debug("No repository for pre-land ref %s", ref)
        return
    try:
        args = ["-d", ref, head] if delete else [ref, head]
        subprocess.run(["git", "--git-dir", repo, "update-ref", *args], check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).warning("Could not update pre-land ref %s", ref, exc_info=True)


def _delete_pre_land_refs(spec, job):
    try:
        fp = job["fingerprint"]
        if job.get("commit_sha"):
            update_pre_land_ref(spec, fp, job["commit_sha"], delete=True)
        if job.get("prior_review_commit_sha"):
            update_pre_land_ref(spec, fp, job["prior_review_commit_sha"], delete=True, suffix="-prev")
    except Exception:
        logging.getLogger(__name__).warning("Could not delete pre-land refs", exc_info=True)


def fail_pre_land_job(db, conn, spec, job, reason, now):
    """The caller selected this attempt under the SQLite write lock."""
    job.update(status="failed", error=reason, completed_at=now, updated_at=now)
    db.kv_cas_put_in_tx(conn, spec.project_id, PRE_LAND_QUEUE, job["fingerprint"], job)
    db.after_commit(lambda: _delete_pre_land_refs(spec, job))


def _matches_claim_generation(job, body):
    # Legacy workers only echo the unique per-claim token.
    return "claim_generation" not in body or (
        type(body["claim_generation"]) is int and body["claim_generation"] == job.get("claim_generation")
    )


def _execution_deadline(job, cfg):
    if job.get("exec_deadline") is not None:
        return job["exec_deadline"]
    # Pre-upgrade leases lack claimed_at. Anchor once to the last persisted lease update.
    return job.get("claimed_at", job["updated_at"]) + cfg.get("timeout_seconds", 300)


def pre_land_job_deadline(job, cfg):
    """Return the next transition time, including for jobs enqueued before deadlines were persisted."""
    if job["status"] == "pending":
        deadline = job.get("queue_deadline")
        if deadline is None:
            deadline = job["created_at"] + cfg.get("queue_wait_timeout_seconds", 1800.0)
        return min(deadline, job.get("exec_deadline", deadline))
    return min(job["lease_until"], _execution_deadline(job, cfg))


def expire_pre_land_job(db, conn, spec, job, cfg, now):
    """Settle or requeue a due job selected inside the caller's write transaction."""
    if job["status"] == "pending":
        if pre_land_job_deadline(job, cfg) > now:
            return False
        reason = "queue_timeout"
    elif _execution_deadline(job, cfg) <= now:
        reason = "execution_timeout"
    elif job["lease_until"] > now:
        return False
    elif job["attempts"] - job.get("prior_attempts", 0) >= job.get(
        "max_claim_attempts", cfg.get("max_claim_attempts", 2),
    ):
        reason = "lease_expired"
    else:
        # A replacement generation retains the execution cap for this attempt_id.
        job["exec_deadline"] = _execution_deadline(job, cfg)
        deadline = min(now + cfg.get("queue_wait_timeout_seconds", 1800.0), job["exec_deadline"])
        job.update(status="pending", claimed_principal=None, claimed_by=None, claim_token=None,
                   lease_until=None, updated_at=now, queue_deadline=deadline)
        db.kv_cas_put_in_tx(conn, spec.project_id, PRE_LAND_QUEUE, job["fingerprint"], job)
        return True
    fail_pre_land_job(db, conn, spec, job, reason, now)
    return True


def expire_pre_land_leases(db, conn, spec, cfg, now):
    expired = conn.execute(
        "SELECT value_inline,value_cas_sha256 FROM pre_land_records WHERE project_id=? AND namespace=? "
        "AND status='claimed' AND lease_until<=?", (spec.project_id, PRE_LAND_QUEUE, now),
    ).fetchall()
    for row in expired:
        expire_pre_land_job(db, conn, spec, db.unpack_json(*row), cfg, now)


def _stale_pending_reason(conn, pid, candidate, created_at, *, stale_base=False):
    gated = candidate.get("mode") == "gated"
    oid = candidate.get("operation_id")
    op_state = None
    if oid and (gated or stale_base):
        row = conn.execute(
            "SELECT state FROM operations WHERE project_id=? AND operation_id=?", (pid, oid),
        ).fetchone()
        op_state = row["state"] if row else None
        if gated and op_state is not None and op_state not in ("queued", "running"):
            return f"operation_{op_state}"

    tid = candidate.get("task_id")
    if tid:
        task = conn.execute(
            "SELECT state FROM tasks WHERE project_id=? AND task_id=?", (pid, tid),
        ).fetchone()
        if task and task["state"] in TERMINAL_TASK_STATES:
            return f"task_{task['state']}"
        newer = conn.execute(
            "SELECT 1 FROM pre_land_records r LEFT JOIN operations o "
            "ON o.project_id=r.project_id AND o.operation_id=r.operation_id "
            "WHERE r.project_id=? AND r.namespace=? AND r.task_id=? AND r.gated=? "
            "AND r.status IN ('pending','claimed') AND (r.created_at,r.key)>(?,?) "
            "AND (r.gated=0 OR r.operation_id IS NULL OR o.state IN ('queued','running')) LIMIT 1",
            (pid, PRE_LAND_QUEUE, tid, gated, created_at, candidate["fingerprint"]),
        ).fetchone()
        if newer:
            return "superseded_by_newer_candidate"

    if stale_base and op_state != "running":
        return "stale_base"
    return None


def _project_reviewers(review):
    fields = ("id", "harness", "cli", "model", "effort", "family", "timeout_sec", "author_default")
    return {name: {k: profile[k] for k in fields if k in profile}
            for name, profile in review.get("reviewers", {}).items()}


def _worker_project_config(spec, cfg, *, cooldown_profiles=(), review_profile=None):
    """Forward only the configuration fields consumed by the review worker."""
    config = candidate_reviewer_config(spec.config)
    review = review_post_land_cfg(config)
    policy_keys = acceptance_batch_policy({}).keys() - {"profiles", "available_harnesses", "harnesses"}
    allowed = {k: review[k] for k in policy_keys | {"require_review_on_land"} if k in review}
    if cooldown_profiles:
        allowed["cooldown_profiles"] = sorted(set(cooldown_profiles))
    if "reviewers" in review:
        allowed["reviewers"] = _project_reviewers(review)
    pre_land_keys = ("mode", "executor", "remote_poll_interval_seconds", "job_ttl_seconds", "timeout_seconds",
                     "queue_wait_timeout_seconds", "max_claim_attempts", "reviewer_timeout_seconds", "policy_version",
                     "max_concurrent_pre_land_reviews",
                     *_ROUTING_FIELDS, "allow_skip_ci_auto_split",
                     "allow_pre_land_direct_done", "allow_skip_ci_direct_done", "fail_open_on_infra_error")
    worker_cfg = {k: cfg[k] for k in pre_land_keys if k in cfg}
    result = {"review": {"post_land": allowed, "pre_land": worker_cfg}}
    if config.get("harnesses"):
        result["harnesses"] = config["harnesses"]
    if review_profile is not None:
        worker_cfg["review_profile"] = review_profile
        if review_profile in cfg.get("custom_review_profiles", {}):
            worker_cfg["review_profile_spec"] = cfg["custom_review_profiles"][review_profile]
    if signoff := review_signoff_cfg(config):
        result["review"]["signoff"] = signoff.copy()
    catalog = config.get("goal_catalog") or {}
    if "repo_relpath" in catalog:
        result["goal_catalog"] = {"repo_relpath": catalog["repo_relpath"]}
    if compound_cfg := compound_review_config(spec.config):
        result["compound"] = compound_cfg
    for lang_key in ("summary_language", "language"):
        raw_lang = spec.config.get(lang_key)
        if isinstance(raw_lang, str) and raw_lang.strip():
            result["summary_language"] = raw_lang.strip()
            break
    return result


def _remaining_rework_findings(meta, frozen, findings, res, threshold):
    """Keep each frozen defect until explicitly closed, preserving its original description."""
    reported_ids = set(res.get("blocking_finding_ids", (
        f["finding_id"] for f in findings if f.get("severity") in ("major", "blocker")
    )))
    closed_ids = closed_finding_ids(res.get("locked_finding_statuses") or []) - reported_ids
    remaining = {fid: f for fid, f in frozen.items() if fid not in closed_ids}
    for f in findings:
        fid = f["finding_id"]
        if fid in reported_ids and (
            not is_scope_locked(meta)
            or blocking_finding_reason(f, meta, threshold)
        ):
            remaining.setdefault(fid, f)
    return remaining, closed_ids


def _rework_meta(task, review):
    return extract_task_rereview_meta({
        **task.to_dict(), "review_profile": review.get("review_profile", "code_strict"),
        "review_profile_spec": review.get("review_profile_spec"),
        **{k: review[k] for k in ("changed_files", "changed_files_verified", "review_path_evidence") if k in review},
    })


def pre_land_rework_updates(
    task: TaskRecord, review: dict[str, Any], fingerprint: str, threshold: float,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    meta = _rework_meta(task, review)
    frozen = {f["finding_id"]: f for f in meta["locked_rework_findings"]}
    findings = review_findings(review, finding_fingerprint)
    remaining, _ = _remaining_rework_findings(meta, frozen, findings, review, threshold)
    remaining_values = list(remaining.values())
    blocker_cnt = sum(
        1 for f in remaining_values
        if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "blocker"
    )
    major_cnt = sum(
        1 for f in remaining_values
        if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "major"
    )
    return {
        "review_reject_count": meta["review_reject_count"] + 1,
        "first_reject_at": task.context.get("first_reject_at") or ts,
        "rework_priority": True,
        "review_feedback": {
            "at": ts,
            "verdict": "reject", "commit_sha": review["commit_sha"], "review_fingerprint": fingerprint,
            "spec_rev": get_task_spec_rev(task.context),
            "locked_finding_statuses": [
                {"finding_id": check["finding_id"], "status": check["status"]}
                for check in review.get("locked_finding_statuses") or [] if isinstance(check, dict)
                and isinstance(check.get("finding_id"), str) and check["finding_id"] in remaining
                and check.get("status") in ("insufficient_evidence", "reproducible")
            ],
            "open_finding_ids": sorted(remaining), "findings": remaining_values,
            **{key: review[key] for key in ("review_profile", "review_path_evidence") if key in review},
            "blocker_count": blocker_cnt, "major_count": major_cnt,
            "summaries": review.get("summaries") or [],
        },
    }


def _reject_requires_signoff(spec, task, alignment, manual_tasks, signoff_items, plugin, *, scope=None):
    ctx = task.context
    alignment = alignment if isinstance(alignment, dict) else {}
    bound = set(alignment.get("all_bound_ids") or ()) | set(alignment.get("all_bound_codes") or ())
    for item in alignment.get("unaccepted_items") or ():
        if isinstance(item, dict):
            bound.update(str(item[key]) for key in ("id", "code") if item.get(key))
    if (ctx.get("requires_human_signoff") or isinstance(ctx.get("human_signoff_pending"), dict)
            or is_manual_acceptance_task(task.to_dict(), manual_tasks) or bound & signoff_items
            or (has_acceptance_rules(spec.config) and evaluate_task_acceptance_rule(
                spec, {**task.to_dict(), **(scope or {})})["requires_human_signoff"])):
        return True
    acceptance = getattr(plugin, "acceptance", None)
    if acceptance is None:
        return False
    try:
        return bool(acceptance.requires_human_signoff(spec, task.task_id, tuple(sorted(bound))))
    except Exception:
        logging.getLogger(__name__).warning("Signoff check failed for %s/%s", spec.project_id, task.task_id, exc_info=True)
        return True


def evaluate_pre_land_reject_settlement(
    spec: ProjectSpec,
    task: TaskRecord,
    review: dict[str, Any],
    updates: dict[str, Any],
    *,
    policy: dict[str, Any],
    plugin: Any | None = None,
    allow_auto_split: bool = True,
    repair=None,
) -> dict[str, Any]:
    """Evaluate unified max-reject circuit breaker, converging round, auto-split, and arbitration for pre-land gated rejects."""
    tid = task.task_id
    ctx = task.context
    max_rejects = max(1, int(policy.get("max_auto_rejects", 2)))
    auto_converge_extra_rounds = max(0, int(policy.get("auto_converge_extra_rounds", 0)))
    auto_split_enabled = bool(policy.get("auto_split_on_non_blocking_max_rejects", False)) and allow_auto_split
    manual_tasks_set = set(policy.get("manual_acceptance_tasks") or ())
    signoff_set = set(policy.get("human_signoff_items") or ())

    meta = _rework_meta(task, review)
    frozen = {f["finding_id"]: f for f in meta["locked_rework_findings"]}
    remaining_list = updates["review_feedback"]["findings"]
    remaining_ids = {f["finding_id"] for f in remaining_list if isinstance(f, dict) and f.get("finding_id")}
    findings = remaining_list or [f for f in (review.get("findings") or []) if isinstance(f, dict)]
    rej_count = int(updates["review_reject_count"])
    needs_signoff = rej_count >= max_rejects and _reject_requires_signoff(
        spec, task, ctx.get("goal_alignment") or {}, manual_tasks_set, signoff_set, plugin, scope=meta,
    )
    # Candidate review historically locks the first rejection unless explicitly disabled.
    decision = decide_rework(
        ctx, prior=set(frozen), closed=closed_finding_ids(review.get("locked_finding_statuses") or []) - remaining_ids,
        remaining=remaining_list, reported=findings, count=rej_count, limit=max_rejects,
        extra_rounds=auto_converge_extra_rounds,
        auto_lock=review_post_land_cfg(spec.config).get("auto_lock_on_first_reject", True),
        allow_split=auto_split_enabled, needs_signoff=needs_signoff, repair=repair,
    )
    feedback = updates["review_feedback"]
    feedback["rework_decision"] = decision.record
    attach_diagnosis(task, feedback, review, decision.record, finding_fingerprint)
    blocker_cnt, major_cnt = decision.blockers, decision.majors
    lock_updates = decision.updates
    if decision.action != "arbitrate":
        result = {
            "decision": decision.action, "reject_count": rej_count, "blocker_count": blocker_cnt,
            "major_count": major_cnt, "extra_updates": lock_updates,
        }
        if decision.action == "split":
            result.update(decision="auto_split_after_ci", split_findings=findings)
        return result

    summaries = [str(s) for s in (review.get("summaries") or ()) if str(s).strip()]
    note_lines = [
        f"[{f.get('source', 'reviewer')}] ({f.get('severity', 'major')}) {f.get('location', '')}: {f.get('detail', '')}".strip()
        for f in findings[:8]
    ] or summaries[:3]
    fb_text = " | ".join(note_lines)[:900]
    recommend_split = decision.can_split and major_cnt > 0
    recommended_action = "allow_land_and_split_followup" if recommend_split else "lock_rework_checklist"
    arb_meta = {
        "reject_count": rej_count,
        "blocker_count": blocker_cnt,
        "major_count": major_cnt,
        "finding_count": len(findings),
        "recommended_action": recommended_action,
        "stage": "pre_land",
    }
    arb_options = [
        {
            "id": "allow_land_and_split_followup",
            "action": "allow_land_and_split_followup",
            "label": "授权经权威 CI 合入主单，并将剩余缺陷拆分为独立 P2 follow-up 任务",
            "detail": f"放行本单跳过重复预审，经完整权威 CI 验证与 CAS 合入后将剩余 {len(findings)} 项缺陷拆入 P2 跟踪单",
            "recommended": recommend_split,
        },
        {
            "id": "lock_rework_checklist",
            "action": "lock_rework_checklist",
            "label": "锁定当前缺陷清单放回 Ready 返工（仅验本清单与回归）",
            "detail": fb_text[:180],
            "recommended": not recommend_split,
        },
        {
            "id": "requeue",
            "action": "requeue",
            "label": "按严格全量口径继续返工",
            "detail": "不锁定复审范围，放回 Ready 做全量返工",
            "recommended": False,
        },
    ]
    questions = list(review.get("questions") or []) or [
        {
            "id": "rework_arbitration",
            "question": f"任务 {tid} 已连续 {rej_count} 次未通过预合入审查（Blocker {blocker_cnt} / Major {major_cnt}），请选择处置方式",
            "multi_select": False,
            "options": arb_options,
        }
    ]
    return {
        "decision": "escalate_arbitration",
        "extra_updates": lock_updates,
        "reject_count": rej_count,
        "blocker_count": blocker_cnt,
        "major_count": major_cnt,
        "arb_meta": arb_meta,
        "questions": questions,
        "reason": f"连续 {rej_count} 次未通过预合入独立审查（Blocker {blocker_cnt} / Major {major_cnt}），转人工仲裁：{fb_text[:300]}",
        "recommended_action": recommended_action,
        "reviewers": list((review.get("reviewer_verdicts") or {}).keys()),
    }


def verify_regression_claims(result, meta, spec, head, *, base=""):
    """Normalize once, outside the writer, before either stage can count a rejection."""
    result.pop("delta_evidence", None)  # Discard any untrusted evidence summary.
    if result.get("verdict") not in ("pass", "reject") or not is_scope_locked(meta):
        return
    findings = result.get("findings") or []
    claims = [f for f in [*findings, *(result.get("scope_lock_downgraded_findings") or [])]
              if isinstance(f, dict) and str(f.get("scope", "")).strip().lower() == "direct_regression"
              and str(f.get("severity", "")).strip().lower() in ("major", "blocker")]
    if not claims:
        return
    prior = meta["prior_review_sha"] if not meta.get("rereview_full_fallback_reason") else ""
    checks = review_delta_evidence(pre_land_repo_path(spec), prior, head, base, claims)
    validation = [{**check, "finding_id": finding_fingerprint(item)} for item, check in zip(claims, checks)]
    result["delta_evidence"] = validation[:16]
    # Never promote a downgraded item. A claim lacking a trustworthy cause is
    # unresolved, even if a remote merger supplied pass or a hand-picked ID list.
    unverified = {id(f) for f, check in zip(claims, checks) if check["status"] != "verified"}
    threshold = acceptance_batch_policy(spec.config)["min_reject_confidence"]
    eligible = []
    for finding in findings:
        if not isinstance(finding, dict) or id(finding) in unverified:
            continue
        if blocking_finding_reason(finding, meta, threshold, result.get("locked_finding_statuses")):
            eligible.append({**finding, "finding_id": finding.get("finding_id") or finding_fingerprint(finding)})
    if eligible and result["verdict"] == "reject":
        result.update(findings=eligible, blocking_finding_ids=sorted({f["finding_id"] for f in eligible}),
                      major_count=sum(f["severity"] == "major" for f in eligible),
                      blocker_count=sum(f["severity"] == "blocker" for f in eligible))
        return
    result.update(verdict="needs_human", infra_retryable=False, infra_errors=[], blocking_finding_ids=[])
    result.pop("infra_reason", None)
    result["summaries"] = ["新增回归的改动或触发证据需要独立复核，未计入作者拒绝次数。",
                           *(result.get("summaries") or [])]


def candidate_review_report(app, spec, snapshot, review, *, fingerprint, mode, executor,
                             elapsed_s, high_risk, packet=None, worker_id=None, reviewer_principal=None):
    if isinstance(packet, dict):
        review = dict(review)
        verify_regression_claims(review, extract_task_rereview_meta(packet), spec, snapshot["commit_sha"],
                                 base=snapshot["authoritative_base_sha"])
    scope = review_inputs(candidate_evidence(snapshot, packet))
    metadata = {"task_id": snapshot["task_id"], "commit_sha": snapshot["commit_sha"],
                "review_path_evidence": scope["review_path_evidence"],
                "authoritative_base_sha": snapshot["authoritative_base_sha"], "executor": executor}
    metadata.update(review_profile=snapshot.get("review_profile", "code_strict"),
                    review_profile_spec=snapshot.get("review_profile_spec"),
                    routing_policy=snapshot.get("routing_policy", {}))
    if worker_id is not None:
        metadata.update(worker_id=worker_id, reviewer_principal=reviewer_principal)
    evidence = app.db.cas.put_json({
        **review, **scope, "fingerprint": fingerprint, "project_id": spec.project_id,
        **{k: snapshot[k] for k in CANDIDATE_FIELDS}, **metadata,
    })
    findings = review.get("findings") or []
    questions = review.get("questions") or []
    report = {
        **metadata, "mode": mode, "verdict": review["verdict"], "would_block": review["verdict"] != "pass",
        "findings_count": len(findings), "questions_count": len(questions),
        **({"delta_evidence": review["delta_evidence"]} if "delta_evidence" in review else {}),
        "elapsed_s": round(elapsed_s, 3), "recorded_at": time.time(),
        "cached": False, "fingerprint": fingerprint, "cas_sha256": evidence.sha256,
        "findings": [{k: str(f.get(k) or "")[:160] for k in ("finding_id", "location", "severity")}
                     for f in findings[:10]],
    }
    if mode == "gated":
        report.update(high_risk=high_risk, infra_reason=_review_infra_reason(review))
    return report


def apply_pre_land_reject(app, conn, spec, task, op, report, now, *, allow_auto_split):
    """Apply a fresh gated rejection under the caller's task and operation fences."""
    pid, tid, fp = spec.project_id, task.task_id, report["fingerprint"]
    evidence = app.db.cas.get_json(report["cas_sha256"])
    policy = acceptance_batch_policy(spec.config)
    updates = pre_land_rework_updates(task, evidence, fp, policy["min_reject_confidence"], now=now)
    plugin = None
    if app.plugins is not None:
        try:
            plugin = app.plugins.get(spec.adapter)
        except NotFoundError:
            pass
    settlement = evaluate_pre_land_reject_settlement(
        spec, task, evidence, updates, policy=policy, plugin=plugin, allow_auto_split=allow_auto_split,
        repair=repair_inputs(app, conn, spec, task, evidence, policy, head=evidence["commit_sha"],
                             runs=evidence.get("reviewer_runs"), profile=evidence.get("review_profile"), scope=evidence),
    )
    consume_repair(app, conn, task, updates["review_feedback"])
    updates.update(settlement.get("extra_updates", {}))
    if task.context.get("pre_land_auto_split_ready") is not None:
        updates["pre_land_auto_split_ready"] = None
    if settlement["decision"] == "escalate_arbitration":
        updates["rework_arbitration_meta"] = settlement["arb_meta"]
        app.tasks.update_task_context(pid, tid, updates, conn=conn, now=now)
        return app.tasks.escalate_task(
            pid, tid, reason=settlement["reason"], questions=settlement["questions"],
            escalation_kind="rework_arbitration",
            escalation_meta={"source_kind": "acceptance", "actor": "pre_land_review",
                             "reviewers": settlement["reviewers"]},
            actor="pre_land_review", conn=conn, now=now,
        )

    # Freezing findings changes the contract. Bind retries to that exact new checklist.
    after_freeze = None
    if op is not None:
        frozen = replace(task, context={**task.context, **updates})
        after_freeze = _pre_land_fingerprint(spec, frozen, op)
        app.db.kv_cas_put_in_tx(conn, pid, "pre_land_review", after_freeze, report)
    if settlement["decision"] == "auto_split_after_ci":
        findings = settlement["split_findings"]
        updates["pre_land_auto_split_ready"] = {
            "commit_sha": report["commit_sha"], "review_fingerprint": fp, "expected_contract_fp": after_freeze,
            "split_findings": findings, "reject_count": settlement["reject_count"],
            "major_count": settlement["major_count"],
            "note": (f"自动止损收敛：Pre-land 连续 {settlement['reject_count']} 次复审已无 Blocker，"
                     f"满足 CI 条件并经 CAS 合入后将剩余 {len(findings)} 项非阻塞问题拆入 P2 follow-up"),
        }
    return app.tasks.update_task_context(pid, tid, updates, conn=conn, now=now)


def settle_late_pre_land_reject(app, conn, spec, job, report, now):
    pid, tid = spec.project_id, job["task_id"]
    row = conn.execute(
        "SELECT * FROM operations WHERE project_id=? AND operation_id=?", (pid, job.get("operation_id")),
    ).fetchone()
    if row and loads_strict_json(row["authority_json"]).get("superseded_by"):
        return None
    if row and row["state"] in ("running", "cancel_requested") and (row["lease_until"] or 0) > now:
        return None  # The waiting worker owns settlement and still expects the original fingerprint.
    try:
        task = app.tasks.get(pid, tid, conn=conn)
    except NotFoundError:
        return None
    ctx = task.context
    if task.state not in ("ready", "claimed", "verifying") or has_active_delivery_fence(ctx, now=now):
        return None
    feedback = ctx.get("review_feedback") or {}
    if (feedback.get("review_fingerprint") == report["fingerprint"]
            or (feedback.get("commit_sha") != job["commit_sha"]
                and (feedback.get("at") or 0) > job.get("created_at", 0))):
        return None
    waiver = ctx.get("pre_land_waiver") or {}
    if (isinstance(waiver, dict) and waiver.get("expected_commit_sha") == job["commit_sha"]
            and waiver.get("expires_at", 0) > now):
        return None
    override = ctx.get("pre_land_split_override")
    if (isinstance(override, dict) and override.get("decision_id")
            and override.get("expected_commit_sha") in (None, "", job["commit_sha"])):
        return None

    op = app.ops.row_to_op(row) if row else None
    if op is not None:
        payload = op.payload
        if "expected_owner_gen" in payload and payload["expected_owner_gen"] != int(ctx.get("owner_gen") or 0):
            return None
        if "pre_land_claim_generation" in payload or "claim_token" in payload:
            generation = payload.get("pre_land_claim_generation", sha256_json(payload.get("claim_token")))
            if generation != sha256_json(task.claim_token):
                return None
        # The queue also pins the candidate for older operation payloads.
        if any(field not in payload for field in CANDIDATE_FIELDS):
            op = replace(op, payload={**{field: job[field] for field in CANDIDATE_FIELDS}, **payload})
        # A revised task or policy requires a fresh review before authorizing a split.
        if _pre_land_fingerprint(spec, task, op) != job["fingerprint"]:
            return None
    cfg = pre_land_config(spec)
    allow_auto_split = op is not None and PreLandCI.for_candidate(spec, op.payload).allows_auto_split(
        _candidate_profile(cfg, op.payload, task)
    )
    settled = apply_pre_land_reject(app, conn, spec, task, op, report, now, allow_auto_split=allow_auto_split)
    if settled.state == "verifying":
        app.tasks.transition_internal(pid, tid, "verifying", "claimed", conn=conn, now=now)
    return settled


def notify_pre_land_reject(app, spec, task):
    """Notify only after the transaction publishing the decision has committed."""
    pid, tid = spec.project_id, task.task_id
    try:
        if task.state == "escalated":
            enqueue_task_operator_notification(app, pid, task, event_kind="task_escalated", now=time.time())
        else:
            wake = build_rework_wake_event(pid, tid, task.context["review_feedback"],
                                           owner_thread=task.owner_thread, active_until=task.claim_lease_until)
            app.wakes.enqueue(wake)
            app.wakes.flush(spec, app.plugins.get(spec.adapter))
    except Exception:
        logging.getLogger(__name__).warning("Unable to notify pre-land rejection for %s/%s", pid, tid, exc_info=True)


def check_pre_land_infra_risk(app, spec, report, task=None):
    if report.get("infra_reason") and not report["high_risk"]:
        task = task or app.tasks.get(spec.project_id, report["task_id"])
        report["high_risk"] = bool(pre_land_acceptance_blocker(app,
            spec, task, acceptance_batch_policy(spec.config), None, task.context.get("goal_alignment") or {},
        ) or evaluate_task_acceptance_rule(spec, task)["requires_human_signoff"])


def pre_land_acceptance_blocker(
    app, spec: ProjectSpec, task: TaskRecord, policy: dict[str, Any],
    catalog: GoalCatalog | None, alignment: dict[str, Any],
) -> str | None:
    """A candidate review covers only the individual task's code contract."""
    if task.context.get("evidence_wait"):
        return "evidence_wait"
    if is_manual_acceptance_task(task.to_dict(), policy["manual_acceptance_tasks"]):
        return "manual_acceptance"
    bound_ids = set(alignment.get("all_bound_ids") or ())
    codes = bound_ids.union(alignment.get("all_bound_codes") or ())
    acceptance = app.plugins.get(spec.adapter).acceptance
    if (task.context.get("requires_human_signoff") or task.context.get("human_signoff_pending")
            or (acceptance and acceptance.requires_human_signoff(spec, task.task_id, tuple(sorted(codes))))):
        return "requires_human_signoff"
    if not (catalog and bound_ids or task.context.get("consolidated_children")):
        return None
    by_id, by_issue = build_task_lookup_maps(app.tasks.list_tasks(spec.project_id))
    if active_child_ids(task, by_id):
        return "consolidated_children"
    if catalog and bound_ids:
        for node in catalog.all_nodes():
            if node.node_id in bound_ids and any(
                tid != task.task_id and (sibling is None or sibling.state != "done")
                for tid, sibling in resolve_catalog_item_bindings(node.issues, node.tasks, by_id, by_issue)
            ):
                return "waiting_siblings"
    return None


def settle_unconsumed_pre_land_reject(app, conn, op):
    """Close the window between a wait ending and its operation relinquishing settlement."""
    row = conn.execute(
        "SELECT value_inline,value_cas_sha256 FROM pre_land_records "
        "WHERE project_id=? AND operation_id=? AND namespace=? AND gated=1 AND status='completed'",
        (op.project_id, op.operation_id, PRE_LAND_QUEUE),
    ).fetchone()
    if row:
        job = app.db.unpack_json(*row)
        report = job.get("report") or {}
        if report.get("verdict") == "reject":
            spec = app.projects.get(op.project_id, conn=conn).spec
            task = settle_late_pre_land_reject(app, conn, spec, job, report, time.time())
            if task is not None:
                return spec, task
    return None
