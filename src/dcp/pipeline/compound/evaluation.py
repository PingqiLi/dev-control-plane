"""Pure estimates over first-submission facts. No governance or review decisions."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from math import hypot, sqrt
import re

from ..rework_evidence import DAY, ReworkFact
from .cards import CompoundCard
from .checks import check_ref, safe_guard_path

_MIN_FAMILIES = 15
_MIN_EFFECT = .02
_GROUPS = ("injected", "holdout", "unmatched")


def _wilson(rate: float, n: int) -> tuple[float, float]:
    z = 1.959963984540054
    scale = 1 + z*z/n
    center = (rate + z*z/(2*n)) / scale
    half = z * sqrt((rate*(1-rate) + z*z/(4*n)) / n) / scale
    return max(0., center-half), min(1., center+half)


def _rate(totals, name, n):
    # Prefer counts. Older stored summaries might have only a rounded rate.
    if n:
        count = totals.get(name + "_first_pass_30d")
        return count / n if count is not None else totals.get(name + "_first_pass_rate")
    return None


def evaluate_lift(totals: dict) -> dict:
    """Newcombe's independent-proportions interval using two Wilson score bounds."""
    n = int(totals.get("injected_done_30d") or 0)
    m = int(totals.get("holdout_done_30d") or 0)
    p, q = _rate(totals, "injected", n), _rate(totals, "holdout", m)
    ready = min(n, m) >= _MIN_FAMILIES and p is not None and q is not None
    delta = interval = None
    verdict = "insufficient_samples"
    if p is not None and q is not None:
        a, b = _wilson(p, n)
        c, d = _wilson(q, m)
        delta = p-q
        lower = max(-1., delta-hypot(p-a, d-q))
        upper = min(1., delta+hypot(b-p, q-c))
        interval = [round(lower, 6), round(upper, 6)]
        if ready:
            verdict = "positive" if lower > _MIN_EFFECT else "negative" if upper < -_MIN_EFFECT else "inconclusive"
    return {"min_samples_per_cohort": _MIN_FAMILIES, "min_effect": _MIN_EFFECT,
            "injected_done_30d": n, "holdout_done_30d": m, "sample_ready": ready,
            "delta_first_pass_rate": round(delta, 6) if delta is not None else None,
            "interval_95": interval, "method": "newcombe_wilson", "verdict": verdict}


def _recurrence(original: ReworkFact, members: list[ReworkFact], cards: dict) -> bool | None:
    """Compare like references only. A shared source path is never proof."""
    if original.cohort != "injected":
        return None
    expected = set(original.check_refs)
    for cid, version in original.versions.items():
        card = cards.get(cid)
        if card and version and card.card_version == version:
            expected.add(check_ref(card))
            if card.guard_test and safe_guard_path(card.guard_test):
                expected.add("test:" + card.guard_test.removeprefix("./"))
    comparable = False
    unknown = False
    for member in members:
        if not member.rejects:
            continue
        observed = {ref for ref in member.defect_refs if ref.startswith("test:") or re.fullmatch(r"[\w:-]+", ref)}
        if expected.intersection(observed):
            return True
        # Absence of a common identifier kind cannot disprove a recurrence.
        kinds = {ref.startswith("test:") for ref in expected}
        if any(ref.startswith("test:") in kinds for ref in observed):
            comparable = True
        else:
            unknown = True
    return False if comparable and not unknown else None


def _manual_match(fact: ReworkFact, cards: dict) -> bool:
    if fact.cohort != "injected" or not fact.manual_refs:
        return False
    if any((ref, "") in fact.manual_refs for ref in fact.check_refs):
        return True
    for cid, revision in fact.versions.items():
        card = cards.get(cid)
        if card and revision and card.card_version == revision and card.guard_test and safe_guard_path(card.guard_test):
            if ("test:" + card.guard_test.removeprefix("./"), revision) in fact.manual_refs:
                return True
    return False


def _empty_group():
    return dict.fromkeys(("families", "completed", "unfinished", "first_pass", "rejected", "same_defect",
                          "unknown_defect", "manual_same_defect", "resubmissions"), 0)


def _ratio(num, den):
    return round(num / den, 6) if den else None


def prevention_metrics(facts: Iterable[ReworkFact], cards: Iterable[CompoundCard], *, now: float) -> dict:
    """Each root enters once, at its first submission. Never bucket using a later read."""
    by_id = {card.card_id: card for card in cards}
    groups = {name: _empty_group() for name in (*_GROUPS, "unknown")}
    intervention = {"families": 0, "rejected_after": 0, "unfinished": 0}
    families = defaultdict(list)
    since = now - 30*DAY
    for fact in facts:
        families[fact.root].append(fact)
    for members in families.values():
        dated = [item for item in members if item.first_submit is not None]
        if not dated:
            groups["unknown"]["families"] += 1
            complete = all(item.completed is not None for item in members)
            groups["unknown"]["unfinished"] += int(not complete)
            groups["unknown"]["completed"] += int(complete)
            continue
        first = min(dated, key=lambda item: (item.first_submit, item.task_id))
        if not since <= first.first_submit <= now:
            continue
        start_groups = {f.cohort for f in dated if f.first_submit == first.first_submit}
        uncertain = len(start_groups) != 1 or any(f.incomplete for f in members)
        group = "unknown" if uncertain else first.cohort
        done = all(item.completed is not None for item in members)
        exposed = [f.first_exposure for f in members if f.first_exposure is not None]
        if exposed and min(exposed) > first.first_submit and not uncertain:
            at = min(exposed)
            intervention["families"] += 1
            intervention["rejected_after"] += int(any(t > at for f in members for t in f.rejects))
            intervention["unfinished"] += int(not done)
        if group == "late":
            continue
        counts = groups[group]
        counts["families"] += 1
        counts["unfinished"] += int(not done)
        counts["completed"] += int(done)
        if group == "unknown":
            continue
        rejected = any(f.rejects for f in members)
        counts["first_pass"] += int(done and not rejected)
        counts["rejected"] += int(rejected)
        for item in members:
            commits = {a.commit for a in item.submissions if a.commit and a.outcome != "infrastructure"}
            counts["resubmissions"] += max(0, len(commits) - 1)
        if rejected:
            # Operator attribution is a separate annotation, never automatic proof.
            counts["manual_same_defect"] += int(_manual_match(first, by_id))
            same = _recurrence(first, members, by_id)
            counts["same_defect"] += int(same is True)
            counts["unknown_defect"] += int(same is None)

    totals = {}
    for name in _GROUPS:
        group = groups[name]
        group["first_reject_rate"] = _ratio(group["rejected"], group["families"])
        group["first_pass_rate"] = _ratio(group["first_pass"], group["completed"])
        group["same_defect_rate"] = _ratio(group["same_defect"], group["rejected"] - group["unknown_defect"])
        totals[name + "_done_30d"] = group["completed"]
        totals[name + "_first_pass_30d"] = group["first_pass"]
    return {"window_start": since, "window_end": now, "unit": "root_task",
            "cohorts": groups, "intervention": intervention, "evaluation": evaluate_lift(totals)}
