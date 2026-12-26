"""Rework metrics report observed intervals, never infer operator wait from escalation."""
import json

import pytest

from dcp.core import TaskBoard
from dcp.core.db import PRE_LAND_QUEUE
from dcp.server import ControlPlaneApp
from test_patrol import _insert_op
from test_rework_evidence_timeline import db, deliver, task, NOW


def audit(db, action, at, tid="T", **diff):
    db.append_audit(project_id="demo", entity_type="task", entity_id=tid, action="task."+action,
                    actor="fixture", now=NOW+at, diff=diff)


def note(db, at, **fields):
    TaskBoard(db).append_task_note("demo", "T", kind="repair_ready", text=json.dumps(fields), now=NOW+at)


def report(db, *, now=NOW+150, **limits):
    from dcp.server.services.rework_metrics import project_flow
    return project_flow(db, "demo", TaskBoard(db).list_tasks("demo"), now=now, **limits)


def review(db, fp, start, *, status="verified"):
    review = {"verdict": "reject", "fingerprint": fp, "recorded_at": NOW+start+10,
              "delta_evidence": [{"finding_id": "f", "status": status, "reason": "changed_hunk"}],
              "summaries": ["private review text"]}
    _insert_op(db, project_id="demo", operation_id=fp, kind="deliver", aggregate_key="task:T",
               state="failed", payload={"task_id": "T", "commit_sha": fp, "claim_token": "secret-token"},
               result={"pre_land_review": review}, created_at=NOW+start, updated_at=NOW+start+10)
    db.kv_cas_put("demo", PRE_LAND_QUEUE, fp, {
        "status": "completed", "task_id": "T", "commit_sha": fp, "fingerprint": fp, "created_at": NOW+start+1,
        "enqueued_at": NOW+start+1, "claimed_at": NOW+start+4, "completed_at": NOW+start+10,
        "claim_token": "private-lease", "operation_id": fp,
    }, now=NOW+start+10)


def test_replay_timing_and_binding(db):
    task(db, review_feedback={"review_fingerprint": "retry", "commit_sha": "retry", "verdict": "reject",
          "at": NOW+80, "rework_decision": {"reason": "blockers_remaining", "introduced": ["f"]}})
    review(db, "candidate", 10, status="insufficient")
    audit(db, "escalate", 21, escalation_kind="rework_arbitration", decision_id="one")
    note(db, 19, decision_id="one")
    note(db, 25, decision_id="two")
    note(db, 27, decision_id="one", round=2)
    note(db, 29, decision_id="one", commit_sha="other")
    note(db, 44, decision_id="one", round=1)
    note(db, 45, decision_id="one")
    audit(db, "decision", 50, decision_id="one")
    note(db, 53, decision_id="one")
    audit(db, "update", 60, owned_paths={"before": ["a"], "after": ["a", "b"]})
    review(db, "retry", 70)
    audit(db, "escalate", 81, escalation_kind="rework_arbitration", decision_id="two")
    note(db, 82, decision_id="one")
    audit(db, "decision", 100, decision_id="two")
    deliver(db, at=110, sha="fixed", fp="ok")
    TaskBoard(db).complete_task("demo", "T", now=NOW+120)
    TaskBoard(db).append_task_note("demo", "T", text="late note", now=NOW+140)
    metrics = report(db)
    assert metrics["families"] == metrics["completed"] == 1 and metrics["unfinished"] == 0
    assert metrics["first_rejected"] == metrics["multiple_rejects"] == 1
    assert metrics["verified_regression"] == metrics["expanded_after_reject"] == metrics["repeat_arbitration"] == 1
    assert metrics["decision_reasons"] == {"blockers_remaining": 1}
    durations = metrics["durations"]
    assert durations["escalation_to_decision"]["n"] == 2
    assert durations["ready_to_decision"] == {"n": 1, "p50_seconds": 6, "p90_seconds": 6}
    assert durations["first_submit_to_complete"]["p50_seconds"] == 110
    assert durations["first_reject_to_complete"]["p90_seconds"] == 100
    assert durations["decision_to_resubmit"]["p50_seconds"] == 15
    assert durations["review_queue"]["p50_seconds"] == 3
    assert durations["review_execution"]["p90_seconds"] == 6
    assert metrics["missing_ready"] == 1 and metrics["sample_note"]
    assert all(s not in json.dumps(metrics) for s in ("secret-token", "private-lease", "private review text", "candidate"))


def test_split_dedup_in_flight_and_unknown(db):
    task(db)
    task(db, "split", root_task_id="T")
    task(db, "unresolved")
    deliver(db, verdict="reject")
    deliver(db, verdict="reject", at=12)  # replay
    deliver(db, tid="split", at=13, sha="b", fp="fp2")
    deliver(db, tid="unresolved", error="verification_failed:pytest")
    deliver(db, tid="unresolved", at=30, sha="c", fp="fp3", error="pre_land_review_unavailable")
    audit(db, "requeue", 16)
    audit(db, "update", 17, description={"before": "old", "after": "new"})
    TaskBoard(db).complete_task("demo", "split", now=NOW+20)
    data = report(db)
    assert data["families"] == data["unfinished"] == 2 and data["completed"] == 0
    assert data["first_rejected"] == 1 and data["multiple_rejects"] == 0
    assert all(data["causes"][name] == 1 for name in ("verification", "infrastructure", "contract_change", "handoff"))
    assert data["durations"]["first_submit_to_complete"] == {"n": 0, "p50_seconds": None, "p90_seconds": None}
    assert report(db, page_size=1, max_pages=1)["incomplete_families"] > 0


@pytest.mark.parametrize("binding", [{"round": 1}, {"commit_sha": "a"}, {"decision_id": "a"}])
def test_repair_ready_requires_one_matching_observation(db, binding):
    task(db)
    deliver(db, verdict="reject")
    audit(db, "escalate", 12, escalation_kind="rework_arbitration", decision_id="a")
    note(db, 17, **binding)
    audit(db, "decision", 20, decision_id="a")
    assert report(db)["durations"]["ready_to_decision"]["p50_seconds"] == 3


def test_completion_window_and_get_progress(db, monkeypatch):
    import dcp.server.services.rework_metrics as service
    task(db)
    deliver(db)
    TaskBoard(db).complete_task("demo", "T", now=NOW+20)
    TaskBoard(db).append_task_note("demo", "T", text="revision", now=NOW+8*86400)
    assert report(db, now=NOW+8*86400)["families"] == 0
    app = ControlPlaneApp(db)
    with monkeypatch.context() as patch:
        patch.setattr(service, "project_flow", lambda *args, **kwargs: pytest.fail("UI touched delivery history"))
        assert "flow_7d" not in app._progress_with_overall("demo")["rework_metrics"]
    response = app.dispatch("GET", "/v1/projects/demo/progress")
    assert response.status == 200 and {"all_time", "last_7d", "flow_7d"} <= response.body["rework_metrics"].keys()


def test_history_budget_is_constant_and_summary_ignores_private_payloads(db, monkeypatch):
    task(db)
    for i in range(100):
        deliver(db, at=i+2, sha=f"sha-{i}", fp=f"fp-{i}")
    decoded = []
    original = db.unpack_json
    def unpack(*args):
        decoded.append(1)
        return original(*args)
    monkeypatch.setattr(db, "unpack_json", unpack)
    sample = report(db, page_size=3, max_pages=2)
    assert sample["incomplete_families"] == 1
    assert len(decoded) <= 15  # Two documents per included operation plus bounded metadata.


def test_malformed_or_mismatched_notes_cannot_advance_the_clock(db):
    task(db)
    deliver(db, verdict="reject")
    audit(db, "escalate", 20, escalation_kind="rework_arbitration", decision_id="d")
    for data in ("{", "[]", '{"round":true}', '{"at":24,"decision_id":"d"}', '{"round":2}'):
        TaskBoard(db).append_task_note("demo", "T", kind="repair_ready", text=data, now=NOW+24)
    audit(db, "decision", 50, decision_id="d")
    flow = report(db)
    assert flow["durations"]["escalation_to_decision"]["p50_seconds"] == 30
    assert not flow["durations"]["ready_to_decision"]["n"] and flow["missing_ready"] == 1


@pytest.mark.parametrize("by_guard", [False, True])
def test_authenticated_defect_note_binds_real_rejection_without_marking_automatic_proof(tmp_path, monkeypatch, by_guard):
    from dcp.core import StateDB, TaskSpec
    from dcp.core.auth import Authenticator
    from dcp.server import worker
    from test_compound_author_checks import write_card
    from test_land_fencing import _init_bare_and_work, _make_project, _push_branch_commit
    from test_pre_land_gated_review import land

    bare, work, base = _init_bare_and_work(tmp_path)
    path = write_card(work)
    base = _push_branch_commit(work, base, "main", {str(path.relative_to(work)): path.read_text(),
                              "src/one.py": "value = 1\n", "tests/test_parser.py": "def test_parser(): pass\n"}, "guard")
    head = _push_branch_commit(work, base, "candidate", {"src/one.py": "value = -1\n"}, "defect")
    spec = _make_project(bare)
    spec.config.update(compound={"enabled": True, "collect": True, "inject_author": True},
                       review={"pre_land": {"mode": "gated", "allow_pre_land_direct_done": True},
                               "post_land": {"auto_route_by_author": False, "default_reviewers": ["claude_opus_high"]}})
    app = ControlPlaneApp(StateDB(tmp_path / "observations.db"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Parse", owned_paths=("src/one.py",)))
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex", lease_seconds=600)
    tokens = {name: f"unit-test-token-for-{name}" for name in ("author", "operator")}
    auth = Authenticator.from_dict({"principals": [
        {"name": name, "token_env": name.upper(), "projects": ["demo"],
         "scopes": ["tasks:write", "tasks:read"] + (["projects:write"] if name == "operator" else [])}
        for name in tokens]}, environ={name.upper(): token for name, token in tokens.items()})

    def request(method, endpoint, *, user="operator", payload=None, **kw):
        return app.dispatch(method, "/v1/projects/demo/" + endpoint,
                            headers={"authorization": "Bearer " + tokens[user]},
                            raw_body=json.dumps(payload or {}).encode(), **kw)

    def classify(data, status=201, user="operator"):
        response = request("POST", "tasks/T/notes", user=user, payload={
            "kind": "defect_ref", "text": json.dumps(data), "actor": "fake-admin"})
        assert response.status == status, response.body

    def group():
        response = request("POST", "compound/collect")
        assert response.status == 200, response.body
        data = request("GET", "compound/status").body["roi_summary"]["prevention"]
        return data["cohorts"]["injected"]

    try:
        lesson, = request("GET", "tasks/T/context", query={"view": "author"}).body["context"]["compound_lessons"]
        binding = {"commit_sha": head, "finding_id": "F-observed"}
        binding.update({"guard_test": lesson["guard_test"], "card_version": lesson["card_version"]} if by_guard
                       else {"check_ref": lesson["check_ref"]})
        classify(binding, 403)  # local no-auth cannot attest
        app.auth = auth
        classify(binding, 403, user="author")
        classify({**binding, "source": "operator"}, 400)
        classify(binding)  # before the rejection it claims to explain
        app.auth = None
        monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **_: {
            "verdict": "reject", "findings": [{"severity": "major", "detail": "invalid value",
                                               "location": "src/one.py:1", "finding_id": "F-observed"}]})
        failed = land(app, head)
        assert failed.error == "pre_land_review_rejected" and failed.result["finding_ids"] == ["F-observed"]
        app.tasks.append_task_note("demo", "T", kind="defect_ref", actor="operator", text=json.dumps(binding))
        app.auth = auth
        classify({**binding, "commit_sha": base})
        classify({**binding, "finding_id": "F-forged"})
        classify({**binding, **({"card_version": "0"*64} if by_guard else {"check_ref": "risk-" + "0"*20})})
        assert group()["manual_same_defect"] == 0
        classify(binding)
        classify(binding)
        state = group()
        assert state["manual_same_defect"] == 1 and state["same_defect"] == 0
        assert state["unknown_defect"] == 1 and state["same_defect_rate"] is None
        assert app.tasks.get("demo", "T").state == "claimed"
        assert group() == state
        fixed = _push_branch_commit(work, head, "candidate", {"src/one.py": "value = 2\n"}, "repair")
        app.auth = None
        monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **_: {"verdict": "pass"})
        assert land(app, fixed).state == "succeeded"
        app.auth = auth
        settled = group()
        assert settled["completed"] == 1 and settled["manual_same_defect"] == 1
        assert settled["first_pass"] == 0 and settled["same_defect"] == 0
    finally:
        app.db.close()


def test_first_delivery_uses_operations_not_review_or_final_task_state(db):
    for tid in ("retry", "direct", "exception", "no-evidence"):
        task(db, tid)
    deliver(db, tid="retry", at=1, error="verification_failed:fast")
    for tid, mode, checks in (
        ("retry", "verified", []),
        ("direct", "verified", []),
        ("exception", "skip_ci_authorized", [{"command": "pytest", "result": "passed"}]),
        ("no-evidence", "skip_ci_authorized", []),
    ):
        _insert_op(db, project_id="demo", operation_id=tid, kind="deliver", aggregate_key=f"task:{tid}",
                   state="succeeded", payload={"task_id": tid, "commit_sha": "b"*40},
                   result={"ci_mode": mode, "skip_ci_attestation": {"local_checks": checks}},
                   created_at=NOW+20, updated_at=NOW+30)
        TaskBoard(db).complete_task("demo", tid, now=NOW+31)
    data = report(db)["delivery"]
    assert data == {"first_attempt_tasks": 4, "first_attempt_succeeded": 3, "first_attempt_success_rate": .75,
                    "incomplete_tasks": 0, "verified": 2, "authorized_skips": 2,
                    "skips_without_local_checks": 1, "unknown_ci_mode": 0}
    reviews = TaskBoard(db).progress_summary("demo", now=NOW+35)["rework_metrics"]["last_7d"]
    assert reviews["reviewed_tasks"] == 0 and reviews["reviewed_first_pass_rate"] is None
    assert reviews["completed_without_review"] == 4
