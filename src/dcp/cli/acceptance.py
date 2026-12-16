"""Multi-model batch acceptance review orchestration for `dcp acceptance review-batch`.

Features:
- Task-scoped concurrent claim + background heartbeat lease renewal (`180s` short lease TTL).
- Fingerprint-bound atomic local Checkpoint & Resume (`AcceptanceCheckpointStore`).
- Smart project-agnostic multi-task cohort coalescing (`plan_review_cohorts`) with automatic split-fallback.
- Event-driven immediate failover, in-run circuit breaker, and configurable transient retry.
- Incremental per-task settlement with idempotent network retry and graceful SIGINT/SIGTERM handling.
- Optional `--drain` continuous backlog draining loop.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import subprocess
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Callable

from ..core.review_policy import review_post_land_cfg, review_pre_land_cfg
from ..core.schema import sha256_json
from ..core.tasks import acceptance_contract_sha256
from ..core.tasks.scheduling import order_key
from ..executors import (
    AcceptanceCheckpointStore,
    ReviewerCooldownStore,
    ReviewerProfile,
    compute_review_snapshot_fingerprint,
    default_checkpoint_base_dir,
    infer_task_author_family,
    infer_task_author_model,
    merge_batch_verdicts,
    run_per_task_reviewers_parallel,
    select_reviewers_for_task,
)
from ..executors.acceptance_reviewer import (
    extract_task_rereview_meta,
    resolve_effective_expected_reviewers,
)
from ..executors.reviewer_profiles import resolve_reviewer_profiles, select_fixed_post_land_reviewers
from ..harnesses import HarnessRegistry
from ..pipeline.compound import load_reviewer_solution_catalog
from ..pipeline.wake import rework_wake_id
from ..pipeline.review_policy import prepare_landed_review
from .errors import NETWORK_ERRORS
from .client import CliClient, _q

_TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504})


def _extract_http_error_info(exc: Exception) -> tuple[int | None, dict[str, Any]]:
    """Extract HTTP status code and parsed JSON error body from remote HTTPError or local ControlPlaneError."""
    if isinstance(exc, urllib.error.HTTPError):
        body: dict[str, Any] = {}
        try:
            raw = exc.read()
            if raw:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            pass
        return int(exc.code), body
    http_status = getattr(exc, "http_status", None)
    raw_body = getattr(exc, "body", None)
    if http_status is not None:
        return int(http_status), raw_body if isinstance(raw_body, dict) else {}
    return None, {}


def _failure_receipt(exc, fallback):
    status, body = _extract_http_error_info(exc)
    if status is None and isinstance(exc, NETWORK_ERRORS):
        code = "request_timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError) else "connection_error"
        return {"error": code, "message": str(exc), "retryable": True}
    return {"error": fallback, "message": str(exc), **body, "http_status": status}


def _is_transient_transport_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return int(exc.code) in _TRANSIENT_HTTP_CODES
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    http_status = getattr(exc, "http_status", None)
    return http_status is not None and int(http_status) in _TRANSIENT_HTTP_CODES


def _post_apply_verdicts_with_retry(
    client: CliClient,
    project_id: str,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
    retry_delays: tuple[float, ...] = (1.0, 3.0, 6.0),
) -> Any:
    """POST `/acceptance/apply-verdicts` with bounded retry on transient transport/5xx errors.

    Safe to retry because the server enforces `(task_id, input_fingerprint, run_id)` idempotency receipts.
    """
    path = f"/v1/projects/{_q(project_id)}/acceptance/apply-verdicts"
    attempts = max(1, int(max_attempts))
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            return client.request("POST", path, payload)
        except Exception as exc:
            last_exc = exc
            if idx + 1 >= attempts or not _is_transient_transport_error(exc):
                raise
            delay = retry_delays[min(idx, len(retry_delays) - 1)]
            if delay > 0:
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _notify_rework_settlements(client: CliClient, project_id: str, settlements: dict[str, Any]) -> None:
    base = f"/v1/projects/{_q(project_id)}"
    for tid, settlement in settlements.items():
        if not isinstance(settlement, dict) or settlement.get("action") not in (
            "requeued_for_rework", "requeued_for_converging_rework",
        ):
            continue
        try:
            ctx = client.request("GET", f"{base}/tasks/{_q(tid)}/context")["context"]
            notes = ctx.get("notes") or {}
            review = ctx.get("review_feedback") or {}
            fingerprint = review.get("review_fingerprint") or review.get("commit_sha")
            if (not fingerprint or ctx.get("state") not in ("ready", "pending")
                    or settlement.get("reject_count") != notes.get("review_reject_count")):
                continue
            client.request("POST", f"{base}/events", {
                "event_id": rework_wake_id(project_id, tid, fingerprint),
                "aggregate_key": f"rework:{tid}",
                "payload": {
                    "dispatch_operation": "flush_wakes",
                    "operation_payload": {"review_fingerprint": fingerprint},
                },
            })
        except Exception:
            logging.getLogger(__name__).warning("Rework wake unavailable for %s/%s", project_id, tid, exc_info=True)


def _checkpoint_base_dir(args: argparse.Namespace, client: CliClient) -> Path | None:
    if getattr(args, "dry_run", False):
        return None
    explicit_dir = getattr(args, "checkpoint_dir", None)
    env_dir = os.environ.get("DCP_ACCEPTANCE_CHECKPOINT_DIR", "").strip()
    if explicit_dir:
        return Path(explicit_dir).expanduser()
    if env_dir:
        return Path(env_dir).expanduser()
    if getattr(client, "is_local", False):
        # Avoid polluting the real home directory during in-process local tests unless explicitly requested.
        return None
    return default_checkpoint_base_dir()


def _resolve_checkpoint_store(
    project_id: str, args: argparse.Namespace, client: CliClient, policy: dict[str, Any],
) -> AcceptanceCheckpointStore | None:
    base_dir = _checkpoint_base_dir(args, client)
    if base_dir is None or getattr(args, "no_resume", False):
        return None
    ttl_sec = max(1800.0, float(policy.get("checkpoint_ttl_hours", 24.0)) * 3600.0)
    return AcceptanceCheckpointStore(base_dir, project_id, ttl_sec=ttl_sec)


def _review_task_text(detail: dict[str, Any], field: str) -> tuple[str, str | None, str | None]:
    """Use only the text actually returned by the authoritative detail read."""
    state = detail.get(f"{field}_status")
    body = detail.get(field)
    digest = detail.get(f"{field}_cas_sha256")
    size = detail.get(f"{field}_bytes")
    if state == "empty" and body in (None, "") and digest is None and size == 0:
        return "empty", None, None
    if state == "complete" and isinstance(body, str):
        raw = body.encode("utf-8")
        if len(raw) == size and hashlib.sha256(raw).hexdigest() == digest:
            return "complete", body, digest
    return "missing_cas", None, None


_DEFAULT_REWORK_WAIT_S = 15 * 60


def select_acceptance_batch_tasks(
    tasks: list[dict[str, Any]], *, batch_size: int, now: float | None = None,
    rework_wait_threshold_s: float = _DEFAULT_REWORK_WAIT_S, impacts: dict[str, dict] | None = None,
) -> list[dict[str, Any]]:
    """Select eligible tasks oldest first, promoting overdue rework and reserving one aged ordinary slot."""
    if batch_size <= 0:
        return []
    ts = time.time() if now is None else now
    cutoff = ts - rework_wait_threshold_s
    ranked = []
    for task in tasks:
        ctx = task.get("context") or {}
        completion = ctx.get("completion_summary") or {}
        commit = next((c for c in ctx.get("recent_commits") or () if isinstance(c, dict)), {})
        timestamps = (
            ctx.get("awaiting_acceptance_since"), task.get("awaiting_acceptance_since"),
            completion.get("landed_at"), task.get("landed_at"),
            commit.get("landed_at"), task.get("updated_at"),
        )
        since = float(next((value for value in timestamps if value is not None), ts))
        rework = bool(ctx.get("rework_priority") or task.get("rework_priority")
                      or int(ctx.get("review_reject_count") or task.get("review_reject_count") or 0) >= 1)
        age_rank = (since, task.get("priority", 50), str(task["task_id"]))
        rank = (not (rework and since <= cutoff), *age_rank)
        if impacts is not None:
            rank = order_key(impacts[task["task_id"]], rank)
        ranked.append((rank, age_rank if not rework and since <= cutoff else None, task))

    ranked.sort(key=lambda entry: entry[0])
    batch = ranked[:batch_size]
    if batch_size >= 2 and not any(ordinary for _, ordinary, _ in batch):
        oldest_ordinary = min((entry for entry in ranked[batch_size:] if entry[1]),
                              key=lambda entry: entry[1], default=None)
        if oldest_ordinary is not None:
            batch[-1] = oldest_ordinary
    return [task for _, _, task in batch]


def _run_single_acceptance_batch(
    *,
    project_id: str,
    args: argparse.Namespace,
    client: CliClient,
    include_exempt: bool = False,
) -> tuple[int, dict[str, Any]]:
    status = client.request("GET", f"/v1/projects/{_q(project_id)}/acceptance/batch-status")
    policy = dict(review_post_land_cfg(status))
    if policy.get("enabled") is False:
        return 0, {"skipped": True, "reason": "review.post_land.enabled is false"}
    if getattr(args, "single_reviewer_lightweight", False):
        policy["lightweight_single_reviewer"] = True
    execution_mode = getattr(args, "execution_mode", None) or policy.get("execution_mode", "parallel")
    diff_chars = getattr(args, "precompute_diff_chars", None)
    if diff_chars is None:
        diff_chars = policy.get("precompute_diff_max_chars", 0)
    trigger = status.get("trigger") or {}
    in_progress = status.get("in_progress") if isinstance(status.get("in_progress"), dict) else None

    task_ids = [str(x) for x in (trigger.get("task_ids") or []) if str(x).strip()]
    if getattr(args, "tasks", None):
        requested = [x.strip() for x in str(args.tasks).split(",") if x.strip()]
        eligible = set(task_ids)
        if include_exempt:
            eligible.update(trigger.get("policy_exempt_task_ids") or ())
        task_ids = [tid for tid in requested if tid in eligible] or requested
    if not task_ids:
        if in_progress and str(in_progress.get("status") or "").lower() == "running" and not in_progress.get("stale"):
            return 0, {
                "skipped": True,
                "reason": "已有进行中的 AI 复审批次，暂无其他可领取任务",
                "in_progress": in_progress,
                "trigger": trigger,
            }
        return 0, {"skipped": True, "reason": trigger.get("reason") or "当前没有排队任务", "trigger": trigger}
    if not args.force and not getattr(args, "tasks", None) and not trigger.get("should_trigger"):
        return 0, {"skipped": True, "reason": trigger.get("reason"), "trigger": trigger}

    registry = HarnessRegistry({"harnesses": policy.get("harnesses", {})})
    # Older servers only exposed the resolved profile catalog.
    declarations = policy.get("reviewers", policy.get("profiles"))
    if not isinstance(declarations, dict):
        declarations = {}
    all_profiles = resolve_reviewer_profiles({"review": {"post_land": {"reviewers": declarations}}}, registry=registry)

    awaiting_resp = client.request("GET", f"/v1/projects/{_q(project_id)}/tasks?state=awaiting_acceptance")
    task_map = {
        str(t["task_id"]): t for t in (awaiting_resp.get("tasks") or []) if isinstance(t, dict) and t.get("task_id")
    }
    if any(tid not in task_map for tid in task_ids):
        all_resp = client.request("GET", f"/v1/projects/{_q(project_id)}/tasks")
        for t in (all_resp.get("tasks") or []):
            if isinstance(t, dict) and t.get("task_id"):
                task_map.setdefault(str(t["task_id"]), t)

    if not getattr(args, "tasks", None):
        max_tasks = int(args.max_tasks) if getattr(args, "max_tasks", None) else int(policy.get("batch_size", 4))
        wait_hours = policy.get("rework_max_wait_hours")
        selected = select_acceptance_batch_tasks(
            [task_map.get(tid, {"task_id": tid}) for tid in task_ids],
            batch_size=max_tasks if max_tasks > 0 else len(task_ids), impacts=trigger.get("scheduling"),
            rework_wait_threshold_s=float(wait_hours) * 3600 if wait_hours is not None else _DEFAULT_REWORK_WAIT_S,
        )
        task_ids = [str(task["task_id"]) for task in selected]

    packets: list[dict[str, Any]] = []
    reviewed_snapshots: dict[str, dict[str, Any]] = {}
    task_fingerprints: dict[str, str] = {}
    task_review_meta: dict[str, dict[str, Any]] = {}
    workdir = args.workdir.expanduser().resolve() if args.workdir else Path.cwd().resolve()
    pre_cfg = review_pre_land_cfg(status)
    for tid in task_ids:
        base_t = dict(task_map.get(tid) or {"task_id": tid})
        try:
            full_resp = client.request("GET", f"/v1/projects/{_q(project_id)}/tasks/{_q(tid)}")
        except Exception as exc:
            return 1, {"task_id": tid, **_failure_receipt(exc, "incomplete_acceptance_contract")}
        detail = full_resp.get("task")
        if not isinstance(detail, dict):
            return 1, {"error": "incomplete_acceptance_contract", "task_id": tid}
        criteria = detail.get("acceptance")
        exploratory = detail.get("exploratory_acceptance", (detail.get("context") or {}).get("exploratory_acceptance", []))
        if not all(isinstance(group, list) and all(isinstance(ac, str) for ac in group)
                   for group in (criteria, exploratory)):
            return 1, {"error": "incomplete_acceptance_contract", "task_id": tid}
        contract_sha = acceptance_contract_sha256(criteria, exploratory)
        if full_resp.get("acceptance_sha256", contract_sha) != contract_sha:
            return 1, {"error": "incomplete_acceptance_contract", "task_id": tid,
                       "message": "Task detail does not contain the complete acceptance criteria."}
        base_t.update(detail, acceptance=criteria, exploratory_acceptance=exploratory)
        for field in ("description", "issue_body"):
            text_status, body, digest = _review_task_text(full_resp, field)
            base_t[f"{field}_status"] = text_status
            base_t[field] = body
            base_t[f"{field}_cas_sha256"] = digest
        try:
            ctx_pkt = client.request("GET", f"/v1/projects/{_q(project_id)}/tasks/{_q(tid)}/context").get("context")
            if isinstance(ctx_pkt, dict):
                if not base_t.get("title") and ctx_pkt.get("title"):
                    base_t["title"] = ctx_pkt["title"]
                notes_ctx = ctx_pkt.get("notes") if isinstance(ctx_pkt.get("notes"), dict) else {}
                if notes_ctx:
                    merged_ctx = dict(notes_ctx)
                    if isinstance(base_t.get("context"), dict):
                        merged_ctx.update(base_t["context"])
                    base_t["context"] = merged_ctx
                base_t["owned_paths"] = ctx_pkt.get("owned_paths") or base_t.get("owned_paths") or []
                base_t["depends_on"] = ctx_pkt.get("depends_on") or base_t.get("depends_on") or []
                base_t["human_decisions"] = ctx_pkt.get("human_decisions") or []
                base_t["human_notes"] = notes_ctx.get("human_notes") or ctx_pkt.get("human_notes") or []
                if ctx_pkt.get("review_feedback"):
                    base_t.setdefault("context", {})["review_feedback"] = ctx_pkt["review_feedback"]
                for meta_k in (
                    "review_reject_count",
                    "locked_rework_findings",
                    "previous_findings",
                    "last_acceptance_review",
                ):
                    if ctx_pkt.get(meta_k) is not None and meta_k not in (base_t.get("context") or {}):
                        base_t.setdefault("context", {})[meta_k] = ctx_pkt[meta_k]
        except Exception:
            pass
        b_ctx = base_t.get("context") if isinstance(base_t.get("context"), dict) else {}
        base_t = prepare_landed_review(pre_cfg, base_t, workdir)
        profile, profile_spec = base_t["review_profile"], base_t["review_profile_spec"]
        if profile == "exempt" and not (include_exempt and base_t.get("state") == "awaiting_acceptance"):
            continue
        base_t["downstream_tasks"] = (status.get("downstream_tasks") or {}).get(tid, [])
        rereview_meta = extract_task_rereview_meta(base_t)
        base_t["review_reject_count"] = rereview_meta["review_reject_count"]
        base_t["previous_findings"] = rereview_meta["previous_findings"]
        base_t["locked_rework_findings"] = rereview_meta["locked_rework_findings"]
        task_review_meta[tid] = rereview_meta
        b_comp = b_ctx.get("completion_summary") if isinstance(b_ctx.get("completion_summary"), dict) else {}
        b_commits = [c for c in (b_ctx.get("recent_commits") or []) if isinstance(c, dict)]
        b_al = b_ctx.get("goal_alignment") if isinstance(b_ctx.get("goal_alignment"), dict) else {}
        snap_entry: dict[str, Any] = {
            "commit_sha": str(b_comp.get("commit_sha") or (b_commits[0].get("commit_sha") if b_commits else "") or ""),
            "node_ids": [
                str(it.get("id") or it.get("code"))
                for it in (b_al.get("unaccepted_items") or [])
                if isinstance(it, dict) and (it.get("id") or it.get("code"))
            ],
        }
        for field in ("description", "issue_body"):
            if base_t[f"{field}_status"] != "missing_cas":
                snap_entry[f"{field}_cas_sha256"] = base_t[f"{field}_cas_sha256"]
        snap_entry["acceptance_sha256"] = contract_sha
        snap_entry["review_profile_sha256"] = sha256_json([profile, profile_spec])
        snap_entry["review_paths_sha256"] = sha256_json(base_t["review_path_evidence"])
        reviewed_snapshots[tid] = snap_entry
        task_fingerprints[tid] = compute_review_snapshot_fingerprint(snap_entry)
        task_fingerprints[tid] = sha256_json([task_fingerprints[tid], profile, profile_spec,
                                              snap_entry["review_paths_sha256"]])
        packets.append(base_t)

    task_ids = [pkt["task_id"] for pkt in packets]
    if not task_ids:
        return 0, {"skipped": True, "reason": "policy_exempt", "trigger": trigger}
    if not getattr(args, "skip_commit_check", False):
        missing_commits: list[str] = []
        for pkt in packets:
            ctx = pkt.get("context") if isinstance(pkt.get("context"), dict) else {}
            comp = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
            commits = [c for c in (ctx.get("recent_commits") or []) if isinstance(c, dict)]
            sha = str(comp.get("commit_sha") or (commits[0].get("commit_sha") if commits else "") or "").strip()
            if sha and len(sha) >= 7:
                chk = subprocess.run(
                    ["git", "-C", str(workdir), "cat-file", "-e", f"{sha}^{{commit}}"],
                    capture_output=True,
                    check=False,
                )
                if chk.returncode != 0:
                    missing_commits.append(f"{pkt.get('task_id')}@{sha[:10]}")
        if missing_commits:
            return 1, {
                "error": "stale_workdir",
                "message": (
                    f"workdir '{workdir}' is missing landed commits ({', '.join(missing_commits)}); "
                    "fetch latest canonical main into a clean checkout and pass --workdir <path>."
                ),
                "missing_commits": missing_commits,
            }

    disabled_reviewers = [str(x) for x in (policy.get("disabled_reviewers") or []) if str(x).strip()]
    cooldown_ttl = float(policy.get("quota_cooldown_sec", 1800))
    cooldown_store = None
    active_cooldowns = {}
    base_dir = _checkpoint_base_dir(args, client)
    if cooldown_ttl > 0 and base_dir is not None:
        cooldown_store = ReviewerCooldownStore(base_dir, ttl_sec=cooldown_ttl)
        cooldown_store.prune_expired()
        active_cooldowns = cooldown_store.active_cooldowns()
    default_author_fam = str(policy.get("default_author_family") or "gpt")
    enable_failover = bool(policy.get("enable_failover", True))
    allow_same_family_failover = bool(policy.get("allow_same_family_failover", True))
    raw_max_failover = policy.get("max_failover_attempts")
    max_failover_attempts = max(0, int(raw_max_failover)) if raw_max_failover is not None else None
    standby_profiles: dict[str, ReviewerProfile] = {}
    for rid in policy.get("fallback_reviewers") or []:
        rid_s = str(rid).strip()
        if rid_s in all_profiles:
            standby_profiles[rid_s] = all_profiles[rid_s]
    for rid, prof in all_profiles.items():
        standby_profiles.setdefault(rid, prof)

    profiles_by_task: dict[str, list[ReviewerProfile]] | None = None
    expected_by_task: dict[str, list[str]] | None = None
    routing_info: dict[str, dict[str, Any]] = {}
    author_families_by_task: dict[str, str] = {}
    author_sources = {}
    for pkt in packets:
        tid = pkt["task_id"]
        family, source = infer_task_author_family(
            pkt, workdir=workdir, default_author_family=default_author_fam, registry=registry, profiles=all_profiles,
        )
        author_sources[tid] = source
        author_families_by_task[tid] = family
        pkt["author_family"] = family
        model, _ = infer_task_author_model(pkt, profiles=all_profiles)
        if model:
            pkt["author_model"] = model
    if args.reviewers:
        chosen_ids = [x.strip() for x in str(args.reviewers).split(",") if x.strip()]
        profiles: list[ReviewerProfile] = []
        for rid in chosen_ids:
            if rid not in all_profiles:
                return 1, {
                    "error": "validation_error",
                    "message": f"unknown reviewer profile '{rid}' (available: {sorted(all_profiles.keys())})",
                }
            profiles.append(all_profiles[rid])
    elif bool(policy.get("auto_route_by_author", True)):
        profiles_by_task, expected_by_task = {}, {}
        union_profiles: dict[str, ReviewerProfile] = {}
        for pkt in packets:
            tid = str(pkt.get("task_id") or "")
            author_fam = author_families_by_task[tid]
            author_mod = pkt.get("author_model")
            routed = select_reviewers_for_task(
                pkt, author_fam, all_profiles, policy=policy, disabled_profiles=disabled_reviewers,
                cooldown_profiles=set(active_cooldowns), workdir=workdir,
            )
            if not routed:
                return 1, {
                    "error": "validation_error",
                    "message": f"no available reviewer profiles for author_family={author_fam}",
                }
            profiles_by_task[tid] = routed
            expected_by_task[tid] = [p.profile_id for p in routed]
            routed_same_fam = any(p.resolved_family() == author_fam for p in routed)
            routing_info[tid] = {
                "author_family": author_fam,
                **({"author_model": author_mod} if author_mod else {}),
                "reason": author_sources[tid],
                "reviewers": [p.profile_id for p in routed],
                **({"degraded_same_family": True} if routed_same_fam else {}),
                **({"active_cooldowns": sorted(active_cooldowns)} if active_cooldowns else {}),
            }
            for p in routed:
                union_profiles[p.profile_id] = p
        profiles = list(union_profiles.values())
    else:
        profiles = select_fixed_post_land_reviewers(policy, standby_profiles, active_cooldowns)
        if not profiles:
            return 1, {"error": "validation_error", "message": "no reviewer profiles selected"}

    rubric_notes = [str(x) for x in (policy.get("rubric_notes") or []) if str(x).strip()]
    rubric_file_content: str | None = None
    if policy.get("rubric_file"):
        rf = (workdir / str(policy["rubric_file"])).resolve()
        if rf.is_file() and rf.is_relative_to(workdir):
            rubric_file_content = rf.read_text(encoding="utf-8", errors="replace")

    max_workers = (
        max(1, min(16, int(args.max_workers)))
        if getattr(args, "max_workers", None) is not None
        else max(1, min(16, int(policy.get("max_workers", 6))))
    )
    coalesce_enabled = (
        False
        if bool(getattr(args, "no_coalesce", False))
        else bool(policy.get("coalesce_enabled", True))
    )
    coalesce_max_tasks = (
        max(1, min(6, int(args.coalesce_max_tasks)))
        if getattr(args, "coalesce_max_tasks", None) is not None
        else max(1, min(6, int(policy.get("coalesce_max_tasks", 3))))
    )
    coalesce_max_paths = max(1, int(policy.get("coalesce_max_paths", 16)))
    coalesce_max_prompt_chars = max(2000, int(policy.get("coalesce_max_prompt_chars", 18000)))
    max_transient_retries = (
        max(0, min(3, int(args.transient_retries)))
        if getattr(args, "transient_retries", None) is not None
        else max(0, min(3, int(policy.get("max_transient_retries", 0))))
    )
    transient_retry_delay_sec = max(0.0, float(policy.get("transient_retry_delay_sec", 3.0)))
    lease_ttl_sec = max(1.0, float(policy.get("run_lease_ttl_sec", 180)))
    heartbeat_interval_sec = min(lease_ttl_sec / 3, max(1.0, float(policy.get("heartbeat_interval_sec", 45))))

    ckpt_store = _resolve_checkpoint_store(project_id, args, client, policy)
    initial_slot_runs: dict[str, dict[str, dict[str, Any]]] = {}
    resumed_slots = 0
    if ckpt_store is not None:
        ckpt_store.prune_expired()
        for tid in task_ids:
            loaded = ckpt_store.load_task_slots(tid, task_fingerprints.get(tid, ""))
            if loaded:
                initial_slot_runs[tid] = loaded
                resumed_slots += len(loaded)

    run_id = f"acc-{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    reported_running = False
    if not args.dry_run:
        try:
            claim_resp = client.request(
                "POST",
                f"/v1/projects/{_q(project_id)}/acceptance/run-state",
                {
                    "status": "running",
                    "run_id": run_id,
                    "task_ids": task_ids,
                    "routing": routing_info,
                    "runner": os.uname().nodename,
                    "ttl_sec": lease_ttl_sec,
                },
            )
        except Exception as exc:
            err_body = _failure_receipt(exc, "acceptance_claim_failed")
            http_status = err_body.get("http_status")
            if http_status == 409 and err_body.get("error") == "acceptance_batch_already_running":
                return 0, {
                    "skipped": True,
                    "claimed": False,
                    **err_body,
                    "reason": "已有进行中的 AI 复审批次占用相同任务，本次独占领取未成功，已跳过启动收费评审",
                    "run_id": run_id,
                    "in_progress": err_body.get("in_progress"),
                }
            return 1, {
                "skipped": True,
                "claimed": False,
                **err_body,
                "reason": f"独占领取验收批次失败，已中止启动收费评审：{exc}",
                "http_status": http_status,
                "run_id": run_id,
            }
        if not isinstance(claim_resp, dict) or not claim_resp.get("ok") or claim_resp.get("claimed") is False:
            error = claim_resp.get("error") if isinstance(claim_resp, dict) else None
            unclaimed = isinstance(claim_resp, dict) and claim_resp.get("claimed") is False
            benign_skip = unclaimed and error in (None, "acceptance_batch_already_running")
            return (0 if benign_skip else 1), {
                "skipped": True,
                "claimed": False,
                "error": error or "acceptance_claim_rejected",
                "reason": "服务端拒绝独占领取验收批次，已中止启动收费评审",
                "run_id": run_id,
                "in_progress": claim_resp.get("in_progress") if isinstance(claim_resp, dict) else None,
            }
        reported_running = True

    cancel_event = threading.Event()
    hb_stop = threading.Event()
    hb_thread: threading.Thread | None = None
    settle_lock = threading.Lock()
    settled_task_ids: set[str] = set()
    incremental_settlements: dict[str, Any] = {}
    incremental_auto_enqueued: list[str] = []
    incremental_errors: dict[str, str] = {}

    def _heartbeat_loop() -> None:
        while not hb_stop.wait(timeout=heartbeat_interval_sec):
            with settle_lock:
                active_rem = [t for t in task_ids if t not in settled_task_ids]
            if not active_rem:
                break
            try:
                client.request(
                    "POST",
                    f"/v1/projects/{_q(project_id)}/acceptance/run-state",
                    {
                        "status": "running",
                        "run_id": run_id,
                        "task_ids": active_rem,
                        "runner": os.uname().nodename,
                        "ttl_sec": lease_ttl_sec,
                        "heartbeat": True,
                    },
                )
            except Exception:
                logging.getLogger(__name__).warning("Acceptance heartbeat failed for %s", run_id, exc_info=True)

    prev_sigint: Any = None
    prev_sigterm: Any = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread():
        def _on_signal(signum: int, _frame: Any) -> None:
            cancel_event.set()

        try:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGTERM, _on_signal)
            installed_signals = True
        except Exception:
            installed_signals = False

    def _on_slot_complete(tid: str, prof_id: str, origin_prof: str, single_run: dict[str, Any]) -> None:
        if ckpt_store is not None:
            try:
                ckpt_store.save_slot(
                    tid,
                    task_fingerprints.get(tid, ""),
                    prof_id,
                    single_run,
                    origin_profile=origin_prof,
                )
            except Exception:
                pass

    incremental_enabled = (not args.dry_run) and (not bool(getattr(args, "no_incremental_settle", False)))

    def _on_task_complete(tid: str, task_runs: list[dict[str, Any]], eff_revs: list[str] | None) -> None:
        if not incremental_enabled or cancel_event.is_set():
            return
        payload = {
            "run_id": run_id,
            "task_ids": [tid],
            "reviewer_runs": task_runs,
            "expected_reviewers_by_task": ({tid: eff_revs} if eff_revs is not None else None),
            "reviewed_snapshots": ({tid: reviewed_snapshots[tid]} if tid in reviewed_snapshots else {}),
            "task_review_meta": ({tid: task_review_meta[tid]} if tid in task_review_meta else {}),
            "auto_award": not bool(args.no_auto_award),
        }
        try:
            resp = _post_apply_verdicts_with_retry(client, project_id, payload)
        except Exception as exc:
            with settle_lock:
                incremental_errors[tid] = str(exc)
            return
        if not isinstance(resp, dict):
            return
        summary = resp.get("summary") if isinstance(resp.get("summary"), dict) else {}
        s_map = summary.get("settlements") if isinstance(summary.get("settlements"), dict) else {}
        _notify_rework_settlements(client, project_id, s_map)
        with settle_lock:
            settled_task_ids.add(tid)
            if tid in s_map:
                incremental_settlements[tid] = s_map[tid]
            for prop_tid in (summary.get("auto_enqueued_proposals") or []):
                if prop_tid not in incremental_auto_enqueued:
                    incremental_auto_enqueued.append(prop_tid)
        # Clear checkpoint on terminal settlement; keep completed reviewer slots if deferred for infra retry!
        if ckpt_store is not None:
            action = str((s_map.get(tid) or {}).get("action") or "")
            if action and action != "deferred_infra_retry":
                ckpt_store.clear_task(tid)

    cohort_plan: list[dict[str, Any]] = []
    try:
        if reported_running:
            hb_thread = threading.Thread(target=_heartbeat_loop, name=f"dcp-acc-hb-{run_id[:12]}", daemon=True)
            hb_thread.start()
        reviewer_runs = run_per_task_reviewers_parallel(
            profiles,
            project_id=project_id,
            task_packets=packets,
            workdir=workdir,
            profiles_by_task=profiles_by_task,
            project_rubric_notes=rubric_notes or None,
            rubric_file_content=rubric_file_content, solution_catalog_lines=load_reviewer_solution_catalog(status, workdir), summary_language=status.get("summary_language"),
            max_workers=max_workers,
            available_profiles=all_profiles,
            standby_profiles=standby_profiles,
            enable_failover=enable_failover,
            disabled_profiles=disabled_reviewers,
            author_families_by_task=author_families_by_task,
            allow_same_family_failover=allow_same_family_failover,
            max_failover_attempts=max_failover_attempts,
            mechanical_checks=status.get("mechanical_checks"),
            semantic_bucket_prefixes=policy.get("semantic_bucket_prefixes"),
            coalesce_enabled=coalesce_enabled,
            coalesce_max_tasks=coalesce_max_tasks,
            coalesce_max_paths=coalesce_max_paths,
            coalesce_max_prompt_chars=coalesce_max_prompt_chars,
            max_transient_retries=max_transient_retries,
            transient_retry_delay_sec=transient_retry_delay_sec,
            initial_slot_runs=initial_slot_runs or None,
            on_slot_complete=_on_slot_complete if ckpt_store is not None else None,
            on_task_complete=_on_task_complete if incremental_enabled else None,
            cancel_event=cancel_event,
            cohort_plan_out=cohort_plan,
            execution_mode=execution_mode,
            coalesce_fallback_pack=bool(policy.get("coalesce_fallback_pack", False)),
            coalesce_fallback_max_paths=int(policy.get("coalesce_fallback_max_paths", 5)),
            precompute_diff_max_chars=max(0, int(diff_chars)),
            min_reject_confidence=float(policy.get("min_reject_confidence", 0.75)),
            cooldown_store=cooldown_store,
            cooldown_ttl_sec=cooldown_ttl,
            cooldown_max_ttl_sec=float(policy.get("quota_cooldown_max_sec", 43200)),
            allow_partial_pass=bool(policy.get("allow_partial_pass", True)),
            min_valid_reviewers=int(policy.get("min_valid_reviewers", 1)),
            escalating_preferred_order=policy.get("escalating_preferred_order") or None,
            author_model_review_prompts=(
                policy.get("author_model_review_prompts")
                if isinstance(policy.get("author_model_review_prompts"), dict)
                else None
            ),
        )
        effective_expected_by_task = resolve_effective_expected_reviewers(expected_by_task, reviewer_runs)
        if effective_expected_by_task:
            for tid, eff_revs in effective_expected_by_task.items():
                if tid in routing_info and eff_revs != routing_info[tid].get("reviewers"):
                    routing_info[tid]["effective_reviewers"] = list(eff_revs)
        merged = merge_batch_verdicts(
            reviewer_runs,
            task_ids=task_ids,
            min_reject_confidence=float(policy.get("min_reject_confidence", 0.75)),
            allow_partial_pass=bool(policy.get("allow_partial_pass", True)),
            min_valid_reviewers=int(policy.get("min_valid_reviewers", 1)),
            expected_reviewers_by_task=effective_expected_by_task,
            task_review_meta=task_review_meta,
            scope_lock_single_reviewer_downgrade=bool(policy.get("scope_lock_single_reviewer_downgrade", False)),
        )
        review_metadata = {
            "execution_mode": execution_mode,
            "active_cooldowns": cooldown_store.active_cooldowns() if cooldown_store else {},
        }
        if args.dry_run:
            return 0, {
                **review_metadata,
                "dry_run": True,
                "project_id": project_id,
                "workdir": str(workdir),
                "trigger": trigger,
                "routing": routing_info,
                "cohorts": cohort_plan,
                "resumed_slots": resumed_slots,
                "task_review_meta": task_review_meta,
                "merged": merged,
                "reviewer_runs": reviewer_runs,
            }

        if cancel_event.is_set():
            rem_unsettled = [t for t in task_ids if t not in settled_task_ids]
            return 130, {
                "ok": False,
                "interrupted": True,
                "run_id": run_id,
                "resumed_slots": resumed_slots,
                "settled_task_ids": sorted(settled_task_ids),
                "remaining_task_ids": rem_unsettled,
                "summary": {"run_id": run_id, "settlements": incremental_settlements},
            }

        # Settle any remaining tasks not yet settled incrementally (e.g. monkeypatched tests or --no-incremental-settle)
        unsettled = [tid for tid in task_ids if tid not in settled_task_ids]
        if unsettled:
            final_resp = _post_apply_verdicts_with_retry(
                client,
                project_id,
                {
                    "run_id": run_id,
                    "task_ids": unsettled,
                    "reviewer_runs": reviewer_runs,
                    "expected_reviewers_by_task": (
                        {tid: effective_expected_by_task[tid] for tid in unsettled if tid in effective_expected_by_task}
                        if isinstance(effective_expected_by_task, dict)
                        else None
                    ),
                    "reviewed_snapshots": {tid: reviewed_snapshots[tid] for tid in unsettled if tid in reviewed_snapshots},
                    "task_review_meta": {tid: task_review_meta[tid] for tid in unsettled if tid in task_review_meta},
                    "auto_award": not bool(args.no_auto_award),
                },
            )
            if isinstance(final_resp, dict):
                f_sum = final_resp.get("summary") if isinstance(final_resp.get("summary"), dict) else {}
                f_settle = f_sum.get("settlements") if isinstance(f_sum.get("settlements"), dict) else {}
                _notify_rework_settlements(client, project_id, f_settle)
                for tid, s_val in f_settle.items():
                    incremental_settlements[tid] = s_val
                    if ckpt_store is not None:
                        act = str((s_val or {}).get("action") or "") if isinstance(s_val, dict) else ""
                        if act and act != "deferred_infra_retry":
                            ckpt_store.clear_task(tid)
                for prop_tid in (f_sum.get("auto_enqueued_proposals") or []):
                    if prop_tid not in incremental_auto_enqueued:
                        incremental_auto_enqueued.append(prop_tid)
                if not settled_task_ids:
                    # Pure single-call settlement path (exact backward-compatible payload)
                    out = dict(final_resp)
                    out.update(review_metadata, routing=routing_info)
                    if cohort_plan:
                        out["cohorts"] = cohort_plan
                    if resumed_slots:
                        out["resumed_slots"] = resumed_slots
                    return 0, out

        return 0, {
            **review_metadata,
            "routing": routing_info,
            "ok": True,
            "deduplicated": False,
            "run_id": run_id,
            "incremental": bool(settled_task_ids),
            "resumed_slots": resumed_slots,
            "cohorts": cohort_plan,
            "summary": {
                "applied_at": time.time(),
                "run_id": run_id,
                "reviewers": merged.get("reviewers") or [],
                "settlements": incremental_settlements,
                "out_of_scope_proposals": list(merged.get("out_of_scope_proposals") or [])[:15],
                "auto_enqueued_proposals": incremental_auto_enqueued,
            },
            "merged": merged,
            **({"incremental_errors": incremental_errors} if incremental_errors else {}),
        }
    finally:
        hb_stop.set()
        if hb_thread is not None and hb_thread.ident is not None:
            hb_thread.join()
        if installed_signals:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)
            except Exception:
                pass
        if reported_running:
            try:
                client.request(
                    "POST",
                    f"/v1/projects/{_q(project_id)}/acceptance/run-state",
                    {"status": "idle", "run_id": run_id},
                )
            except Exception:
                pass


def run_acceptance_review_batch(
    *,
    project_id: str,
    args: argparse.Namespace,
    client: CliClient,
    emit: Callable[[Any], None],
) -> int:
    drain = bool(getattr(args, "drain", False)) and not bool(getattr(args, "dry_run", False)) and not bool(getattr(args, "tasks", None))
    if not drain:
        rc, payload = _run_single_acceptance_batch(
            project_id=project_id, args=args, client=client,
            include_exempt=bool(getattr(args, "tasks", None) and args.force),
        )
        emit(payload)
        return rc

    max_batches = max(1, min(20, int(getattr(args, "max_batches", 5) or 5)))
    batches: list[dict[str, Any]] = []
    combined_settlements: dict[str, Any] = {}
    total_resumed = 0
    final_rc = 0
    stop_reason = "completed_max_batches"

    for _ in range(max_batches):
        rc, payload = _run_single_acceptance_batch(project_id=project_id, args=args, client=client)
        if payload.get("skipped") and (not rc or not batches):
            stop_reason = str(payload.get("reason") or "no_more_eligible_tasks")
            if not batches:
                emit(payload)
                return rc
            break
        batches.append(payload)
        total_resumed += int(payload.get("resumed_slots") or 0)
        s_map = ((payload.get("summary") or {}).get("settlements") or {}) if isinstance(payload.get("summary"), dict) else {}
        if isinstance(s_map, dict):
            combined_settlements.update(s_map)
        if rc != 0 or payload.get("interrupted") or payload.get("error"):
            final_rc = rc
            stop_reason = "interrupted" if payload.get("interrupted") else str(payload.get("error") or "batch_failed")
            break
        # Avoid infinite drain loop if a batch produced zero progress (e.g., all tasks deferred/skipped)
        if not s_map:
            stop_reason = "no_settlements_produced"
            break

    emit(
        {
            "ok": final_rc == 0,
            "drained": True,
            "batches_run": len(batches),
            "stop_reason": stop_reason,
            "resumed_slots": total_resumed,
            "summary": {"settlements": combined_settlements},
            "batches": batches,
        }
    )
    return final_rc
