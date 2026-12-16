from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from dcp.core import ConflictError, TaskSpec, UnavailableError, ValidationError
from dcp.core.review_policy import review_post_land_cfg
from dcp.core.schema import check_finite_number, check_git_sha, sha256_json
from dcp.core.tasks import (
    DEFAULT_BLOCK_KIND,
    acceptance_contract_sha256,
    compute_path_cluster,
    evaluate_task_completion,
    has_active_delivery_fence,
    normalize_block_kind,
    normalize_decision_action,
    resolve_prefix_for_labels,
)
from dcp.core.tasks.fsm import PRE_LAND_WAIVER_ACTIONS
from dcp.pipeline import (
    award_catalog_nodes_commit,
    reconcile_goal_alignment,
    resolve_goal_catalog_track_policy,
    sync_task_completion_best_effort,
)
from dcp.pipeline.goal_catalog import CatalogSnapshot, catalog_snapshots, catalog_write
from dcp.pipeline.issue_sync import resolve_github_sync_policy
from dcp.server.services.acceptance_snapshots import _REQUIRED_REVIEW_SNAPSHOT_KEYS, review_inputs
from dcp.server.services.patrol_service import record_patrol_event
from dcp.server.services.task_notifications import suppress_task_operator_notifications
from dcp.server.services.task_workflow import (
    complete_task_impl,
    extract_safe_finding_paths,
    extract_task_review_findings,
    has_operator_protected_gate,
    inherit_followup_labels,
    live_completion_alignment,
    parse_optional_defer_until,
    parse_strict_bool,
    project_prefix_rules,
    refresh_goal_alignment_best_effort,
    transaction_tasks,
)


def submit_decision(
    app,
    pid: str,
    tid: str,
    body: dict[str, Any],
    *,
    authorized_action: str,
    require_operator: Callable[[], Any],
    actor: str = "operator",
) -> dict[str, Any]:
    result = settle_task_decision(app,
        pid,
        tid,
        body,
        actor=actor,
        authorized_action=authorized_action,
        require_operator=require_operator,
    )
    record_patrol_event(app, pid, reason="task_decision")
    suppress_task_operator_notifications(app, pid, tid, reason=f"task_decision:{authorized_action}")
    return result


def settle_task_decision(
    app,
    pid: str,
    tid: str,
    body: dict[str, Any],
    *,
    authorized_action: str,
    require_operator: Callable[[], Any],
    actor: str = "operator",
) -> dict[str, Any]:
    if not authorized_action:
        raise ValidationError("decision requires a resolved action")
    action = normalize_decision_action(authorized_action)
    answers = body.get("answers") if isinstance(body.get("answers"), list) else []
    custom_note = str(body.get("custom_note") or body.get("note") or "").strip()
    raw_did = body.get("decision_id")
    expected_decision_id = str(raw_did).strip() if isinstance(raw_did, str) and raw_did.strip() else None
    raw_exp_upd = body.get("expected_updated_at")
    expected_updated_at: float | None = (
        check_finite_number(raw_exp_upd, "expected_updated_at") if raw_exp_upd is not None else None
    )
    proj = app.projects.get(pid)
    pre_task = app.tasks.get(pid, tid)
    if has_operator_protected_gate(pre_task.context):
        require_operator()

    if expected_decision_id is not None or expected_updated_at is not None:
        if expected_decision_id is not None:
            cur_did = str(pre_task.context.get("decision_id") or "").strip()
            if pre_task.state != "escalated" or cur_did != expected_decision_id:
                raise ConflictError(
                    f"decision '{expected_decision_id}' for {tid} is stale or already settled (state={pre_task.state})"
                )
        if expected_updated_at is not None and abs(float(pre_task.updated_at) - expected_updated_at) > 1e-3:
            raise ConflictError(f"task {tid} changed concurrently; reload board before submitting decision")

    if action in ("approve_accept", "accept_and_split_followup"):
        task = app.tasks.get(pid, tid)
        fence = has_active_delivery_fence(task.context)
        if fence and not (action == "accept_and_split_followup" and fence == "pending_split_settlement"):
            raise ConflictError(f"cannot settle decision for {tid} while {fence} is active")
        if task.state in ("done", "cancelled"):
            raise ConflictError(f"task {tid} is already {task.state}")
        sync_pref = task.context.get("sync_github_on_complete")
        if "sync_github" in body:
            sync_pref = parse_strict_bool(body, "sync_github", False)

        if action == "approve_accept":
            return _approve_acceptance(app, task, proj, body, custom_note, sync_pref)
        return _accept_and_split_followup(app, task, body, answers, custom_note, sync_pref)

    if action in PRE_LAND_WAIVER_ACTIONS:
        require_operator()
        note = body.get("note") or body.get("custom_note")
        rec = app.tasks.submit_decision(
            pid, tid, action=action, actor=actor, custom_note=note,
            expected_decision_id=expected_decision_id, expected_updated_at=expected_updated_at,
            commit_sha=body.get("expected_commit_sha", body.get("commit_sha")),
            expected_base_sha=body.get("expected_base_sha"), expected_tree_oid=body.get("expected_tree_oid"),
            ttl_seconds=body.get("ttl_seconds"),
        )
        return {"task": rec.to_dict(), "pre_land_waiver": rec.context["pre_land_waiver"]}

    if action == "allow_land_and_split_followup":
        cur_task = app.tasks.get(pid, tid)
        fence = has_active_delivery_fence(cur_task.context)
        if fence:
            raise ConflictError(f"cannot authorize pre-land split override for {tid} while {fence} is active")
        if cur_task.state in ("done", "cancelled"):
            raise ConflictError(f"task {tid} is already {cur_task.state}")
        findings = extract_task_review_findings(cur_task.context, body)
        raw_commit = str(body.get("commit_sha") or "").strip()
        expected_commit_sha = check_git_sha(raw_commit, "commit_sha") if raw_commit else None
        rev_fb = cur_task.context.get("review_feedback") if isinstance(cur_task.context.get("review_feedback"), dict) else {}
        rejected_commit_sha = str(rev_fb.get("commit_sha") or "").strip() or None
        cur_did = str(cur_task.context.get("decision_id") or "").strip()
        ts_now = time.time()
        override_payload: dict[str, Any] = {
            "decision_id": cur_did or f"dec-override-{int(ts_now)}",
            "authorized_by": str(actor or "operator"),
            "authorized_at": ts_now,
            "findings": findings,
            "note": custom_note[:500] if custom_note else "",
            "review_reject_count": int(cur_task.context.get("review_reject_count") or 0),
            **({"expected_commit_sha": expected_commit_sha} if expected_commit_sha else {}),
            **({"rejected_commit_sha": rejected_commit_sha} if rejected_commit_sha else {}),
        }
        rec = app.tasks.submit_decision(
            pid,
            tid,
            answers=answers,
            custom_note=custom_note,
            rework_priority=True,
            action="allow_land_and_split_followup",
            expected_decision_id=expected_decision_id,
            expected_updated_at=expected_updated_at,
            actor=actor,
            now=ts_now,
            extra_context_updates={
                "pre_land_split_override": override_payload,
                "pre_land_waiver": None,
                "locked_rework_findings": None,
                "rework_arbitration_meta": None,
            },
        )
        return {
            "task": rec.to_dict(),
            "pre_land_split_override": override_payload,
            "findings_count": len(findings),
        }

    if action == "lock_rework_checklist":
        cur_task = app.tasks.get(pid, tid)
        locked = extract_task_review_findings(
            cur_task.context,
            body,
            default_scope="previous_finding",
        )
        has_answers = any(isinstance(a, dict) and a for a in answers)
        allow_rework_priority = bool(locked) and not app.tasks._forbids_rework_priority(
            cur_task.context,
            has_human_answers=has_answers,
        )
        try:
            lock_rounds = max(0, int(cur_task.context.get("lock_rework_rounds") or 0)) + 1
        except (TypeError, ValueError):
            lock_rounds = 1
        rec = app.tasks.submit_decision(
            pid,
            tid,
            answers=answers,
            custom_note=custom_note,
            rework_priority=allow_rework_priority,
            action="lock_rework_checklist",
            expected_decision_id=expected_decision_id,
            expected_updated_at=expected_updated_at,
            actor=actor,
            extra_context_updates={
                "locked_rework_findings": locked if locked else None,
                "lock_rework_rounds": lock_rounds,
                "rework_arbitration_meta": None,
            },
        )
        return {
            "task": rec.to_dict(),
            "locked_rework_findings_count": len(locked),
            "lock_rework_rounds": lock_rounds,
        }

    if action == "complete":
        complete_body: dict[str, Any] = {"summary": {"note": custom_note, "answers": answers}}
        if expected_decision_id is not None:
            complete_body["decision_id"] = expected_decision_id
        if expected_updated_at is not None:
            complete_body["expected_updated_at"] = expected_updated_at
        return complete_task_impl(app,
            pid, tid, complete_body, actor=actor, require_operator=require_operator, from_decision=True,
        )

    if action == "rerun_acceptance":
        rec = app.tasks.submit_decision(
            pid,
            tid,
            answers=answers,
            custom_note=custom_note,
            rework_priority=False,
            action="rerun_acceptance",
            expected_decision_id=expected_decision_id,
            expected_updated_at=expected_updated_at,
            actor=actor,
        )
        return {"task": rec.to_dict()}

    if action in ("block_and_release_lease", "keep_current_plan"):
        defer_until = parse_optional_defer_until(body) if action == "block_and_release_lease" else None
        block_kind = (
            normalize_block_kind(body.get("block_kind"), default=DEFAULT_BLOCK_KIND)
            if action == "block_and_release_lease"
            else None
        )
        rec = app.tasks.submit_decision(
            pid,
            tid,
            answers=answers,
            custom_note=custom_note,
            rework_priority=False,
            action=action,
            defer_until=defer_until,
            block_kind=block_kind,
            expected_decision_id=expected_decision_id,
            expected_updated_at=expected_updated_at,
            actor=actor,
        )
        return {"task": rec.to_dict()}

    if action in ("approve_and_unblock", "cancel_task"):
        rec = app.tasks.submit_decision(
            pid,
            tid,
            answers=answers,
            custom_note=custom_note,
            rework_priority=False,
            action=action,
            expected_decision_id=expected_decision_id,
            expected_updated_at=expected_updated_at,
            actor=actor,
            extra_context_updates={"rework_arbitration_meta": None, "locked_rework_findings": None},
        )
        refresh_goal_alignment_best_effort(app, pid)
        rec = app.tasks.get(pid, tid)
        return {"task": rec.to_dict()}

    cur_task = app.tasks.get(pid, tid)
    has_answers = any(isinstance(a, dict) and a for a in answers)
    allow_rework_priority = not app.tasks._forbids_rework_priority(
        cur_task.context,
        has_human_answers=has_answers,
    )
    rec = app.tasks.submit_decision(
        pid,
        tid,
        answers=answers,
        custom_note=custom_note,
        rework_priority=allow_rework_priority,
        action=action,
        expected_decision_id=expected_decision_id,
        expected_updated_at=expected_updated_at,
        actor=actor,
        extra_context_updates={"rework_arbitration_meta": None, "locked_rework_findings": None},
    )
    return {"task": rec.to_dict()}


def _should_close_issue(project, sync_preference):
    policy = resolve_github_sync_policy(project.spec)
    return policy["enabled"] and (
        sync_preference if isinstance(sync_preference, bool) else policy["auto_close_on_complete"]
    )


def _approve_acceptance(app, task, proj, body, custom_note, sync_pref):
    pid, tid = task.project_id, task.task_id
    signoff = task.context.get("human_signoff_pending") if isinstance(task.context.get("human_signoff_pending"), dict) else None
    if task.state != "escalated" or signoff is None:
        raise ConflictError(f"task {tid} is not awaiting operator acceptance signoff")
    signoff_ids = [str(x).strip() for x in (signoff.get("node_ids") or []) if str(x).strip()]
    task_only = signoff.get("task_only") is True and signoff.get("node_ids") == []
    if not signoff_ids and not task_only:
        raise ConflictError(f"task {tid} has no valid frozen signoff node_ids")
    before_award = CatalogSnapshot.load(proj)
    catalog = before_award.catalog
    if catalog is None and (not task_only or proj.spec.config.get("goal_catalog") is not None):
        raise UnavailableError(f"goal catalog unavailable for project {pid}; cannot approve signoff")

    # Verify complete 5-field frozen signoff snapshot against live task state and catalog node outcomes.
    missing_snap_keys = [k for k in _REQUIRED_REVIEW_SNAPSHOT_KEYS if k not in signoff]
    comp = task.context.get("completion_summary") if isinstance(task.context.get("completion_summary"), dict) else {}
    live_head = str(comp.get("commit_sha") or "")
    live_desc_sha = task.context.get("description_cas_sha256") or None
    live_body_sha = task.context.get("issue_body_cas_sha256") or None
    live_ac_sha = acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance)
    live_al = {}
    if catalog is not None:
        live_al = live_completion_alignment(app, pid, task, catalog)
    live_unacc_items = [it for it in (live_al.get("unaccepted_items") or []) if isinstance(it, dict) and it.get("id")]
    live_unacc_by_id = {str(it["id"]): it for it in live_unacc_items}
    live_outcomes_sha = sha256_json(
        [
            {
                "id": nid,
                "outcome": str(live_unacc_by_id[nid].get("outcome") or ""),
                "weight": int(live_unacc_by_id[nid].get("remaining_weight") or 0),
            }
            for nid in sorted(signoff_ids)
            if nid in live_unacc_by_id
        ]
    )
    snap_drifted = (
        bool(missing_snap_keys)
        or (task_only and bool(live_unacc_items))
        or str(signoff.get("commit_sha") or "") != live_head
        or signoff.get("description_cas_sha256") != live_desc_sha
        or signoff.get("issue_body_cas_sha256") != live_body_sha
        or signoff.get("acceptance_sha256") != live_ac_sha
        or (
            "node_outcomes_sha256" in signoff
            and signoff.get("node_outcomes_sha256") != live_outcomes_sha
        )
    )
    if snap_drifted:
        app.tasks.update_task_context(pid, tid, {"human_signoff_pending": None, "decision_questions": None})
        app.tasks.mark_awaiting_acceptance(
            pid,
            tid,
            note="任务提交、规格或目录节点口径在人工签收前发生变化，已退回待重新验收",
        )
        raise ConflictError(
            f"task {tid} commit, specification, or catalog node changed after review; returned to awaiting_acceptance for re-review"
        )

    live_unacc_ids = list(live_unacc_by_id.keys())
    node_ids = [nid for nid in signoff_ids if nid in set(live_unacc_ids)]
    if not node_ids and not task_only:
        raise ConflictError(f"frozen signoff nodes {signoff_ids} are no longer unaccepted/bound on task {tid}")

    ev = f"Operator approved independent acceptance review for {tid}"
    if custom_note:
        ev += f": {custom_note[:200]}"
    award = None
    if node_ids:
        award = award_catalog_nodes_commit(proj.spec, node_ids=node_ids, evidence=ev, actor="dcp-operator-signoff")
        if not award.get("awarded") and award.get("reason") != "already_accepted":
            raise ConflictError(f"goal catalog award failed during signoff: {award.get('reason')}")
    with catalog_write(app.projects, pid, initial=None if node_ids else before_award) as (conn, catalog_snapshot):
        want_gh = _should_close_issue(catalog_snapshot.project, sync_pref)
        current = app.tasks.get(pid, tid, conn=conn)
        if (current.state != "escalated" or current.context.get("human_signoff_pending") != signoff
                or current.context.get("decision_id") != task.context.get("decision_id")
                or review_inputs(current, {})[0] != review_inputs(task, {})[0]):
            raise ConflictError(f"task {tid} changed during signoff; reload before settling")
        approval = {
            "at": time.time(), "note": custom_note, "award": award,
            "review_fingerprint": (task.context.get("last_acceptance_review") or {}).get("review_fingerprint"),
        }
        app.tasks.update_task_context(pid, tid, {
            "human_signoff_pending": None, "decision_questions": None, "decision_id": None,
            "human_signoff_approved": approval,
            **({"sync_github_on_complete": sync_pref} if "sync_github" in body else {}),
        }, conn=conn)
        decision = evaluate_task_completion(
            conn, app.tasks, pid, tid, resolve=catalog_snapshot.resolver(app.plugins),
        )
        summary = {**comp, "approved_by_operator": True, "award": award, "note": custom_note}
        if decision.blockers:
            if decision.requirements.unaccepted:
                app.tasks.update_task_context(pid, tid, {"last_acceptance_review": None}, conn=conn)
            rec = app.tasks.mark_awaiting_acceptance(
                pid, tid, summary={**summary, **decision.summary()}, conn=conn,
            )
            unblocked = []
        else:
            rec, unblocked = app.tasks.complete_task(
                pid, tid, summary=summary, queue_github_close=(True if want_gh else None),
                github_sync_explicit=sync_pref is True, conn=conn,
            )
    if catalog_snapshot.catalog is not None:
        reconcile_goal_alignment(app.projects, app.tasks, pid, plugins=app.plugins)
    gh_sync = None
    if want_gh and isinstance(rec.context.get("github_pending_close"), dict):
        gh_sync = sync_task_completion_best_effort(
            app.projects, app.tasks, app.github, pid, tid, close_issue=True,
            expected_generation=int(rec.context.get("completion_gen") or 1),
        )
        rec = app.tasks.get(pid, tid)
    return {"task": rec.to_dict(), "award": award, "unblocked": unblocked, "github_sync": gh_sync}


def _prepare_followup(app, task, proj, body, custom_note, findings, head_sha):
    pid, tid = task.project_id, task.task_id
    if not findings and not custom_note:
        return None, None, []
    bucket_key = None
    prefix_rules = project_prefix_rules(app, pid)
    policy = resolve_goal_catalog_track_policy(proj.spec.config)
    excluded_labels = {label.lower() for label in policy["non_gate_labels"]}
    excluded_labels.update(track["label"].lower() for track in policy["tracks"] if track["role"] == "excluded")
    followup_labels = inherit_followup_labels(task.context, prefix_rules, proj.spec.config, excluded_labels)
    followup_paths = extract_safe_finding_paths(findings)
    if findings:
        followup_title = f"跟进 {tid} 独立验收剩余边缘项（{len(findings)} 项）"
    else:
        followup_title = f"跟进 {tid} 人工仲裁拆出的剩余项"

    ac_items: list[str] = []
    for f in findings[:15]:
        f_file = str(f.get("file") or "").strip()
        f_line = f.get("line")
        loc_part = (
            f"{f_file}:{f_line}"
            if (f_file and f_line is not None)
            else (f_file or str(f.get("location") or "").strip())
        )
        f_title = str(f.get("title") or "").strip()
        f_summary = str(f.get("summary") or "").strip()
        if f_title and f_summary and f_summary != f_title:
            body_part = f"{f_title} — {f_summary}"
        else:
            body_part = f_title or f_summary
        ac_line = f"[{f.get('severity', 'major')}] {loc_part} {body_part}".strip()
        ac_items.append(ac_line[:240])
    if not ac_items and custom_note:
        ac_items.append(f"完成人工仲裁备注指定的后续跟进项：{custom_note[:200]}")

    desc_lines = [
        f"由主单 `{tid}` 人工验收仲裁（`accept_and_split_followup`）自动拆分生成的 P2 跟进任务。",
        "",
        f"- `source_task_id`: `{tid}`",
        f"- `commit_sha`: `{head_sha or 'unknown'}`",
        f"- 剩余缺陷数: `{len(findings)}`",
    ]
    if custom_note:
        desc_lines.extend(["", "## 人工仲裁备注", custom_note])
    if findings:
        desc_lines.extend(["", "## 剩余验收缺陷明细"])
        for idx, f in enumerate(findings, 1):
            f_file = str(f.get("file") or "").strip()
            f_line = f.get("line")
            loc_txt = (
                f"{f_file}:{f_line}"
                if (f_file and f_line is not None)
                else (f_file or str(f.get("location") or "").strip() or "unspecified")
            )
            desc_lines.append(
                f"{idx}. **[{f.get('severity', 'major')}]** `{loc_txt}` — {f.get('title') or f.get('summary') or ''}"
            )
            if f.get("summary") and f.get("summary") != f.get("title"):
                desc_lines.append(f"   - 说明：{f['summary']}")
            if f.get("evidence"):
                desc_lines.append(f"   - 证据：`{f['evidence']}`")
    root_tid = str(task.context.get("root_task_id") or task.context.get("source_task_id") or tid).strip() or tid
    try:
        parent_depth = max(0, int(task.context.get("rework_chain_depth") or 0))
    except (TypeError, ValueError):
        parent_depth = 0
    followup_ctx: dict[str, Any] = {
        "source_task_id": tid,
        "split_from_task_id": tid,
        "root_task_id": root_tid,
        "rework_chain_depth": parent_depth + 1,
        "split_reason": "rework_arbitration_split_followup",
    }
    if head_sha:
        followup_ctx["split_commit_sha"] = head_sha
    clusters = {compute_path_cluster(path) for path in followup_paths}
    acc_cfg = review_post_land_cfg(proj.spec.config)
    if len(clusters) == 1 and not body.get("no_consolidate") and acc_cfg.get("consolidate_followups", True):
        is_post = any(label.lower() in excluded_labels for label in followup_labels)
        bucket_key = f"followup:{'post' if is_post else 'std'}:{clusters.pop()}"
        followup_ctx.update(consolidation_open=True, consolidation_bucket=bucket_key)
    followup_spec = app.tasks.prepare_task(TaskSpec(
        title=followup_title[:300],
        priority=60,
        depends_on=(),
        owned_paths=followup_paths,
        acceptance=tuple(ac_items),
        context=followup_ctx,
        description="\n".join(desc_lines),
        labels=followup_labels,
    ))
    return followup_spec, bucket_key, prefix_rules


def _accept_and_split_followup(app, task, body, answers, custom_note, sync_pref):
    pid, tid = task.project_id, task.task_id
    findings = extract_task_review_findings(task.context, body)
    def split_snapshot(parent):
        snapshot, _ = review_inputs(parent, {})
        last_review = parent.context.get("last_acceptance_review")
        if not snapshot["commit_sha"] and isinstance(last_review, dict):
            snapshot["commit_sha"] = str(last_review.get("commit_sha") or "")
        return snapshot

    snapshot = split_snapshot(task)
    head_sha = snapshot["commit_sha"].strip()


    decision_inputs = [snapshot, findings, custom_note, answers, sync_pref]
    if body.get("no_consolidate"):
        decision_inputs.append("no_consolidate")
    decision_hash = sha256_json(decision_inputs)

    def append_followup(conn):
        return transaction_tasks(app, conn).append_to_open_bucket(
            pid, bucket_key=bucket_key, new_paths=followup_spec.owned_paths,
            new_acceptance=followup_spec.acceptance, append_description=followup_spec.description,
            priority=followup_spec.priority, add_labels=followup_spec.labels,
            source_meta={"source_task_id": tid, "findings_count": len(findings)},
        )

    def catalog_version(catalog_snapshot):
        return [catalog_snapshot.project.updated_at, list(catalog_snapshot.file_version or ())]

    def check_split_completion(conn, parent, catalog_snapshot, awarded_ids):
        decision = evaluate_task_completion(
            conn, app.tasks, pid, tid, source="split_arbitration",
            decision_id=parent.context.get("decision_id"),
            resolve=catalog_snapshot.resolver(app.plugins, awarded_ids=tuple(awarded_ids)),
        )
        if body.get("automatic_split") is True and (
            decision.requirements.signoff or decision.requirements.manual
            or parent.context.get("requires_human_signoff") or parent.context.get("human_signoff_pending")
        ):
            raise ConflictError(f"automatic split for {tid} requires human signoff")
        if decision.blockers:
            raise ConflictError(f"split settlement for {tid} blocked by {', '.join(decision.blockers)}")

    for before_award in catalog_snapshots(app.projects, pid):
        proj = before_award.project
        catalog = before_award.catalog
        if catalog is None and "goal_catalog" in proj.spec.config:
            raise UnavailableError("goal catalog unavailable during split settlement")
        unacc_ids: list[str] = []
        if catalog is not None:
            live_al = live_completion_alignment(app, pid, task, catalog)
            unacc_ids = [
                str(it.get("id") or it.get("code"))
                for it in (live_al.get("unaccepted_items") or [])
                if isinstance(it, dict) and (it.get("id") or it.get("code"))
            ]

        followup_spec, bucket_key, prefix_rules = _prepare_followup(app, task, proj, body, custom_note, findings, head_sha)
        with app.db.write() as conn:
            if not before_award.matches(app.projects.get(pid, conn=conn)):
                continue
            parent = app.tasks.get(pid, tid, conn=conn)
            if parent != task:
                raise ConflictError(f"parent {tid} changed before split settlement")
            pending = parent.context.get("pending_split_settlement")
            now = time.time()
            reserved = parent.context.get("split_reserved_task_id")
            if not pending and not reserved:
                check_split_completion(conn, parent, before_award, unacc_ids)
            if pending:
                if (pending["decision_hash"] != decision_hash or pending["version"] != parent.updated_at
                        or (not pending.get("award_complete") and now < pending["version"] + 300)):
                    raise ConflictError(f"task {tid} has a pending split settlement")
                unacc_ids = pending["node_ids"]
            # Preserve the reserved ID in catalog evidence when a new follow-up is needed.
            # A rolling bucket is selected at local settlement, after the external award succeeds.
            defer_bucket_choice = bool(bucket_key and not reserved and not pending)
            if defer_bucket_choice and unacc_ids:
                # Use the board's capacity and lease checks without publishing findings before the award.
                conn.execute("SAVEPOINT preview_bucket")
                defer_bucket_choice = append_followup(conn) is not None
                conn.execute("ROLLBACK TO preview_bucket")
                conn.execute("RELEASE preview_bucket")
            if followup_spec is not None and not defer_bucket_choice:
                if not reserved:
                    reserved = app.tasks.allocate_local_task_id(
                        pid, prefix=resolve_prefix_for_labels(followup_spec.labels, prefix_rules), conn=conn,
                    )
                followup_spec = replace(followup_spec, task_id=reserved)
            elif reserved:
                raise ConflictError(f"task {tid} has a reserved follow-up")
            record = {
                **(pending or {}),
                "version": now,
                "parent_updated_at": (pending or {}).get("parent_updated_at", task.updated_at),
                "head_sha": head_sha, "acceptance_snapshot": snapshot,
                "decision_hash": decision_hash, "node_ids": unacc_ids,
                "catalog_version": (pending or {}).get("catalog_version", catalog_version(before_award)),
                "followup_task_id": reserved, "followup_local_number": int(reserved.rsplit("-", 1)[1]) if reserved else None,
            }
            app.tasks.update_task_context(pid, tid, {
                "pending_split_settlement": record, "split_reserved_task_id": reserved,
            }, conn=conn, now=now)
        break

    def verify_split(conn):
        parent = app.tasks.get(pid, tid, conn=conn)
        if (parent.context.get("pending_split_settlement") != record
                or parent.updated_at != record["version"] or parent.state != task.state
                or split_snapshot(parent) != record["acceptance_snapshot"]):
            raise ConflictError(f"parent {tid} changed during split settlement")
        return parent

    clear_split = {"pending_split_settlement": None, "split_reserved_task_id": None}
    try:
        award_res = record.get("award")
        if not record.get("award_complete") and catalog is not None and unacc_ids:
            ev_parts = [f"Operator rework arbitration accepted {tid}"]
            if head_sha:
                ev_parts.append(f"@ {head_sha[:10]}")
            if followup_spec is not None and followup_spec.task_id:
                ev_parts.append(f"(split {len(findings)} remaining finding(s) to {followup_spec.task_id})")
            elif defer_bucket_choice:
                ev_parts.append(f"(see {tid}.split_followup_task_id for the remaining {len(findings)} finding(s))")
            if custom_note:
                ev_parts.append(f": {custom_note[:200]}")
            award_res = award_catalog_nodes_commit(
                proj.spec,
                node_ids=unacc_ids,
                evidence=" ".join(ev_parts),
                actor="dcp-operator-arbitration",
            )
            if not award_res.get("awarded") and award_res.get("reason") != "already_accepted":
                raise ConflictError(
                    f"goal catalog award failed during accept_and_split_followup: {award_res.get('reason')}"
                )

    except Exception:
        with app.db.write() as conn:
            parent = app.tasks.get(pid, tid, conn=conn)
            if parent.context.get("pending_split_settlement") == record:
                app.tasks.update_task_context(pid, tid, clear_split, conn=conn)
        raise

    # Persist the award receipt so a failed local settlement can reuse it on retry.
    with app.db.write() as conn:
        verify_split(conn)
        record = {**record, "award_complete": True, "award": award_res, "version": time.time()}
        app.tasks.update_task_context(pid, tid, {"pending_split_settlement": record},
                                       conn=conn, now=record["version"])
    with catalog_write(app.projects, pid) as (conn, after_award):
        want_gh = _should_close_issue(after_award.project, sync_pref)
        parent = verify_split(conn)
        app.tasks.update_task_context(pid, tid, clear_split, conn=conn)
        followup_rec = None
        if defer_bucket_choice:
            # Append only after the award, atomically with completing the parent.
            followup_rec = append_followup(conn)
        if followup_spec is not None and followup_rec is None:
            followup_rec = app.tasks.insert_prepared_task(
                conn, pid, followup_spec, ts=time.time(), prefix_rules=prefix_rules,
            )
        merged_summary: dict[str, Any] = dict(parent.context.get("completion_summary") or {})
        if head_sha:
            merged_summary["commit_sha"] = head_sha
        merged_summary["accepted_via"] = "rework_arbitration_split_followup"
        merged_summary["split_followup_task_id"] = followup_rec.task_id if followup_rec is not None else None
        merged_summary["split_findings_count"] = len(findings)
        if award_res is not None:
            merged_summary["award"] = award_res
        if custom_note:
            merged_summary["note"] = custom_note
        if answers:
            merged_summary["answers"] = answers

        app.tasks.update_task_context(
            pid,
            tid,
            {
                "rework_priority": False,
                "locked_rework_findings": None,
                "rework_arbitration_meta": None,
                "pre_land_split_override": None,
                "decision_questions": None,
                "human_signoff_pending": None,
                "review_feedback": None,
                "acceptance_infra_backoff": None,
                "split_followup_task_id": followup_rec.task_id if followup_rec is not None else None,
            },
            conn=conn,
        )
        # A resumed reservation can carry an award for a previous catalog with the same node IDs.
        awarded_ids = record["node_ids"] if record["catalog_version"] == catalog_version(after_award) else ()
        check_split_completion(conn, parent, after_award, awarded_ids)
        main_rec, unblocked = app.tasks.complete_task(
            pid,
            tid,
            summary=merged_summary,
            conn=conn,
            queue_github_close=(True if want_gh else None),
            github_sync_explicit=sync_pref is True,
        )
    if after_award.catalog is not None:
        reconcile_goal_alignment(
            app.projects,
            app.tasks,
            pid,
            queue_github_close=None, plugins=app.plugins,
        )
        main_rec = app.tasks.get(pid, tid)

    gh_sync = None
    if want_gh and isinstance(main_rec.context.get("github_pending_close"), dict):
        gh_sync = sync_task_completion_best_effort(
            app.projects,
            app.tasks,
            app.github,
            pid,
            tid,
            close_issue=True,
            expected_generation=int(main_rec.context.get("completion_gen") or 1),
        )
        main_rec = app.tasks.get(pid, tid)

    return {
        "task": main_rec.to_dict(),
        "followup_task": followup_rec.to_dict() if followup_rec is not None else None,
        "award": award_res,
        "unblocked": unblocked,
        "github_sync": gh_sync,
    }
