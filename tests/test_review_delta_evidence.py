"""Verify rerouted regression evidence against real objects, including bare repositories."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.executors.acceptance_reviewer import finding_fingerprint
from dcp.server import worker
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_remote_pull import await_claim, post
from test_pre_land_shadow_review import candidate, run, submit
from test_self_converging_acceptance import _prep_awaiting, _settle


def finding(anchor="entry.py:2"):
    return {"scope": "direct_regression", "confidence": .99, "severity": "major", "finding_id": "",
            "location": "handler.py:1", "detail": "new route reaches unsupported handler",
            "evidence_quote": "raise RuntimeError()", "regression_cause": f"{anchor} now calls handler()"}


@pytest.fixture
def history(candidate):
    app, spec, bare, work, base, _ = candidate
    spec.config["review"]["pre_land"].update(mode="gated", remote_poll_interval_seconds=.01, timeout_seconds=8)
    spec.config["review"]["post_land"].update(max_auto_rejects=4)
    app.projects.update_config(spec)
    prior = _push_branch_commit(work, base, "old", {
        "entry.py": "import util\npass\n# unrelated\n", "handler.py": "raise RuntimeError()\n",
        "guard.py": "if guarded: return\n", "old.py": "one\ntwo\nthree\nfour\nfive\n",
    }, "first candidate")
    _git(work, "mv", "old.py", "new.py")
    (work / "guard.py").unlink()
    (work / "new.py").write_text("one\ntwo\nthree\nfour\nhandler()\n")
    (work / "entry.py").write_text("import util\nhandler()\n# unrelated\n")
    (work / "binary").write_bytes(b"\x00\xffhello")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "new route")
    _git(work, "push", "origin", "HEAD:refs/heads/fix")
    head = _git(work, "rev-parse", "HEAD")
    app.tasks.update_task_context("demo", "T", {
        "review_reject_count": 2, "review_feedback": {"verdict": "reject", "commit_sha": prior, "at": 100},
    })
    return app, spec, bare, work, base, prior, head


@pytest.mark.parametrize("stage", ["local", "remote_pull", "post"])
@pytest.mark.parametrize("anchor,valid", [("entry.py:2", True), ("entry.py:3", False)])
def test_real_candidate_rechecks_local_remote_and_post(history, monkeypatch, stage, anchor, valid):
    app, spec, bare, _, base, _, head = history
    report = {"verdict": "reject", "findings": [finding(anchor)]}
    if stage == "post":
        _prep_awaiting(app, "T", head)
        status, body = _settle(app, "T", **report, run_id="round-two")
        assert status == 200, body
        assert body["summary"]["settlements"]["T"]["action"] == (
            "requeued_for_rework" if valid else "escalated_needs_human")
    else:
        spec.config["review"]["pre_land"]["executor"] = stage
        app.projects.update_config(spec)
        app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
        delivery = submit(app, head, task_id="T")
        if stage == "local":
            monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: report)
            op = run(app, delivery)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(run, app, delivery)
                job = await_claim(app)
                endpoint = f"/{job['fingerprint']}/report"
                body = {"worker_id": "remote", "claim_token": job["claim_token"], "review": report}
                post(app, endpoint, {**body, "claim_token": "stale"}, 409)
                post(app, endpoint, body)
                assert post(app, endpoint, body)["idempotent"]
                op = future.result(10)
        assert op.state == "failed"
        assert op.result["pre_land_review"]["verdict"] == ("reject" if valid else "needs_human")
        assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "T").context["review_reject_count"] == (3 if valid else 2)


def test_git_classification_from_pinned_history(history, monkeypatch):
    from dcp.executors import review_delta
    _, _, bare, work, base, prior, head = history
    def check(anchor, **changes):
        f = {**finding(anchor), **changes}
        return review_delta.review_delta_evidence(bare, prior, head, base, [f])[0]["status"]
    assert check("entry.py:2") == "verified"
    assert check("old:guard.py:1") == "verified"
    assert check("new.py:5") == "verified"
    for anchor in ("missing.py:9", "entry.py:1", "entry.py:4", "new.py:1", "../entry.py:2", "binary:1"):
        assert check(anchor) != "verified"
    assert check("entry.py:2", evidence_quote="fabricated") != "verified"
    assert check("entry.py:2", location="handler.py:3") != "verified"
    assert check("entry.py:2", regression_cause="missing location") != "verified"
    other = _push_branch_commit(work, base, "advanced", {"other": "untouched"}, "base advanced")
    for before, after, current_base in [(other, head, base), (prior, head, other), ("", head, base),
                                         ("a" * 40, head, base), (head, head, base)]:
        assert review_delta.review_delta_evidence(bare, before, after, current_base, [finding()])[0]["status"] != "verified"
    monkeypatch.setattr(review_delta, "MAX_PATCH_BYTES", 8)
    assert check("entry.py:2") == "insufficient"


def test_unverified_claim_does_not_clear_real_blocker(history):
    app, _, _, _, _, _, head = history
    _prep_awaiting(app, "T", head)
    data = {**finding(), "scope": "data_integrity", "severity": "blocker", "regression_cause": "",
            "detail": "writes partial state"}
    status, body = _settle(app, "T", verdict="reject", findings=[finding("made_up.py:9"), data])
    assert status == 200, body
    ctx = app.tasks.get("demo", "T").context
    assert ctx["review_reject_count"] == 3
    assert ctx["review_feedback"]["open_finding_ids"] == [finding_fingerprint(data)]


def test_merged_pass_cannot_hide_unsubstantiated_regression(history):
    app, _, _, _, _, _, head = history
    _prep_awaiting(app, "T", head)
    status, body = _settle(app, "T", verdict="pass", findings=[finding("bogus.py:100")])
    assert status == 200, body
    assert app.tasks.get("demo", "T").state != "done"
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 2


def test_stale_generation_during_git_verification_is_fenced(history, monkeypatch):
    from dcp.server.services import acceptance_service
    app, _, _, _, _, _, head = history
    _prep_awaiting(app, "T", head)
    verify = acceptance_service.review_delta_evidence
    def replace_checklist(*args):
        evidence = verify(*args)
        app.tasks.update_task_context("demo", "T", {"locked_rework_version": 92})
        return evidence
    monkeypatch.setattr(acceptance_service, "review_delta_evidence", replace_checklist)
    status, _ = _settle(app, "T", verdict="reject", findings=[finding("bogus.py:4")])
    assert status == 409
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance" and task.context["review_reject_count"] == 2


def test_prompt_truncation_and_forged_telemetry_are_irrelevant(history):
    from dcp.server.services.acceptance_service import verify_regression_claims
    from dcp.executors.acceptance_reviewer import extract_task_rereview_meta
    app, spec, _, _, _, _, head = history
    meta = extract_task_rereview_meta({**app.tasks.get("demo", "T").to_dict(), "bounded_diff": "[TRUNCATED]"})
    result = {"verdict": "reject", "findings": [finding()], "delta_evidence": [{"status": "unrelated"}]}
    verify_regression_claims(result, meta, spec, head)
    assert result["verdict"] == "reject" and result["delta_evidence"][0]["status"] == "verified"
    result = {"verdict": "reject", "findings": [finding("no.py:8")], "delta_evidence": [{"status": "verified"}]}
    verify_regression_claims(result, meta, spec, head)
    assert result["verdict"] == "needs_human" and result["delta_evidence"][0]["status"] == "unrelated"


def test_raw_reviewer_runs_missing_cause_stay_unresolved(history):
    import json
    from test_rereview_scope_lock import _make_reviewer_run

    app, _, _, _, _, prior, head = history
    _prep_awaiting(app, "T", head)
    run = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject",
                             findings=[{**finding(), "regression_cause": "no line reference"}])
    body = {"reviewer_runs": [run], "task_ids": ["T"],
            "reviewed_snapshots": app._capture_review_snapshots("demo", ["T"])}
    response = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts",
                            raw_body=json.dumps(body).encode())
    assert response.status == 200, response.body
    task = app.tasks.get("demo", "T")
    assert task.state == "escalated" and task.context["review_reject_count"] == 2
    assert task.context["review_feedback"]["commit_sha"] == prior
    assert task.context["last_acceptance_review"]["delta_evidence"][0]["reason"] == "missing_anchor"
