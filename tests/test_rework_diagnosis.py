"""Independent diagnosis is evidence from one existing reviewer, never a new approval."""
import pytest

from dcp.executors import acceptance_reviewer as reviewer
from dcp.core.tasks import TaskSpec
from test_first_pass_review_plan import configure, execute, result
from test_land_fencing import _push_branch_commit
from test_pre_land_gated_review import land
from test_pre_land_shadow_review import candidate
from test_self_converging_acceptance import _make_app, _prep_awaiting, _settle


EXAMPLES = [
    ("interrupt before journal is durable", "prepare then crash", "restart before commit", "assert no orphan"),
    ("replay after recovery", "resume then retry", "already committed", "assert one effect"),
    ("shared entry on test tier", "dispatch with test configuration", "no production secret", "assert test switches"),
]


def defect(reason):
    return {"severity": "major", "location": "last.txt:1", "detail": reason, "confidence": .96,
            "evidence_quote": "last hunk", "scope": "core_ac", "regression_cause": "", "finding_id": ""}


def diagnose(item, trigger, branch, check):
    return {**item, "finding_id": reviewer.finding_fingerprint(item), "scope": "previous_finding",
            "diagnosis": {"trigger": trigger, "call_chain": "dispatch -> prepare -> commit",
                          "missed_branch": branch, "regression_test": check,
                          "minimal_fix": "fix the transition at last.txt:1"}}


def author(app, tid="T"):
    return app.tasks.build_task_context("demo", tid, author_view=True)


@pytest.mark.parametrize("example", EXAMPLES)
def test_candidate_diagnosis_once_from_readonly_slot(candidate, monkeypatch, example):
    reason, trigger, branch, check = example
    app, _, _, work, _, head = candidate
    configure(candidate, max_auto_rejects=4, enabled=False)
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    item = defect(reason)
    calls = []
    def invoke(profile, *, prompt, workdir):
        calls.append(prompt)
        response = result(profile, prompt, reason)
        content = response["payload"]["results"][0]
        if len(calls) == 1:
            content["findings"] = [item]
        else:
            f = diagnose(item, trigger, branch, check)
            content["findings"] = [f]
            content["locked_finding_statuses"] = [
                {"finding_id": f["finding_id"], "status": "reproducible", "evidence": trigger}]
        return response

    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    assert land(app, head).error == "pre_land_review_rejected"
    assert "rework_diagnosis" not in author(app)
    revised = _push_branch_commit(work, head, "candidate", {"first.txt": "revised"}, "fix")
    assert land(app, revised).error == "pre_land_review_rejected"
    packet = author(app)
    dx = packet["rework_diagnosis"]
    assert dx["trigger"] == trigger and dx["regression_test"] == check and dx["missed_branch"] == branch
    assert dx["call_chain"] and dx["minimal_fix"] and dx["commit_sha"] == revised and not dx["missing"]
    assert "Root-cause diagnosis" not in calls[0] and "Root-cause diagnosis" in calls[1]
    assert land(app, revised).result["pre_land_review"]["cached"]
    assert author(app)["rework_diagnosis"] == dx and len(calls) == 2
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 2
    app.tasks.update_task_context("demo", "T", {"spec_rev": 99})
    assert "rework_diagnosis" not in author(app)


def test_post_review_receipt_replay_and_retirement(tmp_path):
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True, "max_auto_rejects": 4})
    app.tasks.add_task("demo", TaskSpec(task_id="T", title="Fix transition", acceptance=("survive restart",)))
    item = defect("missed branch")
    _prep_awaiting(app, "T", "a" * 40)
    _settle(app, "T", verdict="reject", findings=[item])
    _prep_awaiting(app, "T", "b" * 40)
    f = diagnose(item, "repeat", "already committed", "assert once")
    fid = f["finding_id"]
    args = dict(verdict="reject", findings=[f], statuses=[{"finding_id": fid, "status": "reproducible",
                                                          "evidence": "two effects"}], run_id="repeat")
    assert _settle(app, "T", **args)[0] == 200
    dx = author(app)["rework_diagnosis"]
    assert dx["finding_id"] == fid and dx["commit_sha"] == "b" * 40
    assert _settle(app, "T", **args)[1]["deduplicated"]
    assert author(app)["rework_diagnosis"] == dx
    _prep_awaiting(app, "T", "c" * 40)
    assert "rework_diagnosis" not in author(app)
    _settle(app, "T", verdict="pass", findings=[], statuses=[{"finding_id": fid, "status": "closed",
                                                               "evidence": "one effect"}])
    assert "rework_diagnosis" not in author(app)


def test_incomplete_evidence_is_explicit_and_never_starts_an_extra_call(candidate, monkeypatch):
    app, _, _, _, _, _ = candidate
    config = configure(candidate, execution_mode="parallel")
    app.tasks.update_task_context("demo", "T", {"review_reject_count": 1})
    prompts = []
    def invoke(profile, **kw):
        prompts.append(kw["prompt"])
        return result(profile, kw["prompt"])
    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    review = execute(candidate, config)
    assert review["verdict"] == "pass"
    assert len(prompts) == 2 and sum("Root-cause diagnosis" in p for p in prompts) == 1


def test_schema_is_strict_and_legacy_candidate_pass_is_accepted():
    schema = reviewer.BATCH_VERDICT_SCHEMA["properties"]["results"]["items"]["properties"]["findings"]["items"]
    dx = schema["properties"]["diagnosis"]
    assert dx["additionalProperties"] is False and set(dx["required"]) == set(dx["properties"])
    assert "diagnosis" in schema["required"]
    assert reviewer._matches_verdict_schema(defect("legacy"), schema)
    assert not reviewer._matches_verdict_schema({"detail": "missing"}, schema)


def test_partial_note_has_missing_fields_and_cannot_bypass_a_locked_defect(tmp_path):
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True, "max_auto_rejects": 4})
    app.tasks.add_task("demo", TaskSpec(task_id="T", title="Recover"))
    item = defect("lost record")
    _prep_awaiting(app, "T", "a" * 40)
    _settle(app, "T", verdict="reject", findings=[item])
    _prep_awaiting(app, "T", "b" * 40)
    f = diagnose(item, "crash", "replay", "check")
    f["diagnosis"] = {"trigger": "race", "minimal_fix": "x" * 10000, "approve": True}
    _settle(app, "T", verdict="reject", findings=[f],
            statuses=[{"finding_id": f["finding_id"], "status": "reproducible", "evidence": "lost record"}])
    dx = author(app)["rework_diagnosis"]
    assert dx["missing"] == ["call_chain", "missed_branch", "regression_test"]
    assert "approve" not in dx and len(dx["minimal_fix"]) == 300
    task = app.tasks.get("demo", "T")
    assert task.state == "ready" and task.context["review_reject_count"] == 2
    assert all("diagnosis" not in entry for entry in task.context["locked_rework_findings"])
    assert not app.tasks.build_task_context("demo", "T")["requires_deep_refactor"]
