"""A single repair retry never authorizes a merge or resets a family budget."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.core import TaskSpec, ValidationError
from dcp.executors.acceptance_reviewer import finding_fingerprint
from dcp.server import worker
from test_land_fencing import _push_branch_commit
from test_pre_land_gated_review import gated, land
from test_pre_land_shadow_review import candidate
from test_self_converging_acceptance import _make_app, _prep_awaiting, _settle


def issue(name):
    return {"severity": "major", "detail": name, "location": "src/a.py:1", "confidence": .97,
            "evidence_quote": "return stale", "scope": "core_ac"}


A, B = issue("missed cleanup"), issue("missing retry")
A_ID, B_ID = (finding_fingerprint(i) for i in (A, B))
CHECKS = [{"finding_id": A_ID, "status": "closed", "evidence": "cleanup ran"},
          {"finding_id": B_ID, "status": "reproducible", "evidence": "retry count zero"}]
OPEN = {**B, "finding_id": B_ID, "scope": "previous_finding"}


def make(tmp_path, mode="enabled", **options):
    cfg = {"bounded_repair": mode, "auto_converge_extra_rounds": 1,
           "max_auto_rejects": 2, "auto_lock_on_first_reject": True, **options}
    return _make_app(tmp_path, acc_cfg=cfg)


def start(app, tid="T", *, root=None):
    task = app.tasks.add_task("demo", TaskSpec(task_id=tid, title="Task", owned_paths=("src/a.py",)))
    if root:
        app.tasks.update_task_context("demo", tid, {"root_task_id": root, "rework_chain_depth": 1})
    _prep_awaiting(app, tid, "a" * 40)
    assert _settle(app, tid, verdict="reject", findings=[A, B])[0] == 200
    _prep_awaiting(app, tid, "b" * 40)
    return task


def finish(app, tid="T", *, checks=CHECKS, findings=None, run_id=None):
    status, body = _settle(app, tid, verdict="reject", findings=[OPEN] if findings is None else findings,
                           statuses=checks, run_id=run_id)
    assert status == 200, body
    return body["summary"]["settlements"][tid]


def observed(app, tid="T"):
    return app.tasks.get("demo", tid).context["review_feedback"]["rework_decision"]["repair"]


@pytest.mark.parametrize("mode", ["off", "shadow", "enabled"])
def test_modes_and_replay(tmp_path, mode):
    app = make(tmp_path, mode)
    start(app)
    assert finish(app, run_id="round-2")["action"] == "requeued_for_converging_rework"
    assert finish(app, run_id="round-2")["deduplicated"]
    task = app.tasks.get("demo", "T")
    assert task.state == "ready" and not task.claim_token
    if mode == "off":
        assert "repair" not in task.context["review_feedback"]["rework_decision"]
    else:
        note = observed(app)
        assert note["eligible"] and note["granted"] == (mode == "enabled")
        assert note["remaining"] == int(mode == "shadow")
    _prep_awaiting(app, "T", "c" * 40)
    _settle(app, "T", verdict="pass", findings=[],
            statuses=[{"finding_id": B_ID, "status": "closed", "evidence": "retry ran"}])
    assert app.tasks.get("demo", "T").state == "done"


@pytest.mark.parametrize("hazard", ["stalled", "scope", "signoff", "unknown", "no_closure", "new_blocker", "permission"])
def test_unsafe_or_unknown_progress_goes_to_arbitration(tmp_path, hazard):
    app = make(tmp_path)
    start(app)
    checks = CHECKS
    findings = [OPEN]
    if hazard == "scope":
        app.tasks.update_task_context("demo", "T", {"spec_rev": 99})
    elif hazard == "signoff":
        app.tasks.update_task_context("demo", "T", {"requires_human_signoff": True})
    elif hazard in ("stalled", "no_closure"):
        checks = CHECKS[1:]
    elif hazard == "unknown":
        checks = CHECKS[:1]
    elif hazard == "new_blocker":
        findings.append({**issue("risk"), "severity": "blocker", "scope": "data_integrity"})
    elif hazard == "permission":
        findings[0] = {**OPEN, "requires_authorization": True}
    result = finish(app, checks=checks, findings=findings)
    if hazard == "unknown":
        # A reviewer that omitted a required disposition follows the existing retry route.
        assert result["action"] == "deferred_infra_retry"
        assert app.tasks.get("demo", "T").context["review_reject_count"] == 1
        return
    assert result["action"] == "escalated_max_rejects"
    assert not observed(app)["granted"]
    assert app.tasks.get("demo", "T").state == "escalated"


def test_concurrent_splits_share_one_budget(tmp_path):
    app = make(tmp_path, auto_converge_extra_rounds=2)
    app.tasks.add_task("demo", TaskSpec(task_id="root", title="Parent"))
    for tid in ("left", "right"):
        start(app, tid, root="root")
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(lambda tid: finish(app, tid, run_id=tid), ("left", "right")))
    assert sorted(r["action"] for r in receipts) == ["escalated_max_rejects", "requeued_for_converging_rework"]
    assert sum(observed(app, t)["granted"] for t in ("left", "right")) == 1
    start(app, "later", root="root")
    assert finish(app, "later")["action"] == "escalated_max_rejects"
    assert observed(app, "later")["reason"] == "family_budget_exhausted"


def test_pre_land_repair_keeps_claim_and_does_not_authorize_split(gated, monkeypatch):
    app, spec, _, work, _, head = gated
    spec.config["review"]["post_land"].update(bounded_repair="enabled", auto_converge_extra_rounds=2,
                                               max_auto_rejects=2, auto_split_on_non_blocking_max_rejects=True)
    app.projects.update_config(spec)
    original = app.tasks.get("demo", "T")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": [A, B]})
    assert land(app, head).error == "pre_land_review_rejected"
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "fixed"}, "fixed")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {
        "verdict": "reject", "findings": [OPEN], "locked_finding_statuses": CHECKS})
    op = land(app, revised, skip_ci_reason="verified locally")
    assert op.error == "pre_land_review_rejected" and not op.result.get("auto_split_after_ci")
    assert observed(app)["granted"]
    task = app.tasks.get("demo", "T")
    assert task.state == "claimed" and task.claim_token == original.claim_token
    assert land(app, revised, skip_ci_reason="verified locally").result["pre_land_review"]["cached"]
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 2


def test_invalid_mode_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        make(tmp_path, "sometimes")


@pytest.mark.parametrize("reviewers,eligible", [
    (["claude_opus_high", "gemini_neon_high"], True),
    (["claude_opus_high", "claude_opus_high"], False),
    (["claude_opus_high", "codex_astra_high"], False),
    (["claude_opus_high"], False),
])
def test_new_id_requires_independent_corroboration_of_real_delta(candidate, monkeypatch, reviewers, eligible):
    from dcp.executors.acceptance_reviewer import resolve_reviewer_profiles
    app, spec, _, work, _, head = candidate
    spec.config["review"]["pre_land"].update(mode="gated")
    spec.config["review"]["post_land"].update(bounded_repair="enabled", max_auto_rejects=2, auto_converge_extra_rounds=1,
                                               default_reviewers=["claude_opus_high", "gemini_neon_high"])
    app.projects.update_config(spec)
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex", author_model="gpt-6")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": [A]})
    assert land(app, head).error == "pre_land_review_rejected"
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "return stale"}, "fix")
    regression = {**issue("new branch"), "location": "last.txt:1", "scope": "direct_regression", "finding_id": "",
                  "regression_cause": "last.txt:1 bypasses recovery"}
    verdict = {"task_id": "T", "verdict": "reject", "findings": [regression], "locked_finding_statuses": CHECKS[:1]}
    profiles = resolve_reviewer_profiles(spec.config)
    runs = [{"profile": profiles[rid].to_dict(), "ok": True, "payload": {"results": [verdict]}} for rid in reviewers]
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {**verdict, "reviewer_runs": runs})
    op = land(app, revised)
    assert op.error == "pre_land_review_rejected" and not op.result.get("delivered")
    assert observed(app)["granted"] is eligible
    assert observed(app)["reason"] == ("corroborated_regression" if eligible else "unconfirmed_replacement")


def test_budget_rollback_and_edit_do_not_replenish(tmp_path, monkeypatch):
    from dcp.core.tasks import TaskBoard
    app = make(tmp_path)
    start(app)
    old = TaskBoard.requeue_task
    def interrupted(*a, **kw):
        raise RuntimeError("interrupted after allowance")
    monkeypatch.setattr(TaskBoard, "requeue_task", interrupted)
    status, _ = _settle(app, "T", verdict="reject", findings=[OPEN], statuses=CHECKS)
    assert status == 500
    monkeypatch.setattr(TaskBoard, "requeue_task", old)
    assert finish(app)["action"] == "requeued_for_converging_rework"
    app.tasks.update_task_context("demo", "T", {"spec_rev": 9, "auto_converge_rounds_used": 0})
    _prep_awaiting(app, "T", "c" * 40)
    assert finish(app)["action"] == "escalated_max_rejects"
    assert observed(app)["reason"] == "family_budget_exhausted"


def test_repair_does_not_revive_a_released_claim(tmp_path):
    from dcp.core import StaleClaimError
    app = make(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T", title="Recover", owned_paths=("src/a.py",)))
    _prep_awaiting(app, "T", "a" * 40)
    _settle(app, "T", verdict="reject", findings=[A, B])
    original = app.tasks.claim_task("demo", "T", owner_thread="owner-a", harness="codex")
    app.tasks.mark_awaiting_acceptance("demo", "T", summary={"commit_sha": "b" * 40},
                                       expected_claim_token=original.claim_token)
    assert finish(app)["action"] == "requeued_for_converging_rework"
    successor = app.tasks.claim_task("demo", "T", owner_thread="owner-b", harness="codex")
    assert successor.claim_token != original.claim_token
    with pytest.raises(StaleClaimError):
        app.tasks.heartbeat_task("demo", "T", claim_token=original.claim_token)
    assert app.tasks.heartbeat_task("demo", "T", claim_token=successor.claim_token).owner_thread == "owner-b"


def test_observation_with_zero_budget_preserves_existing_arbitration(tmp_path):
    app = make(tmp_path, "shadow", auto_converge_extra_rounds=0)
    start(app)
    assert finish(app)["action"] == "escalated_max_rejects"
    assert observed(app)["reason"] == "no_extra_round" and observed(app)["remaining"] == 0
