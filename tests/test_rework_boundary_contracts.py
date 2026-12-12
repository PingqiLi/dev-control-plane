"""Integration boundaries: advisory evidence cannot replace authorization or verification."""
import pytest

from dcp.server import worker
from test_bounded_repair import finish, make, observed, start
from test_land_fencing import _git
from test_pre_land_gated_review import candidate, gated, land
from test_pre_land_shadow_review import run, submit
from test_review_delta_evidence import finding, history
from test_rework_flow_metrics import NOW, audit, db, deliver, note, report, task
from test_rework_prevention_e2e import record


@pytest.mark.parametrize("anchor,valid", [("entry.py:2", True), ("missing.py:999", False)])
def test_real_and_invented_causality(history, monkeypatch, anchor, valid):
    app, _, bare, _, base, _, head = history
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kwargs: {
        "verdict": "reject", "findings": [finding(anchor)]})
    op = run(app, submit(app, head, task_id="T"))
    assert op.state == "failed" and _git(bare, "rev-parse", "main") == base
    verdict = op.result["pre_land_review"]["verdict"]
    assert verdict == ("reject" if valid else "needs_human")
    after = app.tasks.get("demo", "T").context["review_reject_count"]
    assert after == (3 if valid else 2)
    record("real_delta" if valid else "unconfirmed_delta", {"outcome": verdict, "author_rejects": after - 2})


def test_family_cannot_renew_the_allowance_by_splitting(tmp_path):
    app = make(tmp_path, auto_converge_extra_rounds=2)
    try:
        start(app, "root")
        first = finish(app, "root", run_id="one")
        assert first["action"] == "requeued_for_converging_rework"
        assert finish(app, "root", run_id="one")["deduplicated"]
        start(app, "followup", root="root")
        assert finish(app, "followup", run_id="two")["action"] == "escalated_max_rejects"
        assert observed(app, "followup")["reason"] == "family_budget_exhausted"
        assert app.tasks.get("demo", "root").state == "ready"
        assert app.tasks.get("demo", "followup").state == "escalated"
        record("arbitration", {"repair_grants": int(observed(app, "root")["granted"]),
                               "second_decision": observed(app, "followup")["reason"]})
    finally:
        app.db.close()


def test_passing_early_checks_never_replace_signoff(gated):
    app, spec, _, _, _, head = gated
    spec.config["verify"]["before_review"] = ["ok"]
    spec.config["review"]["post_land"]["manual_acceptance_tasks"] = ["T"]
    app.projects.update_config(spec)
    op = land(app, head)
    assert op.result["candidate_precheck"]["classification"] == "passed"
    assert op.state == "succeeded"
    assert op.result["task_completion"]["state"] == "awaiting_acceptance"
    assert app.tasks.get("demo", "T").state != "done"
    record("signoff", {"verified": True, "completed_without_signoff": False})


def test_repeated_arbitration_clock_does_not_turn_repair_time_into_wait(db):
    task(db, review_reject_count=2, first_reject_at=NOW + 11)
    deliver(db, verdict="reject")
    audit(db, "escalate", 14, escalation_kind="rework_arbitration", decision_id="one")
    note(db, 39, decision_id="one")
    audit(db, "decision", 42, decision_id="one")
    deliver(db, at=50, verdict="reject", sha="b", fp="fp2")
    audit(db, "escalate", 52, escalation_kind="rework_arbitration", decision_id="two")
    audit(db, "decision", 72, decision_id="two")
    flow = report(db)
    assert flow["repeat_arbitration"] == 1 and flow["missing_ready"] == 1
    duration = flow["durations"]["ready_to_decision"]
    assert duration["n"] == 1 and duration["p90_seconds"] == 3
    record("timing", {"observed_wait_seconds": duration["p90_seconds"],
                      "unknown_wait_intervals": flow["missing_ready"]})


@pytest.mark.parametrize("enabled", [False, True])
def test_initial_review_finds_distinct_failures_in_one_round(candidate, monkeypatch, enabled):
    from dcp.executors import acceptance_reviewer
    from test_first_pass_review_plan import configure, result

    app, _, bare, _, base, head = candidate
    configure(candidate, enabled=enabled)
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    calls = []

    def fake(profile, *, prompt, **kw):
        issue = "recovery left partial state" if "failure_recovery" in prompt else "caller missing"
        calls.append(issue)
        return result(profile, prompt, issue)

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", fake)
    op = land(app, head)
    assert op.error == "pre_land_review_rejected" and _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1
    defects = len(set(op.result["finding_ids"]))
    assert len(calls) == defects == (2 if enabled else 1)
    record("parallel_review" if enabled else "escalating_review",
           {"review_calls": len(calls), "first_round_findings": defects, "rejections": 1})
