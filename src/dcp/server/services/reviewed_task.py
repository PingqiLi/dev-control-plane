from __future__ import annotations

from collections import Counter
from typing import Any

from dcp.core import ConflictError
from dcp.core.acceptance_runs import active_child_ids, completion_alignment
from dcp.core.schema import sha256_json
from dcp.core.tasks import get_task_spec_rev
from dcp.executors.acceptance_reviewer import (
    compute_infra_retry_backoff_seconds,
    finding_fingerprint,
    is_manual_acceptance_task,
)
from dcp.pipeline import award_catalog_nodes_commit, reconcile_goal_alignment, sync_task_completion_best_effort
from dcp.pipeline.goal_catalog import resolve_catalog_item_bindings
from dcp.pipeline.milestone_views import evaluate_task_acceptance_rule, has_acceptance_rules
from dcp.server.services.acceptance_service import _reject_requires_signoff, _remaining_rework_findings
from dcp.server.services.task_notifications import (
    enqueue_task_operator_notification,
    suppress_task_operator_notifications,
)
from dcp.server.services.task_workflow import transaction_tasks
from dcp.server.services.verdict_support import (
    VerdictUnavailable,
    apply_auto_split,
    check_rework_snapshot,
    complete_reviewed_task,
    completed_split,
    save_settlement_receipt,
)


class ReviewedTask:
    """Settle one prepared task against its batch snapshot."""

    def __init__(self, batch, entry):
        self.batch = batch
        self.entry = entry
        self.tid = entry["tid"]
        self.res = entry["res"]
        self.task = entry["task"]
        self.verdict = entry["verdict"]
        self.head_sha = entry["head_sha"]
        self.cur_desc_sha = entry["cur_desc_sha"]
        self.cur_body_sha = entry["cur_body_sha"]
        self.cur_ac_sha = entry["cur_ac_sha"]
        self.unacc_items = entry["unacc_items"]
        self.unacc_ids = entry["unacc_ids"]
        self.reviewed_ids = entry["reviewed_ids"]
        self.review_fp = entry["review_fp"]
        self.input_fp = entry["input_fp"]
        self.matched_receipt = entry["matched_receipt"]

    def settle(self):
        batch = self.batch
        task = self.task
        tid = self.tid
        if self.matched_receipt is not None:
            recorded = dict(self.matched_receipt.get("settlement") or {})
            recorded["deduplicated"] = True
            batch.settlements[tid] = recorded
            batch.deduplicated_tids.append(tid)
            return

        self.summaries = list(self.res.get("summaries") or [])
        self.findings = [
            {**f, "finding_id": f.get("finding_id") or finding_fingerprint(f)}
            for f in self.res.get("findings") or [] if isinstance(f, dict)
        ]
        self.questions = list(self.res.get("questions") or [])

        # Strictly require task to still be in `awaiting_acceptance` for ALL verdict types (pass/reject/needs_human).
        prior_split = completed_split(task, self.input_fp) if self.verdict == "reject" else None
        if task.state != "awaiting_acceptance" and not prior_split:
            batch.settlements[tid] = {
                "action": "skipped_state_changed",
                "current_state": task.state,
            }
            return

        self.finding_blocker_cnt = sum(
            1
            for f in self.findings
            if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "blocker"
        )
        finding_major_cnt = sum(
            1
            for f in self.findings
            if isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "major"
        )
        review_blocker_cnt = (
            int(self.res["blocker_count"])
            if isinstance(self.res.get("blocker_count"), int) and not isinstance(self.res.get("blocker_count"), bool)
            else self.finding_blocker_cnt
        )
        review_major_cnt = (
            int(self.res["major_count"])
            if isinstance(self.res.get("major_count"), int) and not isinstance(self.res.get("major_count"), bool)
            else finding_major_cnt
        )
        self.review_record = {
            "at": batch.ts,
            "commit_sha": self.head_sha,
            "review_fingerprint": self.entry["reviewed_fp"],
            "node_ids": sorted(self.reviewed_ids),
            "node_target_hashes": {k: v for k, v in self.entry["targets"].items() if k in self.reviewed_ids},
            "spec_rev": get_task_spec_rev(task.context),
            "verdict": self.verdict,
            **{k: self.res[k] for k in ("wiring_guard", "wiring_check_failed") if k in self.res},
            "degraded_pass": bool(self.res.get("degraded_pass", False)),
            "degraded_same_family": bool(self.res.get("degraded_same_family", False)),
            "failover_events": list(self.res.get("failover_events") or [])[:10],
            "infra_retryable": False,
            "summaries": self.summaries[:6],
            "findings": self.findings[:20],
            "locked_finding_statuses": self.res.get("locked_finding_statuses") or [],
            "blocker_count": review_blocker_cnt,
            "major_count": review_major_cnt,
            "reviewer_verdicts": self.res.get("reviewer_verdicts") or {},
            "reviewers": batch.merged.get("reviewers") or [],
        }

        self.split_review = None
        if prior_split:
            batch.settlements[tid] = prior_split
        elif self.entry["resume_split"]:
            self.split_review = task.context["last_acceptance_review"]
            self.rej_count = task.context["review_reject_count"]
        elif self.verdict == "pass":
            if not self.apply_pass():
                return
        elif self.verdict == "reject":
            self.apply_reject()
        else:
            self.request_review()
        if self.split_review is not None:
            try:
                split = apply_auto_split(batch.app,
                    batch.pid, tid, self.split_review["findings"], self.rej_count, self.split_review["major_count"], batch.req_run_id, self.input_fp,
                )
            except VerdictUnavailable:
                if batch.req_run_id and batch.new_receipt_tasks:
                    save_settlement_receipt(batch.app, batch.pid, batch.req_run_id, new_tasks=batch.new_receipt_tasks,
                                                  summary_kv={"settlements": batch.settlements}, ts=batch.ts)
                raise
            batch.settlements[tid] = split

        if batch.req_run_id and tid in batch.settlements:
            batch.new_receipt_tasks[tid] = {
                "input_fingerprint": self.input_fp,
                "review_fingerprint": self.review_fp,
                "commit_sha": self.head_sha,
                "description_cas_sha256": self.cur_desc_sha,
                "issue_body_cas_sha256": self.cur_body_sha,
                "acceptance_sha256": self.cur_ac_sha,
                "verdict": self.verdict,
                "settlement": dict(batch.settlements[tid]),
                "settled_at": batch.ts,
            }

    def apply_pass(self):
        batch = self.batch
        app = batch.app
        pid = batch.pid
        tid = self.tid
        if self.entry["stale_reason"]:
            batch.settlements[tid] = {"action": "stale_review_requeue_needed", "reason": self.entry["stale_reason"]}
        else:
            awardable_items = list(self.unacc_items)
            newly_bound_ids: list[str] = []
            stale_new_bindings = False
            if set(self.unacc_ids) != self.reviewed_ids:
                awardable_items = [
                    it for it in self.unacc_items if str(it.get("id") or it.get("code")) in self.reviewed_ids
                ]
                newly_bound_ids = [
                    str(it.get("id") or it.get("code"))
                    for it in self.unacc_items
                    if str(it.get("id") or it.get("code")) not in self.reviewed_ids
                ]
                if newly_bound_ids and not awardable_items:
                    batch.settlements[tid] = {
                        "action": "stale_review_requeue_needed",
                        "reason": "review_target_changed" if self.entry["changed_ids"] else "new_goal_nodes_bound_during_review",
                        "unreviewed_node_ids": newly_bound_ids,
                    }
                    stale_new_bindings = True

            if not stale_new_bindings:
                awardable_codes = tuple(str(it.get("code") or it.get("id")) for it in awardable_items)
                # Guard multi-task catalog nodes: never auto-award a node while sibling tasks are
                # unfinished/unreviewed, and never bypass a bound task's manual acceptance protection.
                waiting_siblings: dict[str, list[str]] = {}
                manual_protected_nodes: set[str] = set()
                if batch.catalog is not None and awardable_items:
                    unit_ids = {tid, *active_child_ids(self.task, batch.all_tasks_by_id)}
                    for index, it in enumerate(awardable_items):
                        _nid = str(it.get("id") or "")
                        _ncode = str(it.get("code") or it.get("id"))
                        cat_node = batch.catalog_nodes_by_id.get(_nid) or batch.catalog_nodes_by_code.get(_ncode)
                        if cat_node is None:
                            continue
                        _nid = cat_node.node_id
                        awardable_items[index] = {**it, "id": _nid}
                        node_is_human_signoff = (_nid in batch.signoff_set) or (_ncode in batch.signoff_set)
                        node_bindings = resolve_catalog_item_bindings(
                            cat_node.issues,
                            cat_node.tasks,
                            batch.all_tasks_by_id,
                            batch.all_tasks_by_issue,
                        )
                        if any(
                            key in batch.manual_tasks_set or (rec is not None and (
                                is_manual_acceptance_task(rec.to_dict(), batch.manual_tasks_set)
                                or evaluate_task_acceptance_rule(batch.proj.spec, rec)["requires_human_signoff"]
                            ))
                            for key, rec in node_bindings
                        ):
                            manual_protected_nodes.add(_nid)
                            node_is_human_signoff = True
                        pending_sibs: list[str] = []
                        for b_key, b_rec in node_bindings:
                            if b_rec is None:
                                pending_sibs.append(b_key)
                            elif b_rec.task_id not in unit_ids:
                                umbrella = batch.all_tasks_by_id.get(b_rec.context.get("consolidated_into"))
                                if umbrella and b_rec.task_id in active_child_ids(umbrella, batch.all_tasks_by_id):
                                    b_rec = umbrella
                                if node_is_human_signoff:
                                    # Human-signoff nodes can escalate once all siblings have at least landed.
                                    sib_ok = (
                                        batch.sibling_ready(b_rec, _nid)
                                        or b_rec.state == "awaiting_acceptance"
                                    )
                                else:
                                    sib_ok = batch.sibling_ready(b_rec, _nid)
                                if not sib_ok:
                                    pending_sibs.append(b_rec.task_id)
                        if pending_sibs:
                            waiting_siblings[_nid] = sorted(set(pending_sibs))

                ready_items = [
                    it for it in awardable_items if str(it.get("id") or it.get("code")) not in waiting_siblings
                ]
                ready_ids = tuple(str(it.get("id") or it.get("code")) for it in ready_items)
                ready_codes = tuple(str(it.get("code") or it.get("id")) for it in ready_items)

                if awardable_items and not ready_items:
                    # This sibling/sub-task passed review, but its bound catalog node(s) still have
                    # unfinished or unreviewed sibling tasks; record PASS without awarding the node.
                    app.tasks.update_task_context(
                        pid,
                        tid,
                        {
                            "last_acceptance_review": self.review_record,
                            "rework_priority": False,
                            "review_feedback": None,
                            "locked_rework_findings": None,
                            "locked_rework_version": None,
                            "auto_converge_rounds_used": None,
                            "rework_arbitration_meta": None,
                            "acceptance_infra_backoff": None,
                        },
                        now=batch.ts,
                    )
                    batch.settlements[tid] = {
                        "action": "passed_waiting_sibling_tasks",
                        "node_ids": [str(it.get("id") or it["code"]) for it in awardable_items],
                        "node_codes": list(awardable_codes),
                        "waiting_siblings": waiting_siblings,
                    }
                else:
                    signoff_codes = set(ready_ids) | set(ready_codes)
                    if not self.unacc_items:
                        signoff_codes.update(alignment_code for key in ("all_bound_ids", "all_bound_codes")
                                             for alignment_code in (batch.live_al_map.get(tid) or {}).get(key, ()))
                    needs_signoff = bool(
                        self.task.context.get("requires_human_signoff")
                        or is_manual_acceptance_task(self.task.to_dict(), batch.manual_tasks_set)
                        or (has_acceptance_rules(batch.proj.spec.config)
                            and evaluate_task_acceptance_rule(batch.proj.spec, self.task)["requires_human_signoff"])
                        or (signoff_codes & batch.signoff_set)
                        or (set(ready_ids) & manual_protected_nodes)
                    )
                    if not needs_signoff and batch.plugin.acceptance is not None:
                        try:
                            needs_signoff = bool(
                                batch.plugin.acceptance.requires_human_signoff(batch.proj.spec, tid, tuple(sorted(signoff_codes)))
                            )
                        except Exception:
                            # Fail-closed: signoff policy errors MUST route to human signoff rather than auto-awarding!
                            needs_signoff = True
                    if needs_signoff:
                        node_outcomes_sha = sha256_json(
                            [
                                {
                                    "id": str(it.get("id") or it.get("code")),
                                    "outcome": str(it.get("outcome") or ""),
                                    "weight": int(it.get("remaining_weight") or 0),
                                }
                                for it in sorted(
                                    ready_items, key=lambda item: str(item.get("id") or item.get("code"))
                                )
                            ]
                        )
                        app.tasks.update_task_context(
                            pid,
                            tid,
                            {"last_acceptance_review": self.review_record, "acceptance_infra_backoff": None},
                            now=batch.ts,
                        )
                        app.tasks.escalate_task(
                            pid,
                            tid,
                            reason="独立多模型验收全部 PASS，等待人工终审批准核销得分",
                            signoff_pending={
                                **({"task_only": True} if not self.unacc_items else {}),
                                "at": batch.ts,
                                "commit_sha": self.head_sha,
                                "description_cas_sha256": self.cur_desc_sha,
                                "issue_body_cas_sha256": self.cur_body_sha,
                                "acceptance_sha256": self.cur_ac_sha,
                                "catalog_commit": batch.catalog.source_commit if batch.catalog is not None else None,
                                "node_outcomes_sha256": node_outcomes_sha,
                                "node_ids": list(ready_ids),
                                "node_codes": list(ready_codes),
                                "summaries": self.summaries[:6],
                                "reviewers": batch.merged.get("reviewers") or [],
                            },
                            escalation_meta={
                                "source_kind": "acceptance",
                                "actor": "acceptance",
                                "run_id": batch.req_run_id or None,
                                "reviewers": list((self.res.get("reviewer_verdicts") or {}).keys())
                                or list(batch.merged.get("reviewers") or []),
                            },
                            actor="acceptance",
                            now=batch.ts,
                        )
                        enqueue_task_operator_notification(app,
                            pid,
                            app.tasks.get(pid, tid),
                            event_kind="task_escalated",
                            extra_payload={"node_ids": list(ready_ids), "node_codes": list(ready_codes)},
                            now=batch.ts,
                        )
                        batch.settlements[tid] = {
                            "action": "awaiting_human_signoff",
                            "node_ids": list(ready_ids),
                            "node_codes": list(ready_codes),
                            **({"waiting_siblings": waiting_siblings} if waiting_siblings else {}),
                        }
                    else:
                        return self.award_pass(ready_ids, ready_codes, waiting_siblings, newly_bound_ids)
        return True

    def award_pass(self, ready_ids, ready_codes, waiting_siblings, newly_bound_ids):
        batch = self.batch
        app = batch.app
        pid = batch.pid
        tid = self.tid
        award = None
        if batch.auto_award and ready_ids:
            actual_verdict_keys = list((self.res.get("reviewer_verdicts") or {}).keys())
            rev_tags = ", ".join(actual_verdict_keys) or ", ".join(
                f"{r.get('id')}({r.get('model')}:{r.get('effort')})"
                for r in (batch.merged.get("reviewers") or [])
                if r.get("ok")
            )
            degraded_tags: list[str] = []
            if self.res.get("degraded_pass"):
                degraded_tags.append("degraded-single-pass")
            if self.res.get("degraded_same_family"):
                degraded_tags.append("degraded-same-family")
            degraded_tag = f" [{' '.join(degraded_tags)}]" if degraded_tags else ""
            award = award_catalog_nodes_commit(
                batch.proj.spec,
                node_ids=list(ready_ids), reviewed_targets=self.entry["targets"],
                evidence=f"Independent batch review PASS{degraded_tag} [{rev_tags}] @ {self.head_sha[:10]}: {'; '.join(self.summaries[:2])}",
            )
        if award and (stale := award.get("stale_node_ids")):
            newly_bound_ids.extend(stale)
            if award.get("reason") == "review_target_changed":
                batch.settlements[tid] = {"action": "stale_review_requeue_needed",
                                    "reason": "review_target_changed", "unreviewed_node_ids": stale}
                return False
            ready_codes = tuple(code for nid, code in zip(ready_ids, ready_codes) if nid not in stale)
            ready_ids = tuple(nid for nid in ready_ids if nid not in stale)
        award_ok = award is None or award.get("awarded") or award.get("reason") == "already_accepted"
        if not award_ok:
            batch.settlements[tid] = {"action": "award_failed", "award": award}
            return False
        ctx_upd: dict[str, Any] = {
            "rework_priority": False,
            "review_feedback": None,
            "locked_rework_findings": None,
            "locked_rework_version": None,
            "auto_converge_rounds_used": None,
            "rework_arbitration_meta": None,
            "acceptance_infra_backoff": None,
        }
        if not newly_bound_ids:
            ctx_upd["last_acceptance_review"] = self.review_record
        if batch.request_sync is not None:
            ctx_upd["sync_github_on_complete"] = batch.request_sync
        updated_task = app.tasks.update_task_context(pid, tid, ctx_upd, now=batch.ts)
        sync_pref = updated_task.context.get("sync_github_on_complete")
        want_gh = batch.gh_policy["enabled"] and (sync_pref if isinstance(sync_pref, bool) else batch.gh_policy["auto_close_on_complete"])
        reconcile_rep = reconcile_goal_alignment(
            app.projects,
            app.tasks,
            pid,
            sync_github_overrides=batch.sync_overrides, plugins=app.plugins,
            # Reconcile may promote a directly bound umbrella before its child nodes settle.
            promote_accepted=not (
                self.task.context.get("consolidated_children")
                and (batch.live_al_map.get(tid) or {}).get("all_bound_ids")
            ),
            now=batch.ts,
        )
        cur_t = app.tasks.get(pid, tid)
        post_map = (reconcile_rep or {}).get("task_alignment") or {}
        post_al = post_map.get(tid) or {}
        if post_map and cur_t.context.get("consolidated_children"):
            current_tasks = {t.task_id: t for t in app.tasks.list_tasks(pid)}
            post_al = completion_alignment(cur_t, current_tasks, post_map)
        live_remaining = list(post_al.get("unaccepted_items") or [])
        if waiting_siblings:
            batch.settlements[tid] = {
                "action": "passed_waiting_sibling_tasks",
                "award": award,
                "node_ids": list(ready_ids),
                "node_codes": list(ready_codes),
                "waiting_siblings": waiting_siblings,
            }
        elif newly_bound_ids or live_remaining:
            # Clear old review record if remaining/newly bound nodes still need acceptance review!
            app.tasks.update_task_context(pid, tid, {"last_acceptance_review": None}, now=batch.ts)
            batch.settlements[tid] = {
                "action": "partially_accepted_pending_new_bindings",
                "award": award,
                "node_ids": list(ready_ids),
                "node_codes": list(ready_codes),
                "unreviewed_node_ids": newly_bound_ids
                or [str(it.get("id") or it.get("code")) for it in live_remaining],
            }
        else:
            blockers = []
            if cur_t.state == "awaiting_acceptance" and (
                not self.unacc_ids or (award is not None and award_ok)
            ):
                cur_t, blockers = complete_reviewed_task(app,
                    pid, tid, self.review_record, award, sync_github=want_gh,
                    sync_explicit=sync_pref is True, now=batch.ts,
                )
            gh_sync = None
            if (
                cur_t.state == "done"
                and want_gh
                and isinstance(cur_t.context.get("github_pending_close"), dict)
            ):
                gh_sync = sync_task_completion_best_effort(
                    app.projects,
                    app.tasks,
                    app.github,
                    pid,
                    tid,
                    close_issue=True,
                    expected_generation=int(cur_t.context.get("completion_gen") or 1),
                    now=batch.ts,
                )
            if cur_t.state == "done":
                suppress_task_operator_notifications(app,
                    pid, tid, reason="acceptance_accepted", now=batch.ts
                )
            batch.settlements[tid] = {
                "action": "completion_deferred" if blockers else "accepted",
                **({"blockers": blockers} if blockers else {}),
                "award": award,
                "node_ids": list(ready_ids),
                "node_codes": list(ready_codes),
                "github_sync": gh_sync,
            }

        return True

    def apply_reject(self):
        batch = self.batch
        app = batch.app
        pid = batch.pid
        task = self.task
        tid = self.tid
        if self.entry["stale_reason"]:
            batch.settlements[tid] = {
                "action": "skipped_stale_verdict",
                "reason": self.entry["stale_reason"],
            }
        else:
            prev_rev = task.context.get("review_feedback") or task.context.get("last_acceptance_review")
            if not isinstance(prev_rev, dict):
                prev_rev = {}
            prev_blocker_cnt = 0
            raw_prev_b = prev_rev.get("blocker_count")
            if isinstance(raw_prev_b, int) and not isinstance(raw_prev_b, bool):
                prev_blocker_cnt = max(0, raw_prev_b)
            elif isinstance(prev_rev.get("findings"), list):
                prev_blocker_cnt = sum(
                    1 for pf in prev_rev["findings"]
                    if isinstance(pf, dict) and str(pf.get("severity") or "").strip().lower() == "blocker"
                )
            try:
                auto_converge_used = max(0, int(task.context.get("auto_converge_rounds_used") or 0))
            except (TypeError, ValueError):
                auto_converge_used = 0
            try:
                chain_depth = max(0, int(task.context.get("rework_chain_depth") or 0))
            except (TypeError, ValueError):
                chain_depth = 0

            self.rej_count = int(task.context.get("review_reject_count", 0)) + 1
            meta = batch.task_review_meta[tid]
            frozen = {f["finding_id"]: f for f in meta["locked_rework_findings"]}
            remaining, closed_ids = _remaining_rework_findings(
                meta, frozen, self.findings, self.res, batch.policy["min_reject_confidence"],
            )
            open_findings = list(remaining.values()) or self.findings
            note_lines = [
                f"[{f.get('source', 'reviewer')}] ({f.get('severity', 'major')}) {f.get('location', '')}: {f.get('detail', '')}".strip()
                for f in open_findings[:8]
            ] or self.summaries[:3]
            fb_text = " | ".join(note_lines)[:900]
            self.review_record["open_finding_ids"] = sorted(remaining)
            # An old checklist acquires IDs during this settlement. Until the reviewer
            # returns dispositions for it, the preceding round has only count history.
            had_stable_ids = all(isinstance(f, dict) and f.get("finding_id")
                                 for f in task.context.get("locked_rework_findings") or [])
            prior_ids = set(frozen) if had_stable_ids or closed_ids else set()
            prior_ids = prior_ids or set(prev_rev.get("open_finding_ids") or [])
            if not prior_ids:
                prior_ids = {f["finding_id"] for f in prev_rev.get("findings") or []
                             if isinstance(f, dict) and f.get("finding_id") and f.get("severity") in ("major", "blocker")}
            if prior_ids:
                progressing = bool(remaining) and set(remaining) < prior_ids
            else:
                progressing = 0 < self.finding_blocker_cnt < prev_blocker_cnt
            extra_round = progressing and auto_converge_used < batch.auto_converge_extra_rounds
            lock_updates = {}
            if frozen or (batch.auto_lock_on_first_reject and remaining) or (extra_round and self.rej_count >= batch.max_rejects):
                lock_updates = {
                    "locked_rework_findings": list(remaining.values()),
                    "locked_rework_version": int(task.context.get("locked_rework_version") or 0) + 1,
                }
            reject_updates = {
                "last_acceptance_review": self.review_record,
                "review_feedback": self.review_record,
                "review_reject_count": self.rej_count,
                "first_reject_at": task.context.get("first_reject_at") or batch.ts,
                "rework_priority": True,
                "acceptance_infra_backoff": None,
            }
            reject_needs_signoff = False
            if self.rej_count >= batch.max_rejects:
                counts = Counter(str(f.get("severity") or "").strip().lower() for f in open_findings)
                blocker_cnt, major_cnt = counts["blocker"], counts["major"]
                reject_needs_signoff = _reject_requires_signoff(
                    batch.proj.spec, task, completion_alignment(task, batch.all_tasks_by_id, batch.live_al_map),
                    batch.manual_tasks_set, batch.signoff_set, batch.plugin,
                )
                can_split = blocker_cnt == 0 and not reject_needs_signoff and chain_depth < 2

            if self.rej_count < batch.max_rejects or (extra_round and not reject_needs_signoff):
                converging = self.rej_count >= batch.max_rejects
                if converging:
                    lock_updates.update(
                        lock_rework_rounds=int(task.context.get("lock_rework_rounds") or 0) + 1,
                        auto_converge_rounds_used=auto_converge_used + 1,
                    )
                with app.db.write() as conn:
                    board = transaction_tasks(app, conn)
                    check_rework_snapshot(app, task, board.get(pid, tid))
                    board.update_task_context(pid, tid, reject_updates, now=batch.ts)
                    board.requeue_task(pid, tid, note=f"独立验收打回(#{self.rej_count}): {fb_text}", now=batch.ts)
                    board.update_task_context(pid, tid, {
                        "rework_priority": True, "rework_arbitration_meta": None, **lock_updates,
                    }, now=batch.ts)
                batch.settlements[tid] = {"action": "requeued_for_rework", "reject_count": self.rej_count}
                if lock_updates:
                    batch.settlements[tid]["auto_locked_findings_count"] = len(remaining)
                if converging:
                    batch.settlements[tid].update(
                        action="requeued_for_converging_rework", prev_blocker_count=prev_blocker_cnt,
                        blocker_count=self.finding_blocker_cnt, auto_converge_rounds_used=auto_converge_used + 1,
                        locked_findings_count=len(remaining),
                    )
            elif batch.auto_split_on_non_blocking_max_rejects and can_split and open_findings:
                if task.context.get("pending_split_settlement"):
                    raise ConflictError(f"task {tid} has a different pending split settlement")
                self.review_record.update(
                    auto_split_input=self.input_fp, findings=open_findings, major_count=major_cnt, blocker_count=blocker_cnt,
                )
                with app.db.write() as conn:
                    check_rework_snapshot(app, task, app.tasks.get(pid, tid, conn=conn))
                    app.tasks.update_task_context(pid, tid, reject_updates, now=batch.ts, conn=conn)
                self.split_review = self.review_record
            else:
                recommend_accept_split = can_split and major_cnt > 0
                recommend_lock_rework = not recommend_accept_split
                recommended_action = (
                    "accept_and_split_followup" if recommend_accept_split else "lock_rework_checklist"
                )
                arb_meta = {
                    "reject_count": self.rej_count,
                    "blocker_count": blocker_cnt,
                    "major_count": major_cnt,
                    "finding_count": len(open_findings),
                    "recommended_action": recommended_action,
                }
                arb_options = [
                    {
                        "id": "accept_and_split_followup",
                        "action": "accept_and_split_followup",
                        "label": "验收通过主单，并将剩余缺陷拆分为独立 P2 follow-up 任务",
                        "detail": f"主单标记完成（含关联验收节点核销），剩余 {len(open_findings)} 项缺陷自动生成 P2 跟踪单",
                        "recommended": recommend_accept_split,
                    },
                    {
                        "id": "lock_rework_checklist",
                        "action": "lock_rework_checklist",
                        "label": "锁定当前缺陷清单放回 Ready 返工（仅验本清单与回归）",
                        "detail": fb_text[:180],
                        "recommended": recommend_lock_rework,
                    },
                    {
                        "id": "requeue",
                        "action": "requeue",
                        "label": "按严格全量口径继续返工",
                        "detail": "不锁定复审范围，放回 Ready 做全量返工",
                        "recommended": False,
                    },
                ]
                with app.db.write() as conn:
                    board = transaction_tasks(app, conn)
                    check_rework_snapshot(app, task, board.get(pid, tid))
                    board.update_task_context(pid, tid, {
                        **reject_updates, **lock_updates, "rework_arbitration_meta": arb_meta,
                    }, now=batch.ts)
                    board.escalate_task(
                        pid,
                        tid,
                        reason=f"连续 {self.rej_count} 次未通过独立验收（Blocker {blocker_cnt} / Major {major_cnt}），转人工仲裁：{fb_text[:300]}",
                        questions=self.questions or [
                            {
                                "id": "rework_arbitration",
                                "question": f"任务 {tid} 已连续 {self.rej_count} 次被独立裁判打回（Blocker {blocker_cnt} / Major {major_cnt}），请选择处置方式",
                                "multi_select": False,
                                "options": arb_options,
                            }
                        ],
                        escalation_kind="rework_arbitration",
                        escalation_meta={
                            "source_kind": "acceptance",
                            "actor": "acceptance",
                            "run_id": batch.req_run_id or None,
                            "reviewers": list((self.res.get("reviewer_verdicts") or {}).keys())
                            or list(batch.merged.get("reviewers") or []),
                        },
                        actor="acceptance",
                        now=batch.ts,
                    )
                enqueue_task_operator_notification(app,
                    pid,
                    app.tasks.get(pid, tid),
                    event_kind="task_escalated",
                    extra_payload={
                        "reject_count": self.rej_count,
                        "blocker_count": blocker_cnt,
                        "major_count": major_cnt,
                    },
                    now=batch.ts,
                )
                batch.settlements[tid] = {
                    "action": "escalated_max_rejects",
                    "reject_count": self.rej_count,
                    "blocker_count": blocker_cnt,
                    "major_count": major_cnt,
                    "recommended_action": recommended_action,
                }

    def request_review(self):
        batch = self.batch
        app = batch.app
        pid = batch.pid
        tid = self.tid
        if self.entry["stale_reason"]:
            batch.settlements[tid] = {
                "action": "skipped_stale_verdict",
                "reason": self.entry["stale_reason"],
            }
        elif (self.res.get("infra_retryable") or (self.res.get("infra_errors") and not self.res.get("reviewer_verdicts"))) and not self.findings and not self.questions:
            # Pure reviewer infrastructure failure (quota/429/empty session/timeout):
            # keep task in `awaiting_acceptance` with bounded exponential backoff instead of escalating!
            prev_backoff = (
                self.task.context.get("acceptance_infra_backoff")
                if isinstance(self.task.context.get("acceptance_infra_backoff"), dict)
                else {}
            )
            prev_count = int(prev_backoff.get("retry_count") or 0)
            if prev_backoff.get("review_fingerprint") and prev_backoff.get("review_fingerprint") != self.review_fp:
                prev_count = 0
            retry_count = prev_count + 1
            backoff_sec = compute_infra_retry_backoff_seconds(
                retry_count,
                max_seconds=int(batch.policy.get("infra_backoff_max_sec", 3600)),
            )
            next_review_after = batch.ts + float(backoff_sec)
            self.review_record["infra_retryable"] = True
            self.review_record["infra_retry_count"] = retry_count
            self.review_record["next_review_after"] = next_review_after
            backoff_record = {
                "retry_count": retry_count,
                "backoff_sec": backoff_sec,
                "next_review_after": next_review_after,
                "last_error_at": batch.ts,
                "review_fingerprint": self.review_fp,
                "infra_errors": list(self.res.get("infra_errors") or [])[:10],
                "summaries": self.summaries[:4],
            }
            app.tasks.update_task_context(
                pid,
                tid,
                {
                    "last_acceptance_review": self.review_record,
                    "acceptance_infra_backoff": backoff_record,
                },
                now=batch.ts,
            )
            batch.settlements[tid] = {
                "action": "deferred_infra_retry",
                "infra_retryable": True,
                "infra_retry_count": retry_count,
                "backoff_sec": backoff_sec,
                "next_review_after": next_review_after,
                "state": "awaiting_acceptance",
            }
        else:
            app.tasks.update_task_context(
                pid,
                tid,
                {
                    "last_acceptance_review": self.review_record,
                    "review_feedback": self.review_record,
                    "acceptance_infra_backoff": None,
                },
                now=batch.ts,
            )
            reason_txt = " | ".join(self.summaries[:3])[:450] or "独立验收需要人工决策"
            app.tasks.escalate_task(
                pid,
                tid,
                reason=reason_txt,
                questions=self.questions or None,
                escalation_meta={
                    "source_kind": "acceptance",
                    "actor": "acceptance",
                    "run_id": batch.req_run_id or None,
                    "reviewers": list((self.res.get("reviewer_verdicts") or {}).keys())
                    or list(batch.merged.get("reviewers") or []),
                },
                actor="acceptance",
                now=batch.ts,
            )
            enqueue_task_operator_notification(app,
                pid,
                app.tasks.get(pid, tid),
                event_kind="task_escalated",
                now=batch.ts,
            )
            batch.settlements[tid] = {"action": "escalated_needs_human", "questions": len(self.questions)}
