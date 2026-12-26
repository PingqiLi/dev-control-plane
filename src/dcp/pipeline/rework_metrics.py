"""Aggregate observed family outcomes and stage durations without exposing task data."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable
from math import floor

from .rework_evidence import DAY, ReworkFact

_INTERVALS = ("first_submit_to_complete", "first_reject_to_complete", "reject_to_resubmit",
              "review_queue", "review_execution", "escalation_to_decision", "ready_to_decision", "decision_to_resubmit")
_REASONS = {"within_budget", "signoff_required", "shrinking_checklist", "fewer_blockers", "eligible_followup",
            "blockers_remaining", "chain_limit", "no_findings", "split_not_authorized"}


def _distribution(samples):
    ordered = sorted(samples)

    def percentile(p):
        if not ordered:
            return None
        x = p * (len(ordered) - 1)
        i = floor(x)
        return round(ordered[i] + (x-i) * (ordered[min(i+1, len(ordered)-1)] - ordered[i]), 3)

    return {"n": len(ordered), "p50_seconds": percentile(.5), "p90_seconds": percentile(.9)}


def _arbitration(fact, durations):
    missing = 0
    flow = fact.flow
    submissions = [a.submitted for a in fact.submissions]
    prior = [a for a in fact.submissions if a.outcome == "review_rejected"]
    for decision, start in flow.escalations.items():
        end = flow.decisions.get(decision)
        if end is None or end < start:
            continue
        durations["escalation_to_decision"].append(end-start)
        index = bisect_right(submissions, end)
        if index < len(submissions):
            durations["decision_to_resubmit"].append(submissions[index]-end)
        expected = {"decision_id": decision}
        if not fact.incomplete:
            expected["round"] = bisect_right(fact.rejects, start)
            index = bisect_right(prior, start, key=lambda a: a.submitted)
            if index:
                expected["commit_sha"] = prior[index-1].commit
        ready = min((at for at, note in flow.ready if start <= at <= end
                     and all(expected.get(k) == v for k, v in note.items())), default=None)
        if ready is None:
            missing += 1
        else:
            durations["ready_to_decision"].append(end-ready)
    return missing


def _observations(members, durations, reasons):
    decisions = set()
    verified = expanded = False
    missing = 0
    for member in members:
        flow = member.flow
        if flow is None:
            continue
        for reason in flow.reasons:
            reasons[reason if reason in _REASONS else "other"] += 1
        verified |= bool(flow.verified)
        decisions.update((member.task_id, key) for key in flow.escalations)
        missing += _arbitration(member, durations)
        for enqueued, claimed, finished in flow.queues.values():
            durations["review_queue"].append(claimed-enqueued)
            if finished is not None and finished >= claimed:
                durations["review_execution"].append(finished-claimed)
        if member.rejects:
            expanded |= any(at > member.rejects[0] for at in flow.expansions)
        submitted = [s.submitted for s in member.submissions]
        for rejected in member.rejects:
            index = bisect_right(submitted, rejected)
            if index < len(submitted):
                durations["reject_to_resubmit"].append(submitted[index]-rejected)
    return len(decisions) > 1, verified, expanded, missing


def _delivery_metrics(facts, cutoff):
    """Use the first settled submission per task, independently of review verdicts."""
    first = passed = incomplete = verified = skipped = missing = unknown = 0
    for fact in facts:
        attempts = fact.submissions
        if not attempts or attempts[0].submitted < cutoff:
            continue
        if fact.incomplete:
            incomplete += 1
            continue
        initial = attempts[0]
        if initial.state in ("succeeded", "failed"):
            first += 1
            passed += initial.state == "succeeded"
        for attempt in attempts:
            if attempt.state != "succeeded":
                continue
            if attempt.ci_mode == "verified":
                verified += 1
            elif attempt.ci_mode == "skip_ci_authorized":
                skipped += 1
                missing += not attempt.has_local_checks
            else:
                unknown += 1
    return {
        "first_attempt_tasks": first, "first_attempt_succeeded": passed,
        "first_attempt_success_rate": round(passed / first, 4) if first else None,
        "incomplete_tasks": incomplete, "verified": verified, "authorized_skips": skipped,
        "skips_without_local_checks": missing, "unknown_ci_mode": unknown,
    }


def summarize_flow(facts: Iterable[ReworkFact], *, now: float) -> dict:
    facts = list(facts)
    groups = defaultdict(list)
    cutoff = now - 7 * DAY
    for fact in facts:
        if fact.first_submit is not None or fact.completed is not None:
            groups[fact.root].append(fact)
    durations = {name: [] for name in _INTERVALS}
    counts = dict.fromkeys(("families", "completed", "unfinished", "incomplete_families", "first_rejected",
                            "multiple_rejects", "expanded_after_reject", "verified_regression",
                            "repeat_arbitration", "missing_ready"), 0)
    causes, reasons = Counter(), Counter()
    for members in groups.values():
        done = all(f.completed is not None for f in members)
        finished = max(f.completed for f in members) if done else None
        if done and finished < cutoff:
            continue
        counts["families"] += 1
        counts["completed" if done else "unfinished"] += 1
        incomplete = any(f.incomplete for f in members)
        counts["incomplete_families"] += int(incomplete)
        rejected = sorted(at for f in members for at in f.rejects)
        counts["first_rejected"] += int(bool(rejected))
        counts["multiple_rejects"] += int(len(rejected) >= 2)
        causes.update(set().union(*(m.causes for m in members)))
        repeated, verified, expanded, missing = _observations(members, durations, reasons)
        counts["repeat_arbitration"] += int(repeated)
        counts["verified_regression"] += int(verified)
        counts["expanded_after_reject"] += int(expanded)
        counts["missing_ready"] += missing
        if done and not incomplete:
            durations["first_submit_to_complete"].append(finished-min(f.first_submit for f in members))
            if rejected:
                durations["first_reject_to_complete"].append(finished-rejected[0])
    total = counts["families"]
    rates = {name + "_rate": round(counts[name]/total, 4) if total else None for name in (
        "first_rejected", "multiple_rejects", "expanded_after_reject", "verified_regression", "repeat_arbitration")}
    return {**counts, **rates, "window_start": cutoff, "window_end": now, "unit": "root_task",
            "delivery": _delivery_metrics(facts, cutoff),
            "causes": dict(causes), "decision_reasons": dict(reasons),
            "sample_note": "样本不足 15 个已完成任务族，分位数仅作描述。" if len(durations["first_submit_to_complete"]) < 15 else None,
            "durations": {name: _distribution(values) for name, values in durations.items()}}
