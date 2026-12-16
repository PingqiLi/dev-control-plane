"""Exercise the public land/verify routes, persisted receipts and real Git ref updates."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading
from types import SimpleNamespace

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import _dispatch_command, build_parser
from dcp.core import StateDB, TaskSpec, ValidationError
from dcp.executors.acceptance_reviewer import finding_fingerprint
from dcp.server import ControlPlaneApp, worker
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_shadow_review import candidate, run, submit


@pytest.fixture
def gated(candidate, monkeypatch):
    app, spec, *rest = candidate
    spec.config["review"]["pre_land"] = {"mode": "gated", "allow_pre_land_direct_done": True}
    spec.config["review"]["post_land"]["review_scope"] = "all"
    app.projects.update_config(spec)
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex", lease_seconds=600)
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "pass"})
    return app, spec, *rest


def land(app, head, **fields):
    return run(app, submit(app, head, task_id="T", **fields))


def test_reject_keeps_claim_and_freezes_findings_across_new_heads(gated, monkeypatch):
    app, spec, bare, work, base, head = gated
    original = app.tasks.get("demo", "T")
    spec.config["review"]["pre_land"]["fail_open_on_infra_error"] = True
    app.projects.update_config(spec)
    findings = [{"severity": "major", "detail": name, "location": "last.txt:1"} for name in ("first", "second")]
    ids = sorted(finding_fingerprint(f) for f in findings)
    with monkeypatch.context() as patch:
        patch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("reject reached CI"))
        patch.setattr(worker, "merge_local_cas", lambda *a, **kw: pytest.fail("reject reached CAS"))
        patch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {
            "verdict": "reject", "findings": findings, "infra_retryable": True,
        })
        op = land(app, head, pre_land_pass=True)
        assert op.state == "failed" and op.error == "pre_land_review_rejected"
        assert op.result["finding_ids"] == ids and "pre_land_degraded_reason" not in op.result
        assert "precheck" in op.result["verify_command"]
        assert op.result["rebuttal_api"].endswith("/tasks/T/rebuttals")
        assert _git(bare, "rev-parse", "main") == base
        task = app.tasks.get("demo", "T")
        assert (task.state, task.claim_token, task.owner_thread) == ("claimed", original.claim_token, "author")
        assert task.context["review_feedback"]["open_finding_ids"] == ids
        assert task.context["locked_rework_version"] == 1
        with app.db.read() as conn:
            wake = conn.execute("SELECT target FROM wake_outbox WHERE aggregate_key='task:T'").fetchall()
            assert [row[0] for row in wake] == ["author"]

        patch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("duplicate rejection"))
        duplicate = land(app, head)
        assert duplicate.result["pre_land_review"]["cached"] and duplicate.result["finding_ids"] == ids
        assert app.tasks.get("demo", "T").context["review_reject_count"] == 1

        revised = _push_branch_commit(work, head, "candidate", {"last.txt": "revised"}, "fix")
        app.tasks.record_rework_rebuttal("demo", "T", finding_id=ids[0], commit_sha=revised, evidence="last.txt:1")

        def rereview(task_packet, **kw):
            ctx = task_packet["context"]
            assert {f["finding_id"] for f in ctx["locked_rework_findings"]} == set(ids)
            assert ctx["rework_rebuttals"][0]["commit_sha"] == revised
            return {"verdict": "reject", "findings": [findings[0]]}

        patch.setattr(worker, "run_pre_land_candidate_review", rereview)
        retry = land(app, revised)
        assert retry.result["finding_ids"] == ids
        assert app.tasks.get("demo", "T").context["locked_rework_version"] == 2
        assert _git(bare, "rev-parse", "main") == base


def test_pass_uses_reviewed_and_verified_tree(gated):
    app, _, bare, _, base, head = gated
    op = land(app, head)
    assert op.state == "succeeded", op.error
    assert op.result["merge"]["old_base_sha"] == base
    assert _git(bare, "rev-parse", "main^{tree}") == _git(bare, "rev-parse", f"{head}^{{tree}}")
    task = app.tasks.get("demo", "T")
    summary = task.context["completion_summary"]
    assert task.state == "done" and summary["accepted_via"] == "pre_land_review"
    assert summary["verification_run_id"] and summary["pre_land_review_fingerprint"] == op.result["pre_land_review"]["fingerprint"]


@pytest.mark.parametrize("allow_skip_ci_direct_done", [None, False, True])
def test_authorized_skip_ci_direct_done_requires_opt_in(gated, allow_skip_ci_direct_done):
    app, spec, _, _, _, head = gated
    if allow_skip_ci_direct_done is not None:
        spec.config["review"]["pre_land"]["allow_skip_ci_direct_done"] = allow_skip_ci_direct_done
        app.projects.update_config(spec)
    op = land(app, head, skip_ci_reason="verified locally")
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["verdict"] == "pass"
    task = app.tasks.get("demo", "T")
    summary = task.context["completion_summary"]
    assert summary["ci_mode"] == "skip_ci_authorized" and summary["verification_run_id"] is None
    if allow_skip_ci_direct_done:
        assert task.state == "done" and summary["accepted_via"] == "pre_land_review"
    else:
        assert task.state == "awaiting_acceptance" and summary["post_land_review_required"]
        assert "accepted_via" not in summary


@pytest.mark.parametrize(("blocker", "skip_ci"), [
    ("open_node", False), ("open_node", True), ("human_rule", False), ("human_rule", True),
    ("manual", False), ("evidence_wait", False), ("sibling", False), ("no_opt_in", False),
])
def test_acceptance_obligations_survive_pass(gated, blocker, skip_ci):
    app, spec, _, _, _, head = gated
    if skip_ci:
        spec.config["review"]["pre_land"]["allow_skip_ci_direct_done"] = True
    if blocker in ("open_node", "sibling"):
        app.tasks.add_task("demo", TaskSpec("S", "Sibling"))
        node = {"id": "N", "weight": 1, "earned": int(blocker == "sibling"), "tasks": ["T", "S"]}
        spec.config["goal_catalog"] = {"inline": {"groups": [{"id": "G", "nodes": [node]}]}}
    elif blocker == "manual":
        spec.config["review"]["post_land"]["manual_acceptance_tasks"] = ["T"]
    elif blocker == "human_rule":
        spec.config.setdefault("review", {})["signoff"] = {"human_signoff_labels": ["field"]}
        app.tasks.update_task_context("demo", "T", {"labels": ["field"]})
    elif blocker == "evidence_wait":
        app.tasks.update_task_context("demo", "T", {"evidence_wait": {"reason": "field evidence"}})
    else:
        del spec.config["review"]["pre_land"]["allow_pre_land_direct_done"]
    app.projects.update_config(spec)
    op = land(app, head, **({"skip_ci_reason": "verified locally"} if skip_ci else {}))
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["verdict"] == "pass"
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance" and "accepted_via" not in task.context["completion_summary"]
    if skip_ci:
        assert task.context["completion_summary"]["ci_mode"] == "skip_ci_authorized"
    if blocker == "human_rule":
        assert task.context["completion_summary"]["acceptance_blocker"] == "requires_human_signoff"
    if blocker == "open_node":
        assert task.context["completion_summary"]["awaiting_goal_items"] == ["N"]
        assert app.projects.get("demo").spec.config["goal_catalog"] == spec.config["goal_catalog"]
    if blocker == "sibling":
        from dcp.pipeline.goal_catalog import reconcile_goal_alignment
        from dcp.pipeline.issue_sync import sync_issues_to_board
        from test_github_sync_guards import _ControllableGitHubProvider, _gh_issue

        app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("T",)))
        app.tasks.update_task_context("demo", "T", {"issue_number": 1, "source": "dcp_local_synced"})
        report = reconcile_goal_alignment(app.projects, app.tasks, "demo")
        assert report["task_alignment"]["T"]["all_bound_accepted"]
        assert not report["reconciled"]["promoted_to_done"]
        assert app.tasks.get("demo", "D").state == "pending"
        gh = _ControllableGitHubProvider()
        gh.issues_by_num[1] = _gh_issue(1, "Candidate", state="closed")
        sync_issues_to_board(app.projects, app.tasks, gh, "demo", state="all")
        task = app.tasks.get("demo", "T")
        assert task.state == "awaiting_acceptance" and task.context["github_state"] == "closed"
        assert app.tasks.get("demo", "D").state == "pending"
        assert task.context["completion_summary"]["acceptance_blocker"] == "waiting_siblings"


@pytest.mark.parametrize("when", ["before_submit", "during_ci"])
def test_merge_tree_after_divergence_cannot_inherit_pass(gated, monkeypatch, when):
    app, _, bare, work, base, head = gated

    def advance():
        _push_branch_commit(work, base, "main", {"parallel": "concurrent land"}, "other")

    if when == "before_submit":
        advance()  # B is no longer H's ancestor.
    else:
        verify = app.verifier.run_for_project

        def run_and_advance(*args, **kw):
            result = verify(*args, **kw)
            advance()
            return result

        monkeypatch.setattr(app.verifier, "run_for_project", run_and_advance)
    op = land(app, head)
    assert op.state == "succeeded", op.error
    assert _git(bare, "rev-parse", "main^{tree}") != _git(bare, "rev-parse", f"{head}^{{tree}}")
    assert app.tasks.get("demo", "T").state == "awaiting_acceptance"


@pytest.mark.parametrize("timing", ["before_ref_update", "after_ref_update"])
def test_contract_rechecked_on_both_sides_of_cas(gated, monkeypatch, timing):
    app, _, bare, _, base, head = gated
    merge = worker.merge_local_cas

    def race(*args, **kw):
        if timing == "before_ref_update":
            app.tasks.record_rework_rebuttal("demo", "T", finding_id="F-1", commit_sha=head, evidence="new evidence")
        result = merge(*args, **kw)
        if timing == "after_ref_update":
            app.tasks.record_rework_rebuttal("demo", "T", finding_id="F-1", commit_sha=head, evidence="new evidence")
        return result

    monkeypatch.setattr(worker, "merge_local_cas", race)
    op = land(app, head)
    task = app.tasks.get("demo", "T")
    if timing == "before_ref_update":
        assert op.state == "failed" and task.state == "claimed" and _git(bare, "rev-parse", "main") == base
    else:
        assert op.state == "succeeded" and task.state == "awaiting_acceptance"


def test_cache_hit_same_sha_and_replaced_claim(gated, monkeypatch):
    app, spec, bare, _, base, head = gated
    calls = []
    monkeypatch.setattr(worker, "run_pre_land_candidate_review",
                        lambda **kw: calls.append(kw["head_sha"]) or {"verdict": "pass"})
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    first = land(app, head)
    second = land(app, head)
    assert first.state == second.state == "failed" and calls == [head]
    assert second.result["pre_land_review"] == {**first.result["pre_land_review"], "cached": True}
    queued = submit(app, head, task_id="T", pre_land_pass=True)
    claim = app.tasks.get("demo", "T")
    app.tasks.expire_task_leases(project_id="demo", now=claim.claim_lease_until + 1)
    app.tasks.claim_task("demo", "T", owner_thread="new", harness="codex")
    stale = run(app, queued)
    assert stale.state == "failed" and stale.result["ownership_lost"] and calls == [head]
    fresh = land(app, head)
    assert not fresh.result["pre_land_review"]["cached"] and calls == [head, head]
    assert _git(bare, "rev-parse", "main") == base


@pytest.mark.parametrize(("review", "risk", "allow", "state"), [
    ({"verdict": "needs_human", "infra_errors": [{"category": "quota_exhausted"}],
      "reviewer_verdicts": {}}, None, True, "succeeded"),
    (TimeoutError("deadline"), None, True, "succeeded"),
    (RuntimeError("quota_exhausted"), None, True, "succeeded"),
    ({"verdict": "needs_human", "infra_retryable": True}, "path", True, "failed"),
    ({"verdict": "needs_human", "infra_retryable": True}, "rework", True, "failed"),
    ({"verdict": "error", "infra_retryable": True}, None, False, "failed"),
    ({"verdict": "uncertain", "infra_retryable": True}, None, True, "uncertain"),
    (ValidationError("invalid candidate"), None, True, "failed"),
])
def test_fail_open_requires_recognized_infra_and_ordinary_risk(gated, monkeypatch, review, risk, allow, state):
    app, spec, bare, _, base, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(fail_open_on_infra_error=allow, min_changed_files=1)
    if risk == "path":
        cfg["high_impact_path_prefixes"] = ["first.txt"]
    if risk == "rework":
        cfg["route_on_rework"] = True
        app.tasks.update_task_context("demo", "T", {"review_reject_count": 1})
    app.projects.update_config(spec)

    def reviewer(**kw):
        if isinstance(review, Exception):
            raise review
        return review

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reviewer)
    op = land(app, head, pre_land_pass=True)
    assert op.state == state, op.error
    task = app.tasks.get("demo", "T")
    if state == "succeeded":
        assert task.state == "awaiting_acceptance"
        summary = task.context["completion_summary"]
        assert op.result["pre_land_degraded_reason"] == summary["pre_land_degraded_reason"]
        assert summary["verification_run_id"] and "accepted_via" not in summary
    else:
        assert task.state == "claimed" and _git(bare, "rev-parse", "main") == base
        assert "pre_land_degraded_reason" not in op.result


@pytest.mark.parametrize("route", ["unmatched", "serial", "matched", "rework"])
def test_declarative_routing(gated, monkeypatch, route):
    app, spec, _, _, _, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(route_on_rework=True, high_impact_path_prefixes=["last.txt" if route != "unmatched" else "other/"],
               min_changed_files=50, skip_on_lock_key=True)
    if route == "serial":
        spec.config["merge"]["serialize_deliver_verify"] = True
    if route == "rework":
        cfg["high_impact_path_prefixes"] = []
        app.tasks.update_task_context("demo", "T", {"locked_rework_findings": ["fix last.txt"]})
    app.projects.update_config(spec)
    if route in ("unmatched", "serial"):
        monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("review should be skipped"))
    op = land(app, head)
    assert op.state == "succeeded", op.error
    if route in ("unmatched", "serial"):
        assert op.result["pre_land_review"]["verdict"] == "skipped"
        assert app.tasks.get("demo", "T").state == "awaiting_acceptance"
    else:
        assert op.result["pre_land_review"]["verdict"] == "pass"


def test_pending_settlement_replays_without_rerunning_merge(gated, monkeypatch):
    app, _, bare, _, base, head = gated

    def crash(*args, **kw):
        raise RuntimeError("settlement write failed")

    monkeypatch.setattr(app.tasks, "complete_task", crash)
    op = land(app, head)
    merged = _git(bare, "rev-parse", "main")
    assert op.state == "uncertain" and op.result["settlement_status"] == "merged_pending_settlement"
    assert merged == op.result["merged_commit_sha"] != base
    assert app.db.kv_get("demo", "merged_pending_settlement", f"T:{op.operation_id}")
    settled = app.tasks.settle_pending_merged_task("demo", "T", operation_id=op.operation_id)
    assert settled["state"] == "awaiting_acceptance"
    assert app.tasks.settle_pending_merged_task("demo", "T", operation_id=op.operation_id)["already_settled"]
    assert _git(bare, "rev-parse", "main") == merged


@pytest.mark.parametrize("entry", ["deliver", "land_without_task", "skip_ci", "github_pr"])
def test_other_entries_cannot_claim_direct_completion(gated, monkeypatch, tmp_path, entry):
    app, spec, _, _, base, head = gated
    fields = {"pre_land_pass": True, "pre_land_review": {"verdict": "pass"}, "aggregate_key": "task:T"}
    if entry != "land_without_task":
        fields["task_id"] = "T"
    if entry == "skip_ci":
        fields["skip_ci_reason"] = "authorized"
    if entry == "github_pr":
        spec = replace(spec, provider="github")
        spec.config["merge"]["local_only"] = False
        app = ControlPlaneApp(StateDB(tmp_path / "github.sqlite"))
        app.projects.register(spec)
        app.tasks.add_task("demo", TaskSpec("T", "Candidate"))
        monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *a: SimpleNamespace(
            base_branch="main", base_sha=base, head_sha=head))
        monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: {"sha": head})
        monkeypatch.setattr(app.github, "verify_commit_on_ref", lambda spec, branch, sha: (branch, sha) == ("main", head))
        fields.update(pr_number=1, sync_github=False)
    if entry == "deliver":
        from test_batch2_p1_reliability import request
        rejected = request(app, "POST", "deliver", {"commit_sha": head, **fields})
        assert rejected.status == 400 and "/land" in rejected.body["message"]
        assert not app.ops.list(project_id="demo")
        fields.pop("task_id")
    queued = submit(app, head, "deliver" if entry == "deliver" else "land", **fields)
    assert "pre_land_pass" not in queued["payload"] and "pre_land_review" not in queued["payload"]
    op = run(app, queued)
    assert op.state == "succeeded", op.error
    task = app.tasks.get("demo", "T")
    assert task.state == ("claimed" if entry in ("deliver", "land_without_task") else "awaiting_acceptance")
    assert "accepted_via" not in (task.context.get("completion_summary") or {})


def test_cli_routes_precheck_and_displays_terminal_review(gated, capsys):
    app, _, _, _, _, head = gated
    client = _LocalAppClient(app)
    parser = build_parser()
    args = parser.parse_args(["verify", "--project", "demo", "--aggregate", "task:T",
                              "--commit", head, "--mode", "precheck"])
    assert _dispatch_command(args, client) == 0
    queued = json.loads(capsys.readouterr().out)["operation"]
    assert queued["kind"] == "verify" and queued["payload"]["mode"] == "precheck"
    assert run(app, queued).result["is_authoritative_ci"] is False
    args = parser.parse_args(["land", "--project", "demo", "--task", "T", "--commit", head, "--wait"])
    request = client.request

    def dispatch(method, path, payload=None):
        response = request(method, path, payload)
        if path.endswith("/land"):
            run(app, response["operation"])
        return response

    client.request = dispatch
    assert _dispatch_command(args, client) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["pre_land_review"]["verdict"] == "pass"


def test_review_budget_and_parent_cancellation(tmp_path):
    cfg = {"max_concurrent_pre_land_reviews": 1, "timeout_seconds": 5}
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with worker._review_slot(tmp_path, "demo", cfg, cancel) as first:
            waiting = threading.Event()

            def another():
                waiting.set()
                with worker._review_slot(tmp_path, "demo", {**cfg, "queue_wait_timeout_seconds": 0.1}, cancel):
                    pytest.fail("second reviewer exceeded project budget")

            future = pool.submit(another)
            assert waiting.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=2)
            cancel.set()
            assert first.wait(0) and first.is_set()
    with worker._review_slot(tmp_path, "demo", cfg, threading.Event()) as fresh:
        assert not fresh.is_set()


def test_process_exit_after_ref_update_recovers_from_original_merge_intent(gated, monkeypatch):
    from dcp.server import WorkerPool

    app, _, bare, _, base, head = gated
    queued = submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="interrupted")
    merge = worker.merge_local_cas

    def terminate(*args, **kwargs):
        merge(*args, **kwargs)
        raise SystemExit("worker stopped after update-ref")

    monkeypatch.setattr(worker, "merge_local_cas", terminate)
    with pytest.raises(SystemExit):
        worker.default_operation_handler(app, op, threading.Event())
    merged = _git(bare, "rev-parse", "main")
    assert merged != base and op.operation_id == queued["operation_id"]
    # Restart with an expired worker. The task lease may expire in the same tick.
    with app.db.write() as conn:
        conn.execute("UPDATE operations SET lease_until=0 WHERE operation_id=?", (op.operation_id,))
        conn.execute("UPDATE tasks SET claim_lease_until=0 WHERE task_id='T'")
    WorkerPool(app).run_once()
    assert app.ops.get("demo", op.operation_id).state == "uncertain"
    pending = app.tasks.get("demo", "T").context["merged_pending_settlement"]
    assert pending["merged_commit_sha"] == merged and pending["summary"]["verification_run_id"]
    assert app.tasks.settle_pending_merged_task("demo", "T", operation_id=op.operation_id)["state"] == "awaiting_acceptance"
    assert _git(bare, "rev-parse", "main") == merged


def test_cancel_during_review_does_not_freeze_or_publish(gated, monkeypatch):
    app, _, bare, _, base, head = gated
    submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="cancel")
    cancel = threading.Event()

    def reviewer(cancel_event, **kwargs):
        app.ops.request_cancel("demo", op.operation_id)
        cancel.set()
        assert cancel_event.wait(0)
        return {"verdict": "reject", "findings": []}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reviewer)
    outcome, result, _ = worker.default_operation_handler(app, op, cancel)
    assert outcome == "cancelled" and not result["delivered"]
    assert "review_feedback" not in app.tasks.get("demo", "T").context
    assert _git(bare, "rev-parse", "main") == base
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM kv_state WHERE namespace='pre_land_review'").fetchone()


def test_infra_during_base_change_cannot_fail_open(gated, monkeypatch):
    app, spec, bare, work, base, head = gated
    spec.config["review"]["pre_land"]["fail_open_on_infra_error"] = True
    app.projects.update_config(spec)

    def reviewer(**kw):
        new_base = _push_branch_commit(work, base, "main", {"parallel": "landed"}, "base changed")
        assert _git(bare, "rev-parse", "main") == new_base
        return {"verdict": "needs_human", "infra_retryable": True}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reviewer)
    monkeypatch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("stale snapshot ran CI"))
    op = land(app, head)
    assert op.state == "failed" and op.error == "stale_pre_land_snapshot"
    assert "pre_land_degraded_reason" not in op.result and app.tasks.get("demo", "T").state == "claimed"


def test_gated_reject_cannot_write_into_replacement_claim(gated, monkeypatch):
    app, _, bare, _, base, head = gated

    def reviewer(**kwargs):
        claim = app.tasks.get("demo", "T")
        app.tasks.expire_task_leases(now=claim.claim_lease_until + 1)
        app.tasks.claim_task("demo", "T", owner_thread="replacement", harness="codex")
        return {"verdict": "reject", "findings": [{"severity": "major", "detail": "original claim"}]}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reviewer)
    op = land(app, head)
    task = app.tasks.get("demo", "T")
    assert op.state == "failed" and op.result["ownership_lost"] and task.owner_thread == "replacement"
    assert "locked_rework_findings" not in task.context and _git(bare, "rev-parse", "main") == base
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM kv_state WHERE namespace='pre_land_review'").fetchone()


def test_concurrent_reviewed_lands_only_first_exact_tree_finishes(gated, monkeypatch):
    from dcp.server import WorkerPool

    app, _, bare, work, base, head = gated
    other = _push_branch_commit(work, base, "other", {"other.txt": "second"}, "independent change")
    app.tasks.add_task("demo", TaskSpec("S", "Concurrent candidate"))
    ids = [submit(app, sha, task_id=tid)["operation_id"] for tid, sha in (("T", head), ("S", other))]
    both_verified = threading.Barrier(2)
    verify = app.verifier.run_for_project

    def parallel_ci(*args, **kwargs):
        result = verify(*args, **kwargs)
        both_verified.wait(timeout=20)
        return result

    monkeypatch.setattr(app.verifier, "run_for_project", parallel_ci)
    pool = WorkerPool(app)
    with ThreadPoolExecutor(max_workers=2) as executor:
        lands = [executor.submit(pool.run_once, name, run_maintenance=False) for name in ("worker-a", "worker-b")]
        assert all(future.result(timeout=30) for future in lands)
    ops = [app.ops.get("demo", op_id) for op_id in ids]
    for op in ops:
        assert op.state == "succeeded" and op.result["pre_land_review"]["verdict"] == "pass", op.error
        task = app.tasks.get("demo", op.payload["task_id"])
        if op.result["merge"]["old_base_sha"] == base:
            assert task.state == "done" and task.context["completion_summary"]["accepted_via"] == "pre_land_review"
        else:
            assert task.state == "awaiting_acceptance" and "accepted_via" not in task.context["completion_summary"]
    assert len({op.result["merge"]["old_base_sha"] for op in ops}) == 2
    assert _git(bare, "show", "main:last.txt") == "last hunk"
    assert _git(bare, "show", "main:other.txt") == "second"


@pytest.fixture
def github_pr(candidate, tmp_path, monkeypatch):
    _, spec, _, _, base, head = candidate
    spec = replace(spec, provider="github")
    spec.config["merge"]["local_only"] = False
    spec.config["review"].pop("pre_land")
    app = ControlPlaneApp(StateDB(tmp_path / "remote.sqlite"))
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Deliver candidate", owned_paths=("first.txt", "last.txt")))
    pr = SimpleNamespace(base_branch="main", base_sha=base, head_sha=head, merged=False, merge_commit_sha=None)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *args: pr)
    return app, spec, pr


@pytest.mark.parametrize("endpoint", ["land", "deliver"])
@pytest.mark.parametrize("drift", [None, "base_branch", "head_sha", "base_sha"])
def test_remote_only_pr_snapshot_at_submission(github_pr, monkeypatch, endpoint, drift):
    app, spec, pr = github_pr
    spec.config["verify"].pop("repo_path")
    app.projects.update_config(spec)
    fetched = []

    def snapshot(project, number):
        fetched.append((project.project_id, number))
        return pr

    monkeypatch.setattr(app.github, "fetch_pr_snapshot", snapshot)
    head, base = pr.head_sha, pr.base_sha
    if drift:
        setattr(pr, drift, "elsewhere" if drift == "base_branch" else "a" * 40)
    response = app.dispatch("POST", f"/v1/projects/demo/{endpoint}", raw_body=json.dumps({
        "pr_number": 7, "aggregate_key": "pr:7", "commit_sha": head, "expected_base_sha": base,
    }).encode())
    assert fetched == [("demo", 7)]
    if drift:
        assert response.status == 409 and "mismatch" in response.body["message"]
        assert not app.ops.list(project_id="demo")
    else:
        assert response.status == 202, response.body
        payload = response.body["operation"]["payload"]
        assert payload["target_branch"] == "main"
        assert payload["authoritative_base_sha"] == payload["expected_base_sha"] == base
        assert "candidate_tree_oid" not in payload


@pytest.mark.parametrize("drift", ["base_branch", "head_sha", "base_sha"])
@pytest.mark.parametrize("task_linked", [True, False])
def test_live_pr_changed_during_ci_blocks_merge(github_pr, monkeypatch, drift, task_linked):
    app, _, pr = github_pr
    args = dict(pr_number=7, aggregate_key="pr:7", expected_base_sha=pr.base_sha, sync_github=False)
    if task_linked:
        args["task_id"] = "T"
    queued = submit(app, pr.head_sha, "land" if task_linked else "deliver", **args)
    verify = app.verifier.run_for_project

    def advance(*args, **kwargs):
        result = verify(*args, **kwargs)
        assert result.status == "passed"
        setattr(pr, drift, "unrelated" if drift == "base_branch" else "a" * 40)
        return result

    monkeypatch.setattr(app.verifier, "run_for_project", advance)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: pytest.fail("merged stale PR"))
    op = run(app, queued)
    assert op.state == "failed" and "mismatch" in op.error
    task = app.tasks.get("demo", "T")
    assert task.state == "ready" and "delivery_fence" not in task.context


@pytest.mark.parametrize("confirmation", ["tip", "ancestor", "diverged", "wrong_ref", "lookup_failed", "missing_sha"])
def test_pr_merge_requires_proof_on_exact_target_ref(github_pr, monkeypatch, confirmation):
    from dcp.core import UnavailableError

    app, _, pr = github_pr
    candidate_repo = app.projects.get("demo").spec.config["verify"]["repo_path"]
    merged, tip = "c" * 40, "d" * 40
    checked = []

    def gh(args):
        endpoint = args[-1]
        checked.append(endpoint)
        if endpoint == f"repos/org/demo/git/commits/{merged}":
            return {"sha": merged, "tree": {"sha": _git(candidate_repo, "rev-parse", pr.head_sha + "^{tree}")}}
        if endpoint == "repos/org/demo/git/ref/heads/main":
            if confirmation == "lookup_failed":
                raise UnavailableError("cannot read target ref")
            return {"ref": "refs/heads/other" if confirmation == "wrong_ref" else "refs/heads/main",
                    "object": {"type": "commit", "sha": merged if confirmation == "tip" else tip}}
        assert endpoint == f"repos/org/demo/compare/{merged}...{tip}"
        return {"status": "ahead" if confirmation == "ancestor" else "diverged"}

    monkeypatch.setattr(app.github, "gh_exec", gh)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: {
        "merged": True, "sha": None if confirmation == "missing_sha" else merged,
    })
    queued = submit(app, pr.head_sha, pr_number=7, task_id="T", sync_github=False)
    op = run(app, queued)
    if confirmation == "missing_sha":
        assert not checked
    else:
        assert checked[0] == "repos/org/demo/git/ref/heads/main"
    task = app.tasks.get("demo", "T")
    if confirmation in ("tip", "ancestor"):
        assert op.state == "succeeded" and op.result["merge"]["sha"] == merged
        assert task.state == "done"
    else:
        assert op.state == "uncertain" and not op.result["delivered"]
        assert task.state != "done" and task.context["delivery_fence"]["operation_id"] == op.operation_id
        assert "merged_pending_settlement" not in task.context


@pytest.mark.parametrize("after_timeout", ["confirmed", "unmerged", "retargeted", "absent_on_ref"])
def test_ambiguous_put_reconciles_only_from_merged_pr_and_target_ref(github_pr, monkeypatch, after_timeout):
    from dcp.providers import MergeOutcomeUnknown

    app, _, pr = github_pr
    merged = "c" * 40
    calls = []

    def merge(spec, number, *, expected_head_sha, strategy):
        calls.append(number)
        assert expected_head_sha == pr.head_sha
        pr.merged = after_timeout != "unmerged"
        pr.merge_commit_sha = merged
        pr.base_sha = merged
        if after_timeout == "retargeted":
            pr.base_branch = "other"
        raise MergeOutcomeUnknown("response lost")

    def check_ref(spec, branch, sha):
        assert after_timeout in ("confirmed", "absent_on_ref")
        assert (branch, sha) == ("main", merged)
        return after_timeout == "confirmed"

    monkeypatch.setattr(app.github, "merge_pr_exact_sha", merge)
    monkeypatch.setattr(app.github, "verify_commit_on_ref", check_ref)
    candidate_repo = app.projects.get("demo").spec.config["verify"]["repo_path"]
    monkeypatch.setattr(app.github, "gh_exec", lambda args: {
        "sha": merged, "tree": {"sha": _git(candidate_repo, "rev-parse", pr.head_sha + "^{tree}")}})
    queued = submit(app, pr.head_sha, task_id="T", pr_number=7, expected_base_sha=pr.base_sha, sync_github=False)
    op = run(app, queued)
    assert calls == [7]
    task = app.tasks.get("demo", "T")
    if after_timeout == "confirmed":
        assert op.state == "succeeded" and op.result["merge"]["reconciled"]
        assert task.state == "done"
    else:
        assert op.state == "uncertain" and task.state != "done"


def test_implicit_pr_base_can_advance_before_merge(github_pr, monkeypatch):
    app, _, pr = github_pr
    queued = submit(app, pr.head_sha, "deliver", pr_number=7, aggregate_key="pr:7")
    assert queued["payload"]["authoritative_base_sha"] == pr.base_sha
    assert queued["payload"]["expected_base_sha"] is None
    pr.base_sha = "b" * 40
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *args, **kw: {"sha": "c" * 40})
    monkeypatch.setattr(app.github, "verify_commit_on_ref", lambda spec, branch, sha: (branch, sha) == ("main", "c" * 40))
    op = run(app, queued)
    assert op.state == "succeeded", op.error


@pytest.mark.parametrize("drift", ["add_catalog", "replace_file", "repeated_changes"])
def test_manual_complete_rechecks_catalog_before_settlement(tmp_path, monkeypatch, drift):
    from test_batch1_p0_hardening import _init_catalog_repo
    from test_batch2_p1_reliability import request
    from test_partial_goal_award import watch_catalog_io
    from test_task_track_contract import _inline_catalog, _make_app

    pending = _inline_catalog("A")
    if drift == "replace_file":
        accepted = _inline_catalog("A")
        accepted["groups"][0]["nodes"][0]["earned"] = 10
        path = tmp_path / "catalog.json"
        path.write_text(json.dumps(accepted))
        app = _make_app(tmp_path, goal_catalog_cfg={"file_path": str(path), "require_explicit_catalog_accept": True})
    else:
        bare, _, _ = _init_catalog_repo(tmp_path, pending)
        app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "Review"))
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("A",)))
    changes = 0
    changing = False

    def change_before_write(calls):
        nonlocal changes, changing
        if changing or (changes and drift != "repeated_changes"):
            return
        changing = True
        changes += 1
        if drift == "replace_file":
            assert calls["loads"][-1].all_nodes()[0].accepted
            path.write_text(json.dumps(pending))
        else:
            spec = app.projects.get("demo").spec
            spec.config["goal_catalog"] = {"repo_path": str(bare), "repo_relpath": "docs/catalog.json",
                                           "require_explicit_catalog_accept": True}
            app.projects.update_config(spec)
        changing = False

    with watch_catalog_io(monkeypatch, app.db, before_write=change_before_write) as calls:
        result = request(app, "POST", "tasks/A/complete")
        if drift == "repeated_changes":
            assert result.status == 409 and changes == 3
            assert app.tasks.get("demo", "A").state == "ready"
        else:
            assert result.status == 200, result.body
            assert result.body["task"]["state"] == "awaiting_acceptance"
            assert result.body["awaiting_goal_items"] == ["OPS-01"]
            assert changes == 1
        assert calls["loads"] and (drift == "replace_file" or calls["git"])
    assert app.tasks.get("demo", "D").state == "pending"


def test_pre_land_gated_max_rejects_escalates_and_operator_override_runs_ci_then_splits(gated, monkeypatch):
    """Pre-land gated hits max_auto_rejects -> escalates to rework_arbitration; operator override still requires CI + CAS merge before splitting P2."""
    app, spec, bare, work, base, head = gated
    spec.config["review"]["post_land"]["max_auto_rejects"] = 2
    app.projects.update_config(spec)

    blocker = [{"severity": "blocker", "location": "last.txt:1", "detail": "Must validate boundary", "confidence": 0.95, "evidence_quote": "last"}]
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": blocker})

    # Round 1: stays claimed for quick rework.
    op1 = land(app, head)
    assert op1.state == "failed" and op1.error == "pre_land_review_rejected"
    assert app.tasks.get("demo", "T").state == "claimed"
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1

    # Round 2: hits max_auto_rejects -> escalates directly to rework_arbitration with allow_land_and_split_followup option!
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "round2"}, "round2")
    op2 = land(app, revised)
    assert op2.state == "failed" and op2.error == "pre_land_review_rejected"
    assert op2.result["escalated"] is True
    assert op2.result["escalation_kind"] == "rework_arbitration"
    esc_task = app.tasks.get("demo", "T")
    assert esc_task.state == "escalated" and esc_task.claim_token is None
    assert esc_task.context["rework_arbitration_meta"]["stage"] == "pre_land"
    opts = {o["action"]: o for o in esc_task.context["decision_questions"][0]["options"]}
    assert "allow_land_and_split_followup" in opts and "lock_rework_checklist" in opts
    assert _git(bare, "rev-parse", "main") == base

    # Operator authorizes allow_land_and_split_followup -> task moves to ready with pre_land_split_override.
    did = esc_task.context["decision_id"]
    dec_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T/decision",
        raw_body=json.dumps({
            "action": "allow_land_and_split_followup",
            "decision_id": did,
            "note": "Scope capped; run CI and split remaining finding",
        }).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert dec_resp.status == 200, dec_resp.body
    assert dec_resp.body["task"]["state"] == "ready"
    assert dec_resp.body["pre_land_split_override"]["decision_id"] == did

    # Re-claim and land: pre-land AI review is bypassed, BUT authoritative CI MUST still run!
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex", lease_seconds=600)
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("override should skip duplicate AI review"))

    # If CI fails, merge is blocked and NO follow-up is split!
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    failed_ci = land(app, revised)
    assert failed_ci.state == "failed" and _git(bare, "rev-parse", "main") == base
    assert len(app.tasks.list_tasks("demo")) == 1
    assert app.tasks.get("demo", "T").context.get("pre_land_split_override") is not None

    # Once CI passes, CAS merge lands on main, override is cleared, main task completes, and P2 follow-up is created.
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["true"]}]
    app.projects.update_config(spec)
    passed = land(app, revised)
    assert passed.state == "succeeded", passed.error
    assert _git(bare, "rev-parse", "main^{tree}") == _git(bare, "rev-parse", f"{revised}^{{tree}}")
    done_task = app.tasks.get("demo", "T")
    assert done_task.state == "done"
    assert done_task.context.get("pre_land_split_override") is None
    assert passed.result["task_completion"]["followup_task_id"]
    assert len(app.tasks.list_tasks("demo")) == 2


def test_pre_land_gated_auto_split_on_non_blocking_max_rejects_runs_ci_and_splits(gated, monkeypatch):
    """At max_auto_rejects with 0 blockers and auto_split enabled, pre-land gated proceeds through CI + CAS merge then splits P2."""
    app, spec, bare, work, base, head = gated
    spec.config["review"]["post_land"].update(
        max_auto_rejects=2,
        auto_lock_on_first_reject=True,
        auto_split_on_non_blocking_max_rejects=True,
    )
    app.projects.update_config(spec)
    major = [{"severity": "major", "location": "last.txt:1", "detail": "Non-blocking edge case", "confidence": 0.9, "evidence_quote": "last"}]
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": major})

    # Round 1: stays claimed for rework.
    op1 = land(app, head)
    assert op1.state == "failed" and op1.error == "pre_land_review_rejected"
    assert app.tasks.get("demo", "T").state == "claimed"

    # Round 2: 0 blockers at max_auto_rejects -> proceeds to CI + CAS merge + atomic P2 split!
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "round2"}, "round2")
    op2 = land(app, revised)
    assert op2.state == "succeeded", op2.error
    assert op2.result["auto_split_after_ci"] is True
    assert _git(bare, "rev-parse", "main^{tree}") == _git(bare, "rev-parse", f"{revised}^{{tree}}")
    done_task = app.tasks.get("demo", "T")
    assert done_task.state == "done"
    assert op2.result["task_completion"]["followup_task_id"]
    assert len(app.tasks.list_tasks("demo")) == 2


def test_pre_land_gated_auto_converge_extra_round_keeps_claim_when_subset_shrinks(gated, monkeypatch):
    app, spec, bare, work, base, head = gated
    spec.config["review"]["post_land"].update(max_auto_rejects=2, auto_converge_extra_rounds=1)
    app.projects.update_config(spec)
    b1 = {"severity": "blocker", "location": "last.txt:1", "detail": "First blocker", "confidence": 0.95, "evidence_quote": "a"}
    b2 = {"severity": "blocker", "location": "last.txt:2", "detail": "Second blocker", "confidence": 0.95, "evidence_quote": "b"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": [b1, b2]})
    op1 = land(app, head)
    assert op1.state == "failed" and app.tasks.get("demo", "T").state == "claimed"

    # Round 2 closes b1 leaving strict subset {b2} -> converging extra round keeps claimed!
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "fix1"}, "fix1")
    monkeypatch.setattr(
        worker,
        "run_pre_land_candidate_review",
        lambda **kw: {
            "verdict": "reject",
            "findings": [{**b2, "finding_id": finding_fingerprint(b2)}],
            "locked_finding_statuses": [{"finding_id": finding_fingerprint(b1), "status": "closed", "evidence": "fixed"}],
        },
    )
    op2 = land(app, revised)
    assert op2.state == "failed" and not op2.result.get("escalated")
    t2 = app.tasks.get("demo", "T")
    assert t2.state == "claimed" and t2.context["auto_converge_rounds_used"] == 1 and t2.context["lock_rework_rounds"] == 1

    # Round 3 still fails -> extra round exhausted -> escalates!
    revised3 = _push_branch_commit(work, revised, "candidate", {"last.txt": "fix2"}, "fix2")
    op3 = land(app, revised3)
    assert op3.state == "failed" and op3.result["escalated"] is True
    assert app.tasks.get("demo", "T").state == "escalated"

