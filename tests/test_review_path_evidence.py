"""Path evidence must survive candidate review, retries and final acceptance."""
import json

import pytest

from dcp.core import TaskSpec
from dcp.core.review_policy import gated_review_route, review_route
from dcp.core.schema import sha256_json
from dcp.executors.acceptance_reviewer import (
    blocking_finding_reason, build_batch_acceptance_prompt, extract_task_rereview_meta, merge_batch_verdicts,
    resolve_effective_task_paths,
)
from dcp.pipeline.milestone_views import evaluate_task_acceptance_rule
from dcp.pipeline.review_paths import candidate_evidence
from dcp.pipeline.review_policy import _candidate_route, prepare_landed_review, resolve_landed_review_profile
from dcp.server.services.acceptance_service import candidate_review_report, pre_land_rework_updates
from dcp.server.services.repair_budget import repair_inputs
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_shadow_review import candidate
from test_scoped_review_profiles_and_exempt import CHECKLIST, normalized, reviewer_run
from test_self_converging_acceptance import _settle
from test_shared_non_exclusive_paths_and_lean_context import make_app


BASE = "a" * 40
HEAD = "b" * 40
SIGNOFF = {"review": {"signoff": {"human_signoff_paths": ["protected", "critical/**"]}}}


def packet(files, **summary):
    return {"task_id": "T", "state": "awaiting_acceptance", "owned_paths": ["doc.md"],
            "context": {"labels": ["archive"], "last_settled_operation_id": "op",
                        "completion_summary": {"base_sha": BASE, "commit_sha": HEAD,
                            "changed_files": files, "changed_files_complete": True,
                            "path_operation_id": "op", **summary}}}


def test_actual_scope_and_plan_preserve_independent_authorization_boundaries():
    real = packet(["critical/main.py"])
    assert evaluate_task_acceptance_rule(SIGNOFF, real)["reasons"] == ["human_signoff_path:critical/**"]
    declared = {**packet(["doc.md"]), "delivery_scope": ["protected/write.py"], "reserved_paths": []}
    assert evaluate_task_acceptance_rule(SIGNOFF, declared)["requires_human_signoff"]
    advisory = {**packet(["doc.md"]), "acceptance": ["Read `critical/main.py`"], "effective_paths": ["critical/main.py"]}
    assert not evaluate_task_acceptance_rule(SIGNOFF, advisory)["requires_human_signoff"]
    assert not evaluate_task_acceptance_rule(SIGNOFF, {
        "task_id": "T", "state": "claimed", "acceptance": ["Read `protected/write.py`"],
        "changed_files": ["protected/write.py"], "owned_paths": [],
    })["requires_human_signoff"]
    for case in ({"changed_files_complete": False}, {"path_operation_id": "previous"}, {"commit_sha": "bad"}):
        incomplete = packet(["doc.md"], **case)
        assert "unverified_delivery_paths" in evaluate_task_acceptance_rule(SIGNOFF, incomplete)["reasons"]
        assert resolve_landed_review_profile(normalized(exempt_labels=["archive"]), incomplete)[0] == "code_strict"


def test_manual_completion_cannot_replay_unrelated_commit_and_old_settlement(candidate):
    app, spec, _, work, base, head = candidate
    spec.config["review"]["pre_land"]["exempt_labels"] = ["archive"]
    spec.config["review"]["post_land"]["review_scope"] = "all"
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "T", {"labels": ["archive"], "last_settled_operation_id": "old"})
    doc_head = _push_branch_commit(work, base, "unrelated", {"doc.md": "valid unrelated commit"}, "docs")
    assert doc_head != head
    candidate_claim = packet(["doc.md"], commit_sha=doc_head, base_sha=base, path_operation_id="old")
    response = app.dispatch("POST", "/v1/projects/demo/tasks/T/complete", raw_body=json.dumps(
        {"summary": candidate_claim["context"]["completion_summary"]}).encode())
    assert response.status == 200, response.body
    current = app.tasks.get("demo", "T")
    assert current.state == "awaiting_acceptance"
    assert current.context["completion_summary"]["path_operation_id"] is None
    assert resolve_landed_review_profile(normalized(exempt_labels=["archive"]), current.to_dict(), work)[0] == "code_strict"
    assert app._acceptance_status_dict("demo")["trigger"]["task_ids"] == ["T"]


@pytest.mark.parametrize("local", [True, False])
def test_pinned_candidate_owns_evidence_in_both_report_transports(tmp_path, local):
    app = make_app(tmp_path)
    spec = app.projects.get("demo").spec
    task = app.tasks.add_task("demo", TaskSpec("T", "App", owned_paths=("doc.md",)))
    identity = {"task_id": "T", "commit_sha": HEAD, "authoritative_base_sha": BASE,
                "candidate_tree_oid": "d" * 40, "target_branch": "main", "review_profile": "counts",
                "review_profile_spec": CHECKLIST}
    source = {**identity, "changed_files": ["src/app.py"], "changed_files_verified": True}
    snapshot = source if local else identity
    cfg = normalized(exempt_labels=["archive"])
    assert _candidate_route(cfg, source, {"labels": ["archive"]})[0] == "code_strict"
    item = reviewer_run(location="src/app.py:1", severity="blocker")["payload"]["results"][0]
    item.update(changed_files=["doc.md"], changed_files_verified=True, review_path_evidence={"verified": True})
    review = candidate_review_report(app, spec, snapshot, item, fingerprint="x", mode="gated",
            executor="local" if local else "remote_pull", high_risk=False, elapsed_s=1, packet={**task.to_dict(), **source})
    saved = app.db.cas.get_json(review["cas_sha256"])
    assert saved["changed_files"] == ["src/app.py"] and saved["changed_files_verified"]
    assert review["review_path_evidence"]["digest"] == sha256_json(["src/app.py"])
    assert "changed_files" not in review
    feedback = pre_land_rework_updates(task, saved, "x", .75)["review_feedback"]
    assert feedback["findings"][0]["location"] == "src/app.py:1"
    assert feedback["review_path_evidence"] == review["review_path_evidence"]
    for key in ("commit_sha", "authoritative_base_sha"):
        stale = candidate_evidence(identity, {**source, key: "f" * 40})
        assert not stale.verified and stale.status == "stale"


@pytest.mark.parametrize("profile", ["artifact_integrity", "counts"])
def test_scoped_review_attributes_only_current_changes_and_keeps_frozen_items(profile):
    actual = "src/new.py"
    view = {**packet(["stale.py"]), "changed_files": [actual], "changed_files_verified": True,
            "review_profile": profile, "review_profile_spec": CHECKLIST if profile == "counts" else None}
    assert resolve_effective_task_paths(view) == [actual]
    meta = extract_task_rereview_meta(view)
    for path,expected in ((actual, "reject"), ("src/other.py", "pass"), ("doc.md", "pass"), ("stale.py", "pass")):
        run = reviewer_run(location=path + ":3", severity="blocker")
        verdict = merge_batch_verdicts([run], task_ids=["T"], task_review_meta={"T": meta})
        assert verdict["results"]["T"]["verdict"] == expected
    prompt = build_batch_acceptance_prompt("demo", [view])
    assert "Verified changed files" in prompt and actual in prompt
    locked = {"finding_id": "fixed-id", "detail": "Earlier regression", "severity": "blocker",
              "location": "src/previous.py:1", "confidence": .97, "evidence_quote": "not fixed"}
    frozen = extract_task_rereview_meta({**view, "locked_rework_findings": [locked]})
    assert frozen["locked_rework_findings"][0]["finding_id"] == "fixed-id"
    assert blocking_finding_reason(locked, frozen, .75)
    unknown = extract_task_rereview_meta({**view, "changed_files_verified": False})
    assert blocking_finding_reason(locked, unknown, .75)


def test_truncated_multicommit_delivery_recovers_first_change_and_both_rename_paths(candidate):
    app, spec, _, work, base, head = candidate
    original = _push_branch_commit(work, base, "initial", {"protected/old.py": "print(42)"}, "original")
    _git(work, "checkout", "-b", "moved", original)
    (work / "docs").mkdir()
    _git(work, "mv", "protected/old.py", "docs/report.md")
    _git(work, "commit", "-m", "move")
    moved = _git(work, "rev-parse", "HEAD")
    files = {f"docs/{i}.md": f"report {i}" for i in range(65)}
    final = _push_branch_commit(work, moved, "reports", files, "reports")
    summary = packet(list(files)[:64], changed_files_complete=False, base_sha=original, commit_sha=final)
    cfg = normalized(exempt_labels=["archive"])
    assert resolve_landed_review_profile(cfg, summary)[0] == "code_strict"
    result = prepare_landed_review(cfg, summary, work)
    assert result["review_profile"] == "code_strict" and result["changed_files_verified"]
    assert set(result["changed_files"]) == {"protected/old.py", "docs/report.md", *files}
    assert result["base_sha"] == original
    assert evaluate_task_acceptance_rule(SIGNOFF, result)["reasons"] == ["human_signoff_path:protected"]
    stale = prepare_landed_review(cfg, {**summary, "commit_sha": head}, work)
    assert not stale["changed_files_verified"] and stale["review_path_evidence"]["status"] == "stale"


def test_repair_budget_uses_protected_actual_paths_and_stable_family(tmp_path):
    app = make_app(tmp_path, {"protected_paths": ["ops/"]})
    task = app.tasks.add_task("demo", TaskSpec("T", "Fix", owned_paths=("docs/note.md",)))
    spec = app.projects.get("demo").spec
    policy = {"bounded_repair": "enabled"}
    def check(paths, verified=True):
        with app.db.write() as conn:
            return repair_inputs(app, conn, spec, task, {}, policy, head=HEAD, runs=[], profile="code_strict",
                    scope={"changed_files": paths, "changed_files_verified": verified})
    prior, expanded = check(["docs/note.md"]), check(["docs/note.md", "ops/critical.py"])
    assert not prior["risk"] and expanded["risk"] and check([], False)["risk"]
    assert prior["family_key"] == expanded["family_key"] and prior["scope_sha256"] == expanded["scope_sha256"]


@pytest.mark.parametrize("protected", [True, False])
def test_awaiting_pass_rechecks_full_delivery_and_preserves_summary(tmp_path, protected):
    app = make_app(tmp_path, SIGNOFF)
    app.tasks.add_task("demo", TaskSpec("T", "Doc", owned_paths=("doc.md",)))
    files = ["protected/entry.py"] if protected else ["src/other.py"]
    summary = packet(files)["context"]["completion_summary"]
    app.tasks.mark_awaiting_acceptance("demo", "T", operation_id="op", summary=summary)
    status, body = _settle(app, "T", verdict="pass", findings=[])
    assert status == 200, body
    task = app.tasks.get("demo", "T")
    assert task.state == ("escalated" if protected else "done")
    assert task.context["last_acceptance_review"]["review_path_evidence"]["verified"]
    assert all(task.context["completion_summary"][k] == v for k, v in summary.items())


@pytest.mark.parametrize("rule", [False, True])
def test_frozen_item_is_not_auto_waived_by_switching_to_docs(rule):
    declaration = ({"profile_routing_rules": [{"match_globs": ["*.md"], "profile": "exempt"}]}
                   if rule else {"exempt_labels": ["archive"]})
    cfg = normalized(**declaration, min_changed_files=10)
    t = packet(["doc.md"])
    assert review_route(cfg, ["doc.md"], t)[0] == "exempt"
    t["context"]["locked_rework_findings"] = [{"location": "prior.py:2", "detail": "Still failing"}]
    assert review_route(cfg, ["doc.md"], t)[0] != "exempt"
    assert gated_review_route(cfg, ["doc.md"], t, None) == (None, True)
    assert resolve_landed_review_profile(cfg, t)[0] != "exempt"


def test_anchored_new_regression_in_unchanged_caller_requires_evidence():
    view = {"owned_paths": ["docs/a"], "changed_files": ["src/trigger.py"], "changed_files_verified": True,
            "review_profile": "counts", "review_profile_spec": CHECKLIST, "review_reject_count": 2}
    meta = extract_task_rereview_meta(view)
    f = reviewer_run(location="upstream.py:3", severity="blocker", scope="direct_regression",
                     regression_cause="src/trigger.py:1 enables the faulty call", finding_id="")["payload"]["results"][0]["findings"][0]
    assert blocking_finding_reason(f, meta, .75)
    assert not blocking_finding_reason({**f, "regression_cause": "old.py:2 preexisting"}, meta, .75)


def test_same_commit_but_replaced_receipt_invalidates_an_in_flight_review(tmp_path):
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Doc", owned_paths=("doc.md",)))
    app.tasks.mark_awaiting_acceptance("demo", "T", operation_id="op", summary=packet(["doc.md"])["context"]["completion_summary"])
    current = app.tasks.get("demo", "T")
    snap = app._capture_review_snapshots("demo", ["T"])
    paths = prepare_landed_review({}, current.to_dict())["review_path_evidence"]
    snap["T"]["review_paths_sha256"] = sha256_json(paths)
    replacement = packet(["docs/new.md"], path_operation_id="next")["context"]["completion_summary"]
    app.tasks.mark_awaiting_acceptance("demo", "T", operation_id="next", summary=replacement)
    response = app.dispatch("POST", "/v1/projects/demo/acceptance/apply-verdicts", raw_body=json.dumps({
        "reviewed_snapshots": snap,
        "merged": {"results": {"T": {"verdict": "pass", "findings": []}}},
    }).encode())
    assert response.status == 200, response.body
    assert response.body["summary"]["settlements"]["T"]["action"] == "stale_review_requeue_needed"
    assert app.tasks.get("demo", "T").state == "awaiting_acceptance"


def test_unverified_short_summary_cannot_reduce_required_reviewers():
    from dcp.executors import acceptance_batch_policy, select_reviewers_for_task
    from test_reviewer_token_efficiency import CATALOG, FIRST, SECOND
    policy = acceptance_batch_policy({"review": {"post_land": {"lightweight_single_reviewer": True}}})
    raw = packet(["doc.md"])
    raw["context"].pop("last_settled_operation_id")
    raw["context"]["labels"] = ["review:followup"]
    unverified = prepare_landed_review({}, raw)
    assert not unverified["changed_files_verified"]
    assert select_reviewers_for_task(unverified, "gpt", CATALOG, policy=policy) == [FIRST, SECOND]
