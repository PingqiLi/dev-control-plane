"""Regression coverage for task decision settlement, label edits, dependencies and guide rules."""

import re

import pytest

from dcp.core import Authenticator, TaskSpec
from test_batch2_p1_reliability import apply_passes, request
from test_review_routing_agent_awareness import CHECKLIST, dispatch
from test_rework_arbitration_ui import _make_app


@pytest.mark.parametrize("changed_field", [None, "acceptance", "exploratory_acceptance"])
def test_signoff_checks_both_kinds_of_acceptance(tmp_path, changed_field):
    app = _make_app(tmp_path, config={"review": {"signoff": {"human_signoff_labels": ["manual"]}}})
    app.tasks.add_task("demo", TaskSpec("T", "Validate report", labels=("manual",),
                                        acceptance=("Verify totals",), exploratory_acceptance=("Compare trends",)))
    app.tasks.mark_awaiting_acceptance("demo", "T")
    review = apply_passes(app, ["T"], app._capture_review_snapshots("demo", ["T"]))
    assert review["T"]["action"] == "awaiting_human_signoff"

    if changed_field:
        edit = request(app, "PATCH", "tasks/T", {changed_field: ["Revised criterion"]})
        assert edit.status == 200, edit.body
    approval = request(app, "POST", "tasks/T/decision", {"action": "approve_accept"})
    task = app.tasks.get("demo", "T")
    if changed_field:
        assert approval.status == 409 and "changed after review" in approval.body["message"]
        assert task.state == "awaiting_acceptance"
    else:
        assert approval.status == 200, approval.body
        assert task.state == "done"
        assert task.context["human_signoff_approved"]
    assert not task.context.get("human_signoff_pending")


@pytest.mark.parametrize(("action", "state"), [
    ("allow_land_and_split_followup", "ready"),
    ("lock_rework_checklist", "ready"),
    ("rerun_acceptance", "awaiting_acceptance"),
    ("block_and_release_lease", "blocked"),
    ("keep_current_plan", "ready"),
    ("approve_and_unblock", "ready"),
    ("cancel_task", "cancelled"),
    ("requeue", "ready"),
    ("apply_guidance_and_requeue", "ready"),
])
def test_decision_settles_context_before_another_writer(tmp_path, monkeypatch, action, state):
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    app.tasks.escalate_task("demo", "T", reason="Choose a resolution")
    previous_findings = [{"detail": "Previous finding"}]
    pending = app.tasks.update_task_context("demo", "T", {
        "rework_arbitration_meta": {"round": 1}, "locked_rework_findings": previous_findings,
        "lock_rework_rounds": 2, "pre_land_waiver": {"decision_id": "old"},
    })
    did = pending.context["decision_id"]
    submit = app.tasks.submit_decision

    def submit_then_write(*args, **kwargs):
        record = submit(*args, **kwargs)
        # Another connection sees the committed decision before the router resumes.
        settled = app.tasks.get("demo", "T")
        assert settled.state == state
        ctx = settled.context
        assert "rework_arbitration_meta" not in ctx
        assert ctx["human_decisions"][-1]["decision_id"] == did
        if action == "allow_land_and_split_followup":
            override = ctx["pre_land_split_override"]
            assert override["decision_id"] == did
            assert override["findings"][0]["detail"] == "Current finding"
            assert "pre_land_waiver" not in ctx and "locked_rework_findings" not in ctx
        elif action == "lock_rework_checklist":
            assert ctx["lock_rework_rounds"] == 3
            assert ctx["locked_rework_findings"][0]["detail"] == "Current finding"
        elif action in ("rerun_acceptance", "block_and_release_lease", "keep_current_plan"):
            assert ctx["locked_rework_findings"] == previous_findings
        else:
            assert "locked_rework_findings" not in ctx
        app.tasks.update_task_context("demo", "T", {"rework_arbitration_meta": {"round": 2}})
        return record

    monkeypatch.setattr(app.tasks, "submit_decision", submit_then_write)
    response = request(app, "POST", "tasks/T/decision", {
        "action": action, "decision_id": did, "expected_updated_at": pending.updated_at,
        "findings": [{"detail": "Current finding"}],
    })
    assert response.status == 200, response.body
    assert response.body["task"]["state"] == state
    assert app.tasks.get("demo", "T").context["rework_arbitration_meta"] == {"round": 2}


@pytest.mark.parametrize("guard", ["decision_id", "expected_updated_at", "delivery_fence"])
def test_decision_rechecks_guards_at_write_time(tmp_path, monkeypatch, guard):
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    pending = app.tasks.escalate_task("demo", "T", reason="Choose a resolution")
    submit = app.tasks.submit_decision
    body = {"action": "allow_land_and_split_followup"}
    if guard == "decision_id":
        body["decision_id"] = pending.context["decision_id"]
        update = {"decision_id": "new-decision"}
    elif guard == "expected_updated_at":
        body["expected_updated_at"] = pending.updated_at
        update = {"review_reject_count": 2}
    else:
        update = {"delivery_fence": {"operation_id": "landing", "expires_at": pending.updated_at + 3600}}

    def race(*args, **kwargs):
        app.tasks.update_task_context("demo", "T", update, now=pending.updated_at + 1)
        return submit(*args, **kwargs)

    monkeypatch.setattr(app.tasks, "submit_decision", race)
    response = request(app, "POST", "tasks/T/decision", body)
    assert response.status == 409, response.body
    task = app.tasks.get("demo", "T")
    assert task.state == "escalated"
    assert not task.context.get("pre_land_split_override") and not task.context.get("human_decisions")


@pytest.mark.parametrize("label", ["skip-review", "skip-acceptance", "exempt-route", "artifact", "scoped"])
def test_post_reject_label_downgrade_requires_operator(tmp_path, monkeypatch, label):
    policy = {
        "exempt_labels": ["skip-review"],
        "custom_review_profiles": {"report": CHECKLIST},
        "profile_routing_rules": [
            {"profile": "exempt", "match_labels": ["exempt-route"]},
            {"profile": "artifact_integrity", "match_labels": ["artifact"]},
            {"profile": "report", "match_labels": ["scoped"], "match_globs": ["docs/**"]},
            {"profile": "code_strict", "match_labels": ["strict"]},
        ],
    }
    principals = []
    for actor, scopes in (("writer", ["tasks:write"]), ("operator", ["tasks:write", "projects:write"])):
        env = f"TEST_{actor.upper()}_TOKEN"
        monkeypatch.setenv(env, f"secret-token-for-{actor}")
        principals.append({"token_env": env, "name": actor, "projects": ["demo"], "scopes": scopes})
    app = _make_app(tmp_path, config={
        "review": {"pre_land": policy, "signoff": {"exempt_labels": ["skip-acceptance"]}},
    }, auth=Authenticator.from_dict({"principals": principals}))
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    path = "/v1/projects/demo/tasks/T"

    def edit(actor, **fields):
        return dispatch(app, "PATCH", path, fields, actor)

    assert edit("writer", add_labels=[label]).status == 200
    app.tasks.update_task_context("demo", "T", {"review_feedback": {"verdict": "reject"}})
    assert edit("writer", labels=[label.upper(), "strict"]).status == 200
    assert edit("writer", remove_labels=[label.upper()]).status == 200
    for field in ("add_labels", "labels"):
        denied = edit("writer", **{field: [label.upper()]}, title="Denied")
        assert denied.status == 403 and "projects:write" in denied.body["message"]
        task = app.tasks.get("demo", "T")
        assert task.title == "Review" and task.context["labels"] == ["strict"]
    assert edit("operator", add_labels=[label.upper()]).status == 200


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_dependency_warnings_identify_missing_and_cancelled_targets(tmp_path, method):
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("active", "Active"))
    app.tasks.add_task("demo", TaskSpec("cancelled", "Cancelled"))
    app.tasks.cancel_task("demo", "cancelled")
    deps = ["active", "missing", "cancelled"]
    if method == "POST":
        response = request(app, method, "tasks", {"task_id": "T", "title": "Dependent", "depends_on": deps})
        assert response.status == 201, response.body
    else:
        app.tasks.add_task("demo", TaskSpec("T", "Dependent"))
        response = request(app, method, "tasks/T", {"depends_on": deps})
        assert response.status == 200, response.body
    assert response.body["task"]["state"] == "pending"
    assert set(response.body["warnings"]) == {
        "depends_on target does not exist: missing",
        "dependency 'cancelled' is cancelled; task will remain pending until depends_on is updated",
    }


@pytest.mark.parametrize("goal_catalog", [False, True])
@pytest.mark.parametrize("review_routing", [False, True])
def test_guide_numbers_only_the_enabled_rules(tmp_path, goal_catalog, review_routing):
    config = {}
    if goal_catalog:
        config["goal_catalog"] = {"require_track_label": True}
    if review_routing:
        config.setdefault("review", {})["pre_land"] = {"exempt_labels": ["skip-review"]}
    response = request(_make_app(tmp_path, config=config), "GET", "guide")
    assert response.status == 200, response.body
    rules = response.body["markdown"].split("## Rules\n", 1)[1].split("\n## ", 1)[0]
    assert ("This project uses a Goal Catalog" in rules) == goal_catalog
    assert ("Review Profiles & Exemption" in rules) == review_routing
    numbers = [int(number) for number in re.findall(r"^(\d+)\. ", rules, re.MULTILINE)]
    assert numbers and numbers == list(range(1, len(numbers) + 1))
