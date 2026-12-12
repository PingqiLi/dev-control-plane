"""Policy routing, independent review packets, and settlement at both delivery stages."""

import argparse

import pytest

from dcp.cli import acceptance as cli
from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, TaskSpec, ValidationError
from dcp.executors.acceptance_reviewer import (
    blocking_finding_reason,
    build_batch_acceptance_prompt,
    extract_task_rereview_meta,
    merge_batch_verdicts,
)
from dcp.server import worker
from dcp.server.routers.acceptance import (
    _pre_land_fingerprint,
    _worker_project_config,
    pre_land_config,
    resolve_pre_land_review_profile,
    resolve_landed_review_profile,
    resolve_review_profile_and_spec,
)
from test_land_fencing import _push_branch_commit
from test_pre_land_gated_review import candidate, gated, land
from test_pre_land_remote_pull import claim, configure_gate, pass_run, remote, report_job
from test_pre_land_shadow_review import run, submit
from test_pre_land_tiering_and_waiver import no_jobs


CHECKLIST = {
    "mode": "scoped_checklist",
    "summary": "Verify published totals",
    "focus_checks": ["Reconcile row counts"],
    "explicitly_out_of_scope": ["Storage engine performance"],
    "blocker_criteria": "The published count contradicts its source",
}
RULE = {"profile": "counts", "match_globs": ["**/*.txt"]}
POLICY = {"custom_review_profiles": {"counts": CHECKLIST}, "profile_routing_rules": [RULE]}


def normalized(**cfg):
    spec = ProjectSpec.from_dict({"id": "demo", "config": {"review": {"pre_land": cfg}}})
    return pre_land_config(spec)


@pytest.mark.parametrize("overrides", [
    {"custom_review_profiles": []},
    *({"custom_review_profiles": {name: CHECKLIST}} for name in ("", "a b", "exempt", "code_strict", "artifact_integrity")),
    *({"custom_review_profiles": {"counts": {**CHECKLIST, **patch}}} for patch in (
        {"mode": "other"}, {"summary": " "}, {"focus_checks": []}, {"focus_checks": [" "]},
        {"explicitly_out_of_scope": "none"}, {"blocker_criteria": ""},
        {"allow_reject_on_major": 1}, {"non_blocking_outside_owned_paths": "yes"}, {"route_in_pre_land": 0},
    )),
    {"profile_routing_rules": {}},
    *({"profile_routing_rules": [rule]} for rule in (
        {"profile": "absent", "match_labels": ["x"]}, {"profile": "counts"}, {"profile": "counts", "match_globs": []},
        {**RULE, "match_labels": [""]}, {**RULE, "match_path_prefixes": "a"}, {**RULE, "require_non_code": 1},
    )),
])
def test_invalid_policy(overrides):
    with pytest.raises(ValidationError):
        normalized(**{**POLICY, **overrides})


def test_ordered_matchers_and_fail_closed_classification():
    cfg = normalized(
        **{**POLICY, "profile_routing_rules": [
            {"profile": "counts", "match_labels": ["Tagged", "other"], "match_path_prefixes": ["docs/", "notes/"],
             "match_globs": ["**/*.txt", "**/*.md"]},
            {"profile": "code_strict", "match_labels": ["strict"]},
        ]},
        exempt_labels=["EXEMPT"], non_code_globs=["**/*.md"], executable_globs=["**/*.tool"],
        high_impact_path_prefixes=["docs/private/"], production_input_globs=["**/live.txt"],
    )
    task = {"context": {"labels": ["TAGGED", "strict", "exempt"]}}
    spec = {**CHECKLIST, "allow_reject_on_major": False, "non_blocking_outside_owned_paths": True,
            "route_in_pre_land": True}
    assert resolve_review_profile_and_spec(cfg, ["docs/summary.md", "notes/a/b.txt"], task) == ("counts", spec)
    for files in (["docs/a.txt", "other/b.md"], ["docs/a.md", "docs/b.csv"]):
        assert resolve_review_profile_and_spec(cfg, files, task) == ("code_strict", None)
    for path in ("docs/a.py", "docs/Dockerfile", "docs/private/a.md", "docs/sub/live.txt", "docs/a.tool"):
        assert resolve_pre_land_review_profile(cfg, ["docs/a.md", path], {"context": {"labels": ["tagged", "exempt"]}}) == "code_strict"
    assert resolve_pre_land_review_profile(cfg, [], task) == "code_strict"
    assert resolve_pre_land_review_profile(cfg, ["a.txt"], {"context": {"labels": ["exempt"]}}) == "exempt"
    assert resolve_pre_land_review_profile(cfg, ["a.md"]) == "artifact_integrity"
    for profile, expected in [("counts", "counts"), ("exempt", "code_strict")]:
        opt_out = {**cfg, "profile_routing_rules": [{"profile": profile, "require_non_code": False, "match_labels": ["tagged"]}]}
        assert resolve_pre_land_review_profile(opt_out, ["tool.py"], task) == expected


def test_scoped_prompt_and_context():
    packet = {"task_id": "T", "owned_paths": ["reports"], "author_model": "example",
              "context": {"review_profile": "counts", "review_profile_spec": CHECKLIST, "downstream_tasks": [
                  {"task_id": f"D-{n}", "state": "pending", "title": f"Follow up {n}"} for n in range(6)]}}
    prompt = build_batch_acceptance_prompt("demo", [packet], author_model_review_prompts={"example": "MODEL AUDIT"},
                                           project_rubric_notes=["EXTRA AUDIT"])
    for value in [CHECKLIST["summary"], *CHECKLIST["focus_checks"], *CHECKLIST["explicitly_out_of_scope"],
                  CHECKLIST["blocker_criteria"], "ONLY", "task.owned_paths", "NEVER reject", "out_of_scope_proposals",
                  "major is non-blocking", "Downstream / follow-up tasks:", "D-4", "Follow up 4"]:
        assert value in prompt
    for forbidden in ("D-5", "MODEL AUDIT", "EXTRA AUDIT", "Trace the real production", "tests exercise the real behavior"):
        assert forbidden not in prompt
    artifact = build_batch_acceptance_prompt("demo", [{"task_id": "T", "review_profile": "artifact_integrity"}])
    assert "upstream code" in artifact and "task.owned_paths" in artifact


def reviewer_run(**overrides):
    finding = {"severity": "major", "confidence": 0.98, "location": "report.txt:2",
               "evidence_quote": "count=3", "detail": "The source has four rows", **overrides}
    return {"ok": True, "profile": {"id": "claude_opus_high"}, "payload": {"results": [
        {"task_id": "T", "verdict": "reject", "summary": "Count mismatch", "findings": [finding]}]}}


@pytest.mark.parametrize(("profile", "spec", "finding", "expected"), [
    ("counts", CHECKLIST, {}, "pass"),
    ("counts", CHECKLIST, {"severity": "blocker"}, "reject"),
    ("counts", {**CHECKLIST, "allow_reject_on_major": True}, {}, "reject"),
    ("counts", CHECKLIST, {"severity": "blocker", "confidence": 0.4}, "needs_human"),
    ("counts", CHECKLIST, {"severity": "blocker", "evidence_quote": ""}, "needs_human"),
    ("counts", CHECKLIST, {"severity": "blocker", "location": ""}, "needs_human"),
    ("counts", CHECKLIST, {"severity": "blocker", "detail": ""}, "needs_human"),
    ("counts", CHECKLIST, {"severity": "blocker", "location": "src/upstream.py:7"}, "pass"),
    ("artifact_integrity", None, {"location": "src/upstream.py:7"}, "pass"),
    ("code_strict", None, {}, "reject"),
])
def test_merger(profile, spec, finding, expected):
    packet = {"review_profile": profile, "review_profile_spec": spec, "owned_paths": ["report.txt"]}
    meta = extract_task_rereview_meta(packet)
    run = reviewer_run(**finding)
    raw = run["payload"]["results"][0]["findings"][0]
    assert bool(blocking_finding_reason(raw, meta, .75)) == (expected == "reject")
    merged = merge_batch_verdicts([run], task_ids=["T"], task_review_meta={"T": meta})
    assert merged["results"]["T"]["verdict"] == expected
    if expected == "pass":
        assert not merged["results"]["T"]["blocking_finding_ids"]
        assert [p["severity"] for p in merged["out_of_scope_proposals"]] == ["P2"]


@pytest.mark.parametrize(("route", "skip"), [("label", False), ("rule", False), ("rule", True)])
def test_exempt_lands_without_any_review(gated, monkeypatch, route, skip):
    app, spec, *_, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(executor="remote_pull", allow_pre_land_direct_done=False, allow_skip_ci_direct_done=skip)
    if route == "label":
        cfg["exempt_labels"] = ["archive"]
        app.tasks.update_task_context("demo", "T", {"labels": ["Archive"]})
    else:
        cfg["profile_routing_rules"] = [{**RULE, "profile": "exempt"}]
    app.projects.update_config(spec)
    monkeypatch.setattr(worker, "_candidate_task_packet", lambda *a: pytest.fail("exempt delivery created a review packet"))
    op = land(app, head, **({"skip_ci_reason": "CI attested"} if skip else {}))
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["reason"] == "policy_exempt"
    task = app.tasks.get("demo", "T")
    assert task.state == "done"
    assert task.context["completion_summary"]["accepted_via"] == "policy_exempt"
    no_jobs(app)
    assert app._acceptance_status_dict("demo")["trigger"]["pending_count"] == 0


@pytest.mark.parametrize("hold", ["skip_ci", "goal", "human", "policy_edit"])
def test_exemption_rechecked_at_settlement(gated, monkeypatch, hold):
    app, spec, *_, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg["profile_routing_rules"] = [{**RULE, "profile": "exempt"}]
    if hold == "goal":
        spec.config["goal_catalog"] = {"inline": {"groups": [{"id": "G", "nodes": [
            {"id": "N", "weight": 1, "earned": 0, "tasks": ["T"]}]}]}}
    if hold == "human":
        app.tasks.update_task_context("demo", "T", {"requires_human_signoff": True})
    app.projects.update_config(spec)
    if hold == "policy_edit":
        merge = worker.merge_local_cas

        def edit_after_cas(*args, **kwargs):
            result = merge(*args, **kwargs)
            cfg["production_input_globs"] = ["first.txt"]
            app.projects.update_config(spec)
            return result
        monkeypatch.setattr(worker, "merge_local_cas", edit_after_cas)
    op = land(app, head, **({"skip_ci_reason": "CI attested"} if hold == "skip_ci" else {}))
    assert op.state == "succeeded", op.error
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance" and "accepted_via" not in task.context["completion_summary"]


@pytest.mark.parametrize("protected", ["module.py", "inputs/live.txt"])
def test_exempt_label_cannot_skip_code_or_production(gated, protected):
    app, spec, _, work, _, head = gated
    head = _push_branch_commit(work, head, "mixed", {protected: "content"}, "mixed changes")
    spec.config["review"]["pre_land"].update(exempt_labels=["archive"], production_input_globs=["inputs/**"])
    app.tasks.update_task_context("demo", "T", {"labels": ["archive"]})
    app.projects.update_config(spec)
    op = land(app, head)
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["review_profile"] == "code_strict"
    assert op.result["pre_land_review"]["verdict"] == "pass"


def test_small_scoped_candidate_routes_and_finishes(gated, monkeypatch):
    app, spec, *_, head = gated
    cfg = spec.config["review"]["pre_land"]
    cfg.update(POLICY, min_changed_files=100)
    app.projects.update_config(spec)
    app.tasks.add_task("demo", TaskSpec("D", "Rerun", depends_on=("T",)))
    task = app.tasks.get("demo", "T")
    op = app.ops.get("demo", submit(app, head, task_id="T")["operation_id"])
    fp = _pre_land_fingerprint(spec, task, op)
    cfg["custom_review_profiles"] = {"counts": {**CHECKLIST, "summary": "Inspect totals"}}
    spec_fp = _pre_land_fingerprint(spec, task, op)
    assert spec_fp != fp
    cfg["profile_routing_rules"] = [{**RULE, "match_labels": ["other"]}]
    assert _pre_land_fingerprint(spec, task, op) != spec_fp
    cfg.update(POLICY)
    expected = pre_land_config(spec)["custom_review_profiles"]["counts"]
    exported = _worker_project_config(spec, pre_land_config(spec))["review"]["pre_land"]
    assert exported["custom_review_profiles"]["counts"] == expected and exported["profile_routing_rules"]

    def review(task_packet, **kw):
        assert task_packet["review_profile"] == "counts" and task_packet["review_profile_spec"] == expected
        assert task_packet["downstream_tasks"] == [{"task_id": "D", "state": "pending", "title": "Rerun"}]
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    result = run(app, op.to_dict())
    assert result.state == "succeeded", result.error
    assert result.result["pre_land_review"]["review_profile_spec"] == expected
    assert app.tasks.get("demo", "T").context["completion_summary"]["accepted_via"] == "pre_land_review"


@pytest.mark.parametrize("git_fallback", [False, True])
def test_post_land_cli_and_server_use_same_policy(candidate, monkeypatch, git_fallback):
    app, spec, _, work, base, head = candidate
    cfg = spec.config["review"]["pre_land"]
    cfg.update(POLICY, exempt_labels=["skip"])
    app.projects.update_config(spec)
    app.tasks.add_task("demo", TaskSpec("D", "Rerun", depends_on=("T",)))
    app.tasks.add_task("demo", TaskSpec("E", "Archive"))
    app.tasks.update_task_context("demo", "E", {"labels": ["skip"]})
    app.tasks.mark_awaiting_acceptance("demo", "E", operation_id="land:E", summary={
        "commit_sha": head, "changed_files": ["doc.md"], "changed_files_complete": True})
    app.tasks.mark_awaiting_acceptance("demo", "T", operation_id="land:T", summary={
        "commit_sha": head, "base_sha": base, "path_operation_id": "land:T",
        **({} if git_fallback else {"changed_files": ["first.txt", "last.txt"], "changed_files_complete": True}),
    })
    assert app._acceptance_status_dict("demo")["trigger"]["task_ids"] == ["T"]
    expected = pre_land_config(spec)["custom_review_profiles"]["counts"]
    seen = []

    def review(profiles, *, task_packets, **kw):
        pkt, = task_packets
        seen.append(pkt["review_profile"])
        assert pkt["review_profile_spec"] == expected
        assert pkt["downstream_tasks"] == [{"task_id": "D", "state": "pending", "title": "Rerun"}]
        return [reviewer_run(location="last.txt:1")]

    monkeypatch.setattr(cli, "run_per_task_reviewers_parallel", review)
    args = argparse.Namespace(force=True, tasks="T", workdir=work, reviewers="claude_opus_high",
                              dry_run=True, no_auto_award=False, checkpoint_dir=work.parent / "checkpoint")
    client = _LocalAppClient(app)
    rc, dry = cli._run_single_acceptance_batch(project_id="demo", args=args, client=client)
    assert rc == 0 and dry["merged"]["results"]["T"]["verdict"] == "pass"
    args.dry_run = False
    rc, result = cli._run_single_acceptance_batch(project_id="demo", args=args, client=client)
    assert rc == 0, result
    assert seen == ["counts", "counts"]
    assert app.tasks.get("demo", "T").state == "done"
    args.tasks = "E"
    rc, result = cli._run_single_acceptance_batch(project_id="demo", args=args, client=client)
    assert rc == 0 and result["reason"] == "policy_exempt"


def test_remote_worker_cannot_turn_a_scoped_major_into_a_veto(remote, monkeypatch):
    app, spec, *_, head = remote
    configure_gate(remote, **POLICY, min_changed_files=100, allow_pre_land_direct_done=True)
    expected = pre_land_config(spec)["custom_review_profiles"]["counts"]

    def submit_evidence(*args):
        lease = claim(app)
        job = lease["job"]
        for packet in (job, lease["task_packet"]):
            assert packet["review_profile"] == "counts" and packet["review_profile_spec"] == expected
        review = pass_run()
        result, = review["payload"]["results"]
        result.update(verdict="reject", findings=[{
            "finding_id": "", "scope": "core_ac", "regression_cause": "", "severity": "major",
            "location": "last.txt:1", "evidence_quote": "last hunk", "confidence": 1, "detail": "Count mismatch",
        }])
        return report_job(app, job, {"verdict": "pass", "reviewer_runs": [review]})["report"]

    monkeypatch.setattr(worker, "_wait_remote_review", submit_evidence)
    op = land(app, head)
    assert op.state == "succeeded", op.error
    assert op.result["pre_land_review"]["verdict"] == "pass"
    assert app.tasks.get("demo", "T").context["completion_summary"]["accepted_via"] == "pre_land_review"


def test_truncated_landed_paths_never_authorize_exemption(candidate):
    _, _, _, work, _, head = candidate
    mixed = _push_branch_commit(work, head, "mixed", {"tool.py": "pass"}, "mixed")
    cfg = normalized(exempt_labels=["safe"])
    summary = {"changed_files": ["doc.md"] * 64, "commit_sha": mixed}
    packet = {"context": {"labels": ["safe"], "completion_summary": summary}}
    assert resolve_landed_review_profile(cfg, packet) == ("code_strict", None)
    assert resolve_landed_review_profile(cfg, packet, work) == ("code_strict", None)
