"""Regression coverage for delivery exemptions and pre/post-land reject settlement."""

import argparse

import pytest

from dcp.cli import acceptance as cli
from dcp.cli.client import _LocalAppClient
from dcp.core import TaskSpec
from dcp.server import worker
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_gated_review import candidate, gated, github_pr, land
from test_pre_land_shadow_review import run, submit
from test_self_converging_acceptance import _finding, _make_app, _prep_awaiting, _settle


@pytest.mark.parametrize("mode", ["off", "shadow", "gated"])
@pytest.mark.parametrize("route", ["label", "rule"])
def test_exempt_land_survives_unrelated_base_advance(gated, mode, route):
    app, spec, _, work, base, head = gated
    cfg = {"mode": mode}
    if route == "rule":
        cfg["profile_routing_rules"] = [{"profile": "exempt", "match_globs": ["**/*.txt"]}]
    else:
        cfg["exempt_labels"] = ["archive"]
        app.tasks.update_task_context("demo", "T", {"labels": ["Archive"]})
    spec.config["review"]["pre_land"] = cfg
    app.projects.update_config(spec)
    queued = submit(app, head, task_id="T")
    advanced = _push_branch_commit(work, base, "main", {"parallel.py": "pass"}, "another task")
    op = run(app, queued)
    assert op.state == "succeeded", op.error
    assert op.result["merge"]["old_base_sha"] == advanced
    task = app.tasks.get("demo", "T")
    assert task.state == "done"
    summary = task.context["completion_summary"]
    assert summary["accepted_via"] == "policy_exempt"
    assert set(summary["changed_files"]) == {"first.txt", "last.txt"}
    assert not summary.get("post_land_review_required")


@pytest.mark.parametrize("mode", ["gated", "off"])
def test_concurrent_rename_into_code_revokes_exemption(gated, mode):
    app, spec, _, work, base, _ = gated
    spec.config["review"]["pre_land"] = {"mode": mode, "exempt_labels": ["archive"]}
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "T", {"labels": ["archive"]})
    head = _push_branch_commit(work, base, "edit", {"init.txt": "revised\n"}, "update text")
    queued = submit(app, head, task_id="T")
    _git(work, "checkout", "-B", "main", base)
    _git(work, "mv", "init.txt", "init.py")
    _git(work, "commit", "-m", "rename to code")
    _git(work, "push", "origin", "HEAD:main")
    op = run(app, queued)
    assert op.state == "failed" and op.result["error_code"] == "requires_rebase"
    assert op.result["projected_paths"] == ["init.py"]
    assert app.tasks.get("demo", "T").state == "claimed"
    assert _git(work, "rev-parse", "HEAD") == _git(gated[2], "rev-parse", "main")
    assert not app.ops.get("demo", op.operation_id).result.get("delivered")
    # Reapply against the renamed file. Its code path must no longer inherit
    # the exemption from the old name even with the same task and label.
    replacement = _push_branch_commit(work, _git(work, "rev-parse", "HEAD"), "rebased",
                                      {"init.py": "revised\n"}, "update production code")
    retry = run(app, submit(app, replacement, task_id="T"))
    assert retry.state == "succeeded", retry.error
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance"
    assert task.context["completion_summary"]["changed_files"] == ["init.py"]
    assert app._acceptance_status_dict("demo")["trigger"]["task_ids"] == ["T"]


@pytest.mark.parametrize("remote_only", [False, True])
@pytest.mark.parametrize("drift", [False, True])
def test_exempt_pr_uses_confirmed_changes_after_target_moves(github_pr, candidate, monkeypatch, remote_only, drift):
    # Even a policy-exempt PR may not silently substitute a different tree.
    # An unverifiable PUT is reconciled separately, never sent a second time.
    app, spec, pr = github_pr
    _, _, _, work, base, head = candidate
    spec.config.setdefault("review", {})["pre_land"] = {"mode": "gated", "exempt_labels": ["archive"]}
    spec.config["review"]["post_land"]["review_scope"] = "all"
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "T", {"labels": ["archive"]})
    advanced = _push_branch_commit(work, base, "advanced", {"other.py": "pass"}, "another task")
    files = {"first.txt": "first hunk\n", "last.txt": "last hunk\n"}
    merged = "c" * 40 if remote_only else _push_branch_commit(work, advanced, "squashed", files, "PR")

    if not drift:
        merged = "c" * 40 if remote_only else head
    remote_tree = "e" * 40 if drift else _git(work, "rev-parse", head + "^{tree}")
    monkeypatch.setattr(app.github, "gh_exec", lambda args: {"sha": merged, "tree": {"sha": remote_tree}})

    def merge(*args, **kwargs):
        pr.merged, pr.merge_commit_sha = True, merged
        pr.base_sha, pr.changed_files, pr.complete = advanced if drift else base, tuple(files), True
        return {"merged": True, "sha": merged}

    monkeypatch.setattr(app.github, "merge_pr_exact_sha", merge)
    monkeypatch.setattr(app.github, "verify_commit_on_ref", lambda *args: True)
    op = land(app, head, pr_number=7, sync_github=False)
    if drift:
        assert op.state == "uncertain" and "tree differs" in op.error
        assert app.tasks.get("demo", "T").state != "done"
        return
    assert op.state == "succeeded", op.error
    task = app.tasks.get("demo", "T")
    assert task.state == "done"
    assert task.context["completion_summary"]["accepted_via"] == "policy_exempt"


@pytest.mark.parametrize("blocker", ["requires_human_signoff", "manual_acceptance", "unaccepted_goal", "waiting_siblings",
                                      "independent_review"])
def test_exemption_rechecks_paths_and_completion_obligations(gated, blocker):
    app, spec, _, work, _, head = gated
    spec.config["review"]["pre_land"] = {"mode": "off", "exempt_labels": ["archive"]}
    app.tasks.update_task_context("demo", "T", {"labels": ["archive"]})
    if blocker == "requires_human_signoff":
        app.tasks.update_task_context("demo", "T", {"requires_human_signoff": True})
    elif blocker == "manual_acceptance":
        spec.config["review"]["post_land"]["manual_acceptance_tasks"] = ["T"]
    elif blocker == "independent_review":
        head = _push_branch_commit(work, head, "mixed", {"module.py": "pass"}, "code changes")
    else:
        tasks = ["T"]
        if blocker == "waiting_siblings":
            app.tasks.add_task("demo", TaskSpec("S", "Sibling"))
            tasks.append("S")
        node = {"id": "N", "weight": 1, "earned": int(blocker == "waiting_siblings"), "tasks": tasks}
        spec.config["goal_catalog"] = {"inline": {"groups": [{"id": "G", "nodes": [node]}]}}
    app.projects.update_config(spec)
    op = land(app, head)
    assert op.state == "succeeded", op.error
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance"
    assert task.context["completion_summary"]["acceptance_blocker"] == blocker


@pytest.mark.parametrize("requested", ["E", "E,T"])
def test_explicit_forced_batch_reviews_exempt_task(candidate, monkeypatch, requested):
    app, spec, _, work, _, head = candidate
    spec.config["review"]["pre_land"]["exempt_labels"] = ["archive"]
    spec.config["review"]["post_land"]["review_scope"] = "all"
    app.projects.update_config(spec)
    app.tasks.add_task("demo", TaskSpec("E", "Archived record", labels=("archive",)))
    for tid in ("T", "E"):
        summary = {"changed_files": ["first.txt", "last.txt"], "commit_sha": head, "changed_files_complete": True}
        app.tasks.mark_awaiting_acceptance("demo", tid, summary=summary, operation_id="land:" + tid)
    trigger = app._acceptance_status_dict("demo")["trigger"]
    assert trigger["task_ids"] == ["T"]
    assert trigger["policy_exempt_task_ids"] == ["E"]

    reviewed = []

    def review(profiles, *, task_packets, **kwargs):
        reviewed.extend(packet["task_id"] for packet in task_packets)
        return [{"ok": True, "profile": {"id": profiles[0].profile_id}, "payload": {"results": [
            {"task_id": tid, "verdict": "pass", "summary": "Checked delivery", "findings": []} for tid in reviewed
        ]}}]

    monkeypatch.setattr(cli, "run_per_task_reviewers_parallel", review)
    args = argparse.Namespace(force=True, tasks=requested, workdir=work, reviewers="claude_opus_high",
                              dry_run=False, no_auto_award=False, checkpoint_dir=work.parent / "checkpoint")
    results = []
    rc = cli.run_acceptance_review_batch(project_id="demo", args=args, client=_LocalAppClient(app), emit=results.append)
    assert rc == 0, results
    assert reviewed == requested.split(",")
    assert all(app.tasks.get("demo", tid).state == "done" for tid in reviewed)


@pytest.mark.parametrize("auto_lock", [None, False, True])
def test_pre_land_first_reject_preserves_feedback_and_respects_lock_policy(gated, monkeypatch, auto_lock):
    app, spec, *_, head = gated
    if auto_lock is not None:
        spec.config["review"]["post_land"]["auto_lock_on_first_reject"] = auto_lock
        app.projects.update_config(spec)
    finding = _finding("Incorrect total")
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: {"verdict": "reject", "findings": [finding]})
    op = land(app, head)
    assert op.state == "failed" and op.error == "pre_land_review_rejected"
    ctx = app.tasks.get("demo", "T").context
    assert ctx["review_feedback"]["open_finding_ids"] == op.result["finding_ids"]
    assert ctx["review_feedback"]["findings"][0]["detail"] == finding["detail"]
    assert ctx["review_reject_count"] == 1
    if auto_lock is False:
        assert not ctx.get("locked_rework_version") and not ctx.get("locked_rework_findings")
    else:
        assert ctx["locked_rework_version"] == 1
        assert ctx["locked_rework_findings"] == ctx["review_feedback"]["findings"]


@pytest.mark.parametrize("hold", ["requires_human_signoff", "human_signoff_pending", "bound_id", "bound_code", "adapter"])
def test_post_land_reject_keeps_signoff_in_arbitration(tmp_path, monkeypatch, hold):
    policy = {"max_auto_rejects": 1, "auto_split_on_non_blocking_max_rejects": True}
    if hold in ("bound_id", "bound_code"):
        policy["human_signoff_items"] = ["N" if hold == "bound_id" else "display"]
    app = _make_app(tmp_path, acc_cfg=policy)
    app.tasks.add_task("demo", TaskSpec("T", "Needs approval"))
    _prep_awaiting(app, "T", "a" * 40)
    ctx = {"goal_alignment": {"all_bound_ids": ["N"], "all_bound_codes": ["display"], "unaccepted_items": []}}
    if hold in ("requires_human_signoff", "human_signoff_pending"):
        ctx[hold] = True if hold == "requires_human_signoff" else {}
    if hold == "adapter":
        monkeypatch.setattr(app.plugins.get("generic.v1").acceptance, "requires_human_signoff",
                            lambda spec, tid, items: {"N", "display"}.issubset(items))
    app.tasks.update_task_context("demo", "T", ctx)
    status, result = _settle(app, "T", verdict="reject", findings=[_finding("Incorrect total")])
    assert status == 200, result
    assert result["summary"]["settlements"]["T"]["action"] == "escalated_max_rejects"
    assert [(t.task_id, t.state) for t in app.tasks.list_tasks("demo")] == [("T", "escalated")]


def test_post_land_split_rechecks_signoff_before_writing(tmp_path, monkeypatch):
    app = _make_app(tmp_path, acc_cfg={"max_auto_rejects": 1, "auto_split_on_non_blocking_max_rejects": True})
    app.tasks.add_task("demo", TaskSpec("T", "Late approval requirement"))
    _prep_awaiting(app, "T", "a" * 40)
    from dcp.server.services import verdict_support
    submit_decision = verdict_support.submit_decision

    def add_signoff(app, pid, tid, body, **kwargs):
        app.tasks.update_task_context(pid, tid, {"requires_human_signoff": True})
        return submit_decision(app, pid, tid, body, **kwargs)

    monkeypatch.setattr(verdict_support, "submit_decision", add_signoff)
    status, result = _settle(app, "T", verdict="reject", findings=[_finding("Incorrect total")])
    assert status == 503 and "requires human signoff" in result["message"]
    assert [(t.task_id, t.state) for t in app.tasks.list_tasks("demo")] == [("T", "awaiting_acceptance")]


def test_arbitration_counts_and_prompt_include_unresolved_frozen_blocker(tmp_path):
    app = _make_app(tmp_path, acc_cfg={"auto_lock_on_first_reject": True, "auto_split_on_non_blocking_max_rejects": True})
    app.tasks.add_task("demo", TaskSpec("T", "Repair storage"))
    blocker = _finding("Lost write", severity="blocker")
    major = _finding("Duplicate result")
    _prep_awaiting(app, "T", "a" * 40)
    assert _settle(app, "T", verdict="reject", findings=[blocker, major])[0] == 200
    _prep_awaiting(app, "T", "b" * 40)
    status, result = _settle(app, "T", verdict="reject", findings=[major])
    assert status == 200, result
    assert result["summary"]["settlements"]["T"]["action"] == "escalated_max_rejects"
    ctx = app.tasks.get("demo", "T").context
    meta = ctx["rework_arbitration_meta"]
    assert (meta["blocker_count"], meta["major_count"], meta["finding_count"]) == (1, 1, 2)
    assert meta["recommended_action"] == "lock_rework_checklist"
    question, = ctx["decision_questions"]
    assert "Blocker 1 / Major 1" in question["question"]
    options = {option["action"]: option for option in question["options"]}
    assert "2 项" in options["accept_and_split_followup"]["detail"]
    assert "Lost write" in options["lock_rework_checklist"]["detail"]
