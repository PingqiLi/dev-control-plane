"""One decision vocabulary for both review stages, with caller-supplied capabilities."""
import pytest

from dcp.pipeline.rework_policy import decide_rework


def major(fid):
    return dict(finding_id=fid, severity="major")


def decide(ids, closed=(), *, signoff=False, split=False, age=0, initial=False):
    prior = [] if initial else [major("a"), major("b")]
    return decide_rework(
        {"locked_rework_findings": prior, "rework_chain_depth": age},
        prior={f["finding_id"] for f in prior}, closed=set(closed),
        remaining=[major(fid) for fid in ids], reported=[], count=2, limit=2,
        extra_rounds=1, auto_lock=True, allow_split=split, needs_signoff=signoff,
    )


@pytest.mark.parametrize("ids,closed,action,missing", [
    ("ab", "", "arbitrate", []), ("ac", "b", "arbitrate", []),
    ("c", "ab", "arbitrate", []), ("a", "b", "converging_rework", []),
    ("ac", "", "arbitrate", ["b"]),
])
def test_progress_is_not_a_decrease_in_number_alone(ids, closed, action, missing):
    result = decide(ids, closed)
    assert result.action == action
    assert result.record["unconfirmed"] == missing
    assert result.record["persistent"] == sorted(set(ids) & set("ab"))
    assert result.record["introduced"] == sorted(set(ids) - set("ab"))
    assert result.record["closed"] == sorted(set(closed))
    assert result == decide(ids, closed)


def test_split_capability_signoff_and_legacy_count_history():
    assert decide("ab", split=True).action == "split"
    assert decide("ab", split=True, age=2).action == "arbitrate"
    assert decide("a", "b", split=True, signoff=True).record["reason"] == "signoff_required"
    assert decide("ab", split=False).can_split  # manual consideration is still possible
    result = decide_rework({"review_feedback": {"blocker_count": 2}, "locked_rework_findings": ["legacy"]},
        prior={"generated"}, remaining=[dict(major("x"), severity="blocker")], reported=[], closed=set(),
        count=2, limit=2, extra_rounds=1, auto_lock=False, allow_split=True, needs_signoff=False)
    assert result.action == "converging_rework"
    assert result.record["basis"] == "legacy_count" and not result.can_split


@pytest.mark.parametrize("lock", [True, False])
def test_first_lock_is_supplied_by_the_stage(lock):
    result = decide_rework({}, prior=set(), remaining=[major("a")], reported=[], closed=set(),
                            count=1, limit=2, extra_rounds=0, auto_lock=lock, allow_split=False, needs_signoff=False)
    assert bool(result.updates) is lock
    assert result.action == "rework"


def test_candidate_and_post_land_persist_the_same_classification(tmp_path):
    from dcp.core import TaskSpec
    from dcp.server.services.acceptance_service import pre_land_rework_updates, evaluate_pre_land_reject_settlement
    from test_self_converging_acceptance import _make_app, _prep_awaiting, _settle

    app = _make_app(tmp_path)
    task = app.tasks.add_task("demo", TaskSpec("T", "Test"))
    report = {"commit_sha": "a" * 40, "verdict": "reject",
              "findings": [{"severity": "major", "location": "entry.py:12", "detail": "Missing handler"}]}
    updates = pre_land_rework_updates(task, report, "candidate", 0.75)
    result = evaluate_pre_land_reject_settlement(app.projects.get("demo").spec, task, report, updates, policy={})
    assert result["extra_updates"]["locked_rework_version"] == 1
    _prep_awaiting(app, "T", report["commit_sha"])
    assert _settle(app, "T", verdict="reject", findings=report["findings"])[0] == 200
    ctx = app.tasks.get("demo", "T").context
    assert not ctx.get("locked_rework_findings")  # Preserve the post-land default.
    assert ctx["review_feedback"]["rework_decision"] == updates["review_feedback"]["rework_decision"]
    assert ctx["review_feedback"]["rework_decision"]["introduced"]
