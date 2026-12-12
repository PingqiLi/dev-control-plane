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


def _repair_observation(ctx, inputs, *, known, current, closed, remaining, count, limit, rounds, signoff):
    """Report the shadow result even when the legacy policy still owns the action."""
    previous = ctx.get("review_feedback") or {}
    baseline = ((previous.get("rework_decision") or {}).get("repair") or {}).get("scope_sha256")
    used = inputs["spent"] or _count(ctx.get("auto_converge_rounds_used")) > 0
    introduced = current - known
    if count < limit:
        reason = "within_budget"
    elif signoff:
        reason = "signoff_required"
    elif used:
        reason = "family_budget_exhausted"
    elif not rounds:
        reason = "no_extra_round"
    elif not baseline or baseline != inputs["scope_sha256"]:
        reason = "scope_changed_or_unknown"
    elif not inputs["head"] or not previous.get("commit_sha") or inputs["head"] == previous["commit_sha"]:
        reason = "unchanged_or_missing_candidate"
    elif inputs["risk"] or any(f.get("requires_authorization") or f.get("severity") != "major" or f.get("scope") not in (
            "previous_finding", "core_ac", "direct_regression") for f in remaining):
        reason = "risk_or_unknown_scope"
    elif not known or not current or not known.intersection(closed) or known - current - closed:
        reason = "no_evidenced_progress"
    elif introduced:
        if known.issubset(closed) and current.issubset(inputs["confirmed_regressions"]):
            reason = "corroborated_regression"
        else:
            reason = "unconfirmed_replacement"
    elif current < known and current.issubset(inputs["reproduced"]):
        reason = "verified_subset"
    else:
        reason = "unverified_remaining"
    eligible = reason in ("verified_subset", "corroborated_regression")
    granted = inputs["mode"] == "enabled" and eligible
    return {"mode": inputs["mode"], "scope_sha256": inputs["scope_sha256"],
            "root_task_id": inputs["root_task_id"], "family_key": inputs["family_key"], "reason": reason, "eligible": eligible,
            "granted": granted, "remaining": int(not used and not granted and rounds > 0)}


def decide_rework(ctx, *, prior, closed, remaining, reported, count, limit, extra_rounds,
                  auto_lock, allow_split, needs_signoff, legacy_blockers=None, repair=None):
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
    observation = None
    legacy_extra = extra
    if repair is not None:
        observation = _repair_observation(ctx, repair, known=known, current=current, closed=closed,
                                          remaining=remaining, count=count, limit=limit, rounds=extra_rounds,
                                          signoff=needs_signoff)
        if repair["mode"] == "enabled":
            extra = observation["granted"]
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
    elif legacy_extra:
        # Declining a retry must never turn what used to be a rejection into an automatic merge.
        action, reason = "arbitrate", observation["reason"]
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
    if observation is not None:
        observation["next_action"] = action
        record["repair"] = observation
        if observation["granted"]:
            record["reason"] = observation["reason"]
    return ReworkDecision(action, can_split, blockers, majors, previous_blockers, updates, record)
