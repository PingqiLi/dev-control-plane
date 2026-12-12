"""Replay the same task state through HTTP, the CLI and the independent reviewer."""
import json
import shlex
from urllib.parse import parse_qs, urlsplit

import pytest

from dcp.cli.main import main
from dcp.core import TaskSpec
from dcp.core.tasks.models import acceptance_contract_sha256
from dcp.executors.acceptance_reviewer import (
    _incomplete_checklist,
    build_batch_acceptance_prompt,
    extract_task_rereview_meta,
    finding_fingerprint,
)
from dcp.server.services.acceptance_service import pre_land_rework_updates
from test_shared_non_exclusive_paths_and_lean_context import make_app


def defect(fid, **fields):
    return {"finding_id": fid, "location": f"src/{fid}.py:19", "detail": f"repair {fid}",
            "severity": "major", "ac_ref": "AC-1", "recheck_hint": "verify retry after cancellation", **fields}


def reject(fid, at=None, head="b", **fields):
    return {"verdict": "reject", "findings": [defect(fid)], "open_finding_ids": [fid], "commit_sha": head * 40,
            **({"at": at} if at is not None else {}), **fields}


def packet(app, *, full=False):
    response = app.dispatch("GET", "/v1/projects/demo/tasks/T/context",
                            query={"view": "author", "paths": "lean", **({"full": "true"} if full else {})})
    assert response.status == 200
    return response.body["context"]


def cli(app, capsys):
    assert main(["--db", str(app.db.path), "task", "context", "--project", "demo", "--id", "T"]) == 0
    return json.loads(capsys.readouterr().out)["context"]


@pytest.fixture
def app(tmp_path):
    instance = make_app(tmp_path)
    instance.tasks.add_task("demo", TaskSpec("T", "Retry", acceptance=("Recover",)))
    instance.tasks.claim_task("demo", "T", owner_thread="author", harness="human")
    return instance


@pytest.mark.parametrize("reverse", [False, True])
def test_latest_rejection_overrides_earlier_pass_or_reject_without_diagnosis(app, capsys, reverse):
    earlier = {"verdict": "pass", "at": 10, "commit_sha": "a" * 40, "spec_rev": 1}
    recent = reject("fresh", 20, spec_rev=1)
    keys = ["last_acceptance_review", "review_feedback"]
    updates = dict(zip(reversed(keys) if reverse else keys, (earlier, recent)))
    current = app.tasks.update_task_context("demo", "T", {**updates, "review_reject_count": 3})
    for context in (packet(app), packet(app, full=True), cli(app, capsys)):
        assert [f["finding_id"] for f in context["open_findings"]] == ["fresh"]
        finding, = context["open_findings"]
        assert finding["location"] == "src/fresh.py:19" and finding["ac_ref"] == "AC-1"
        assert finding["recheck_hint"] == "verify retry after cancellation"
        assert "fix" in context["recheck_hint"] and "rerun" in context["recheck_hint"]
        assert not {"next_action", "optional_rebuttal"} & context.keys()
    full = packet(app, full=True)
    assert full["rework_guidance"]["latest_findings"][0]["file"] == "src/fresh.py"
    assert full["review_feedback"]["commit_sha"] == "b"*40
    persisted = current.to_dict()
    persisted["previous_findings"] = [defect("old")]
    meta = extract_task_rereview_meta(persisted)
    assert meta["review_reject_count"] == 3 and meta["prior_review_sha"] == "b"*40
    assert [x["finding_id"] for x in meta["previous_findings"]] == ["fresh"]
    prompt = build_batch_acceptance_prompt("demo", [persisted])
    assert "repair fresh" in prompt and "repair old" not in prompt
    assert app.tasks.get("demo", "T") == current


@pytest.mark.parametrize("latest", [
    {"at": 50, "verdict": "pass"},
    {"at": 50, "verdict": "reject", "open_finding_ids": [], "findings": [defect("obsolete")]},
])
def test_closed_author_round_cannot_clear_review_obligations_without_proof(app, capsys, latest):
    old = reject("obsolete", 10)
    cur = app.tasks.update_task_context("demo", "T", {
        "review_reject_count": 2, "last_acceptance_review": latest, "review_feedback": old,
        "locked_rework_findings": old["findings"], "locked_rework_version": 2,
        "requires_human_signoff": True,
    })
    live = cli(app, capsys)
    assert not {"open_findings", "next_action", "optional_rebuttal", "recheck_hint"} & live.keys()
    assert "rework_guidance" not in packet(app, full=True)
    meta = extract_task_rereview_meta(cur.to_dict())
    assert meta["previous_findings"] == [] and not meta["prior_review_sha"]
    assert _incomplete_checklist({"verdict": "pass", "locked_finding_statuses": []}, meta, .75)
    assert cur.context["requires_human_signoff"] and app.tasks.get("demo", "T") == cur


def test_older_closed_status_cannot_override_new_reproduction_or_repeat_ids(app, capsys):
    old = reject("same", 10, open_finding_ids=[], locked_finding_statuses=[
        {"finding_id": "same", "status": "closed", "evidence": "older commit"}])
    fresh = reject("same", 20, findings=[defect("proof"), defect("same"), defect("same")],
                   open_finding_ids=["proof", "same", "same"], locked_finding_statuses=[
                       {"finding_id": "same", "status": "reproducible", "evidence": "reproduced"},
                       {"finding_id": "proof", "status": "insufficient_evidence"}])
    saved = app.tasks.update_task_context("demo", "T", {
        "last_acceptance_review": old, "review_feedback": fresh, "review_reject_count": 2,
        "locked_rework_findings": [defect("same", detail="older wording"), defect("proof")]})
    guidance = cli(app, capsys)
    first, evidence = guidance["open_findings"]
    assert first["summary"] == "repair same" and first["status"] == "reproducible"
    assert evidence["finding_id"] == "proof" and "next_action" not in guidance
    command = shlex.split(guidance["optional_rebuttal"])
    assert command[command.index("--finding-id") + 1] == "proof"
    review = extract_task_rereview_meta(saved.to_dict())
    assert review["closed_finding_ids"] == []
    assert {i["finding_id"] for i in review["locked_rework_findings"]} == {"same", "proof"}
    assert len(review["previous_findings"]) == 2


@pytest.mark.parametrize("timestamp", [None, "bad", "NaN", "Infinity"])
def test_unstamped_and_infra_rounds_keep_last_usable_rejection_after_reclaim(app, timestamp):
    board = app.tasks
    old = reject("real", timestamp, head="d")
    task = board.update_task_context("demo", "T", {"review_reject_count": 2, "review_feedback": old,
        "last_acceptance_review": {"at": 15, "verdict": "needs_human", "infra_retryable": True, "findings": []}})
    for _ in range(2):
        current = packet(app)
        assert [i["finding_id"] for i in current["open_findings"]] == ["real"]
        assert extract_task_rereview_meta(task.to_dict())["prior_review_sha"] == "d"*40
        board.requeue_task("demo", "T", expected_claim_token=task.claim_token)
        task = board.claim_task("demo", "T", owner_thread="second", harness="human")
    assert task.context["review_reject_count"] == 2


def test_new_contract_ignores_old_round_and_human_resolution_precedes_repair(app, capsys):
    board = app.tasks
    board.update_task_context("demo", "T", {"review_reject_count": 1, "review_feedback": reject("stale", 500, spec_rev=1)})
    board.update_task("demo", "T", acceptance=["New requirement"])
    changed = cli(app, capsys)
    assert "open_findings" not in changed and " ack " in changed["next_action"]
    task = board.get("demo", "T")
    assert not extract_task_rereview_meta(task.to_dict())["previous_findings"]
    board.ack_task_spec("demo", "T", claim_token=task.claim_token, expected_rev=2)
    board.update_task_context("demo", "T", {"last_acceptance_review": reject("applicable", 20, spec_rev=2)})
    assert packet(app)["open_findings"][0]["finding_id"] == "applicable"
    board.escalate_task("demo", "T", reason="Policy decision", escalation_kind="rework_arbitration")
    waiting = cli(app, capsys)
    assert " decision " in waiting["next_action"] and "optional_rebuttal" not in waiting


def test_current_diagnosis_only_and_original_contract_fingerprint(app):
    dx = {"commit_sha": "b"*40, "finding_id": "same", "spec_rev": 1, "reject_count": 2,
          "acceptance_sha256": acceptance_contract_sha256(["Recover"], [])}
    app.tasks.update_task_context("demo", "T", {"review_reject_count": 2,
        "review_feedback": reject("same", 5, diagnosis=dx), "last_acceptance_review": reject("same", 10, head="c")})
    assert "rework_diagnosis" not in packet(app)
    app.tasks.update_task_context("demo", "T", {"review_feedback": reject("same", 20, diagnosis=dx)})
    assert packet(app)["rework_diagnosis"] == dx


def test_pre_land_rejection_records_revision_and_only_open_dispositions(app):
    task = app.tasks.get("demo", "T")
    raw = {"file": "src/legacy.py", "line": 6, "detail": "verify launch", "severity": "major"}
    fid = finding_fingerprint(raw)
    report = {"verdict": "reject", "findings": [raw], "commit_sha": "e"*40, "locked_finding_statuses": [
        {"finding_id": fid, "status": "reproducible", "evidence": "retry"},
        {"finding_id": "closed", "status": "closed", "evidence": "verified"},
    ]}
    updates = pre_land_rework_updates(task, report, "fp", .75, now=20)
    feedback = updates["review_feedback"]
    assert feedback["spec_rev"] == 1 and feedback["locked_finding_statuses"] == [
        {"finding_id": fid, "status": "reproducible"}]
    app.tasks.update_task_context("demo", "T", updates)
    finding, = packet(app)["open_findings"]
    assert finding["location"] == "src/legacy.py:6" and finding["finding_id"] == fid


@pytest.mark.parametrize("newer", [
    {"verdict": "pass", "commit_sha": "b" * 40},
    {"verdict": "reject", "open_finding_ids": []},
])
def test_undated_settled_result_precedes_unversioned_stale_copy(app, newer):
    saved = app.tasks.update_task_context("demo", "T", {
        "review_reject_count": 1, "last_acceptance_review": newer, "review_feedback": reject("old")})
    assert "open_findings" not in packet(app)
    assert not extract_task_rereview_meta(saved.to_dict())["previous_findings"]


def test_legacy_commit_and_live_context_refer_to_same_rejection(app):
    previous = {"file": "src/old.py", "line": 19, "summary": "old failure"}
    new = {"file": "src/new.py", "line": 23, "summary": "new failure"}
    before = {"verdict": "reject", "commit_sha": "a" * 40, "findings": [previous]}
    after = {"verdict": "reject", "commit_sha": "b" * 40, "findings": [new]}
    saved = app.tasks.update_task_context("demo", "T", {
        "review_reject_count": 1, "completion_summary": {"commit_sha": "a" * 40},
        "last_acceptance_review": before, "review_feedback": after})
    current = packet(app)
    meta = extract_task_rereview_meta(saved.to_dict())
    assert current["open_findings"][0]["finding_id"] == meta["previous_findings"][0]["finding_id"]
    assert current["open_findings"][0]["location"] == "src/new.py:23"
    assert meta["prior_review_sha"] == after["commit_sha"]


def test_unchanged_ordinary_author_request_never_fetches_more_review_data(app, monkeypatch, capsys):
    from dcp.cli.client import _LocalAppClient
    monkeypatch.chdir(app.db.path.parent)
    calls = []
    original = _LocalAppClient.request

    def capture(self, method, url, *args, **kwargs):
        calls.append((method, url))
        return original(self, method, url, *args, **kwargs)

    monkeypatch.setattr(_LocalAppClient, "request", capture)
    plain = cli(app, capsys)
    assert "open_findings" not in plain and "optional_rebuttal" not in plain
    # This reader has no binding to the active author. Inspecting the task
    # must remain one read and must not spend the author's presentation budget.
    (method, url), = calls
    target = urlsplit(url)
    assert method == "GET" and target.path == "/v1/projects/demo/tasks/T/context"
    assert parse_qs(target.query, keep_blank_values=True) == {
        "view": ["author"], "paths": ["lean"], "read_intent": ["preview"],
    }
    assert app.tasks.get("demo", "T").claim_token not in url


def test_pre_land_and_post_land_use_same_round_after_live_rejection_and_infra_retry(tmp_path):
    from test_self_converging_acceptance import _make_app, _prep_awaiting, _settle

    app = _make_app(tmp_path, acc_cfg={"max_auto_rejects": 4})
    app.tasks.add_task("demo", TaskSpec("T", "Update worker", acceptance=("Retry once",)))
    _prep_awaiting(app, "T", "a"*40)
    status, body = _settle(app, "T", verdict="reject", findings=[defect("old")], run_id="post")
    assert status == 200 and body["summary"]["settlements"]["T"]["action"] == "requeued_for_rework"
    cur = app.tasks.claim_task("demo", "T", owner_thread="new-author", harness="human")
    report = {"verdict": "reject", "findings": [defect("new")], "commit_sha": "b"*40}
    updates = pre_land_rework_updates(cur, report, "second", .75, now=cur.updated_at+10)
    for _ in range(2):
        saved = app.tasks.update_task_context("demo", "T", updates)
        assert packet(app)["open_findings"][0]["finding_id"] == "new"
        assert extract_task_rereview_meta(saved.to_dict())["previous_findings"][0]["finding_id"] == "new"
    app.tasks.update_task_context("demo", "T", {"last_acceptance_review": {
        "at": cur.updated_at+20, "verdict": "needs_human", "infra_retryable": True, "findings": []}})
    assert [item["finding_id"] for item in packet(app)["open_findings"]] == ["new"]
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 2
