"""Per-family, time-ordered estimates are distinct from legacy activity counters."""
from dataclasses import replace
import json

import pytest

from dcp.pipeline import compound
from dcp.pipeline.compound.cadence import _roi_evaluation
from dcp.pipeline.rework_evidence import ReworkFact, Submission
from dcp.server.ui.compound import _roi_panel
from test_rework_evidence_timeline import NOW, db, deliver, spec, task
from dcp.core import TaskBoard


@pytest.mark.parametrize("i,n,h,m,expected", [
    (8, 15, 7, 15, "inconclusive"), (3, 15, 2, 5, "insufficient_samples"),
    (0, 0, 0, 0, "insufficient_samples"), (95, 100, 10, 100, "positive"),
    (10, 100, 95, 100, "negative"), (100, 100, 100, 100, "inconclusive"),
])
def test_interval_and_minimum_effect(i, n, h, m, expected):
    result = _roi_evaluation({"injected_done_30d": n, "injected_first_pass_30d": i,
                              "holdout_done_30d": m, "holdout_first_pass_30d": h})
    assert result["verdict"] == expected
    if n and m:
        low, high = result["interval_95"]
        assert low <= i/n - h/m <= high
        assert -1 <= low <= high <= 1
        if n == m == 15:
            assert low == pytest.approx(-.256, abs=.01) and high == pytest.approx(.37, abs=.01)
    else:
        assert result["delta_first_pass_rate"] is result["interval_95"] is None


def sample(tid, *, cohort="injected", refs=("risk-a",), defects=("risk-a",), **changes):
    fact = ReworkFact(tid, tid, NOW, NOW+30, cohort, NOW-1, {"card": "v1"}, (NOW+3,),
                      (Submission("a", NOW, NOW+3, "f", "review_rejected"),
                       Submission("a", NOW+6, NOW+7, "", "infrastructure"),
                       Submission("b", NOW+8, NOW+12, "g", "succeeded")),
                      frozenset({"review_rejected"}), False, frozenset(refs), frozenset(defects))
    return replace(fact, **changes)


def test_families_unknown_evidence_and_late_exposure_are_separate():
    from dcp.pipeline.compound.evaluation import prevention_metrics
    facts = [sample("a"), sample("child", root="a", first_submit=NOW+10),
             sample("b", defects=("risk-b",)), sample("missing", defects=()),
             sample("late", cohort="late", first_exposure=NOW+5),
             sample("active", completed=None, rejects=()),
             sample("old", first_submit=NOW-31*86400),
             sample("handoff", cohort="holdout", first_exposure=None, rejects=(), defects=(),
                    causes=frozenset({"infrastructure", "handoff"}))]
    data = prevention_metrics(facts, [], now=NOW+40)
    group = data["cohorts"]["injected"]
    assert group["families"] == 4 and group["completed"] == 3 and group["unfinished"] == 1
    assert group["rejected"] == 3 and group["first_reject_rate"] == .75
    assert group["same_defect"] == 1 and group["unknown_defect"] == 1 and group["same_defect_rate"] == .5
    assert data["cohorts"]["holdout"]["rejected"] == 0
    assert data["intervention"]["families"] == 1 and data["intervention"]["rejected_after"] == 0
    assert data["evaluation"]["injected_done_30d"] == 3
    assert "child" not in json.dumps(data)


def test_guard_needs_version_and_explicit_confirmation():
    from dcp.pipeline.compound.evaluation import prevention_metrics
    card = compound.CompoundCard("card", "docs/cards/a.md", "active", "Bad init", "Check", ("app/a.py",),
                                "2026-01-01", card_version="v1", guard_test="tests/test_init.py")
    match = sample("match", refs=(), defects=("test:tests/test_init.py",))
    stale = replace(match, task_id="stale", root="stale", versions={"card": "v0"})
    path_only = sample("path-only", refs=(), defects=("app/a.py",))
    group = prevention_metrics([match, stale, path_only], [card], now=NOW+40)["cohorts"]["injected"]
    assert group["same_defect"] == 1 and group["unknown_defect"] == 2


def test_live_collection_uses_original_receipt_and_consistent_status_and_panel(db):
    task(db, review_feedback={"verdict": "reject", "review_fingerprint": "fp1", "commit_sha": "a",
                              "at": NOW+11, "findings": [{"check_ref": "risk-one", "detail": "private example"}]})
    for when in (1, 5):
        compound.record_compound_injection_receipt(db, "demo", "T", card_ids=["a"],
            mounts=[{"id": "a", "check_ref": "risk-one"}], now=NOW+when)
    deliver(db, verdict="reject")
    deliver(db, at=20, sha="b", fp="fp2")
    TaskBoard(db).complete_task("demo", "T", now=NOW+30)
    result = compound.collect_compound_signals(db, spec(), now=NOW+40)["roi_summary"]
    assert compound.build_compound_status_view(db, spec(), now=NOW+40)["roi_summary"] == result
    assert result["prevention"]["cohorts"]["injected"]["same_defect"] == 1
    assert result["prevention"]["cohorts"]["injected"]["resubmissions"] == 1
    assert result["evaluation"] == result["prevention"]["evaluation"]
    dossier = compound.build_compound_distill_dossier(db, spec(), now=NOW+40, dry_run=True)
    assert dossier["roi_summary"]["evaluation"] == result["evaluation"]
    assert dossier["roi_summary"]["injected_done_30d"] == 1
    assert "private example" not in json.dumps(result)
    html = _roi_panel(result)
    for label in ("任务族", "首拒率", "同类复发", "首提后", "在途", "重提", "样本不足", "95%", "百分点"):
        assert label in html
