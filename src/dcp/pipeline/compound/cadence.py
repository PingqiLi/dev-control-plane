"""Collect task signals and prepare bounded distillation dossiers."""
from __future__ import annotations

import json
import math
import subprocess
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dcp.core.db import StateDB
from dcp.core.engine import OperationEngine
from dcp.core.errors import ConflictError, ControlPlaneError
from dcp.core.projects import (
    ProjectSpec, is_compound_subfeature_enabled, resolve_compound_config, resolve_compound_summary_language,
)
from dcp.core.schema import check_exact_keys, require, sha256_json
from dcp.core.tasks import TERMINAL_TASK_STATES, TaskRecord
from dcp.core.tasks.path_inputs import delivered_paths
from dcp.pipeline.path_evidence import git_delivery_paths
from dcp.pipeline.patrol_signals import extract_historical_patterns
from dcp.pipeline.rework_evidence import parent_task_id, read_rework_facts, task_family_roots
from .backlog import evidence_dossier, recurring_roots, retain_examples
from .cards import (
    COMPOUND_CARD_STATUSES, CompoundCard, _DAY, _iso_timestamp,
    is_narrow_compound_path, load_compound_cards, scan_compound_card_drift,
)
from .evaluation import evaluate_lift as _roi_evaluation, prevention_metrics
from .state import (
    _governance, _open_governance, active_task_rows, archived_context_fingerprints, card_exposures,
    freeze_batch, load_compound_state, load_task_receipts, save_collection,
)


def _evidence_tasks(
    db: StateDB, pid: str, state: dict, ts: float, referenced: set[str], *, dossier: bool = False,
) -> dict[str, TaskRecord]:
    """Load active work, the ROI window and older tasks specifically cited by evidence."""
    needed = referenced.union(tid for family in state["pending_evidence"].values() for tid in family["task_ids"])
    tasks = {}
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        active = active_task_rows(conn, pid)
        if dossier:
            terminal = conn.execute("SELECT * FROM tasks WHERE project_id=? AND state='done' "
                                    "ORDER BY updated_at DESC, task_id LIMIT 200", (pid,))
        else:
            terminal = conn.execute("SELECT * FROM tasks WHERE project_id=? AND updated_at>=? "
                                    "AND state IN (SELECT value FROM json_each(?))",
                                    (pid, ts - 30 * _DAY, json.dumps(sorted(TERMINAL_TASK_STATES))))
        for rows in (active, terminal):
            for row in rows:
                tasks[row["task_id"]] = TaskRecord.from_row(row)
        # Old split parents are needed to retain family identity across the window boundary.
        needed.update(parent_task_id(t) for t in tasks.values())
        missing = needed - tasks.keys()
        while missing:
            parents = set()
            for row in conn.execute("SELECT * FROM tasks WHERE project_id=? AND task_id IN "
                                    "(SELECT value FROM json_each(?))", (pid, json.dumps(sorted(missing)))):
                task = tasks[row["task_id"]] = TaskRecord.from_row(row)
                parents.add(parent_task_id(task))
            missing = parents - tasks.keys()
    return tasks


def _card_health(loaded: dict, ts: float, days: int) -> dict:
    cards = loaded["cards"]
    health = dict.fromkeys(COMPOUND_CARD_STATUSES, 0)
    expired = []
    for card in cards:
        health[card.status] += 1
        if card.is_expired(ts, default_review_days=days):
            expired.append(card.card_id)
    return {**health, "invalid_cards": loaded["invalid_cards"], "total": len(cards), "expired": len(expired), "invalid": len(loaded["invalid_cards"]),
            "expired_card_ids": expired, "error": loaded["error"]}


_REJECTED = ("changes_requested", "rejected", "reject")


def _context_signals(task: TaskRecord) -> dict[str, tuple[str, float]]:
    # Store only fingerprints. An unrelated edit to a task must not recreate an
    # already distilled decision or make an old rejection count as recent again.
    ctx = task.context
    signals = {}
    reviews = [
        review for review in (ctx.get("last_acceptance_review"), ctx.get("review_feedback"))
        if isinstance(review, dict) and not review.get("infra_retryable") and review.get("verdict") in _REJECTED
    ]
    count = ctx.get("review_reject_count")
    if reviews or (isinstance(count, int) and count > 0) or ctx.get("review_verdict") in _REJECTED:
        times = [review.get("at") for review in reviews] + [ctx.get("first_reject_at")]
        at = max((t for t in times if type(t) in (int, float)), default=task.updated_at)
        signals["review_rejected"] = sha256_json([count, reviews, ctx.get("review_verdict")]), at
    decisions = ctx.get("decision_history") or ctx.get("human_decisions")
    if decisions:
        last = decisions[-1] if isinstance(decisions, list) else None
        at = last.get("at") if isinstance(last, dict) else None
        signals["human_decision"] = sha256_json(decisions), at if type(at) in (int, float) else task.updated_at
    if task.failure_count or ctx.get("rework_priority") or ctx.get("locked_rework_findings"):
        fingerprint = sha256_json([task.failure_count, ctx.get("rework_priority"), ctx.get("locked_rework_findings")])
        signals["rework"] = fingerprint, task.updated_at
    return signals


def _audit_signals(entry: dict) -> list[str]:
    action = entry["action"].casefold()
    if action == "task.requeue" and entry.get("actor") == "dependency_discovered":
        return []
    diff = entry["diff"] if isinstance(entry["diff"], dict) else {}
    signals = []
    if "reject" in action or ("review" in action and diff.get("verdict") in _REJECTED):
        signals.append("review_rejected")
    verb = action.rsplit(".", 1)[-1]
    if verb in ("escalate", "decision"):
        signals.append("human_decision")
    before = diff.get("state")
    before = before.get("before") if isinstance(before, dict) else None
    if verb in ("rework", "requeued_for_converging_rework") or ("requeue" in action and before in (None, "claimed", "awaiting_acceptance", "escalated")):
        signals.append("rework")
    return signals


def _add_evidence(members: dict, task_id: str, signal: str, at: float, revision: int) -> None:
    item = members.setdefault(task_id, {"first_seen_at": at, "last_seen_at": at, "signals": []})
    item["first_seen_at"] = min(at, item["first_seen_at"])
    item["last_seen_at"] = max(at, item["last_seen_at"])
    item["revision"] = revision
    if signal not in item["signals"]:
        item["signals"].append(signal)


def _group_evidence(members: dict, roots: dict) -> dict:
    grouped: dict = {}
    for tid, evidence in members.items():
        grouped.setdefault(roots[tid], {})[tid] = evidence
    pending = {}
    for root, group in grouped.items():
        signals = sorted({signal for item in group.values() for signal in item["signals"]})
        pending[root] = {
            "task_ids": sorted(group), "signals": signals,
            "first_seen_at": min(item["first_seen_at"] for item in group.values()),
            "last_seen_at": max(item["last_seen_at"] for item in group.values()),
            "has_rejection": "review_rejected" in signals, "has_decision": "human_decision" in signals,
        }
        pending[root]["revision"] = sum(item.get("revision", 0) for item in group.values())
        # Keep provenance for split families: reparenting one member or marking
        # it as governance must not transfer its rejection to the other members.
        if len(group) > 1:
            pending[root]["members"] = group
    return pending


def _pending_members(pending: dict, tasks: dict) -> dict:
    members = {}
    for family in pending.values():
        if "pattern" in family:
            continue
        for tid in family["task_ids"]:
            if tid in tasks:
                member = family.get("members", {}).get(tid, family)
                members[tid] = {k: member[k] for k in ("first_seen_at", "last_seen_at", "signals")}
                members[tid]["revision"] = member.get("revision", 0)
                members[tid]["signals"] = list(member["signals"])
    return members


_HISTORY_FAMILY_LIMIT = 256
# Each wiring window contains up to 200 verification runs, deliveries and acceptance reviews apiece.
_HISTORY_SOURCE_LIMIT = 600


def _remember_pattern_sources(versions: dict, key: str, row: dict, task_ids: list[str], ts: float,
                              already_pending: bool) -> str | None:
    sources = row.get("commit_ids", row.get("run_ids", task_ids))
    current = set(sources)
    previous = versions.get(key, {})
    if isinstance(previous, str):
        # A legacy hash cannot distinguish new arrivals from old sources rolling off.
        # Baseline consumed windows and refresh changed evidence already in the queue.
        old_row = {k: v for k, v in row.items() if k != "commit_ids"}
        seen = [] if already_pending and previous != sha256_json([old_row, task_ids[:32]]) else sources
    else:
        seen = previous.get("sources", [])
    remembered = [source for source in seen if source not in current] + sources
    versions[key] = {"sources": remembered[-_HISTORY_SOURCE_LIMIT:], "last_seen_at": ts}
    return None if current.issubset(seen) else sha256_json(sources)


def _historical_families(patterns: dict, state: dict, tasks: dict, ts: float) -> dict:
    pending = {key: family for key, family in state["pending_evidence"].items() if "pattern" in family}
    versions = state.setdefault("historical_versions", {})
    for kind, rows in patterns.items():
        for row in rows[:20]:
            identity = row.get("path") or row.get("files") or row["pattern"]
            key = f"history/{kind}/{sha256_json(identity)}"
            task_ids = [tid for tid in row["task_ids"] if tid in tasks]
            if not task_ids:
                continue
            version = _remember_pattern_sources(versions, key, row, task_ids, ts, key in pending)
            if version is None:
                if key in pending and not any(tid in tasks for tid in pending[key]["task_ids"]):
                    pending[key] = {**pending[key], "task_ids": task_ids[:32]}
                continue
            details = {k: v for k, v in row.items() if k not in ("task_ids", "source_version", "commit_ids")}
            for field in ("run_ids", "aggregate_keys"):
                if field in details:
                    details[field] = details[field][:32]
            pending[key] = {"task_ids": task_ids[:32],
                            "signals": [kind], "pattern": details, "version": version,
                            "first_seen_at": pending.get(key, {}).get("first_seen_at", ts), "last_seen_at": ts,
                            "has_rejection": False, "has_decision": False}
    if len(versions) > _HISTORY_FAMILY_LIMIT:
        def recency(key):
            entry = versions[key]
            return (entry["last_seen_at"] if isinstance(entry, dict) else float("-inf"), key)
        state["historical_versions"] = {k: versions[k] for k in sorted(versions, key=recency)[-_HISTORY_FAMILY_LIMIT:]}
    return {k: family for k, family in pending.items() if any(tid in tasks for tid in family["task_ids"])}


def _task_metrics(tasks: dict, rejected: dict, ts: float, ratio: float) -> tuple[dict, dict]:
    days = set()
    total = 0
    domains: dict = {}
    models: dict = {}
    for tid, task in tasks.items():
        done = task.state == "done" and task.updated_at >= ts - 14 * _DAY
        rejection = tid in rejected
        if not done and not rejection:
            continue
        if done:
            total += 1
            days.add(datetime.fromtimestamp(task.updated_at, UTC).date())
        model = task.context.get("author_model")
        for groups, key in ((domains, tid.partition("-")[0]), (models, model if isinstance(model, str) else "unknown")):
            group = groups.setdefault(key, {"done_14d": 0, "rejected_tasks_14d": 0})
            group["done_14d"] += int(done)
            group["rejected_tasks_14d"] += int(rejection)
    average = round(total / len(days), 2) if days else 0.0
    return (
        {"done_14d": total, "active_days_14d": len(days), "done_per_active_day_14d": average,
         "dynamic_fast_done_threshold": min(12, max(4, math.ceil(average * ratio)))},
        {"by_domain": domains, "by_author_model": models},
    )


_COHORTS = ("injected", "holdout", "unmatched")


def _cohort_totals(summaries: Sequence[dict]) -> dict:
    totals = {}
    for cohort in _COHORTS:
        done_key = f"{cohort}_done_30d"
        pass_key = f"{cohort}_first_pass_30d"
        done = totals[done_key] = sum(s.get(done_key, 0) for s in summaries)
        passed = totals[pass_key] = sum(s.get(pass_key, 0) for s in summaries)
        totals[f"{cohort}_first_pass_rate"] = round(passed / done, 3) if done else None
    return totals


def _roi_summary(cards: Sequence[CompoundCard], tasks: dict, rejected_ids: set[str], rework_times: dict,
                 receipts: dict, ts: float, *, facts: dict) -> dict:
    metrics = {card.card_id: dict.fromkeys(("hit_tasks_30d", "done_tasks_30d", "first_pass_done_30d",
                                            "rework_after_inject_30d"), 0) for card in cards}
    cohorts = _cohort_totals([])
    for tid, task in tasks.items():
        receipt = receipts.get(tid, {})
        exposures = card_exposures(receipt)
        at = rework_times.get(tid)
        recent = task.updated_at >= ts - 30 * _DAY
        if not recent and at is None and receipt.get("recorded_at", 0) < ts - 30 * _DAY:
            continue
        done = recent and task.state == "done"
        rework = bool(task.context.get("review_reject_count") or tid in rejected_ids or at is not None)
        first_pass = done and not rework
        cohort = "injected" if exposures else "holdout" if receipt.get("holdout") else "unmatched"
        fact = facts[tid]
        # Preserve old unlinked activity counters for existing consumers. Only
        # the dated cohort projection below is usable for a prevention study.
        linked = fact.first_submit is not None or fact.completed is not None or task.context.get("first_reject_at") is not None
        if linked:
            cohort = fact.cohort
            done = fact.completed is not None and fact.completed >= ts - 30 * _DAY
            first_pass = done and fact.first_pass is True
        if cohort in _COHORTS:
            cohorts[f"{cohort}_done_30d"] += int(done)
            cohorts[f"{cohort}_first_pass_30d"] += int(first_pass)
        for card_id, exposure in exposures.items():
            if card_id in metrics:
                counts = metrics[card_id]
                counts["hit_tasks_30d"] += 1
                eligible = not linked or (cohort == "injected" and card_id in fact.versions)
                counts["done_tasks_30d"] += int(done and eligible)
                counts["first_pass_done_30d"] += int(first_pass and eligible)
                counts["rework_after_inject_30d"] += int(at is not None and at > exposure["first_injected_at"])
    for card in cards:
        counts = metrics[card.card_id]
        done = counts["done_tasks_30d"]
        rate = round(counts["first_pass_done_30d"] / done, 3) if done else None
        counts.update(first_pass_rate=rate,
                      low_effectiveness=counts["rework_after_inject_30d"] >= 2 or (done >= 3 and rate < 0.5),
                      zero_hit_30d=card.status == "active" and counts["hit_tasks_30d"] == 0
                      and ts - _iso_timestamp(card.verified_at) >= 14 * _DAY)
    totals = _cohort_totals([cohorts])
    prevention = prevention_metrics(facts.values(), cards, now=ts)
    return {**totals, "card_metrics": metrics, "prevention": prevention, "evaluation": prevention["evaluation"],
            "low_effectiveness_cards": sorted(cid for cid, m in metrics.items() if m["low_effectiveness"]),
            "zero_hit_cards": sorted(cid for cid, m in metrics.items() if m["zero_hit_30d"])}


def _collect_audit_pages(db: StateDB, pid: str, state: dict, ts: float) -> tuple[list, int]:
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        return _read_audit_pages(db, pid, state, ts)


def _read_audit_pages(db, pid, state, ts):
    cursor = state["cursor_audit_seq"]
    gap = db.kv_get(pid, "compound", "audit_gap_before_seq")
    if gap and gap[1] > cursor:
        marker = {"kind": "audit_pruned", "after_seq": cursor, "through_seq": gap[1]}
        if marker not in state["coverage_gaps"]:
            state["coverage_gaps"] = (state["coverage_gaps"] + [marker])[-20:]
    new_events = 0
    audit_signals = []
    for _ in range(10):
        page = db.list_audit(pid, after_seq=cursor, limit=500)
        for entry in page:
            tid = entry["entity_id"]
            if entry["entity_type"] == "task":
                for signal in _audit_signals(entry):
                    audit_signals.append((tid, signal, entry["created_at"]))
        if page:
            cursor = page[-1]["audit_id"]
        new_events += len(page)
        if len(page) < 500:
            if gap:
                cursor = max(cursor, gap[1])
            break
    else:
        state["coverage_gaps"] = (state["coverage_gaps"] + [
            {"kind": "page_cap_reached", "after_seq": cursor, "at": ts}
        ])[-20:]
    state["cursor_audit_seq"] = cursor
    return audit_signals, new_events


def collect_compound_evidence(
    db: StateDB, spec: ProjectSpec, *, now: float | None = None,
    repo_dir: str | Path | None = None, require_enabled: bool = True,
) -> dict[str, Any]:
    if require_enabled and not is_compound_subfeature_enabled(spec.config, "collect"):
        raise ConflictError("compound collect is disabled for project")
    ts = time.time() if now is None else now
    pid = spec.project_id
    cfg = resolve_compound_config(spec.config)
    version, state = load_compound_state(db, pid)
    new_signals, new_events = _collect_audit_pages(db, pid, state, ts)

    # Read the board after the last audit page so newly created tasks can be
    # resolved before advancing the cursor past their first events.
    patterns = extract_historical_patterns(db, pid, limit=200, include_sources=True, pair_path_limit=64)
    cited = {tid for rows in patterns.values() for row in rows[:20] for tid in row["task_ids"]}
    cited.update(tid for tid, _, _ in new_signals)
    all_tasks = _evidence_tasks(db, pid, state, ts, cited)
    roots = task_family_roots(all_tasks)
    tasks = {tid: t for tid, t in all_tasks.items() if not _governance(t)}
    members = _pending_members(state["pending_evidence"], tasks)
    # Undated context counters and task.updated_at cannot establish when a rejection happened.
    rework_times = state.get("last_dated_rework_at", {})
    for tid, signal, at in new_signals:
        if signal in ("review_rejected", "rework") and at <= ts:
            rework_times[tid] = max(at, rework_times.get(tid, at))
    previous = state.get("context_signal_fingerprints", {})
    archived = archived_context_fingerprints(db, pid, all_tasks.keys() - previous.keys())
    previous = previous | archived
    fingerprints = {tid: entry for tid, entry in previous.items() if tid not in all_tasks}
    for tid, task in tasks.items():
        ctx = task.context
        dated = [ctx.get("first_reject_at")]
        for review in (ctx.get("review_feedback"), ctx.get("last_acceptance_review")):
            if isinstance(review, dict) and review.get("verdict") in _REJECTED and not review.get("infra_retryable"):
                dated.append(review.get("at"))
        for at in dated:
            if type(at) in (int, float) and at <= ts:
                rework_times[tid] = max(rework_times.get(tid, at), at)
        signals = _context_signals(task)
        if signals:
            fingerprints[tid] = {signal: value[0] for signal, value in signals.items()}
        for signal, (fingerprint, at) in signals.items():
            if previous.get(tid, {}).get(signal) == fingerprint:
                continue
            new_signals.append((tid, signal, at))
    rejected = state.get("last_rejected_at", {})
    for tid, signal, at in new_signals:
        if tid in tasks:
            _add_evidence(members, tid, signal, at, version + 1)
            if signal == "review_rejected":
                rejected[tid] = max(rejected.get(tid, at), at)

    # Remember the previous board snapshot independently of the two run counters.
    # Clearing a counter on a run must not re-enroll unchanged completed tasks.
    done = {tid for tid, task in tasks.items() if task.state == "done"}
    newly_done = done.difference(state.get("observed_done_task_ids", ()))
    for mode in ("fast", "slow"):
        key = f"done_task_ids_since_{mode}"
        baselines = [state["last_slow_run_at"]]
        if mode == "fast":
            baselines.append(state["last_fast_run_at"])
        since = max((value for value in baselines if value is not None), default=None)
        additions = {tid for tid in newly_done if since is None or tasks[tid].updated_at > since}
        # Keep older completions outside the read window until their batch is submitted.
        state[key] = sorted(set(state[key]).difference(all_tasks.keys() - tasks.keys()) | additions)
    rejected = {tid: at for tid, at in rejected.items() if tid in tasks and at >= ts - 30 * _DAY}
    recent_rejections = {tid: at for tid, at in rejected.items() if at >= ts - 14 * _DAY}
    velocity, kpis = _task_metrics(tasks, recent_rejections, ts, cfg["fast_done_ratio"])
    loaded = load_compound_cards(spec, repo_dir=repo_dir, now=ts)
    drift = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
    health = _card_health(loaded, ts, cfg["card_review_days"]) | {"broken_anchor_count": drift["broken_anchor_count"]}
    rejected_ids = set(rejected).union(tid for tid, signals in fingerprints.items() if "review_rejected" in signals or "rework" in signals)
    rework_times = {tid: at for tid, at in rework_times.items() if tid in tasks and ts - 30 * _DAY <= at <= ts}
    state["last_dated_rework_at"] = rework_times
    receipts = load_task_receipts(db, pid, tasks)
    facts = read_rework_facts(db, pid, tasks, receipts, now=ts, roots=roots)
    roi = _roi_summary(loaded["cards"], tasks, rejected_ids, rework_times, receipts, ts, facts=facts)
    roi["timing"] = {group: sum(f.cohort == group for f in facts.values())
                     for group in (*_COHORTS, "late", "unknown")}
    if state["first_seen_at"] is None:
        state["first_seen_at"] = ts
    pending = _group_evidence(members, roots) | _historical_families(patterns, state, tasks, ts)
    retain_examples(pending, state["pending_evidence"], tasks)
    state.update(
        last_collect_at=ts, observed_done_task_ids=sorted(done), last_rejected_at=rejected,
        context_signal_fingerprints=fingerprints, velocity=velocity, kpis=kpis, card_health=health,
        pending_evidence=pending, card_drift=drift, roi_summary=roi,
    )
    save_collection(db, pid, version, state, tasks, archived, ts)
    return {"project_id": pid, "collected_at": ts, "new_audit_events": new_events, "cursor_audit_seq": state["cursor_audit_seq"],
            "coverage_gaps": state["coverage_gaps"], "velocity": velocity, "card_health": health,
            "card_drift": drift, "roi_summary": roi,
            "triggers": evaluate_compound_triggers(state, spec.config, now=ts, open_governance_tasks=_open_governance(all_tasks.values()))}


def evaluate_compound_triggers(
    state: dict[str, Any], config: dict[str, Any] | None, *, now: float | None = None,
    open_governance_tasks: int | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    cfg = resolve_compound_config(config)
    families = state.get("pending_evidence") or {}
    rejected = sum(f.get("has_rejection") is True and f["last_seen_at"] >= ts - _DAY for f in families.values())
    fast_done = len(state.get("done_task_ids_since_fast") or [])
    slow_done = len(state.get("done_task_ids_since_slow") or [])
    threshold = (state.get("velocity") or {}).get("dynamic_fast_done_threshold", 4)
    reasons = []
    if rejected >= cfg["fast_min_independent_families"]:
        reasons.append("independent_rejections")
    fast_families = [f for f in families.values() if "pattern" not in f]
    if fast_done >= threshold and fast_families:
        reasons.append("fast_done_threshold")
    condition_met = bool(reasons)
    blocked = []
    runs = sum(t >= ts - _DAY for t in state.get("fast_run_timestamps") or [])
    if condition_met:
        earliest = min(f["first_seen_at"] for f in fast_families)
        if cfg["fast_coalesce_seconds"] > 0 and ts - earliest < cfg["fast_coalesce_seconds"]:
            blocked.append("coalescing")
        last_fast = state.get("last_fast_run_at")
        if last_fast is not None and ts - last_fast < cfg["fast_cooldown_seconds"]:
            blocked.append("cooldown")
        if runs >= cfg["fast_max_runs_per_24h"]:
            blocked.append("daily_budget_exhausted")
    fast_due = condition_met and not blocked
    last_slow = state.get("last_slow_run_at")
    baseline = state.get("first_seen_at") if last_slow is None else last_slow
    elapsed = ts - baseline if baseline is not None else 0.0
    health = state.get("card_health") or {}
    volume_due = slow_done >= cfg["slow_done_threshold"] and (last_slow is None or elapsed >= cfg["slow_min_interval_seconds"])
    cadence_due = elapsed >= cfg["slow_max_interval_seconds"] and bool(health.get("active") or health.get("expired") or families)
    if volume_due:
        reasons.append("slow_done_threshold")
    if cadence_due:
        reasons.append("slow_max_interval")
    pending = sum(p.get("status", "pending") == "pending" for p in state.get("pending_proposals") or [])
    pending += state.get("pending_overflow_count", 0)
    pause_on_backlog = bool(cfg["pause_distill_on_backlog"])
    hygiene_checks = {
        "broken_anchors": health.get("broken_anchor_count", 0) >= 1,
        "expired_cards": health.get("expired", 0) >= cfg["slow_expired_cards_threshold"],
        "invalid_cards": health.get("invalid", 0) >= 1,
        "pending_proposals_backlog": (not pause_on_backlog) and pending >= cfg["slow_pending_proposals_threshold"],
    }
    hygiene_reasons = [reason for reason, due in hygiene_checks.items() if due]
    hygiene_due = bool(hygiene_reasons) and (last_slow is None or elapsed >= 21600)
    if hygiene_due:
        reasons.extend(hygiene_reasons)
    slow_due = volume_due or cadence_due or hygiene_due
    backlog_blocked: list[str] = []
    if pause_on_backlog:
        if (
            cfg["auto_create_governance_tasks"]
            and open_governance_tasks is not None
            and open_governance_tasks >= cfg["max_open_governance_tasks"]
        ):
            backlog_blocked.append("governance_quota_full")
        if pending >= cfg["slow_pending_proposals_threshold"]:
            backlog_blocked.append("proposal_backlog_full")
        if backlog_blocked:
            fast_due = False
            slow_due = False
            for reason in backlog_blocked:
                if reason not in blocked:
                    blocked.append(reason)
    return {
        "due": slow_due or fast_due, "recommended_mode": "slow" if slow_due else "fast" if fast_due else None,
        "paused_for_backlog": bool(backlog_blocked), "backlog_blocked_reasons": backlog_blocked,
        "fast": {"due": fast_due, "condition_met": condition_met, "blocked_reasons": blocked,
                 "pending_families": len(fast_families), "rejected_families_24h": rejected,
                 "done_since_last_fast": fast_done, "dynamic_fast_done_threshold": threshold, "runs_24h": runs},
        "slow": {"due": slow_due, "volume_due": volume_due, "cadence_due": cadence_due,
                 "hygiene_due": hygiene_due, "hygiene_reasons": hygiene_reasons,
                 "done_since_last_slow": slow_done, "elapsed_seconds": elapsed},
        "reasons": reasons + blocked,
    }


def _object_schema(properties: dict) -> dict:
    # OpenAI/Codex strict structured outputs require every property in `required`
    # and disallow unsupported regex lookaheads / array maxItems constraints.
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties.keys()),
        "additionalProperties": False,
    }


_STRING = {"type": "string"}
_OPT_STRING = {"type": ["string", "null"]}
_STRINGS = {"type": "array", "items": _STRING}
_PROPOSAL_KINDS_ALL = ("solution_card", "guard_test", "rubric_update", "process_fix")
_PROPOSAL_KINDS_LEAN = ("solution_card", "rubric_update", "process_fix")


def _proposal_schema(kinds: Sequence[str]) -> dict[str, Any]:
    return _object_schema({
        "kind": {"type": "string", "enum": list(kinds)},
        "title": _STRING,
        "plain_summary": _STRING,
        "target_paths": _STRINGS,
        "mechanism": _STRING,
        "check": _STRING,
        "evidence_tasks": _STRINGS,
        "rationale": _STRING,
        "card_id": _OPT_STRING,
    })


_PROPOSAL = _proposal_schema(_PROPOSAL_KINDS_ALL)
_RETIRE = _object_schema({
    "card_id": _STRING,
    "recommended_status": {"type": "string", "enum": list(COMPOUND_CARD_STATUSES[1:])},
    "reason": _STRING,
    "superseded_by": _OPT_STRING,
})
_MERGE = _object_schema({"source_card_ids": _STRINGS, "target_card_id": _STRING, "target_path": _STRING,
                         "mechanism": _STRING, "check": _STRING, "reason": _STRING})
_RENEW = _object_schema({"card_id": _STRING, "reason": _STRING})


def _distill_schema_for_kinds(kinds: Sequence[str]) -> dict[str, Any]:
    return _object_schema({
        "mode": {"type": "string", "enum": ["fast", "slow"]},
        "summary": _STRING,
        "proposals": {"type": "array", "items": _proposal_schema(kinds)},
        "retire_candidates": {"type": "array", "items": _RETIRE},
        "merge_candidates": {"type": "array", "items": _MERGE},
        "renew_candidates": {"type": "array", "items": _RENEW},
        "no_action_reason": _OPT_STRING,
        "dossier_sha256": _OPT_STRING,
    })


COMPOUND_DISTILL_SCHEMA: dict[str, Any] = _distill_schema_for_kinds(_PROPOSAL_KINDS_ALL)
_COMPOUND_DISTILL_SCHEMA_LEAN: dict[str, Any] = _distill_schema_for_kinds(_PROPOSAL_KINDS_LEAN)


def build_compound_distill_schema(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the strict JSON schema matching project compound proposal policy."""
    cfg = resolve_compound_config(config)
    return COMPOUND_DISTILL_SCHEMA if cfg["allow_guard_test_proposals"] else _COMPOUND_DISTILL_SCHEMA_LEAN
_REPORT_ARRAY_CAPS = {"report.proposals": 8, "report.retire_candidates": 20,
                      "report.merge_candidates": 10, "report.renew_candidates": 20}


def _check_report_field(value: Any, schema: dict, label: str) -> None:
    kind = schema["type"]
    if kind == "object":
        props = schema["properties"]
        optional = {k for k, sub in props.items() if sub.get("type") == ["string", "null"]}
        required = set(props) - optional
        require(isinstance(value, dict) and all(isinstance(k, str) for k in value), f"{label} must be a JSON object")
        obj = check_exact_keys(value, required, label, optional=optional)
        for key, item in obj.items():
            _check_report_field(item, props[key], f"{label}.{key}")
    elif kind == "array":
        require(isinstance(value, list), f"{label} must be an array")
        cap = _REPORT_ARRAY_CAPS.get(label)
        if cap is not None:
            require(len(value) <= cap, f"{label} has too many items")
        for i, item in enumerate(value):
            _check_report_field(item, schema["items"], f"{label}[{i}]")
    elif value is not None or kind != ["string", "null"]:
        require(isinstance(value, str), f"{label} must be a string")
        if "enum" in schema:
            require(value in schema["enum"], f"invalid {label}")
        if ".target_paths[" in label or label.endswith(".target_path"):
            require(is_narrow_compound_path(value), f"{label} must be a narrow path")


def _normalized_distill_report(raw: Any) -> dict[str, Any]:
    require(isinstance(raw, dict), "report must be a JSON object")
    report = {"merge_candidates": [], "renew_candidates": [], **raw}
    _check_report_field(report, COMPOUND_DISTILL_SCHEMA, "report")
    for idx, proposal in enumerate(report["proposals"]):
        require(bool(proposal["title"].strip()), f"report.proposals[{idx}].title must be non-empty")
        plain = proposal["plain_summary"]
        require(isinstance(plain, str) and bool(plain.strip()),
                f"report.proposals[{idx}].plain_summary must be a non-empty string")
        require(len(plain.strip()) <= 400, f"report.proposals[{idx}].plain_summary exceeds 400 characters")
    for candidate in report["merge_candidates"]:
        ids = candidate["source_card_ids"]
        require(len(set(ids)) >= 2 and all(cid.strip() for cid in ids),
                "merge_candidates require at least two distinct non-empty source_card_ids")
    return report


def validate_compound_distill_report(raw: Any) -> dict[str, Any]:
    """Validate both versions, preserving the supplied wire format for CLI callers."""
    _normalized_distill_report(raw)
    return raw


def _case_summary(task: TaskRecord) -> str:
    for review in (task.context.get("review_feedback"), task.context.get("last_acceptance_review")):
        if isinstance(review, dict) and review.get("verdict") in _REJECTED:
            summaries = review.get("summaries")
            for summary in summaries if isinstance(summaries, list) else ():
                if isinstance(summary, str) and summary.strip():
                    return summary[:300]
    decisions = task.context.get("decision_history") or task.context.get("human_decisions")
    if isinstance(decisions, list) and decisions and isinstance(decisions[-1], dict):
        summary = decisions[-1].get("summary")
        if isinstance(summary, str) and summary.strip():
            return summary[:300]
    return task.title[:300]


def _case_paths(task: TaskRecord, db: StateDB, repo) -> dict:
    """Use a bound delivery receipt or recover the exact target diff for sampled cases."""
    plan = [p for p in task.planned_paths if is_narrow_compound_path(p)][:8]
    if task.state not in ("done", "awaiting_acceptance"):
        return {"owned_paths": plan}  # Unfinished case, keep its legacy planning-only schema.
    result = {"owned_paths": [], "planned_paths": plan, "path_basis": "unknown"}
    operation_id = task.context.get("last_settled_operation_id")
    if not isinstance(operation_id, str) or not operation_id:
        return result
    try:
        operation = OperationEngine(db).get(task.project_id, operation_id)
        if (operation.kind != "deliver" or operation.state != "succeeded"
                or not isinstance(operation.payload, dict) or operation.payload.get("task_id") != task.task_id
                or not isinstance(operation.result, dict) or operation.result.get("delivered") is not True):
            return result
        merge = operation.result.get("merge")
        if not isinstance(merge, dict) or merge.get("merged") is not True:
            return result
        commit = merge.get("new_head_sha") or merge.get("sha")
        if not commit:
            return result
        evidence = delivered_paths(task, expected_commit=commit, trusted=True)
        if evidence.status == "stale":
            return result
        if not evidence.verified:
            if not repo or not merge.get("old_base_sha"):
                return result
            evidence = git_delivery_paths(repo, base_sha=merge["old_base_sha"], commit_sha=commit)
        sample = [p for p in evidence.paths if is_narrow_compound_path(p)][:8]
        result.update(owned_paths=sample, path_basis="delivery", delivered_commit=evidence.commit_sha,
                      omitted_paths=len(evidence.paths) - len(sample))
    except (ControlPlaneError, OSError, ValueError, subprocess.SubprocessError):
        # Incomplete or pruned receipts cannot be replaced by today's task plan.
        pass
    return result


def _case_batch(tasks: list[TaskRecord], pending: dict, mode: str, limit: int, *, db, repo) -> list[dict]:
    by_id = {t.task_id: t for t in tasks if not _governance(t)}
    recurrent = recurring_roots(pending)
    ranked = sorted(pending.items(), key=lambda item: (
        item[0] not in recurrent,
        not (item[1]["has_rejection"] or item[1]["has_decision"]), -item[1]["last_seen_at"], item[0],
    ))
    cases = []
    for root, family in ranked:
        members = [by_id[tid] for tid in family["task_ids"] if tid in by_id]
        if not members:
            continue
        if "pattern" in family:
            if mode == "slow":
                cases.append({"root_task_id": root, "task_ids": [t.task_id for t in members],
                              "signals": family["signals"], "pattern": family["pattern"]})
                if len(cases) == limit:
                    return cases
            continue
        members = sorted(members, key=lambda t: t.task_id)[:32]
        records = family.get("members", {})
        signals = {s for t in members for s in records.get(t.task_id, family)["signals"]}
        sample = max(members, key=lambda t: (t.updated_at, t.task_id))
        cases.append({"root_task_id": root, "task_ids": [t.task_id for t in members],
                      "summary": _case_summary(sample), **_case_paths(sample, db, repo), "signals": [
                          s for s in ("review_rejected", "human_decision", "rework") if s in signals
                      ],
                      "has_rejection": "review_rejected" in signals, "has_decision": "human_decision" in signals})
        if len(cases) >= limit:
            return cases
    if mode == "slow":
        included = {c["root_task_id"] for c in cases}
        roots = task_family_roots(by_id)
        completed = sorted((t for t in by_id.values() if t.state == "done"), key=lambda t: (-t.updated_at, t.task_id))
        for task in completed:
            root = roots[task.task_id]
            if root not in included:
                included.add(root)
                cases.append({"root_task_id": root, "task_ids": [task.task_id], "summary": task.title[:300],
                              **_case_paths(task, db, repo), "signals": ["done"],
                              "has_rejection": False, "has_decision": False})
                if len(cases) >= limit:
                    break
    return cases


def build_compound_distill_dossier(
    db: StateDB, spec: ProjectSpec, *, mode: str = "auto", now: float | None = None,
    repo_dir: str | Path | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    require(mode in ("auto", "fast", "slow"), "invalid compound distillation mode")
    ts = time.time() if now is None else now
    cfg = resolve_compound_config(spec.config)
    _, state = load_compound_state(db, spec.project_id)
    loaded = load_compound_cards(spec, repo_dir=repo_dir, now=ts)
    health = _card_health(loaded, ts, cfg["card_review_days"])
    drift = scan_compound_card_drift(spec, loaded["cards"], repo_dir=repo_dir)
    health["broken_anchor_count"] = drift["broken_anchor_count"]
    tasks = list(_evidence_tasks(db, spec.project_id, state, ts, set(), dossier=True).values())
    open_gov = _open_governance(tasks)
    triggers = evaluate_compound_triggers(
        {**state, "card_health": health, "card_drift": drift}, spec.config, now=ts, open_governance_tasks=open_gov,
    )
    roi = state["roi_summary"]
    metrics = roi.get("card_metrics", {})
    if mode == "auto":
        mode = triggers["recommended_mode"] or "fast"
    cards = [{"id": c.card_id, "path": c.rel_path, "verified_at": c.verified_at,
              "check": c.check, "domain": c.domain, "guard_test": c.guard_test,
              "mechanism": c.mechanism, "applies_to_paths": list(c.applies_to_paths[:4]),
              "hit_tasks_30d": metrics.get(c.card_id, {}).get("hit_tasks_30d", 0),
              "rework_after_inject_30d": metrics.get(c.card_id, {}).get("rework_after_inject_30d", 0),
              "expired": c.is_expired(ts, default_review_days=cfg["card_review_days"])}
             for c in loaded["cards"] if c.status == "active"]
    roi_totals = _cohort_totals([roi])
    if "prevention" in roi:
        for label in _COHORTS:
            group = roi["prevention"]["cohorts"][label]
            roi_totals[label + "_done_30d"] = group["completed"]
            roi_totals[label + "_first_pass_30d"] = group["first_pass"]
            roi_totals[label + "_first_pass_rate"] = group["first_pass_rate"]
    body = {
        "project_id": spec.project_id, "mode": mode,
        "summary_language": resolve_compound_summary_language(spec.config),
        "policy": {
            "allow_guard_test_proposals": cfg["allow_guard_test_proposals"],
            "min_evidence_tasks_for_proposal": cfg["min_evidence_tasks_for_proposal"],
            "pause_distill_on_backlog": cfg["pause_distill_on_backlog"],
        },
        "cases": _case_batch(tasks, state["pending_evidence"], mode, cfg["max_cases_per_batch"], db=db,
                             repo=repo_dir or (spec.config.get("verify") or {}).get("repo_path")
                             or (spec.config.get("goal_catalog") or {}).get("repo_path")),
        "card_drift": {key: drift[key][:20] for key in ("broken_anchor_cards", "crowded_dirs")},
        "roi_summary": {**roi_totals, "evaluation": roi["evaluation"] if "prevention" in roi else _roi_evaluation({}),
                        **{key: roi.get(key, [])[:20] for key in ("low_effectiveness_cards", "zero_hit_cards")}},
        "pending_proposals": [{key: p.get(key) for key in ("proposal_id", "kind", "title", "target_paths", "status")}
                              for p in state["pending_proposals"]],
        "active_cards": cards, "velocity": {
            k: state["velocity"][k] for k in ("done_14d", "active_days_14d", "done_per_active_day_14d",
                                              "dynamic_fast_done_threshold") if k in state["velocity"]
        }, "card_health": health,
        "coverage_gaps": [{k: gap[k] for k in ("kind", "after_seq", "at") if k in gap}
                          for gap in state["coverage_gaps"][-20:]],
        "open_governance_tasks": open_gov, "max_open_governance_tasks": cfg["max_open_governance_tasks"],
    }
    body.update(evidence_dossier(body["cases"], state["pending_evidence"]))
    family_map = task_family_roots({t.task_id: t for t in tasks})
    body["member_roots"] = {tid: family_map[tid] for case in body["cases"] for tid in case["task_ids"]}
    families = {}
    for case in body["cases"]:
        key = case["root_task_id"]
        if key in state["pending_evidence"]:
            families[key] = sha256_json(state["pending_evidence"][key])
    body["batch_families"] = families
    # Freeze the completion counters separately so arrivals during inference survive submission.
    counters = {key: state[key] for key in ("done_task_ids_since_fast", "done_task_ids_since_slow")}
    body["completion_sha256"] = sha256_json(counters)
    body["config_sha256"] = sha256_json(cfg)
    body["previous_run_id"] = state["recent_runs"][-1].get("run_id") if state["recent_runs"] else None
    # Trigger diagnostics follow the clock. Only the resolved mode belongs to the batch identity.
    digest = sha256_json(body)
    if not dry_run:
        mechanisms = {}
        for samples in body["failure_examples"].values():
            for item in samples:
                if item["mechanism_id"] and item["trigger"]:
                    mechanisms.setdefault(item["task_id"], []).append(item["mechanism_id"])
        freeze_batch(db, spec.project_id, digest, {
            "member_mechanisms": mechanisms,
            "mode": mode, "families": families, "member_roots": body["member_roots"],
            "cases": {c["root_task_id"]: c["task_ids"] for c in body["cases"]},
            **counters,
        })
    return {**body, "triggers": triggers, "dossier_sha256": digest}
