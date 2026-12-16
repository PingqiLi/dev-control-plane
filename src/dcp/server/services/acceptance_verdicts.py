from __future__ import annotations

import logging
import time
from typing import Any

from dcp.core import AuthorizationError, ConflictError, NotFoundError, ValidationError
from dcp.core.acceptance_runs import active_acceptance_runs, completion_alignment
from dcp.core.schema import sha256_json
from dcp.core.tasks import review_snapshot_fingerprint
from dcp.executors import acceptance_batch_policy, merge_batch_verdicts
from dcp.executors.acceptance_reviewer import extract_task_rereview_meta
from dcp.pipeline import compute_goal_alignment, linked_issue_number, load_project_goal_catalog
from dcp.pipeline.github_policy import resolve_github_sync_policy
from dcp.pipeline.review_paths import receipt_identity
from dcp.pipeline.review_policy import (
    pre_land_config,
    pre_land_repo_path,
    prepare_landed_review,
)
from dcp.server.services.acceptance_service import (
    _acceptance_cooldown_runs, record_reviewer_cooldowns_from_runs, verify_regression_claims,
)
from dcp.server.services.acceptance_snapshots import (
    _REQUIRED_REVIEW_SNAPSHOT_KEYS,
    frozen_targets,
    review_inputs,
)
from dcp.server.services.patrol_service import record_patrol_event
from dcp.server.services.task_workflow import parse_strict_bool
from dcp.server.services.verdict_support import (
    VerdictConflict,
    VerdictUnavailable,
    _SETTLEMENT_RECEIPT_NS,
    auto_enqueue_acceptance_proposals,
    check_merged_scope,
    matches_settlement_receipt,
    proposal_paths,
    save_settlement_receipt,
    synthesize_in_progress_kv,
)
from .reviewed_task import ReviewedTask


def apply_acceptance_verdicts(app, pid, body, *, principal: Any = None) -> dict[str, Any]:
    batch = VerdictBatch(app, pid, body, principal=principal)
    batch.load()
    batch.prepare_entries()
    for entry in batch.prepared_entries:
        ReviewedTask(batch, entry).settle()
    return batch.finish()


class VerdictBatch:
    def __init__(self, app, pid, body, *, principal: Any = None):
        self.app = app
        self.pid = pid
        self.body = body
        self.principal = principal

    def _task_authors(self, task: Any) -> set[str]:
        ctx = task.context if isinstance(task.context, dict) else {}
        authors = {
            name
            for name in (task.owner_thread, ctx.get("last_owner_thread"), ctx.get("author_principal"))
            if isinstance(name, str) and name
        }
        comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
        for op_id in (ctx.get("last_settled_operation_id"), comp.get("path_operation_id")):
            if isinstance(op_id, str) and op_id:
                try:
                    op = self.app.ops.get(self.pid, op_id)
                except NotFoundError:
                    op = None
                if op is not None:
                    op_principal = (op.authority or {}).get("principal")
                    if isinstance(op_principal, str) and op_principal:
                        authors.add(op_principal)
        return authors

    def load(self):
        self.proj = self.app.projects.get(self.pid)
        self.policy = acceptance_batch_policy(self.proj.spec.config)
        self.plugin = self.app.plugins.get(self.proj.spec.adapter)

        self.pre_cfg = pre_land_config(self.proj.spec)

        self.task_review_meta = {}
        if isinstance(self.body.get("reviewer_runs"), list):
            task_ids = [str(x) for x in (self.body.get("task_ids") or []) if str(x).strip()]
            if not task_ids:
                task_ids = [t.task_id for t in self.app.tasks.list_tasks(self.pid, state="awaiting_acceptance")]
            expected_by_task = (
                self.body.get("expected_reviewers_by_task")
                if isinstance(self.body.get("expected_reviewers_by_task"), dict)
                else None
            )
            for meta_tid in task_ids:
                try:
                    t_rec = self.app.tasks.get(self.pid, meta_tid)
                except NotFoundError:
                    continue
                self.task_review_meta[meta_tid] = self.landed_meta(t_rec)
            # Validate the original paths before the verdict merger normalizes locations for display.
            for run in self.body["reviewer_runs"]:
                payload = run.get("payload") if isinstance(run, dict) else None
                if isinstance(payload, dict):
                    for prop in payload.get("out_of_scope_proposals") or ():
                        if isinstance(prop, dict):
                            prop["files"] = list(proposal_paths(prop))
            self.merged = merge_batch_verdicts(
                self.body["reviewer_runs"],
                task_ids=task_ids,
                min_reject_confidence=float(self.policy.get("min_reject_confidence", 0.75)),
                allow_partial_pass=bool(self.policy.get("allow_partial_pass", True)),
                min_valid_reviewers=int(self.policy.get("min_valid_reviewers", 1)),
                expected_reviewers_by_task=expected_by_task,
                task_review_meta=self.task_review_meta or None,
                scope_lock_single_reviewer_downgrade=bool(self.policy.get("scope_lock_single_reviewer_downgrade", False)),
            )
        elif isinstance(self.body.get("merged"), dict):
            self.merged = self.body["merged"]
        else:
            raise ValidationError("provide either `reviewer_runs` or `merged` batch verdict payload")

        self.ts = time.time()
        self.auto_award = bool(self.body.get("auto_award", True))
        self.req_run_id = str(self.body.get("run_id") or "").strip()
        ip_kv_pre = self.app.db.kv_get(self.pid, "acceptance_review", "in_progress")
        self.ip_pre = ip_kv_pre[1] if (ip_kv_pre is not None and isinstance(ip_kv_pre[1], dict)) else None
        all_runs_pre = active_acceptance_runs(self.ip_pre, ts_now=self.ts, include_expired=True)
        self.active_runs_pre = active_acceptance_runs(self.ip_pre, ts_now=self.ts, include_expired=False)
        self.ip_active = bool(self.active_runs_pre)
        self.ip_run_id = str(self.ip_pre.get("run_id") or "").strip() if isinstance(self.ip_pre, dict) else ""

        receipt_kv = (
            self.app.db.kv_get(self.pid, _SETTLEMENT_RECEIPT_NS, f"run:{self.req_run_id}")
            if self.req_run_id
            else None
        )
        self.existing_receipt = (
            receipt_kv[1] if (receipt_kv is not None and isinstance(receipt_kv[1], dict)) else None
        )
        self.existing_receipt_tasks: dict[str, dict[str, Any]] = (
            dict(self.existing_receipt.get("tasks") or {})
            if isinstance(self.existing_receipt, dict) and isinstance(self.existing_receipt.get("tasks"), dict)
            else {}
        )

        self.server_snaps: dict[str, Any] = {}
        if self.req_run_id and self.req_run_id in all_runs_pre:
            self.server_snaps = dict(all_runs_pre[self.req_run_id].get("reviewed_snapshots") or {})
        elif not self.req_run_id and all_runs_pre:
            for r_entry in all_runs_pre.values():
                if isinstance(r_entry.get("reviewed_snapshots"), dict):
                    self.server_snaps.update(r_entry["reviewed_snapshots"])
        self.caller_snaps_supplied = "reviewed_snapshots" in self.body and self.body.get("reviewed_snapshots") is not None
        self.caller_snaps = (
            self.body.get("reviewed_snapshots")
            if isinstance(self.body.get("reviewed_snapshots"), dict)
            else {}
        )
        # Validate BOTH caller-supplied reviewer input snapshot and server-frozen run-start snapshot
        # so an incomplete/truncated reviewer input is NEVER masked by a later server snapshot.
        self.snaps_enforced_globally = bool(self.server_snaps or self.caller_snaps_supplied)
        self.gh_policy = resolve_github_sync_policy(self.proj.spec)
        self.request_sync = parse_strict_bool(self.body, "sync_github", False) if "sync_github" in self.body else None
        self.signoff_set = set(self.policy.get("human_signoff_items") or [])
        self.manual_tasks_set = {
            str(x).strip() for x in (self.policy.get("manual_acceptance_tasks") or ()) if str(x).strip()
        }
        self.max_rejects = int(self.policy.get("max_auto_rejects", 2))
        self.auto_lock_on_first_reject = bool(self.policy.get("auto_lock_on_first_reject", False))
        self.auto_split_on_non_blocking_max_rejects = bool(self.policy.get("auto_split_on_non_blocking_max_rejects", False))
        self.auto_converge_extra_rounds = max(0, min(2, int(self.policy.get("auto_converge_extra_rounds", 0))))
        self.settlements: dict[str, dict[str, Any]] = {}
        self.live_al_map: dict[str, dict[str, Any]] = {}
        all_tasks_list = self.app.tasks.list_tasks(self.pid)
        self.all_tasks_by_id = {t.task_id: t for t in all_tasks_list}
        self.all_tasks_by_issue: dict[int, list[Any]] = {}
        for _t in all_tasks_list:
            _inum = linked_issue_number(_t)
            if _inum is not None:
                self.all_tasks_by_issue.setdefault(_inum, []).append(_t)
        try:
            self.catalog = load_project_goal_catalog(self.proj.spec)
        except Exception as exc:
            raise VerdictUnavailable({"error": "goal_catalog_unavailable", "retryable": True, "message": str(exc)})
        if self.catalog is None and ("goal_catalog" in self.proj.spec.config or self.proj.spec.config.get("require_explicit_catalog_accept")):
            raise VerdictUnavailable({"error": "goal_catalog_unavailable", "retryable": True})
        self.catalog_nodes_by_id: dict[str, Any] = {}
        self.catalog_nodes_by_code: dict[str, Any] = {}
        if self.catalog is not None:
            self.live_al_map = compute_goal_alignment(self.catalog, all_tasks_list).get("task_alignment") or {}
            for _node in self.catalog.all_nodes():
                self.catalog_nodes_by_id[_node.node_id] = _node
                if _node.display_code:
                    self.catalog_nodes_by_code[_node.display_code] = _node

    def landed_meta(self, task):
        packet = prepare_landed_review(self.pre_cfg, task.to_dict(), pre_land_repo_path(self.proj.spec))
        return extract_task_rereview_meta(packet)

    def prepare_entries(self):
        # Pre-flight validation: compute per-task input fingerprints & enforce strict run_id / idempotency rules
        self.prepared_entries: list[dict[str, Any]] = []
        for tid, res in (self.merged.get("results") or {}).items():
            if not isinstance(res, dict):
                continue
            try:
                task = self.app.tasks.get(self.pid, tid)
            except NotFoundError:
                continue
            if self.app.auth is not None and self.principal is not None:
                if self.principal.name in self._task_authors(task):
                    raise AuthorizationError(f"task author cannot submit an independent acceptance review for {tid}")
            if tid not in self.task_review_meta:
                self.task_review_meta[tid] = self.landed_meta(task)
            meta = self.task_review_meta[tid]
            live_snap, unacc_items = review_inputs(task, completion_alignment(task, self.all_tasks_by_id, self.live_al_map))
            head_sha = live_snap["commit_sha"]
            cur_desc_sha = live_snap["description_cas_sha256"]
            cur_body_sha = live_snap["issue_body_cas_sha256"]
            cur_ac_sha = live_snap["acceptance_sha256"]
            unacc_ids = live_snap["node_ids"]
            c_snap = self.caller_snaps.get(tid) if isinstance(self.caller_snaps.get(tid), dict) else None
            s_snap = self.server_snaps.get(tid) if isinstance(self.server_snaps.get(tid), dict) else None
            review_fp = review_snapshot_fingerprint(live_snap)
            active_snaps = [x for x in (c_snap, s_snap) if x is not None]
            require_complete_snap = bool(self.snaps_enforced_globally or (self.auto_award and unacc_items))
            snap_complete = bool(active_snaps) and all(
                all(k in x for k in _REQUIRED_REVIEW_SNAPSHOT_KEYS) and isinstance(x["node_ids"], list)
                for x in active_snaps
            ) and (not self.caller_snaps_supplied or c_snap is not None) and (not self.server_snaps or s_snap is not None)
            snap_drifted = any(
                x.get(k) != live_snap[k]
                for x in active_snaps for k in _REQUIRED_REVIEW_SNAPSHOT_KEYS if k != "node_ids"
            )
            snap_drifted |= any(
                "locked_rework_version" in snap and snap["locked_rework_version"] != (task.context.get("locked_rework_version") or 0)
                for snap in active_snaps
            )
            if c_snap and "review_profile_sha256" in c_snap:
                snap_drifted |= c_snap["review_profile_sha256"] != sha256_json([meta["review_profile"], meta["review_profile_spec"]])
            snap_drifted |= meta["review_path_evidence"]["receipt_sha256"] != receipt_identity(task.to_dict())
            if c_snap and "review_paths_sha256" in c_snap:
                snap_drifted |= c_snap["review_paths_sha256"] != sha256_json(meta["review_path_evidence"])
            reviewed_ids = set(unacc_ids)
            if snap_complete:
                for x in active_snaps:
                    reviewed_ids.intersection_update(str(node_id).strip() for node_id in x["node_ids"])
            targets = frozen_targets(live_snap, active_snaps)
            changed_ids = reviewed_ids - targets.keys() if targets is not None else set()
            reviewed_ids.difference_update(changed_ids)
            stale_reason = None
            if require_complete_snap and not snap_complete:
                stale_reason = "missing_or_incomplete_review_snapshot"
            elif snap_drifted:
                stale_reason = "task_spec_or_commit_changed_during_review"
            c_snap_has_all = (
                c_snap is not None
                and all(k in c_snap for k in _REQUIRED_REVIEW_SNAPSHOT_KEYS)
                and isinstance(c_snap.get("node_ids"), list)
            )
            c_snap_fp = review_snapshot_fingerprint(c_snap) if c_snap_has_all and c_snap is not None else None
            input_fp = c_snap_fp if c_snap_fp is not None else review_fp

            res["verdict"] = str(res.get("verdict") or "needs_human").lower()
            previous_review = task.context.get("last_acceptance_review") or {}
            resume_split = not stale_reason and previous_review.get("auto_split_input") == input_fp
            if not resume_split and not isinstance(self.body.get("reviewer_runs"), list) and task.state == "awaiting_acceptance":
                check_merged_scope(
                    tid, res, meta,
                    self.policy["min_reject_confidence"], self.merged.setdefault("out_of_scope_proposals", []),
                )
            if not stale_reason and not resume_split and task.state == "awaiting_acceptance":
                verify_regression_claims(res, meta, self.proj.spec, head_sha)
            verdict = "reject" if resume_split else str(res.get("verdict") or "needs_human").lower()

            matched_receipt: dict[str, Any] | None = None
            if self.req_run_id and tid in self.existing_receipt_tasks:
                rec = self.existing_receipt_tasks[tid]
                if isinstance(rec, dict) and matches_settlement_receipt(
                    rec,
                    input_fp=input_fp,
                    has_caller_snap=(c_snap_fp is not None),
                    head_sha=head_sha,
                    cur_desc_sha=cur_desc_sha,
                    cur_body_sha=cur_body_sha,
                    cur_ac_sha=cur_ac_sha,
                    verdict=verdict,
                ):
                    matched_receipt = rec
                else:
                    raise VerdictConflict({
                        "ok": False,
                        "error": "stale_or_mismatched_run_id",
                        "message": (
                            f"run_id '{self.req_run_id}' already settled task '{tid}' with a different input fingerprint"
                        ),
                        "run_id": self.req_run_id,
                        "task_id": tid,
                    })
            self.prepared_entries.append(
                {
                    "tid": tid,
                    "res": res,
                    "task": task,
                    "verdict": verdict,
                    "head_sha": head_sha,
                    "cur_desc_sha": cur_desc_sha,
                    "cur_body_sha": cur_body_sha,
                    "cur_ac_sha": cur_ac_sha,
                    "unacc_items": unacc_items,
                    "unacc_ids": unacc_ids,
                    "reviewed_ids": reviewed_ids, "targets": targets or {}, "changed_ids": changed_ids,
                    "reviewed_fp": review_snapshot_fingerprint({**live_snap, "node_ids": sorted(reviewed_ids)}),
                    "stale_reason": stale_reason,
                    "review_fp": review_fp,
                    "input_fp": input_fp,
                    "matched_receipt": matched_receipt,
                    "resume_split": resume_split,
                }
            )

        if self.req_run_id and self.ip_active and self.req_run_id not in self.active_runs_pre:
            all_dedup_replay = bool(self.prepared_entries) and all(
                entry["matched_receipt"] is not None for entry in self.prepared_entries
            )
            if not all_dedup_replay:
                raise VerdictConflict({
                    "ok": False,
                    "error": "stale_or_mismatched_run_id",
                    "message": f"run_id '{self.req_run_id}' does not match active in_progress batch '{self.ip_run_id}'",
                    "run_id": self.req_run_id,
                    "active_run_id": self.ip_run_id,
                    "in_progress": self.ip_pre,
                })

        self.deduplicated_tids: list[str] = []
        self.new_receipt_tasks: dict[str, dict[str, Any]] = {}
        self.batch_reviews = {entry["tid"]: entry for entry in self.prepared_entries}

        self.sync_overrides = {tid: self.request_sync for tid in self.batch_reviews} if self.request_sync is not None else None

    def sibling_ready(self, sib_rec: Any, node_id: str) -> bool:
        if sib_rec.state in ("done", "cancelled"):
            return True
        if sib_rec.state != "awaiting_acceptance":
            return False
        entry = self.batch_reviews.get(sib_rec.task_id)
        if entry is not None:
            receipt = entry["matched_receipt"]
            if receipt and (receipt.get("settlement") or {}).get("action") != "passed_waiting_sibling_tasks":
                return False
            return (
                entry["verdict"] == "pass"
                and entry["task"].state == "awaiting_acceptance"
                and entry["stale_reason"] is None
                and node_id in entry["targets"] and node_id in entry["reviewed_ids"]
            )
        sib_rev = sib_rec.context.get("last_acceptance_review")
        if not isinstance(sib_rev, dict) or sib_rev.get("verdict") != "pass" or sib_rev.get("infra_retryable"):
            return False
        sib_snap, _ = review_inputs(sib_rec, completion_alignment(sib_rec, self.all_tasks_by_id, self.live_al_map))
        return (
            node_id in sib_snap["node_ids"]
            and node_id in (sib_rev.get("node_target_hashes") or {})
            and sib_rev["node_target_hashes"][node_id] == sib_snap["node_target_hashes"].get(node_id)
            and sib_rev.get("review_fingerprint") == review_snapshot_fingerprint(sib_snap)
        )

    def finish(self):
        if self.req_run_id and self.deduplicated_tids and not self.new_receipt_tasks:
            prior_summary = (
                dict(self.existing_receipt.get("summary") or {})
                if isinstance(self.existing_receipt, dict) and isinstance(self.existing_receipt.get("summary"), dict)
                else {}
            )
            prior_summary["settlements"] = self.settlements
            prior_summary["deduplicated"] = True
            return {
                "ok": True,
                "deduplicated": True,
                "run_id": self.req_run_id,
                "summary": prior_summary,
                "merged": self.merged,
            }

        auto_enqueued = auto_enqueue_acceptance_proposals(self.app,
            self.pid, list(self.merged.get("out_of_scope_proposals") or []), now=self.ts,
            reviewed_ids=tuple(entry["tid"] for entry in self.prepared_entries),
        )
        # Persist full report in compressed ContentStore, pin it against GC, and save summary in KV
        report_blob = self.app.db.cas.put_json(
            {"merged": self.merged, "settlements": self.settlements, "auto_enqueued_proposals": auto_enqueued, "applied_at": self.ts}
        )
        with self.app.db.write() as conn:
            conn.execute(
                "DELETE FROM cas_pins WHERE owner_type = 'acceptance_report' AND owner_id = ?",
                (f"{self.pid}:latest",),
            )
            conn.execute(
                "INSERT OR REPLACE INTO cas_pins(owner_type, owner_id, sha256, created_at) "
                "VALUES ('acceptance_report', ?, ?, ?)",
                (f"{self.pid}:latest", report_blob.sha256, self.ts),
            )
        try:
            with self.app.db.write() as conn:
                record_reviewer_cooldowns_from_runs(
                    self.app.db, conn, self.pid, _acceptance_cooldown_runs(self.body, self.merged), self.policy, source="acceptance", now=self.ts,
                )
        except Exception:
            logging.getLogger(__name__).warning("Could not record acceptance reviewer cooldowns for %s", self.pid, exc_info=True)
        summary_kv = {
            "applied_at": self.ts,
            "run_id": self.req_run_id or None,
            "report_cas_sha256": report_blob.sha256,
            "reviewers": self.merged.get("reviewers") or [],
            "settlements": self.settlements,
            "out_of_scope_proposals": list(self.merged.get("out_of_scope_proposals") or [])[:15],
            "auto_enqueued_proposals": auto_enqueued,
        }
        self.app.db.kv_cas_put(self.pid, "acceptance_review", "latest", summary_kv, now=self.ts)
        if self.req_run_id and self.new_receipt_tasks:
            save_settlement_receipt(self.app,
                self.pid,
                self.req_run_id,
                new_tasks=self.new_receipt_tasks,
                summary_kv=summary_kv,
                ts=self.ts,
            )
        # Incrementally trim settled tasks from matching active run via conditional CAS;
        # remove run only once all of its tasks are settled (preserving concurrent sibling runs).
        settled_set = set(self.settlements.keys())
        for _attempt in range(3):
            ip_kv = self.app.db.kv_get(self.pid, "acceptance_review", "in_progress")
            ip_cur = ip_kv[1] if (ip_kv is not None and isinstance(ip_kv[1], dict)) else None
            if ip_kv is None or not isinstance(ip_cur, dict):
                break
            live_runs = active_acceptance_runs(ip_cur, ts_now=self.ts, include_expired=False)
            all_runs = active_acceptance_runs(ip_cur, ts_now=self.ts, include_expired=True)
            if not all_runs:
                break
            next_runs = dict(live_runs)
            changed = False
            if self.req_run_id:
                target_entry = next_runs.get(self.req_run_id) or all_runs.get(self.req_run_id)
                if target_entry is not None:
                    rem_tids = [t for t in (target_entry.get("task_ids") or []) if t not in settled_set]
                    if rem_tids and self.req_run_id in next_runs:
                        updated_entry = dict(target_entry)
                        updated_entry["task_ids"] = rem_tids
                        snaps = dict(updated_entry.get("reviewed_snapshots") or {})
                        for stid in settled_set:
                            snaps.pop(stid, None)
                        updated_entry["reviewed_snapshots"] = snaps
                        updated_entry["updated_at"] = self.ts
                        next_runs[self.req_run_id] = updated_entry
                    else:
                        next_runs.pop(self.req_run_id, None)
                    changed = True
            else:
                for rid_k, entry in list(next_runs.items()):
                    entry_tids = list(entry.get("task_ids") or [])
                    if not entry_tids or bool(set(entry_tids) & settled_set):
                        rem_tids = [t for t in entry_tids if t not in settled_set]
                        if rem_tids:
                            updated_entry = dict(entry)
                            updated_entry["task_ids"] = rem_tids
                            updated_entry["updated_at"] = self.ts
                            next_runs[rid_k] = updated_entry
                        else:
                            next_runs.pop(rid_k, None)
                        changed = True
            if not changed:
                break
            next_ip = synthesize_in_progress_kv(
                next_runs,
                idle_run_id=self.req_run_id or str(ip_cur.get("run_id") or ""),
                ts=self.ts,
            )
            try:
                self.app.db.kv_cas_put(
                    self.pid,
                    "acceptance_review",
                    "in_progress",
                    next_ip,
                    expected_version=ip_kv[0],
                    now=self.ts,
                )
                break
            except ConflictError:
                continue
        if self.settlements:
            record_patrol_event(self.app, self.pid, reason="acceptance_verdict")
        return {
            "ok": True,
            "deduplicated": False,
            "run_id": self.req_run_id or None,
            "summary": summary_kv,
            "merged": self.merged,
        }
