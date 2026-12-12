"""Goal catalog reconciliation/award and multi-model acceptance batch review router mixin."""

from __future__ import annotations
from dcp.pipeline.review_policy import (
    PreLandCI,
    check_exempt_label_paths_warning,
    pre_land_config,
    pre_land_repo_path,
    resolve_landed_review_profile as _resolve_landed_review_profile,
    resolve_pre_land_review_profile,
)
from dcp.server.services import (
    acceptance_service,
    acceptance_snapshots,
    acceptance_verdicts,
    task_workflow,
    verdict_support,
)
from dcp.server.services.acceptance_service import (
    CANDIDATE_FIELDS,
    _delete_pre_land_refs,
    _execution_deadline,
    _matches_claim_generation,
    _pre_land_fingerprint,
    _project_reviewers,
    _stale_pending_reason,
    _worker_project_config,
    active_reviewer_cooldowns,
    expire_pre_land_job,
    expire_pre_land_leases,
    fail_pre_land_job,
    record_reviewer_cooldowns_from_runs,
)

from ...core.acceptance_runs import (
    active_acceptance_runs, active_child_ids, completion_alignment, review_queue_packet, reviewing_task_ids,
)

import logging
import re
import secrets
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any

from ...core import AuthorizationError, ConflictError, NotFoundError, UnavailableError, ValidationError
from ...core.policy import delivery_mode_for
from ...core.review_policy import (
    candidate_reviewer_config,
    review_post_land_cfg,
    _ROUTING_FIELDS,
    _seconds,
    resolve_review_profile_and_spec,
)
from ...core.db import PRE_LAND_ATTEMPT, PRE_LAND_QUEUE
from ...core.schema import check_sha256, check_text, sha256_json
from ...core.tasks import review_snapshot_fingerprint
from ...executors import acceptance_batch_policy, evaluate_batch_trigger
from ...executors.acceptance_reviewer import (
    blocking_finding_reason,
    extract_task_rereview_meta,
    resolve_reviewer_profiles,
    reviewer_policy_with_cooldowns,
    select_fixed_reviewers,
    validate_candidate_pass,
)
from ...pipeline import (
    award_catalog_nodes_commit,
    compute_goal_alignment,
    load_project_goal_catalog,
    reconcile_goal_alignment,
    sync_task_completion_best_effort,
)
from ...pipeline.github_policy import resolve_github_sync_policy
from ...pipeline.goal_calibration import calibrate_confirmed_tasks, confirm_project_calibration, preview_project_calibration
from ...pipeline.merge import _resolve_repo_target_head
from .base import HttpResponse
from ..services.acceptance_snapshots import review_inputs



def resolve_landed_review_profile(cfg, packet, workdir=None):
    return _resolve_landed_review_profile(cfg, packet, workdir)


class AcceptanceRouterMixin:
    """Handlers for goal-catalog reconcile/award and acceptance batch-status/run-state/apply-verdicts."""

    db: Any
    github: Any
    plugins: Any
    projects: Any
    tasks: Any


    _candidate_review_report = acceptance_service.candidate_review_report
    _settle_late_pre_land_reject = acceptance_service.settle_late_pre_land_reject
    _notify_pre_land_reject = acceptance_service.notify_pre_land_reject
    _check_pre_land_infra_risk = acceptance_service.check_pre_land_infra_risk

    def _pre_land_status_dict(
        self,
        pid: str,
        *,
        limit: int = 50,
        offset: int = 0,
        include_queue: bool = True,
        window_hours: float = 2.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        cfg = pre_land_config(self.projects.get(pid).spec)
        cutoff = (time.time() if now is None else now) - window_hours * 3600.0
        with self.db.read() as conn:
            conn.execute("BEGIN")  # Observe queue completion and its report in the same snapshot.
            scope = "FROM pre_land_records WHERE project_id=? AND visible_review"
            counts: dict[str, int] = {}
            blocked = 0
            for verdict, count, would_block in conn.execute(
                f"SELECT status,count(*),sum(would_block) {scope} GROUP BY status", (pid,),
            ):
                counts[verdict] = count
                blocked += would_block
            durations = f"{scope} AND elapsed_s IS NOT NULL"
            size = conn.execute(f"SELECT count(*) {durations}", (pid,)).fetchone()[0]

            def percentile(fraction):
                if not size:
                    return None
                pos = fraction * (size - 1)
                lo = int(pos)
                values = conn.execute(
                    f"SELECT elapsed_s {durations} ORDER BY elapsed_s LIMIT 2 OFFSET ?", (pid, lo),
                ).fetchall()
                return values[0][0] + (pos - lo) * (values[-1][0] - values[0][0])

            def unpack_report(row):
                value = self.db.unpack_json(row["value_inline"], row["value_cas_sha256"])
                return value["report"] if row["namespace"] == PRE_LAND_ATTEMPT else value

            page = {
                (row["namespace"], row["key"]): unpack_report(row)
                for row in conn.execute(
                    f"SELECT namespace,key,value_inline,value_cas_sha256 {scope} "
                    "ORDER BY created_at DESC, namespace, key LIMIT ? OFFSET ?", (pid, limit, offset),
                )
            }
            recent_counts: Counter[str] = Counter()
            rejects: Counter[str] = Counter()
            elapsed = []
            timeouts = 0
            for row in conn.execute(
                f"SELECT namespace,key,value_inline,value_cas_sha256,elapsed_s {scope} AND created_at >= ?",
                (pid, cutoff),
            ):
                report = page.get((row["namespace"], row["key"])) or unpack_report(row)
                verdict = report["verdict"]
                recent_counts[verdict] += 1
                if verdict == "reject" and report.get("task_id"):
                    rejects[report["task_id"]] += 1
                if report.get("infra_reason") == "timeout":
                    timeouts += 1
                if row["elapsed_s"] is not None:
                    elapsed.append(row["elapsed_s"])
            total = sum(recent_counts.values())
            queue_scope = "FROM pre_land_records WHERE project_id=? AND namespace=?"
            queue_counts = dict.fromkeys(("pending", "claimed", "completed", "failed"), 0)
            queue_counts.update(conn.execute(
                f"SELECT status,count(*) {queue_scope} GROUP BY status", (pid, PRE_LAND_QUEUE),
            ))
            result: dict[str, Any] = {
                "project_id": pid, "mode": cfg.get("mode", "off"), "executor": cfg.get("executor", "local"),
                "summary": {"total_reviews": sum(counts.values()), "verdict_counts": counts,
                            "would_block_count": blocked, "p50_elapsed_s": percentile(.50),
                            "p95_elapsed_s": percentile(.95)},
                "recent_window": {
                    "window_hours": float(window_hours), "since": cutoff, "total_reviews": total,
                    "verdict_counts": dict(recent_counts), "timeout_count": timeouts,
                    "timeout_rate": round(timeouts / total, 4) if total else None,
                    "p50_elapsed_s": median(elapsed) if elapsed else None,
                    "multi_reject_tasks": [
                        {"task_id": tid, "rejects": n}
                        for tid, n in sorted(rejects.items(), key=lambda item: (-item[1], item[0])) if n >= 2
                    ],
                },
                "queue_counts": queue_counts, "reviews": list(page.values()),
                "active_cooldowns": active_reviewer_cooldowns(self.db, pid, conn=conn),
            }
            if include_queue:
                result["queue"] = []
                for row in conn.execute(
                    f"SELECT value_inline,value_cas_sha256 {queue_scope} "
                    "ORDER BY created_at DESC, key LIMIT ? OFFSET ?", (pid, PRE_LAND_QUEUE, limit, offset),
                ):
                    job = self.db.unpack_json(*row)
                    result["queue"].append({
                        k: v for k, v in job.items() if k not in ("claim_token", "request_sha", "report")
                    })
        return result

    def _handle_pre_land_status(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        limit = min(200, max(1, int(query.get("limit", 50))))
        offset = min(sys.maxsize, max(0, int(query.get("offset", 0))))
        include = query.get("include_queue", "true")
        if include not in ("true", "false"):
            raise ValidationError("include_queue must be true or false")
        try:
            window_hours = float(query.get("window_hours", 2.0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("window_hours must be a positive number up to 720") from exc
        if not 0 < window_hours <= 720:
            raise ValidationError("window_hours must be a positive number up to 720")
        return HttpResponse(
            200,
            self._pre_land_status_dict(pid, limit=limit, offset=offset, include_queue=(include == "true"),
                                       window_hours=window_hours),
        )

    def _handle_pre_land_claim(self, params, raw_body, headers, query):
        pid = params["pid"]
        principal = self._authenticate(headers, "acceptance:review", pid)
        spec = self.projects.get(pid).spec
        cfg = pre_land_config(spec)
        body = self._parse_json(raw_body)
        owner = check_text(body.get("worker_id"), "worker_id")
        lease = _seconds(body.get("lease_seconds", 600), "lease_seconds", maximum=3600)
        attempts = body.get("max_attempts", cfg["max_claim_attempts"])
        if type(attempts) is not int or not 1 <= attempts <= 20:
            raise ValidationError("max_attempts must be an integer in [1, 20]")
        with self.db.write() as conn:
            now = time.time()
            def complete_from_cache(candidate):
                fp = candidate["fingerprint"]
                report = self.db.reusable_pre_land_report(conn, pid, fp, now)
                if not report:
                    return False
                candidate.update(status="completed", verdict=report["verdict"], completed_at=now, updated_at=now)
                self.db.after_commit(lambda: _delete_pre_land_refs(spec, candidate))
                self.db.kv_cas_put_in_tx(conn, pid, PRE_LAND_QUEUE, fp, candidate)
                return True

            expire_pre_land_leases(self.db, conn, spec, cfg, now)

            job = None
            while True:
                row = conn.execute(
                    "SELECT value_inline,value_cas_sha256,created_at FROM pre_land_records "
                    "WHERE project_id=? AND namespace=? AND status='pending' AND "
                    "(? IS NULL OR NOT EXISTS (SELECT 1 FROM json_each(authors_json) WHERE value=?)) "
                    "ORDER BY gated DESC, created_at, key LIMIT 1",
                    (pid, PRE_LAND_QUEUE, principal.name if self.auth else None, principal.name),
                ).fetchone()
                if not row:
                    break
                candidate = self.db.unpack_json(row["value_inline"], row["value_cas_sha256"])
                now = time.time()
                if expire_pre_land_job(self.db, conn, spec, candidate, cfg, now) or complete_from_cache(candidate):
                    continue
                reason = _stale_pending_reason(conn, pid, candidate, row["created_at"])
                if candidate.get("attempts", 0) - candidate.get("prior_attempts", 0) >= attempts:
                    reason = "lease_expired"
                if reason:
                    fail_pre_land_job(self.db, conn, spec, candidate, reason, now)
                    continue
                job = candidate
                break
            if job:
                attempt_id = job.setdefault("attempt_id", secrets.token_hex(16))
                # Validate the same route even if a cooldown expires or is cleared during the lease.
                active = active_reviewer_cooldowns(self.db, pid, conn=conn, now=now)
                job["cooldown_profiles"] = sorted(active)
                exec_deadline = min(now + cfg.get("timeout_seconds", 300), job.get("exec_deadline", float("inf")))
                job.update(status="claimed", claimed_by=owner, claimed_principal=principal.name,
                           claim_token=f"plr-{attempt_id}-{secrets.token_hex(16)}",
                           claimed_at=now, exec_deadline=exec_deadline, lease_until=min(now + lease, exec_deadline),
                           claim_generation=int(job.get("claim_generation") or 0) + 1,
                           max_claim_attempts=min(job.get("max_claim_attempts", cfg.get("max_claim_attempts", 2)), attempts),
                           attempts=int(job.get("attempts") or 0) + 1, updated_at=now)
                self.db.kv_cas_put_in_tx(conn, pid, PRE_LAND_QUEUE, job["fingerprint"], job)
                packet = self.db.cas.get_json(job["task_packet_cas_sha256"])
                worker_cfg = cfg
                if "routing_policy" in job:
                    worker_cfg = {**{k: v for k, v in cfg.items() if k not in _ROUTING_FIELDS}, **job["routing_policy"]}
                config = _worker_project_config(spec, worker_cfg, cooldown_profiles=tuple(active),
                                                review_profile=job.get("review_profile"))
        if not job:
            return HttpResponse(200, {"claimed": False, "job": None})
        remaining = max(0.0, job["exec_deadline"] - time.time())
        return HttpResponse(200, {"claimed": True, "job": job, "task_packet": packet,
                                  "project_config": config, "remaining_exec_seconds": remaining})

    def _pre_land_live_base(self, spec, job, heads):
        branch = job.get("target_branch")
        if not branch:
            return None
        pr_number = None
        if delivery_mode_for(spec.provider, spec.config) == "github_pr":
            if not job.get("operation_id"):
                return None
            try:
                op = self.ops.get(spec.project_id, job["operation_id"])
            except NotFoundError:
                return None
            if op.state == "running":
                return None
            pr_number = op.payload.get("pr_number")
        key = (branch, pr_number)
        if key not in heads:
            if pr_number is not None:
                # A GitHub delivery pins the PR base, which may be ahead of the local mirror.
                try:
                    pr = self.github.fetch_pr_snapshot(spec, pr_number)
                    heads[key] = pr.base_sha if pr.base_branch == branch else None
                except (UnavailableError, ValidationError):
                    heads[key] = None
            else:
                repo = pre_land_repo_path(spec)
                _, heads[key] = _resolve_repo_target_head([Path(repo)] if repo else [], branch)
        return heads[key]

    def _handle_pre_land_purge_stale(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "acceptance:review", pid)
        include_base = self._parse_strict_bool(self._parse_json(raw_body), "include_stale_base", False)
        spec = self.projects.get(pid).spec
        pending = (
            "SELECT key,version,created_at,value_inline,value_cas_sha256 FROM pre_land_records "
            "WHERE project_id=? AND namespace=? AND status='pending' ORDER BY created_at,key"
        )
        stale_bases = set()
        if include_base:
            with self.db.read() as conn:
                rows = conn.execute(pending, (pid, PRE_LAND_QUEUE)).fetchall()
            heads = {}
            for row in rows:
                job = self.db.unpack_json(row["value_inline"], row["value_cas_sha256"])
                head = self._pre_land_live_base(spec, job, heads)
                if head and job.get("authoritative_base_sha") and head != job["authoritative_base_sha"]:
                    stale_bases.add((row["key"], row["version"]))
        reasons = {}
        with self.db.write() as conn:
            now = time.time()
            if stale_bases and self.projects.get(pid, conn=conn).spec != spec:
                stale_bases.clear()
            for row in conn.execute(pending, (pid, PRE_LAND_QUEUE)).fetchall():
                job = self.db.unpack_json(row["value_inline"], row["value_cas_sha256"])
                reason = _stale_pending_reason(conn, pid, job, row["created_at"],
                                               stale_base=(row["key"], row["version"]) in stale_bases)
                if reason:
                    fail_pre_land_job(self.db, conn, spec, job, reason, now)
                    reasons[row["key"]] = reason
        return HttpResponse(200, {"purged": len(reasons), "purged_fingerprints": list(reasons), "reasons": reasons})

    def _pre_land_claimed_job(self, conn, key, body, principal, now, *, allow_completed=False):
        entry = self.db.kv_get_in_tx(conn, *key)
        if not entry:
            raise NotFoundError("pre-land review job not found")
        job = entry[1]
        if principal.name != job.get("claimed_principal"):
            raise ConflictError("pre-land review lease principal mismatch")
        if (check_text(body.get("worker_id"), "worker_id") != job.get("claimed_by")
                or not job.get("claim_token") or body.get("claim_token") != job["claim_token"]):
            raise ConflictError("pre-land review claim changed")
        if not _matches_claim_generation(job, body):
            raise ConflictError("pre-land review claim generation changed")
        if allow_completed and job["status"] == "completed":
            return job
        if job["status"] == "claimed" and "exec_deadline" not in job:
            cfg = pre_land_config(self.projects.get(key[0], conn=conn).spec)
            job["exec_deadline"] = _execution_deadline(job, cfg)
        if job["status"] != "claimed" or min(job["lease_until"], job["exec_deadline"]) <= now:
            raise ConflictError("pre-land review lease expired or inactive")
        return job

    def _handle_pre_land_heartbeat(self, params, raw_body, headers, query):
        pid, fp = params["pid"], params["fp"]
        principal = self._authenticate(headers, "acceptance:review", pid)
        key = (pid, PRE_LAND_QUEUE, check_sha256(fp, "fingerprint"))
        body = self._parse_json(raw_body)
        lease = _seconds(body.get("lease_seconds", 600), "lease_seconds", maximum=3600)
        with self.db.write() as conn:
            now = time.time()
            job = self._pre_land_claimed_job(conn, key, body, principal, now)
            job.update(lease_until=min(now + lease, job["exec_deadline"]), updated_at=now)
            self.db.kv_cas_put_in_tx(conn, *key, job)
        return HttpResponse(200, {"ok": True, "fingerprint": fp, "lease_until": job["lease_until"]})

    def _handle_pre_land_report(self, params, raw_body, headers, query):
        pid, fp = params["pid"], params["fp"]
        principal = self._authenticate(headers, "acceptance:review", pid)
        key = (pid, PRE_LAND_QUEUE, check_sha256(fp, "fingerprint"))
        body = self._parse_json(raw_body)
        review = body.get("review")
        if not isinstance(review, dict) or review.get("verdict") not in ("pass", "reject", "needs_human", "uncertain", "error"):
            raise ValidationError("invalid review verdict")
        for field in ("findings", "infra_errors"):
            entries = review.get(field) or []
            if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
                raise ValidationError(f"review.{field} must be a list of objects")
        elapsed = _seconds(body.get("elapsed_s", 0), "elapsed_s", allow_zero=True)
        spec = self.projects.get(pid).spec
        report = None
        notify_task = None
        request_sha = sha256_json(review)
        token = check_text(body.get("claim_token"), "claim_token")
        token_parts = token.split("-", 2)
        while True:
            with self.db.write() as conn:
                now = time.time()
                # A retry may arrive after the next delivery already replaced the queue entry.
                if len(token_parts) == 3 and token_parts[0] == "plr":
                    receipt = self.db.kv_get_in_tx(conn, pid, PRE_LAND_ATTEMPT, token_parts[1])
                    if receipt:
                        saved = receipt[1]
                        if (saved["report"]["fingerprint"] != fp or saved.get("claim_token") != token
                                or not _matches_claim_generation(saved, body)
                                or saved.get("claimed_principal") != principal.name or saved["request_sha"] != request_sha
                                or saved["report"]["worker_id"] != body.get("worker_id")):
                            raise ConflictError("pre-land review attempt receipt mismatch")
                        return HttpResponse(200, {"accepted": True, "idempotent": True, "report": saved["report"]})
                job = self._pre_land_claimed_job(conn, key, body, principal, now, allow_completed=True)
                if job["status"] == "completed":
                    if job.get("request_sha") != request_sha:
                        raise ConflictError("pre-land review already completed with a different report")
                    existing = job["report"]
                    return HttpResponse(200, {"accepted": True, "idempotent": True, "report": existing})
                if report and report["mode"] == job["mode"]:
                    record_reviewer_cooldowns_from_runs(
                        self.db, conn, pid, review.get("reviewer_runs") or [], acceptance_batch_policy(spec.config),
                        source="pre_land", now=now,
                    )
                    if report["verdict"] in ("pass", "reject"):
                        self.db.pin_cas(conn, "pre_land_review", fp, [report["cas_sha256"]])
                        self.db.kv_cas_put_in_tx(conn, pid, "pre_land_review", fp, report)
                    else:
                        attempt_id = job["attempt_id"]
                        self.db.pin_cas(conn, PRE_LAND_ATTEMPT, attempt_id, [report["cas_sha256"]])
                        self.db.kv_cas_put_in_tx(conn, pid, PRE_LAND_ATTEMPT, attempt_id, {
                            "report": report, "request_sha": request_sha, "claim_token": token,
                            "claimed_principal": principal.name, "claim_generation": job.get("claim_generation"),
                        })
                    if job["mode"] == "gated" and report["verdict"] == "reject":
                        spec = self.projects.get(pid, conn=conn).spec
                        notify_task = self._settle_late_pre_land_reject(conn, spec, job, report, now)
                    job.update(report=report, request_sha=request_sha)
                    self.db.after_commit(lambda: _delete_pre_land_refs(spec, job))
                    job.update(status="completed", updated_at=now, completed_at=now, verdict=report["verdict"])
                    self.db.kv_cas_put_in_tx(conn, *key, job)
                    break
            # Store cold evidence outside the writer, then fence publication against
            # lease expiry, another report, or a concurrent upgrade to gated mode.
            packet = None
            scoped_reject = review["verdict"] == "reject" and job.get("review_profile_spec") is not None
            if review["verdict"] in ("pass", "reject") or (self.auth is not None and "authors" not in job):
                packet = self.db.cas.get_json(job["task_packet_cas_sha256"])
            if self.auth is not None:
                authors = list(job.get("authors", []))
                if packet:
                    ctx = packet.get("context") or {}
                    authors.extend([packet.get("owner_thread"), ctx.get("last_owner_thread"), ctx.get("author_principal")])
                if "authors" not in job and job.get("operation_id"):
                    authors.append(self.ops.get(pid, job["operation_id"]).authority.get("principal"))
                if principal.name in authors:
                    raise AuthorizationError("candidate author cannot submit an independent review")
            if scoped_reject:
                meta = extract_task_rereview_meta(packet)
                threshold = acceptance_batch_policy(spec.config)["min_reject_confidence"]
                if not any(blocking_finding_reason(f, meta, threshold, review.get("locked_finding_statuses"))
                           for f in review.get("findings") or ()):
                    raise ValidationError("scoped candidate rejection requires an eligible grounded finding")
            if review["verdict"] == "pass":
                if (job.get("review_policy_sha256") is not None
                        and job["review_policy_sha256"] != sha256_json(review_post_land_cfg(candidate_reviewer_config(spec.config)))):
                    raise ConflictError("candidate review policy changed")
                review = validate_candidate_pass(
                    review, packet, spec.config, cooldown_profiles=job.get("cooldown_profiles", ()),
                )
            report = self._candidate_review_report(
                spec, job, review, packet=packet, fingerprint=fp, mode=job["mode"], executor="remote_pull",
                high_risk=job["high_risk"], worker_id=body["worker_id"], reviewer_principal=principal.name, elapsed_s=elapsed,
            )
            self._check_pre_land_infra_risk(spec, report)
        if notify_task is not None:
            self._notify_pre_land_reject(spec, notify_task)
        return HttpResponse(200, {"accepted": True, "report": report})

    _snapshot_fingerprint = staticmethod(review_snapshot_fingerprint)

    _proposal_dedup_key = staticmethod(verdict_support.proposal_dedup_key)
    _auto_enqueue_acceptance_proposals = verdict_support.auto_enqueue_acceptance_proposals
    _synthesize_in_progress_kv = staticmethod(verdict_support.synthesize_in_progress_kv)

    @staticmethod
    def _resolve_acceptance_head_sha(
        spec: Any,
        awaiting_tasks: list[dict[str, Any]],
        probe_task_ids: tuple[str, ...],
    ) -> str:
        """Resolve authoritative head SHA from project repo HEAD or freshest awaiting task commit."""
        cfg = spec.config if isinstance(spec.config, dict) else {}
        branch = str(getattr(spec, "default_branch", "") or "main").strip() or "main"
        for section in ("verify", "merge", "goal_catalog"):
            sec_cfg = cfg.get(section)
            raw_repo = sec_cfg.get("repo_path") if isinstance(sec_cfg, dict) else None
            if not raw_repo:
                continue
            repo = Path(str(raw_repo))
            if not repo.is_dir():
                continue
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{branch}"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except Exception:
                continue
        by_id = {str(t.get("task_id") or ""): t for t in awaiting_tasks}
        seen: set[str] = set()
        ordered: list[dict[str, Any]] = []
        for tid in probe_task_ids:
            if tid in by_id and tid not in seen:
                seen.add(tid)
                ordered.append(by_id[tid])
        for t in awaiting_tasks:
            tid = str(t.get("task_id") or "")
            if tid not in seen:
                seen.add(tid)
                ordered.append(t)
        for t in ordered:
            ctx = t.get("context") if isinstance(t.get("context"), dict) else {}
            comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
            independent = comp.get("independent_review") if isinstance(comp.get("independent_review"), dict) else {}
            commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
            sha = str(
                comp.get("commit_sha")
                or independent.get("commit_sha")
                or (commits[0].get("commit_sha") if commits else "")
                or ""
            ).strip()
            if sha:
                return sha
        return ""

    def _acceptance_status_dict(
        self,
        pid: str,
        task_records: list[Any] | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        proj = self.projects.get(pid)
        policy = acceptance_batch_policy(proj.spec.config)
        # Batch clients need the original declarations to resolve their local harnesses.
        post_land = review_post_land_cfg(proj.spec.config)
        policy["reviewers"] = _project_reviewers(post_land)
        policy["max_awaiting_backpressure"] = post_land.get("max_awaiting_backpressure")
        records = task_records if task_records is not None else self.tasks.list_tasks(pid)
        awaiting = [t.to_dict() for t in records if t.state == "awaiting_acceptance"]
        if any(t["context"].get("consolidated_children") for t in awaiting):
            catalog = load_project_goal_catalog(proj.spec)
            if catalog is not None:
                by_id = {t.task_id: t for t in records}
                alignments = compute_goal_alignment(catalog, records)["task_alignment"]
                for packet in awaiting:
                    if packet["context"].get("consolidated_children"):
                        task = by_id[packet["task_id"]]
                        packet["context"] = {
                            **task.context, "goal_alignment": self._completion_alignment(task, by_id, alignments),
                        }
        awaiting_id_set = {str(t["task_id"]) for t in awaiting}
        ts_now = time.time() if now is None else now
        ip_kv = self.db.kv_get(pid, "acceptance_review", "in_progress")
        ip_raw = ip_kv[1] if (ip_kv is not None and isinstance(ip_kv[1], dict)) else None
        in_progress_info: dict[str, Any] | None = None
        active_ip_ids: list[str] = []
        all_runs = active_acceptance_runs(ip_raw, ts_now=ts_now, include_expired=True)
        if all_runs:
            live_runs_view: list[dict[str, Any]] = []
            non_stale_tids: list[str] = []
            all_live_tids: list[str] = []
            all_reported_tids: list[str] = []
            merged_routing: dict[str, Any] = {}
            for r in sorted(all_runs.values(), key=lambda x: (float(x.get("started_at") or 0.0), str(x.get("run_id") or ""))):
                raw_tids = list(r.get("task_ids") or [])
                live_tids = [tid for tid in raw_tids if tid in awaiting_id_set]
                if not live_tids:
                    continue
                started_at = float(r.get("started_at") or 0.0)
                expires_at = float(r.get("expires_at") or 0.0)
                stale = bool(expires_at and ts_now > expires_at)
                elapsed_sec = max(0.0, ts_now - started_at) if started_at > 0 else 0.0
                live_runs_view.append(
                    {
                        "run_id": str(r.get("run_id") or ""),
                        "task_ids": live_tids,
                        "reported_task_ids": raw_tids,
                        "runner": str(r.get("runner") or ""),
                        "started_at": started_at,
                        "expires_at": expires_at,
                        "elapsed_sec": round(elapsed_sec, 1),
                        "stale": stale,
                    }
                )
                for tid in live_tids:
                    if tid not in all_live_tids:
                        all_live_tids.append(tid)
                    if not stale and tid not in non_stale_tids:
                        non_stale_tids.append(tid)
                for tid in raw_tids:
                    if tid not in all_reported_tids:
                        all_reported_tids.append(tid)
                if isinstance(r.get("routing"), dict):
                    merged_routing.update(r["routing"])
            if live_runs_view:
                active_views = [v for v in live_runs_view if not v["stale"]]
                primary_v = active_views[0] if active_views else live_runs_view[0]
                in_progress_info = {
                    "status": "running",
                    "run_id": primary_v["run_id"],
                    "task_ids": non_stale_tids if active_views else all_live_tids,
                    "reported_task_ids": all_reported_tids,
                    "routing": merged_routing,
                    "runner": primary_v["runner"],
                    "started_at": min(v["started_at"] for v in (active_views or live_runs_view)),
                    "expires_at": max(v["expires_at"] for v in (active_views or live_runs_view)),
                    "elapsed_sec": primary_v["elapsed_sec"],
                    "stale": not bool(active_views),
                    "active_runs": live_runs_view,
                }
                active_ip_ids = non_stale_tids
        pre_cfg = pre_land_config(proj.spec)
        for packet in awaiting:
            packet["review_profile"], _ = resolve_landed_review_profile(pre_cfg, packet, pre_land_repo_path(proj.spec))
        downstream = {}
        for task in records:
            for dep in task.depends_on:
                if dep in awaiting_id_set and len(downstream.setdefault(dep, [])) < 5:
                    downstream[dep].append({"task_id": task.task_id, "state": task.state, "title": task.title})
        trigger = evaluate_batch_trigger(
            [review_queue_packet(packet) for packet in awaiting],
            batch_size=policy["batch_size"],
            max_wait_hours=policy["max_wait_hours"],
            rework_max_wait_hours=policy.get("rework_max_wait_hours"),
            manual_task_ids=policy.get("manual_acceptance_tasks") or (),
            in_progress_task_ids=active_ip_ids,
            now=ts_now,
        )
        requests = self.db.kv_get(pid, "acceptance_review", "requested")
        if requests:
            explicitly_requested = {t["task_id"] for t in awaiting if requests[1].get(t["task_id"]) == t["updated_at"]}
            if explicitly_requested:
                with self.db.read() as conn:
                    explicitly_requested.difference_update(reviewing_task_ids(self.db, conn, pid, ts_now))
            eligible = trigger["task_ids"]
            if explicitly_requested.intersection(eligible):
                trigger.update(should_trigger=True, reason="操作员请求验收",
                               task_ids=sorted(eligible, key=lambda tid: tid not in explicitly_requested))
        if not policy["enabled"]:
            trigger.update(should_trigger=False, reason="review.post_land.enabled is false")
        mechanical_checks: list[dict[str, Any]] = []
        mechanical_checks_error: str | None = None
        plugin = None
        if self.plugins is not None:
            try:
                plugin = self.plugins.get(proj.spec.adapter)
            except NotFoundError:
                plugin = None
        if plugin is not None and plugin.acceptance is not None:
            build_checks = getattr(plugin.acceptance, "build_mechanical_checks", None)
            if callable(build_checks):
                probe_task_ids = tuple(
                    str(tid).strip() for tid in (trigger.get("task_ids") or ()) if str(tid).strip()
                )
                if not probe_task_ids and awaiting:
                    probe_task_ids = tuple(
                        str(t.get("task_id") or "").strip()
                        for t in awaiting
                        if str(t.get("task_id") or "").strip()
                    )
                head_sha = self._resolve_acceptance_head_sha(proj.spec, awaiting, probe_task_ids)
                try:
                    raw_checks = build_checks(
                        proj.spec,
                        task_ids=probe_task_ids,
                        head_sha=head_sha,
                    )
                    if not isinstance(raw_checks, list) or any(not isinstance(item, dict) for item in raw_checks):
                        raise TypeError("build_mechanical_checks must return a list of dicts")
                    mechanical_checks = [dict(item) for item in raw_checks]
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "AcceptanceVerifier.build_mechanical_checks failed for project=%s adapter=%s: %s",
                        pid,
                        proj.spec.adapter,
                        exc,
                        exc_info=True,
                    )
                    mechanical_checks = []
                    mechanical_checks_error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                    # Fail-closed: prevent auto-triggering batch review when mechanical checks cannot be constructed.
                    trigger = dict(trigger)
                    trigger["should_trigger"] = False
                    trigger["mechanical_checks_error"] = mechanical_checks_error
                    trigger["reason"] = f"机械检查探针构造失败（fail-closed）：{mechanical_checks_error}"
        kv = self.db.kv_get(pid, "acceptance_review", "latest")
        last_report = kv[1] if (kv is not None and isinstance(kv[1], dict)) else None
        cooldowns = active_reviewer_cooldowns(self.db, pid, now=ts_now)
        if cooldowns:
            # Auto-routed batch workers consume `cooldown_profiles` via `select_reviewers_for_task`
            # (skipping cooled-down models when alternatives exist, while still allowing strict-quorum
            # checkpoint recovery when no non-cooling standby exists).
            if policy["auto_route_by_author"]:
                cooling = sorted(set(cooldowns) - set(policy["disabled_reviewers"]))
                policy = {**policy, "cooldown_profiles": cooling}
            else:
                policy = reviewer_policy_with_cooldowns(policy, cooldowns)
                if set(policy["default_reviewers"]) & set(policy["cooldown_profiles"]):
                    fixed = select_fixed_reviewers(policy, resolve_reviewer_profiles(proj.spec.config))
                    policy["default_reviewers"] = [p.profile_id for p in fixed]
                    if not fixed:
                        # The batch worker otherwise picks an arbitrary standby when the fixed quorum is unavailable.
                        policy["disabled_reviewers"] = sorted(policy["profiles"])
        return {
            "review": {"post_land": policy, "pre_land": {k: pre_cfg[k] for k in _ROUTING_FIELDS if k in pre_cfg}},
            "active_cooldowns": cooldowns,
            "downstream_tasks": downstream,
            "trigger": trigger,
            "in_progress": in_progress_info,
            "last_report": last_report,
            "mechanical_checks": mechanical_checks,
            "mechanical_checks_error": mechanical_checks_error,
        }

    def _handle_acceptance_status(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)  # type: ignore[attr-defined]
        return HttpResponse(200, self._acceptance_status_dict(pid))

    _active_child_ids = staticmethod(active_child_ids)
    _completion_alignment = staticmethod(completion_alignment)

    _live_completion_alignment = task_workflow.live_completion_alignment


    _review_inputs = staticmethod(review_inputs)

    def _capture_review_snapshots(self, pid: str, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Capture authoritative server-side task + catalog snapshots at acceptance review start."""
        proj = self.projects.get(pid)
        all_tasks = self.tasks.list_tasks(pid)
        by_id = {t.task_id: t for t in all_tasks}
        catalog = load_project_goal_catalog(proj.spec)
        live_al_map = (
            compute_goal_alignment(catalog, all_tasks).get("task_alignment") or {}
            if catalog is not None
            else {}
        )
        out: dict[str, dict[str, Any]] = {}
        for tid in task_ids:
            t = by_id.get(tid)
            if t is None:
                continue
            snap, _ = self._review_inputs(t, self._completion_alignment(t, by_id, live_al_map))
            out[tid] = {
                **snap, "catalog_commit": catalog.source_commit if catalog is not None else None,
                "locked_rework_version": t.context.get("locked_rework_version") or 0,
            }
        return out

    def _handle_ui_request_acceptance(self, params, raw_body, headers, query):
        pid, tid = params["pid"], params["tid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        expected = self._parse_json(raw_body).get("expected_updated_at")
        status = self._acceptance_status_dict(pid)
        if (not status["review"]["post_land"]["enabled"] or status["trigger"].get("mechanical_checks_error")
                or tid not in status["trigger"]["task_ids"]):
            raise ConflictError("任务已离开可验收队列")
        with self.db.write() as conn:
            awaiting = dict(conn.execute("SELECT task_id,updated_at FROM tasks WHERE project_id=? AND state='awaiting_acceptance'",
                                         (pid,)))
            if tid not in awaiting or awaiting[tid] != expected or tid in reviewing_task_ids(self.db, conn, pid, time.time()):
                raise ConflictError("任务已更新，请刷新看板")
            prior = self.db.kv_get_in_tx(conn, pid, "acceptance_review", "requested")
            pending = {k: v for k, v in (prior[1] if prior else {}).items() if awaiting.get(k) == v}
            pending[tid] = expected
            self.db.kv_cas_put_in_tx(conn, pid, "acceptance_review", "requested", pending)
        return HttpResponse(200, {"requested": True, "task_id": tid})

    def _handle_acceptance_run_state(self, params, raw_body, headers, query) -> HttpResponse:
        """Record, heartbeat, or release task-scoped AI acceptance review leases via atomic KV-CAS."""
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        project = self.projects.get(pid)
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        status = str(body.get("status") or "idle").strip().lower()
        if status not in ("running", "idle"):
            raise ValidationError("status must be 'running' or 'idle'")
        run_id = str(body.get("run_id") or "").strip()
        ts = time.time()
        if status == "running":
            task_ids = [str(x).strip() for x in (body.get("task_ids") or []) if str(x).strip()]
            if not task_ids:
                raise ValidationError("task_ids must be non-empty when status='running'")
            task_ids = list(dict.fromkeys(task_ids))
            req_tid_set = set(task_ids)
            ttl_sec = max(1.0, min(7200.0, float(body.get("ttl_sec", 1200.0))))
            is_heartbeat = bool(body.get("heartbeat", False))
            if not is_heartbeat and not review_post_land_cfg(project.spec.config).get("enabled", True):
                raise ValidationError("review.post_land.enabled is false")
            if is_heartbeat and not run_id:
                raise ValidationError("run_id is required for a heartbeat")
            has_explicit_started_at = body.get("started_at") is not None
            started_at = float(body["started_at"]) if has_explicit_started_at else ts
            eff_run_id = run_id or f"acc-{int(ts)}"
            routing_in = body.get("routing") if isinstance(body.get("routing"), dict) else {}
            runner_in = str(body.get("runner") or "").strip()

            for _attempt in range(4):
                existing_kv = self.db.kv_get(pid, "acceptance_review", "in_progress")
                expected_ver = existing_kv[0] if existing_kv is not None else 0
                existing = existing_kv[1] if (existing_kv is not None and isinstance(existing_kv[1], dict)) else None
                active_runs = active_acceptance_runs(existing, ts_now=ts, include_expired=False)

                # Reject any overlap with ANOTHER active (non-expired) run on the same task_id(s)
                conflicting_run: dict[str, Any] | None = None
                conflicting_tids: list[str] = []
                for other_rid, other_entry in active_runs.items():
                    if other_rid == eff_run_id:
                        continue
                    overlap = [tid for tid in task_ids if tid in set(other_entry.get("task_ids") or [])]
                    if overlap:
                        conflicting_run = other_entry
                        conflicting_tids = overlap
                        break
                if conflicting_run is not None:
                    return HttpResponse(
                        409,
                        {
                            "ok": False,
                            "claimed": False,
                            "error": "acceptance_batch_already_running",
                            "message": (
                                f"acceptance task(s) {', '.join(conflicting_tids)} already running "
                                f"(run_id={conflicting_run.get('run_id')})"
                            ),
                            "conflicting_task_ids": conflicting_tids,
                            "in_progress": conflicting_run,
                        },
                    )

                prev_self = active_runs.get(eff_run_id)
                if is_heartbeat and prev_self is not None:
                    # A renewal may race incremental settlement. Never use a stale request
                    # to add settled tasks back to the run or replace its current owner.
                    wrong_runner = prev_self["runner"] and runner_in != prev_self["runner"]
                    if wrong_runner or req_tid_set != set(prev_self["task_ids"]):
                        return HttpResponse(409, {"ok": False, "claimed": False, "error": "acceptance_lease_mismatch"})
                if prev_self is not None:
                    # Heartbeat / lease renewal: preserve frozen start snapshots for already-claimed tasks
                    prev_snaps = dict(prev_self.get("reviewed_snapshots") or {})
                    new_tids = [tid for tid in task_ids if tid not in prev_snaps]
                    if new_tids:
                        prev_snaps.update(self._capture_review_snapshots(pid, new_tids))
                    kept_snaps = {tid: prev_snaps[tid] for tid in task_ids if tid in prev_snaps}
                    eff_started = float(prev_self.get("started_at") or started_at)
                    eff_expires = ts + ttl_sec
                    eff_routing = dict(prev_self.get("routing") or {})
                    eff_routing.update(routing_in)
                    eff_runner = runner_in or str(prev_self.get("runner") or "")
                else:
                    if is_heartbeat:
                        # Heartbeat for an already-released/expired run must not silently re-claim
                        return HttpResponse(
                            409,
                            {
                                "ok": False,
                                "claimed": False,
                                "error": "acceptance_run_not_active",
                                "message": f"heartbeat ignored: run_id '{eff_run_id}' is no longer active",
                                "in_progress": existing,
                            },
                        )
                    kept_snaps = self._capture_review_snapshots(pid, task_ids)
                    eff_started = started_at
                    eff_expires = (started_at + ttl_sec) if has_explicit_started_at else (ts + ttl_sec)
                    eff_routing = routing_in
                    eff_runner = runner_in

                run_entry: dict[str, Any] = {
                    "status": "running",
                    "run_id": eff_run_id,
                    "task_ids": task_ids,
                    "reviewed_snapshots": kept_snaps,
                    "routing": eff_routing,
                    "runner": eff_runner,
                    "started_at": eff_started,
                    "expires_at": eff_expires,
                    "updated_at": ts,
                }
                next_runs = dict(active_runs)
                next_runs[eff_run_id] = run_entry
                payload = self._synthesize_in_progress_kv(next_runs, ts=ts)
                try:
                    with self.db.write() as conn:
                        new_ver = self.db.kv_cas_put_in_tx(conn, pid, "acceptance_review", "in_progress", payload,
                                                          expected_version=expected_ver, now=ts)
                        if not is_heartbeat:
                            prior = self.db.kv_get_in_tx(conn, pid, "acceptance_review", "requested")
                            if prior and req_tid_set.intersection(prior[1]):
                                pending = {k: v for k, v in prior[1].items() if k not in req_tid_set}
                                self.db.kv_cas_put_in_tx(conn, pid, "acceptance_review", "requested", pending)
                    return HttpResponse(
                        200,
                        {
                            "ok": True,
                            "claimed": True,
                            "heartbeat": prev_self is not None,
                            "version": new_ver,
                            "run": run_entry,
                            "in_progress": payload,
                        },
                    )
                except ConflictError:
                    latest_kv = self.db.kv_get(pid, "acceptance_review", "in_progress")
                    latest = latest_kv[1] if (latest_kv is not None and isinstance(latest_kv[1], dict)) else None
                    latest_runs = active_acceptance_runs(latest, ts_now=ts, include_expired=False)
                    # Retry CAS only if another disjoint run raced us; immediately 409 on any task overlap
                    has_overlap = any(
                        other_rid != eff_run_id and bool(req_tid_set & set(other.get("task_ids") or []))
                        for other_rid, other in latest_runs.items()
                    )
                    if has_overlap or _attempt == 3:
                        return HttpResponse(
                            409,
                            {
                                "ok": False,
                                "claimed": False,
                                "error": "acceptance_batch_already_running",
                                "message": "concurrent acceptance batch claim conflict",
                                "in_progress": latest,
                            },
                        )

        # status == "idle": release ONLY matching `run_id` without clobbering concurrent disjoint runs
        for _attempt in range(4):
            existing_kv = self.db.kv_get(pid, "acceptance_review", "in_progress")
            expected_ver = existing_kv[0] if existing_kv is not None else 0
            existing = existing_kv[1] if (existing_kv is not None and isinstance(existing_kv[1], dict)) else None
            all_runs = active_acceptance_runs(existing, ts_now=ts, include_expired=True)
            live_runs = active_acceptance_runs(existing, ts_now=ts, include_expired=False)

            if run_id:
                if run_id in all_runs:
                    next_runs = {k: v for k, v in live_runs.items() if k != run_id}
                elif live_runs:
                    return HttpResponse(
                        200,
                        {"ok": True, "ignored": True, "released": False, "in_progress": existing},
                    )
                else:
                    next_runs = {}
            else:
                if live_runs:
                    return HttpResponse(
                        200,
                        {"ok": True, "ignored": True, "released": False, "in_progress": existing},
                    )
                next_runs = {}

            next_payload = self._synthesize_in_progress_kv(next_runs, idle_run_id=run_id, ts=ts)
            try:
                new_ver = self.db.kv_cas_put(
                    pid,
                    "acceptance_review",
                    "in_progress",
                    next_payload,
                    expected_version=expected_ver,
                    now=ts,
                )
                return HttpResponse(
                    200,
                    {"ok": True, "released": True, "version": new_ver, "in_progress": next_payload},
                )
            except ConflictError:
                latest_kv = self.db.kv_get(pid, "acceptance_review", "in_progress")
                latest = latest_kv[1] if (latest_kv is not None and isinstance(latest_kv[1], dict)) else None
                latest_runs = active_acceptance_runs(latest, ts_now=ts, include_expired=True)
                if not run_id or run_id not in latest_runs or _attempt == 3:
                    return HttpResponse(
                        200,
                        {"ok": True, "ignored": True, "released": False, "in_progress": latest},
                    )
        return HttpResponse(200, {"ok": True, "ignored": True, "released": False, "in_progress": None})

    def _handle_apply_acceptance_verdicts(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        try:
            receipt = acceptance_verdicts.apply_acceptance_verdicts(self, pid, self._parse_json(raw_body))
        except (verdict_support.VerdictConflict, verdict_support.VerdictUnavailable) as exc:
            return HttpResponse(exc.http_status, exc.receipt)
        return HttpResponse(200, receipt)

    def _project_calibration_preview(self, pid: str) -> HttpResponse:
        return HttpResponse(200, preview_project_calibration(self.projects, self.tasks, pid, self.plugins))

    def _project_calibration_confirm(self, pid: str, body: dict[str, Any]) -> HttpResponse:
        return HttpResponse(200, confirm_project_calibration(self.projects, self.tasks, pid, self.plugins, body))

    def _reconcile_goal_impl(self, pid: str, body: dict[str, Any], *, scoped: bool = False) -> HttpResponse:
        if "mode" in body:
            raise ValidationError("全项目双向校准请使用预览与确认接口")
        if scoped or "task_ids" in body:
            ids = body.get("task_ids")
            versions = body.get("expected_versions")
            if (not isinstance(ids, list) or not ids or any(not isinstance(t, str) or not t.strip() for t in ids)
                    or len(set(ids)) != len(ids)):
                raise ValidationError("task_ids must be a non-empty list of distinct task IDs")
            if body.get("promote_accepted") is not False or body.get("auto_calibrate_premature_done") is not True:
                raise ValidationError("scoped calibration requires demotion only")
            return HttpResponse(200, calibrate_confirmed_tasks(self.projects, self.tasks, pid, ids, versions))
        auto_cal = bool(body.get("auto_calibrate_premature_done", False))
        rep = reconcile_goal_alignment(
            self.projects,
            self.tasks,
            pid,
            auto_calibrate_premature_done=auto_cal, plugins=self.plugins,
        )
        if rep is None:
            return HttpResponse(200, {"configured": False, "project_id": pid})
        return HttpResponse(200, {"configured": True, "project_id": pid, **rep})

    def _handle_reconcile_preview(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        return self._project_calibration_preview(pid)

    def _handle_reconcile_full(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        return self._project_calibration_confirm(pid, self._parse_json(raw_body))

    def _handle_reconcile_goal(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        return self._reconcile_goal_impl(pid, self._parse_json(raw_body))  # type: ignore[attr-defined]

    def _award_goal_nodes_impl(
        self,
        pid: str,
        body: dict[str, Any],
        *,
        authorized_by: str,
    ) -> HttpResponse:
        proj = self.projects.get(pid)
        raw_nodes = body.get("node_ids")
        if raw_nodes is None and body.get("node_id") is not None:
            raw_nodes = [body.get("node_id")]
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise ValidationError("node_ids must be a non-empty list of catalog node IDs or codes")
        node_ids: list[str] = []
        for item in raw_nodes:
            s = str(item or "").strip()
            if not s:
                raise ValidationError("node_ids must not contain empty entries")
            if s not in node_ids:
                node_ids.append(s)

        evidence = str(body.get("evidence") or "").strip()
        raw_node_ev = body.get("node_evidence")
        node_ev_map: dict[str, str] = {}
        if raw_node_ev is not None:
            if not isinstance(raw_node_ev, dict):
                raise ValidationError("node_evidence must be a JSON object mapping node_id to evidence string")
            for k, v in raw_node_ev.items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if ks and vs:
                    node_ev_map[ks] = vs
        if not evidence:
            missing_ev = [nid for nid in node_ids if not node_ev_map.get(nid)]
            if missing_ev:
                raise ValidationError(
                    f"non-empty evidence is required for every awarded node (missing: {', '.join(missing_ev)})"
                )

        actor = str(body.get("actor") or "dcp-operator-signoff").strip()
        if not re.fullmatch(r"[A-Za-z0-9._:@-]{2,64}", actor):
            raise ValidationError("invalid actor identifier")

        gh_policy = resolve_github_sync_policy(proj.spec)
        sync_github = self._parse_strict_bool(body, "sync_github", gh_policy["auto_close_on_complete"]) and gh_policy["enabled"]

        award = award_catalog_nodes_commit(
            proj.spec,
            node_ids=node_ids,
            evidence=evidence or f"Operator signoff by {authorized_by}",
            actor=actor,
            node_evidence=node_ev_map or None,
            strict_unknown=True,
        )
        if award.get("reason") == "unknown_node_ids":
            bad = ", ".join(award.get("unknown_node_ids") or [])
            raise ValidationError(f"unknown catalog node_ids: {bad}")
        if not award.get("awarded") and award.get("reason") != "already_accepted":
            raise ValidationError(f"catalog award rejected: {award.get('reason')}")

        reconciled = reconcile_goal_alignment(
            self.projects,
            self.tasks,
            pid,
            auto_calibrate_premature_done=False, plugins=self.plugins,
            queue_github_close=sync_github if "sync_github" in body else None,
        )

        promoted_ids = list(((reconciled or {}).get("reconciled") or {}).get("promoted_to_done") or [])
        completed_tasks: list[dict[str, Any]] = []
        for tid in promoted_ids:
            gh_sync = None
            if sync_github and proj.spec.provider == "github":
                pt = self.tasks.get(pid, tid)
                if isinstance(pt.context.get("github_pending_close"), dict):
                    gh_sync = sync_task_completion_best_effort(
                        self.projects,
                        self.tasks,
                        self.github,
                        pid,
                        tid,
                        close_issue=True,
                        expected_generation=int(pt.context.get("completion_gen") or 1),
                    )
            completed_tasks.append({"task_id": tid, "github_sync": gh_sync})

        progress = self._progress_with_overall(pid)  # type: ignore[attr-defined]
        progress.pop("_task_alignment", None)
        return HttpResponse(
            200,
            {
                "project_id": pid,
                "award": award,
                "reconciled": (reconciled or {}).get("reconciled"),
                "completed_tasks": completed_tasks,
                "goal_catalog": progress.get("goal_catalog"),
                "authorized_by": authorized_by,
            },
        )

    def _handle_award_goal_nodes(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "projects:write", pid)  # type: ignore[attr-defined]
        return self._award_goal_nodes_impl(pid, self._parse_json(raw_body), authorized_by=principal.name)  # type: ignore[attr-defined]
