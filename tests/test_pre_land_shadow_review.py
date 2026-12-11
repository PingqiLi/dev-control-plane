"""Prechecks and pre-land observations on the ordinary verify and deliver paths."""

from __future__ import annotations

import json
import time
import threading
from contextlib import contextmanager

import pytest

from dcp.core import StateDB, TaskSpec, ValidationError
from dcp.executors import acceptance_reviewer
from dcp.server import ControlPlaneApp, WorkerPool, worker
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit


@pytest.fixture
def candidate(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    first = _push_branch_commit(work, base, "first", {"first.txt": "first hunk\n"}, "first")
    head = _push_branch_commit(work, first, "candidate", {"last.txt": "last hunk\n"}, "last")
    spec = _make_project(bare)
    spec.config.setdefault("review", {})["pre_land"] = {"mode": "shadow", "policy_version": 1}
    spec.config.setdefault("review", {})["post_land"] = {"auto_route_by_author": False, "default_reviewers": ["claude_opus_high"]}
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec(task_id="T", title="Candidate", acceptance=("Read both hunks",),
                                        description="Candidate contract"))
    yield app, spec, bare, work, base, head
    app.shadow_reviews.stop()


def submit(app, head, endpoint="land", **fields):
    response = app.dispatch("POST", f"/v1/projects/demo/{endpoint}",
                            raw_body=json.dumps({"commit_sha": head, **fields}).encode())
    assert response.status == 202, response.body
    return response.body["operation"]


def run(app, op):
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", op["operation_id"])


@pytest.mark.parametrize("single", [False, True])
def test_precheck_never_supplies_ci(candidate, single):
    app, spec, _, _, _, head = candidate
    checks = [{"name": "wiring", "cmd": ["true"], "input_paths": ["first.txt"]}]
    if not single:
        checks += [
            {"name": "lint", "cmd": ["true"]}, {"name": "integration", "cmd": ["false"]},
            {"name": "suite", "cmd": ["pytest", "-q", "tests"]},
            {"name": "later", "cmd": ["false"], "stage": 1},
        ]
    spec.config["verify"]["commands"] = checks
    app.projects.update_config(spec)
    op = run(app, submit(app, head, "verify", mode="precheck", aggregate_key="task:T"))
    assert op.state == "succeeded", op.error
    assert op.result["is_authoritative_ci"] is False
    assert [s["name"] for s in op.result["steps"]] == (["wiring"] if single else ["wiring", "lint"])
    assert app.verifier.find_passing("demo", commit_sha=head) is None
    assert app.verifier.latest_for_head("demo", "task:T", head) is None
    assert app.verifier.latest_for_commit("demo", head) is None
    with app.db.read() as conn:
        row = conn.execute("SELECT summary_json FROM verification_runs").fetchone()
        assert json.loads(row[0])["mode"] == "precheck"
        assert not conn.execute("SELECT 1 FROM lane_cache").fetchone()
    # Include the identical plan_digest case. Its single lane still has to run.
    if single:
        formal = run(app, submit(app, head, "verify", aggregate_key="task:T"))
        assert formal.state == "succeeded" and formal.result["run_id"] != op.result["run_id"]
        assert not formal.result["steps"][0]["cached"]
        run(app, submit(app, head, "verify", aggregate_key="task:T", mode="precheck", operation_id="another"))
        assert app.verifier.latest_for_head("demo", "task:T", head).run_id == formal.result["run_id"]


def test_external_precheck_never_supplies_ci(candidate):
    app, spec, _, _, _, head = candidate
    plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), commit_sha=head,
                                       mode="precheck", aggregate_key="task:T")
    app.verifier.record_external_result(
        spec, plan, outcome="succeeded", reported_result={
            "commit_sha": head, "status": "passed",
            "steps": [{"name": cmd.name, "argv": list(cmd.argv), "exit_code": 0} for cmd in plan.commands],
        },
    )
    with app.db.read() as conn:
        assert conn.execute("SELECT status FROM verification_runs").fetchone()[0] == "passed"
    assert app.verifier.find_passing("demo", commit_sha=head, plan_digest=plan.plan_digest) is None


def await_report(app, queued):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        entry = app.db.kv_get("demo", "pre_land_review", queued["fingerprint"])
        if entry:
            return entry[1]
        time.sleep(.02)
    pytest.fail(f"shadow observation did not finish for {queued['fingerprint']}")


def test_shadow_land_finishes_while_candidate_reviewer_is_blocked(candidate, monkeypatch):
    app, _, bare, work, base, head = candidate
    fid = "F-existing"
    app.tasks.update_task_context("demo", "T", {
        "completion_summary": {"commit_sha": "a" * 40},
        "locked_rework_version": 1, "locked_rework_findings": [{"finding_id": fid, "detail": "broken result"}],
        "rework_rebuttals": [{"finding_id": fid, "commit_sha": head, "evidence": "inspect the last hunk"}],
    })
    order, workdirs = [], []
    release = threading.Event()
    entered = threading.Event()
    original_lock = worker._branch_merge_lock

    @contextmanager
    def lock(*args):
        order.append("lock")
        with original_lock(*args):
            yield

    def reviewer(profile, *, prompt, workdir):
        entered.set()
        assert release.wait(10), "delivery waited for the shadow reviewer"
        order.append("review")
        workdirs.append(workdir)
        assert workdir != work and _git(workdir, "rev-parse", "HEAD") == head
        assert not (workdir.stat().st_mode & 0o222)
        assert not ((workdir / "first.txt").stat().st_mode & 0o222)
        assert f"{base}..{head}" in prompt and "+first hunk" in prompt and "+last hunk" in prompt
        assert "Candidate contract" in prompt and "inspect the last hunk" in prompt and "a" * 40 not in prompt
        return {"ok": True, "profile": profile.to_dict(), "payload": {"results": [{
            "task_id": "T", "verdict": "reject", "summary": "Unresolved finding",
            "locked_finding_statuses": [{"finding_id": fid, "status": "reproducible", "evidence": "last hunk"}],
            "findings": [{"finding_id": fid, "scope": "previous_finding", "severity": "major", "confidence": 0.99,
                          "location": "last.txt:1", "evidence_quote": "last hunk", "detail": "broken result"}],
        }]}}

    original_verify = app.verifier.run_for_project

    def verify(*args, **kwargs):
        order.append("verify")
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(worker, "_branch_merge_lock", lock)
    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", reviewer)
    monkeypatch.setattr(app.verifier, "run_for_project", verify)
    tree = _git(bare, "rev-parse", f"{head}^{{tree}}")
    queued = submit(app, head, task_id="T", authoritative_base_sha="f" * 40,
                    candidate_tree_oid="f" * 40, target_branch="wrong", pre_land_review={"verdict": "pass"})
    payload = queued["payload"]
    assert [payload[k] for k in ("target_branch", "authoritative_base_sha", "commit_sha", "candidate_tree_oid")] == [
        "main", base, head, tree]
    op = run(app, queued)
    assert op.state == "succeeded", op.error
    try:
        assert order == ["verify", "lock"] and entered.wait(5)
        assert _git(bare, "rev-parse", "main^{tree}") == tree
        assert app.tasks.get("demo", "T").state == "done"
        receipt = op.result["pre_land_review"]
        assert receipt["verdict"] == "queued" and not receipt["would_block"]
    finally:
        release.set()
    summary = await_report(app, receipt)
    assert summary["queue_wait_seconds"] >= 0 and summary["duration_seconds"] > 0
    assert summary["reviewer_call_count"] == 1 and not workdirs[0].exists()
    assert summary["verdict"] == "reject" and summary["would_block"] and summary["findings_count"] == 1
    assert summary == app.db.kv_get("demo", "pre_land_review", summary["fingerprint"])[1]
    assert "reviewer_runs" not in summary and summary["elapsed_s"] >= 0 and not summary["cached"]
    evidence = app.db.cas.get_json(summary["cas_sha256"])
    assert evidence["reviewer_runs"] and evidence["findings"][0]["finding_id"] == fid
    assert _git(bare, "rev-parse", "main^{tree}") == tree
    assert app.tasks.get("demo", "T").state == "done"


def test_shadow_cache_invalidation(candidate, monkeypatch):
    app, spec, bare, work, base, head = candidate
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    calls = []

    def review(**kwargs):
        calls.append(kwargs)
        return {"verdict": "pass", "findings": []}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)

    def attempt():
        op = run(app, submit(app, head, task_id="T"))
        assert op.state == "failed" and not op.result["delivered"]
        return op.result["pre_land_review"]

    previous = await_report(app, attempt())
    hit = attempt()
    assert hit == {**previous, "cached": True} and len(calls) == 1
    for mutate in (
        lambda: app.tasks.update_task("demo", "T", description="amended"),
        lambda: app.tasks.clear_github_drift_fields("demo", "T", synced_fields=[], max_revision=0, issue_body="issue"),
        lambda: app.tasks.update_task("demo", "T", acceptance=["new AC"]),
        lambda: app.tasks.update_task_context("demo", "T", {"locked_rework_version": 2}),
        lambda: app.tasks.update_task_context("demo", "T", {"locked_rework_findings": [{"detail": "new item"}]}),
    ):
        mutate()
        fresh = attempt()
        assert not fresh["cached"] and fresh["fingerprint"] != previous["fingerprint"]
        previous = await_report(app, fresh)
    assert calls[-1]["task_packet"]["description"] == "amended"
    assert calls[-1]["task_packet"]["issue_body"] == "issue"
    spec.config["review"]["pre_land"]["policy_version"] = 2
    app.projects.update_config(spec)
    policy_change = attempt()
    assert not policy_change["cached"] and policy_change["fingerprint"] != previous["fingerprint"]
    head = _push_branch_commit(work, head, "candidate", {"new.txt": "new"}, "new head")
    new_head = attempt()
    assert not new_head["cached"] and new_head["fingerprint"] != policy_change["fingerprint"]
    _push_branch_commit(work, base, "main", {"unrelated": "base change"}, "new base")
    new_base = attempt()
    assert not new_base["cached"] and new_base["fingerprint"] != new_head["fingerprint"]
    await_report(app, new_base)
    assert len(calls) == 9


@pytest.mark.parametrize("when", ["before_cache_hit", "during_review"])
def test_gated_claim_fences_reads_and_late_writes(candidate, monkeypatch, when):
    app, spec, bare, _, base, head = candidate
    spec.config["review"]["pre_land"]["mode"] = "gated"
    claim = app.tasks.claim_task("demo", "T", owner_thread="first", harness="codex", lease_seconds=600)
    calls = []

    def reclaim():
        app.tasks.expire_task_leases(project_id="demo", now=claim.claim_lease_until + 1)
        app.tasks.claim_task("demo", "T", owner_thread="second", harness="codex")

    def review(**kwargs):
        calls.append(1)
        if when == "during_review":
            reclaim()
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    spec.config["verify"]["commands"] = [{"name": "fail", "cmd": ["false"]}]
    app.projects.update_config(spec)
    if when == "before_cache_hit":
        first = run(app, submit(app, head, task_id="T", claim_token=claim.claim_token))
        assert first.result["pre_land_review"]["verdict"] == "pass"
    queued = submit(app, head, task_id="T")  # Legacy tokenless land still pins the server generation.
    if when == "before_cache_hit":
        reclaim()
    monkeypatch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("stale claim ran CI"))
    op = run(app, queued)
    assert op.state == "failed" and op.result["ownership_lost"] and len(calls) == 1
    assert _git(bare, "rev-parse", "main") == base
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM kv_state WHERE namespace='pre_land_review'").fetchone()[0] == (
            1 if when == "before_cache_hit" else 0)


def test_pinned_base_rechecked_before_review(candidate, monkeypatch):
    app, _, _, work, base, head = candidate
    op = submit(app, head, task_id="T", expected_base_sha=base)
    _push_branch_commit(work, base, "main", {"other": "new base"}, "advance target")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("stale base reviewed"))
    settled = run(app, op)
    assert settled.state == "failed" and settled.result["pre_verify_base_mismatch"]


def test_candidate_review_rejects_wrong_checkout(candidate):
    _, _, _, work, base, head = candidate
    with pytest.raises(ValidationError, match="pinned head and tree"):
        acceptance_reviewer.run_pre_land_candidate_review(task_packet={}, base_sha=base, head_sha=head,
                                                          candidate_tree_oid="f" * 40, workdir=work)


def test_no_lightweight_subset_uses_one_bounded_fallback(candidate):
    app, spec, _, _, _, head = candidate
    spec.config["verify"]["commands"] = [
        {"name": "full", "cmd": ["false"], "timeout_seconds": 500},
        {"name": "integration", "cmd": ["true"], "stage": 1, "timeout_seconds": 60},
    ]
    plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), commit_sha=head,
                                       mode="precheck", aggregate_key="task:T")
    assert "mode:precheck" in plan.reasons and [c.name for c in plan.commands] == ["integration"]


def test_gated_submission_pins_actual_branch_even_at_head(candidate):
    app, spec, bare, _, base, _ = candidate
    spec.config["review"]["pre_land"]["mode"] = "gated"
    app.projects.update_config(spec)
    payload = submit(app, base)["payload"]
    assert payload["authoritative_base_sha"] == payload["commit_sha"] == base
    assert payload["candidate_tree_oid"] == _git(bare, "rev-parse", f"{base}^{{tree}}")
    assert payload["expected_base_sha"] is None


def test_shadow_review_failure_does_not_bypass_final_base_cas(candidate, monkeypatch):
    app, _, bare, work, base, head = candidate

    def unavailable(**kwargs):
        raise RuntimeError("reviewer unavailable")

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", unavailable)
    verify = app.verifier.run_for_project

    def move_during_ci(*args, **kwargs):
        _push_branch_commit(work, base, "main", {"other.txt": "concurrent change"}, "advance target")
        return verify(*args, **kwargs)

    monkeypatch.setattr(app.verifier, "run_for_project", move_during_ci)
    op = run(app, submit(app, head, task_id="T", expected_base_sha=base))
    assert op.state == "failed" and op.result["base_branch_moved"]
    summary = await_report(app, op.result["pre_land_review"])
    assert summary["verdict"] == "error" and summary["would_block"]
    assert "reviewer unavailable" in app.db.cas.get_json(summary["cas_sha256"])["error"]
    assert _git(bare, "ls-tree", "--name-only", "main").splitlines() == ["init.txt", "other.txt"]


def test_shadow_reads_queued_snapshot_after_non_conflicting_land(candidate, monkeypatch):
    app, _, bare, work, base, head = candidate
    queued = submit(app, head, task_id="T")
    new_base = _push_branch_commit(work, base, "main", {"other.txt": "concurrent change"}, "advance target")
    observed = []

    def review(**kwargs):
        observed.append((kwargs["base_sha"], kwargs["head_sha"], _git(kwargs["workdir"], "rev-parse", "HEAD")))
        return {"verdict": "reject", "findings": []}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    op = run(app, queued)
    await_report(app, op.result["pre_land_review"])
    assert observed == [(base, head, head)]
    assert op.state == "succeeded" and op.result["merge"]["old_base_sha"] == new_base
    assert _git(bare, "show", "main:other.txt") == "concurrent change"


def test_remote_pr_pins_provider_base_instead_of_stale_local_ref(candidate, monkeypatch, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    _, spec, bare, work, base, head = candidate
    remote_base = _push_branch_commit(work, base, "remote-main", {"remote.txt": "new base"}, "advance remote")
    spec = replace(spec, provider="github")
    spec.config["merge"]["local_only"] = False
    app = ControlPlaneApp(StateDB(tmp_path / "pr.sqlite"))
    app.projects.register(spec)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *args: SimpleNamespace(
        base_branch="main", base_sha=remote_base, head_sha=head))
    op = submit(app, head, pr_number=1)
    assert _git(bare, "rev-parse", "main") == base
    assert op["payload"]["authoritative_base_sha"] == remote_base
    assert op["payload"]["candidate_tree_oid"] == _git(work, "rev-parse", f"{head}^{{tree}}")


def test_pending_shadow_deduplicates_across_deliveries(candidate, monkeypatch):
    app, spec, _, _, _, head = candidate
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    release, entered = threading.Event(), threading.Event()
    other = ControlPlaneApp(StateDB(app.db.path))
    observed = []

    def review(*, task_packet, **kwargs):
        observed.append(task_packet["description"])
        entered.set()
        assert release.wait(10)
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    try:
        first = run(app, submit(app, head, task_id="T"))
        assert entered.wait(5)
        second = run(other, submit(other, head, task_id="T"))
        receipt = first.result["pre_land_review"]
        assert second.result["pre_land_review"] == receipt and receipt["verdict"] == "queued"
        app.tasks.update_task("demo", "T", description="Replacement contract")
    finally:
        release.set()
        other.shadow_reviews.stop()
    assert await_report(app, receipt)["verdict"] == "pass"
    fresh = run(app, submit(app, head, task_id="T")).result["pre_land_review"]
    assert fresh["fingerprint"] != receipt["fingerprint"]
    await_report(app, fresh)
    assert observed == ["Candidate contract", "Replacement contract"]


def test_pre_land_review_uses_merge_base_diff_when_target_branch_diverges(candidate, monkeypatch):
    app, spec, bare, work, base, head = candidate
    # Advance main concurrently after head branched off base so base_sha is NOT an ancestor of head.
    diverged_base = _push_branch_commit(work, base, "main", {"unrelated.txt": "other task change"}, "concurrent main")
    _git(work, "checkout", "--detach", head)
    captured_prompts: list[str] = []

    def fake_run(profile, *, prompt, workdir):
        captured_prompts.append(prompt)
        return {
            "ok": True, "profile": profile.to_dict(), "prompt_sha256": "0" * 16, "elapsed_s": 1.0,
            "error": None, "error_info": None,
            "payload": {"results": [{"task_id": "T", "verdict": "pass", "summary": "ok", "findings": [],
                                     "questions": [], "locked_finding_statuses": []}],
                        "out_of_scope_proposals": []},
        }

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", fake_run)
    packet = app.tasks.get("demo", "T").to_dict()
    review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=packet, base_sha=diverged_base, head_sha=head,
        candidate_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
        workdir=work, project_config=spec.config,
    )
    assert review["verdict"] == "pass", review
    assert captured_prompts
    prompt = captured_prompts[0]
    assert f"git diff {base}..{head}" in prompt
    assert "unrelated.txt" not in prompt


def test_pre_land_review_enforces_budget_and_per_reviewer_timeout_cap(candidate, monkeypatch):
    app, spec, bare, work, base, head = candidate
    seen_timeouts: list[int] = []

    def fast_run(profile, *, prompt, workdir):
        seen_timeouts.append(profile.timeout_sec)
        return {
            "ok": True, "profile": profile.to_dict(), "prompt_sha256": "0" * 16, "elapsed_s": 0.1,
            "error": None, "error_info": None,
            "payload": {"results": [{"task_id": "T", "verdict": "pass", "summary": "ok", "findings": [],
                                     "questions": [], "locked_finding_statuses": []}],
                        "out_of_scope_proposals": []},
        }

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", fast_run)
    packet = app.tasks.get("demo", "T").to_dict()
    cfg = {
        **spec.config,
        "review": {**spec.config["review"], "pre_land": {"mode": "shadow", "timeout_seconds": 400, "reviewer_timeout_seconds": 180}},
    }
    ok_review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=packet, base_sha=base, head_sha=head,
        candidate_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
        workdir=work, project_config=cfg,
    )
    assert ok_review["verdict"] == "pass"
    assert seen_timeouts and all(t <= 180 for t in seen_timeouts)

    # Deadline expiry returns structured retryable timeout error instead of hanging/needs_human.
    def slow_run(profile, *, prompt, workdir):
        time.sleep(0.08)
        return {
            "ok": False, "cancelled": True, "profile": profile.to_dict(), "prompt_sha256": "0" * 16,
            "elapsed_s": 0.08, "error": "cancelled", "payload": None,
        }

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", slow_run)
    expired_cfg = {
        **spec.config,
        "review": {**spec.config["review"], "pre_land": {"mode": "shadow", "timeout_seconds": 0.02}},
    }
    timeout_review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=packet, base_sha=base, head_sha=head,
        candidate_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
        workdir=work, project_config=expired_cfg,
    )
    assert timeout_review["verdict"] == "error"
    assert timeout_review["infra_reason"] == "timeout"
    assert timeout_review["infra_retryable"] is True


def test_stage_specific_http_reviewer_uses_pinned_candidate(candidate, monkeypatch):
    import io
    from types import SimpleNamespace
    from urllib import request
    app, spec, bare, _, _, head = candidate
    spec.config["review"]["pre_land"].update(
        mode="gated", reviewers={"api": {"harness": "http_llm", "model": "opaque-v1", "family": "new-family"}},
        auto_route_by_author=False, default_reviewers=["api"],
    )
    app.projects.update_config(spec)
    calls = []

    def generate(req, *, timeout):
        data = json.loads(req.data)
        assert data["response_format"]["json_schema"]["schema"] == acceptance_reviewer.BATCH_VERDICT_SCHEMA
        assert "last hunk" in data["messages"][0]["content"]
        calls.append(data["model"])
        verdict = {"results": [{"task_id": "T", "verdict": "pass", "summary": "ok", "findings": [],
                                "questions": [], "locked_finding_statuses": []}], "out_of_scope_proposals": []}
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(verdict)}}]}).encode())

    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=generate))
    op = run(app, submit(app, head, task_id="T"))
    assert op.state == "succeeded", op.error
    assert calls == ["opaque-v1"] and op.result["pre_land_review"]["verdict"] == "pass"
    assert _git(bare, "rev-parse", "main^{tree}") == _git(bare, "rev-parse", f"{head}^{{tree}}")


def test_shadow_slot_wait_does_not_block_land_or_shutdown(candidate, monkeypatch):
    app, spec, _, _, _, head = candidate
    calls = []
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: calls.append(kw))
    cfg = worker.pre_land_config(spec)
    with worker._review_slot(app.db.path.parent, "demo", cfg, threading.Event()):
        op = run(app, submit(app, head, task_id="T"))
        assert op.state == "succeeded" and op.result["pre_land_review"]["verdict"] == "queued"
        assert app.tasks.get("demo", "T").state == "done"
        WorkerPool(app).stop()
        result = await_report(app, op.result["pre_land_review"])
        assert result["verdict"] == "error" and result["queue_wait_seconds"] > 0
        assert result["duration_seconds"] == result["reviewer_call_count"] == 0
    assert calls == []


def test_submit_failure_releases_committed_reservation(candidate, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    app, *_ = candidate
    key = ("demo", "local_shadow_pending", "candidate")
    other = StateDB(app.db.path)

    def rejected_submit(self, *args):
        assert other.kv_get(*key) is not None  # Visible to a different connection before submission.
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(ThreadPoolExecutor, "submit", rejected_submit)
    with pytest.raises(RuntimeError, match="executor unavailable"):
        app.shadow_reviews.submit("demo", key[-1], {"queue_wait_timeout_seconds": 30}, lambda *_: None)
    assert other.kv_get(*key) is None


def test_publish_failure_rolls_back_report_and_releases_reservation(candidate):
    app, *_ = candidate
    entered = threading.Event()
    key = ("demo", "local_shadow_pending", "candidate")
    report = ("demo", "test_reports", "candidate")
    cfg = {"queue_wait_timeout_seconds": 30}

    def broken(conn):
        app.db.kv_cas_put_in_tx(conn, *report, "partial")
        entered.set()
        raise RuntimeError("failed to publish")

    app.shadow_reviews.submit("demo", key[-1], cfg, lambda *_: broken)
    assert entered.wait(5)
    deadline = time.monotonic() + 5
    while app.db.kv_get(*key) and time.monotonic() < deadline:
        time.sleep(.01)
    assert app.db.kv_get(*key) is None and app.db.kv_get(*report) is None
    retried = threading.Event()
    app.shadow_reviews.submit("demo", key[-1], cfg, lambda *_: retried.set())
    assert retried.wait(5)


def test_shadow_stop_cancels_backlog_and_bounds_active_wait(candidate, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dcp.server import shadow_review

    app, *_ = candidate
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(shadow_review, "ThreadPoolExecutor", lambda **kw: pool)
    running, release, finished = threading.Event(), threading.Event(), threading.Event()
    may_publish, writer_held = threading.Event(), threading.Event()
    submitted = []
    submit_job = pool.submit

    def track_submit(*args):
        future = submit_job(*args)
        submitted.append(future)
        return future

    monkeypatch.setattr(pool, "submit", track_submit)
    cancelled_calls = []
    cfg = {"queue_wait_timeout_seconds": 30}

    def blocked(stop, queued):
        running.set()
        assert may_publish.wait(5)

        def publish(conn):
            writer_held.set()
            assert release.wait(5)
            assert stop.is_set()
            finished.set()
        return publish

    try:
        app.shadow_reviews.submit("demo", "active", cfg, blocked)
        assert running.wait(5)
        app.shadow_reviews.submit("demo", "queued", cfg, lambda *_: cancelled_calls.append("queued"))
        may_publish.set()
        assert writer_held.wait(5)
        start = time.monotonic()
        WorkerPool(app).stop(timeout=.05)
        assert time.monotonic() - start < 1 and not finished.is_set()
        assert submitted[1].cancelled()
        assert app.db.kv_get("demo", "local_shadow_pending", "active") is not None
    finally:
        may_publish.set()
        release.set()
        app.shadow_reviews.stop()
    assert finished.is_set() and not cancelled_calls
    assert app.db.kv_get("demo", "local_shadow_pending", "queued") is None
    assert app.db.kv_get("demo", "local_shadow_pending", "active") is None
    assert app.db.kv_get("demo", "pre_land_review", "queued") is None


def test_shadow_queued_for_slot_keeps_original_text(candidate, monkeypatch):
    app, spec, _, _, _, head = candidate
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    app.tasks.bind_github_issue("demo", "T", issue_number=1, issue_url="https://example.test/1", issue_body="Old issue")
    observed = []

    def review(*, task_packet, **kwargs):
        observed.append((task_packet["description"], task_packet["issue_body"]))
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    with worker._review_slot(app.db.path.parent, "demo", worker.pre_land_config(spec), threading.Event()):
        receipt = run(app, submit(app, head, task_id="T")).result["pre_land_review"]
        assert receipt["verdict"] == "queued" and not observed
        app.tasks.update_task("demo", "T", description="New contract")
        app.tasks.bind_github_issue("demo", "T", issue_number=1, issue_url="https://example.test/1", issue_body="New issue")
    assert await_report(app, receipt)["verdict"] == "pass"
    assert observed == [("Candidate contract", "Old issue")]


@pytest.mark.parametrize("fail", [True, False])
def test_worker_once_always_stops_shadow_reviews(tmp_path, monkeypatch, capsys, fail):
    from dcp.cli.main import main

    observed = []
    def once(pool):
        observed.append(pool.app.shadow_reviews)
        if fail:
            raise RuntimeError("iteration failed")

    monkeypatch.setattr(WorkerPool, "run_once", once)
    args = ["--db", str(tmp_path / "db"), "worker", "--once"]
    if fail:
        assert main(args) == 1
        error = json.loads(capsys.readouterr().err)
        assert error["code"] == "internal_error" and "iteration failed" in error["message"]
    else:
        assert main(args) == 0
    with pytest.raises(RuntimeError, match="stopping"):
        observed[0].submit("demo", "new", {}, lambda *_: None)


def test_previous_shadow_owner_cannot_publish_or_release_replacement(candidate):
    app, *_ = candidate
    running, release = threading.Event(), threading.Event()
    published = []
    key = ("demo", "local_shadow_pending", "candidate")
    replacement = {"owner": "new-worker", "expires": time.time() + 600}

    def observe(stop, queued):
        running.set()
        assert release.wait(5)
        return lambda conn: published.append(True)

    app.shadow_reviews.submit("demo", key[-1], {"queue_wait_timeout_seconds": 30}, observe)
    try:
        assert running.wait(5)
        with app.db.write() as conn:
            app.db.kv_cas_put_in_tx(conn, *key, replacement)
    finally:
        release.set()
        app.shadow_reviews.stop()
    assert not published and app.db.kv_get(*key)[1] == replacement
