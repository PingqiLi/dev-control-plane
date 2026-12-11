"""Candidate-bound routing, operator decisions and CI policy through the normal land worker."""

from dataclasses import replace
import json
import time

import pytest

from dcp.core.db import PRE_LAND_QUEUE
from dcp.server import worker
from dcp.server.routers.acceptance import _pre_land_fingerprint, resolve_pre_land_review_profile
from test_land_fencing import _git
from test_pre_land_gated_review import candidate, gated, github_pr, land
from test_pre_land_remote_pull import claim, configure_gate, reject_review, remote, report_job
from test_pre_land_shadow_review import run, submit


def decide(app, action, **fields):
    return app.dispatch("POST", "/v1/projects/demo/tasks/T/decision",
                        raw_body=json.dumps({"action": action, **fields}).encode())


def no_jobs(app):
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM pre_land_records WHERE namespace=?", (PRE_LAND_QUEUE,)).fetchone()


@pytest.mark.parametrize(("paths", "profile"), [
    (["README.md", "docs/nested/guide", "reports/table.csv"], "artifact_integrity"),
    (["docs/guide", "docs/run.py"], "code_strict"), (["docs/Dockerfile.base"], "code_strict"),
    (["inputs/runtime.csv"], "code_strict"), (["critical/manual.md"], "code_strict"),
    (["raw.dat"], "code_strict"), ([], "code_strict"), (["docs/tool.custom"], "code_strict"),
])
def test_profile(paths, profile):
    cfg = {"non_code_globs": ["docs/**", "**/*.md", "**/*.csv"], "production_input_globs": ["inputs/**"],
           "high_impact_path_prefixes": ["critical/"], "executable_globs": ["**/*.custom"]}
    assert resolve_pre_land_review_profile(cfg, paths, None) == profile
    assert resolve_pre_land_review_profile({**cfg, "review_profiles": ["code_strict"]}, paths, None) == "code_strict"


def test_profile_and_policy_version_the_pass_fingerprint(gated):
    app, spec, *_, head = gated
    task = app.tasks.get("demo", "T")
    op = app.ops.get("demo", submit(app, head, task_id="T")["operation_id"])
    cfg = spec.config["review"]["pre_land"]
    strict = _pre_land_fingerprint(spec, task, op)
    cfg.update(non_code_globs=["**/*.txt"], review_profiles={"code_strict": {}, "artifact_integrity": {}})
    artifact = _pre_land_fingerprint(spec, task, op)
    assert artifact != strict
    mixed = replace(op, payload={**op.payload, "changed_files": ["module.py", "last.txt"]})
    assert artifact != _pre_land_fingerprint(spec, task, mixed)
    cfg["production_input_globs"] = ["inputs/**"]
    assert artifact != _pre_land_fingerprint(spec, task, op)


@pytest.mark.parametrize("scenario", ["operator", "auto", "strict", "infra", "signoff", "blocker"])
def test_skip_ci_settlement(gated, monkeypatch, scenario):
    app, spec, bare, _, base, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(non_code_globs=["**/*.txt"], allow_skip_ci_direct_done=True, fail_open_on_infra_error=True)
    if scenario in ("strict", "operator"):
        cfg["production_input_globs"] = ["first.txt"]
    spec.config["review"]["post_land"].update(max_auto_rejects=1, auto_split_on_non_blocking_max_rejects=True)
    if scenario == "signoff":
        spec.config["review"]["post_land"]["manual_acceptance_tasks"] = ["T"]
    app.projects.update_config(spec)
    if scenario == "operator":
        app.tasks.update_task_context("demo", "T", {"review_feedback": {"findings": reject_review()["findings"]}})
        response = decide(app, "allow_land_and_split_followup", commit_sha=head, note="Schedule the remaining work")
        assert response.status == 200, response.body

    def reviewer(task_packet, **kwargs):
        assert scenario != "operator"
        assert task_packet["review_profile"] == ("code_strict" if scenario == "strict" else "artifact_integrity")
        if scenario == "infra":
            return {"verdict": "error", "infra_retryable": True}
        return reject_review("blocker" if scenario == "blocker" else "major")

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reviewer)
    monkeypatch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("unexpected CI"))
    op = land(app, head, skip_ci_reason="operator verified locally")
    if scenario in ("strict", "blocker", "signoff"):
        assert op.error == "pre_land_review_rejected" and _git(bare, "rev-parse", "main") == base
        return
    assert op.state == "succeeded", op.error
    task = app.tasks.get("demo", "T")
    if scenario == "infra":
        assert task.state == "awaiting_acceptance" and op.result["pre_land_degraded_reason"]
    else:
        assert task.state == "done"
        followup = app.tasks.get("demo", op.result["task_completion"]["followup_task_id"])
        assert "priority:P2" in followup.context["labels"]


@pytest.mark.parametrize(("action", "hold", "skip"), [
    ("waive_pre_land", None, False), ("allow_land_direct", None, True),
    ("allow_land_direct", "goal", False), ("allow_land_direct", "human", True),
])
def test_waiver_land(gated, monkeypatch, action, hold, skip):
    app, spec, bare, _, base, head = gated
    spec.config["review"]["pre_land"].update(executor="remote_pull", allow_pre_land_direct_done=False)
    app.projects.update_config(spec)
    feedback = {"commit_sha": head, "open_finding_ids": ["F1"]}
    ctx = {"review_feedback": feedback, "review_reject_count": 1}
    if hold == "goal":
        ctx["goal_alignment"] = {"unaccepted_items": [{"id": "x"}]}
    elif hold == "human":
        ctx["human_signoff_pending"] = {"node_ids": ["x"]}
    original = app.tasks.update_task_context("demo", "T", ctx)
    reply = decide(app, action, note="Inspected candidate", expected_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
                   expected_base_sha=base)
    assert reply.status == 200, reply.body
    waiver = reply.body["pre_land_waiver"]
    assert waiver["actor"] and waiver["expected_commit_sha"] == head and waiver["waived_finding_ids"] == ["F1"]
    assert app.tasks.get("demo", "T").claim_token == original.claim_token
    op = land(app, head, **({"skip_ci_reason": "tested locally"} if skip else {}))
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["verdict"] == "waived"
    task = app.tasks.get("demo", "T")
    assert task.context["review_feedback"] == feedback and task.context["review_reject_count"] == 1
    assert task.context["pre_land_waiver"]["consumed_operation_id"] == op.operation_id
    if action == "allow_land_direct" and not hold:
        assert task.state == "done" and task.context["completion_summary"]["accepted_via"] == "operator_waiver"
    else:
        assert task.state == "awaiting_acceptance"
    no_jobs(app)
    assert len(app.tasks.list_tasks("demo")) == 1


@pytest.mark.parametrize("mismatch", ["commit", "base", "tree", "expiry", "policy", "contract", "tampered", "merge"])
def test_waiver_mismatch_fails_closed(gated, monkeypatch, mismatch):
    app, spec, bare, _, base, head = gated
    kw = {}
    if mismatch in ("tree", "base"):
        kw["expected_tree_oid" if mismatch == "tree" else "expected_base_sha"] = "1" * 40
    if mismatch == "expiry":
        kw["ttl_seconds"] = 1
    reply = decide(app, "allow_land_direct", commit_sha=base if mismatch == "commit" else head,
                   note="Reviewed", **kw)
    assert reply.status == 200, reply.body
    if mismatch == "expiry":
        monkeypatch.setattr(time, "time", lambda: reply.body["pre_land_waiver"]["expires_at"] + 1)
    if mismatch == "policy":
        spec.config["review"]["pre_land"]["exempt_labels"] = ["exempt"]
        app.projects.update_config(spec)
    if mismatch == "contract":
        app.tasks.update_task_context("demo", "T", {"labels": ["new"]})
    if mismatch == "tampered":
        app.tasks.update_task_context("demo", "T", {"pre_land_waiver": {**reply.body["pre_land_waiver"], "note": "edited"}})
    if mismatch == "merge":
        original = worker.merge_local_cas

        def merge(*args, **kwargs):
            spec.config["review"]["pre_land"]["exempt_labels"] = ["changed"]
            app.projects.update_config(spec)
            return original(*args, **kwargs)

        monkeypatch.setattr(worker, "merge_local_cas", merge)
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("unexpected review"))
    op = land(app, head)
    assert op.state == "failed" and "waiver" in op.error
    assert _git(bare, "rev-parse", "main") == base
    no_jobs(app)


def test_waiver_input_and_escalated_state(gated):
    app, _, *_, head = gated
    assert decide(app, "waive_pre_land", note="No candidate").status == 400
    assert decide(app, "waive_pre_land", note=" ", commit_sha=head).status == 400
    task = app.tasks.escalate_task("demo", "T", reason="Need decision")
    reply = decide(app, "waive_pre_land", commit_sha=head, note="Reviewed", decision_id=task.context["decision_id"])
    assert reply.status == 200 and reply.body["task"]["state"] == "ready"
    assert decide(app, "allow_land_direct", commit_sha=head, note="Reviewed again").status == 200


def test_narrowed_ownership_before_review(gated, monkeypatch):
    app, _, bare, _, base, head = gated
    op = submit(app, head, task_id="T")
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET owned_paths_json=? WHERE task_id='T'", (json.dumps(["first.txt"]),))
    monkeypatch.setattr(worker, "_pre_land_review", lambda *a, **kw: pytest.fail("unexpected review"))
    result = run(app, op)
    assert result.state == "failed" and "owned_paths" in result.error and "last.txt" in result.error
    assert _git(bare, "rev-parse", "main") == base
    no_jobs(app)


@pytest.mark.parametrize(("production", "opt_in", "should_split"), [(False, False, True), (True, False, False),
                                                                     (True, True, True)])
def test_late_remote_reject_applies_same_skip_ci_policy(remote, monkeypatch, production, opt_in, should_split):
    app, spec, *_, head = remote
    spec.config["review"]["post_land"].update(max_auto_rejects=1, auto_split_on_non_blocking_max_rejects=True)
    configure_gate(remote, non_code_globs=["**/*.txt"], production_input_globs=["first.txt"] if production else [],
                   allow_skip_ci_direct_done=True, allow_skip_ci_auto_split=opt_in)
    leases = []

    def claim_without_waiting(*args):
        leases.append(claim(app))

    monkeypatch.setattr(worker, "_wait_remote_review", claim_without_waiting)
    timed_out = land(app, head, skip_ci_reason="Ran checks")
    assert timed_out.state == "failed"
    lease, = leases
    profile = "code_strict" if production else "artifact_integrity"
    assert lease["job"]["review_profile"] == lease["task_packet"]["review_profile"] == profile
    assert lease["project_config"]["review"]["pre_land"]["review_profile"] == profile
    report = report_job(app, lease["job"], reject_review())["report"]
    assert report["review_profile"] == profile and report["routing_policy"]["non_code_globs"] == ["**/*.txt"]
    task = app.tasks.get("demo", "T")
    if should_split:
        assert task.context["pre_land_auto_split_ready"]["commit_sha"] == head
        retry = land(app, head, skip_ci_reason="Ran checks")
        assert retry.state == "succeeded" and retry.result["task_completion"]["followup_task_id"]
        assert len(leases) == 1
    else:
        assert task.state == "escalated" and not task.context.get("pre_land_auto_split_ready")


@pytest.mark.parametrize(("files", "expected"), [
    (["doc.md"], ("policy_exempt", False)),
    (["runtime.json"], (None, True)),
    (["critical/doc.md"], (None, True)),
    (["docs/tool.py"], (None, True)),
])
def test_label_route_respects_protected_inputs_and_code(gated, files, expected):
    app, _, *_, head = gated
    task = app.tasks.update_task_context("demo", "T", {"labels": ["ARTIFACT"], "review_reject_count": 1})
    op = app.ops.get("demo", submit(app, head, task_id="T")["operation_id"])
    op = replace(op, payload={**op.payload, "changed_files": files})
    cfg = {"non_code_globs": ["**"], "exempt_labels": ["artifact"], "route_on_rework": True,
           "production_input_globs": ["runtime.json"], "high_impact_path_prefixes": ["critical/"]}
    assert worker._gated_review_route(cfg, op, task) == expected


def test_operator_api_cli_and_active_badge(gated, capsys):
    from dcp.cli.client import _LocalAppClient
    from dcp.cli.main import _dispatch_command, build_parser
    from test_pre_land_remote_pull import reviewer_accounts

    app, _, *_, head = gated
    args = build_parser().parse_args(["task", "decision", "--project", "demo", "--id", "T", "--action",
                                      "waive_pre_land", "--commit", head, "--ttl-seconds", "900", "--note", "Audited"])
    assert _dispatch_command(args, _LocalAppClient(app)) == 0
    waiver = json.loads(capsys.readouterr().out)["pre_land_waiver"]
    assert waiver["expires_at"] - waiver["created_at"] == 900
    page = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert 'data-preland-status="waived"' in page and "豁免本次预审并允许合入" in page
    accounts = reviewer_accounts(app)
    for prefix in ("/v1", "/ui/api"):
        response = app.dispatch("POST", f"{prefix}/projects/demo/tasks/T/decision", headers=accounts["writer"],
                                raw_body=json.dumps({"action": "allow_land_direct", "commit_sha": head,
                                                     "note": "Denied"}).encode())
        assert response.status == 403
    assert app.tasks.get("demo", "T").context["pre_land_waiver"] == waiver


def test_rereview_uses_full_candidate_for_profile(remote):
    from test_land_fencing import _push_branch_commit

    app, spec, _, work, _, head = remote
    spec.config["review"]["pre_land"].update(non_code_globs=["**/*.txt"], production_input_globs=["first.txt"])
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "T", {"review_feedback": {"verdict": "reject", "commit_sha": head}})
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "updated"}, "revise text")
    queued = land(app, revised)
    assert queued.state == "succeeded", queued.error
    lease = claim(app)
    assert lease["job"]["prior_review_commit_sha"] == head
    assert lease["task_packet"]["review_profile"] == "code_strict"
    assert set(lease["task_packet"]["changed_files"]) == {"first.txt", "last.txt"}


def test_cached_pass_replaced_after_policy_edit(gated, monkeypatch):
    app, spec, _, _, _, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(non_code_globs=["**/*.txt"])
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    calls = []

    def pass_review(task_packet, **kw):
        calls.append(task_packet["review_profile"])
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", pass_review)
    first = land(app, head)
    assert first.state == "failed" and first.result["pre_land_review"]["verdict"] == "pass"
    cached = land(app, head)
    assert cached.result["pre_land_review"]["cached"]
    cfg.update(production_input_globs=["first.txt"])
    app.projects.update_config(spec)
    third = land(app, head)
    assert calls == ["artifact_integrity", "code_strict"]
    assert third.result["pre_land_review"]["fingerprint"] != first.result["pre_land_review"]["fingerprint"]


def test_waiver_remains_available_after_ci_failure_and_settlement_replays_once(gated, monkeypatch):
    app, _, bare, _, base, head = gated
    assert decide(app, "allow_land_direct", commit_sha=head, note="Reviewed").status == 200
    original = app.verifier.run_for_project

    def wrong_commit(*args, **kwargs):
        return replace(original(*args, **kwargs), commit_sha=base)

    with monkeypatch.context() as patch:
        patch.setattr(app.verifier, "run_for_project", wrong_commit)
        failed = land(app, head)
    assert failed.state == "failed" and _git(bare, "rev-parse", "main") == base
    assert not app.tasks.get("demo", "T").context["pre_land_waiver"].get("consumed_operation_id")
    result = land(app, head)
    assert result.state == "succeeded", result.error
    task = app.tasks.get("demo", "T")
    replay = app.tasks.settle_pending_merged_task("demo", "T", operation_id=result.operation_id, strict=True)
    assert replay["already_settled"] and replay["task"] == task
    assert task.context["pre_land_waiver"]["consumed_operation_id"] == result.operation_id
    no_jobs(app)


def test_shadow_waiver_suppresses_remote_job(remote):
    app, _, *_, head = remote
    assert decide(app, "waive_pre_land", commit_sha=head, note="Reviewed candidate").status == 200
    result = land(app, head)
    assert result.state == "succeeded", result.error
    assert result.result["pre_land_review"]["verdict"] == "waived"
    assert result.result["task_completion"]["state"] == "awaiting_acceptance"
    no_jobs(app)


@pytest.mark.parametrize("confirmed", [True, False])
def test_pr_waiver_requires_confirmed_merge(github_pr, candidate, monkeypatch, confirmed):
    from test_land_fencing import _push_branch_commit

    app, spec, pr = github_pr
    _, _, _, work, base, head = candidate
    spec.config.setdefault("review", {})["pre_land"] = {"mode": "gated"}
    app.projects.update_config(spec)
    reply = decide(app, "allow_land_direct", commit_sha=head, expected_base_sha=base, note="Reviewed PR")
    assert reply.status == 200
    merged = _push_branch_commit(work, base, "squashed", {"first.txt": "first hunk\n", "last.txt": "last hunk\n"}, "squash")
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *args, **kw: {"merged": True, "sha": merged})
    monkeypatch.setattr(app.github, "verify_commit_on_ref", lambda *args: confirmed)
    result = land(app, pr.head_sha, pr_number=7, sync_github=False)
    task = app.tasks.get("demo", "T")
    if confirmed:
        assert result.state == "succeeded", result.error
        assert task.state == "done" and task.context["completion_summary"]["accepted_via"] == "operator_waiver"
    else:
        assert result.state == "uncertain" and task.state == "ready"
        assert not task.context["pre_land_waiver"].get("consumed_operation_id")
    no_jobs(app)
