"""Pure reject disposition shared by candidate and post-delivery review."""
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class ReworkDecision:
    action: str
    can_split: bool
    blockers: int
    majors: int
    previous_blockers: int
    updates: dict
    record: dict


def _count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _counts(findings):
    return Counter(str(f.get("severity") or "").strip().lower()
                   for f in findings if isinstance(f, dict))


def _prior_issues(ctx, prior, closed):
    previous = ctx.get("review_feedback") or ctx.get("last_acceptance_review")
    previous = previous if isinstance(previous, dict) else {}
    blockers = previous.get("blocker_count")
    if type(blockers) is not int:
        blockers = _counts(previous.get("findings") or ())["blocker"]
    # Old checklists first acquire IDs during settlement. Don't mistake generated
    # IDs for prior history until the reviewer supplies a disposition.
    stable = all(isinstance(f, dict) and f.get("finding_id") for f in ctx.get("locked_rework_findings") or ())
    known = prior if stable or closed else set()
    known = known or set(previous.get("open_finding_ids") or ()) or {
        f["finding_id"] for f in previous.get("findings") or ()
        if isinstance(f, dict) and f.get("finding_id") and f.get("severity") in ("major", "blocker")
    }
    return known, _count(blockers)


def decide_rework(ctx, *, prior, closed, remaining, reported, count, limit, extra_rounds,
                  auto_lock, allow_split, needs_signoff, legacy_blockers=None):
    """Classify evidence separately from permissions. Never authorizes landing."""
    current = {f["finding_id"] for f in remaining if f.get("finding_id")}
    closed = closed - current
    known, previous_blockers = _prior_issues(ctx, prior, closed)
    findings = remaining or reported
    counts = _counts(findings)
    blockers, majors = counts["blocker"], counts["major"]
    used = _count(ctx.get("auto_converge_rounds_used"))
    fallback = blockers if legacy_blockers is None else legacy_blockers
    progressing = bool(current) and current < known if known else 0 < fallback < previous_blockers
    extra = count >= limit and progressing and used < extra_rounds
    can_split = not blockers and not needs_signoff and _count(ctx.get("rework_chain_depth")) < 2
    updates = {}
    if prior or auto_lock or extra:
        updates.update(locked_rework_findings=remaining,
                       locked_rework_version=_count(ctx.get("locked_rework_version")) + 1)
    if count < limit:
        action, reason = "rework", "within_budget"
    elif needs_signoff:
        action, reason = "arbitrate", "signoff_required"
    elif extra:
        action, reason = "converging_rework", "shrinking_checklist" if known else "fewer_blockers"
        updates.update(lock_rework_rounds=_count(ctx.get("lock_rework_rounds")) + 1,
                       auto_converge_rounds_used=used + 1)
    elif allow_split and can_split and findings:
        action, reason = "split", "eligible_followup"
    else:
        action = "arbitrate"
        reason = ("blockers_remaining" if blockers else "chain_limit" if not can_split
                  else "no_findings" if not findings else "split_not_authorized")
    record = {
        "action": action, "reason": reason, "basis": "finding_ids" if known else "legacy_count" if previous_blockers else "initial",
        "persistent": sorted(known & current), "introduced": sorted(current - known),
        "closed": sorted(known & closed), "unconfirmed": sorted(known - current - closed),
        "reject_count": count, "limit": limit, "extra_rounds_used": used + int(action == "converging_rework"),
        "extra_rounds": extra_rounds, "blockers": blockers, "majors": majors,
        "signoff_required": needs_signoff, "split_enabled": allow_split,
    }
    return ReworkDecision(action, can_split, blockers, majors, previous_blockers, updates, record)
