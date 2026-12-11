"""Regressions from the independent Batch 2 review."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from dcp.cli.main import _build_task_update_payload, build_parser
from dcp.core import ConflictError, TaskSpec, UnavailableError, ValidationError
from dcp.core.tasks.models import MAX_LOCAL_TASK_NUMBER, MAX_TASK_TEXT_CHARS
from dcp.pipeline import issue_sync
from dcp.pipeline.goal_catalog import reconcile_goal_alignment
from dcp.providers.github import GitHubIssue, GitHubIssuesPageResult, parse_issue_task_metadata
from test_batch2_p1_reliability import github_project, request
from test_rework_arbitration_ui import _make_app


def catalog(*task_ids):
    return {"goal_catalog": {"inline": {"groups": [{"id": "G", "nodes": [
        {"id": "G-1", "weight": 1, "earned": 0, "tasks": list(task_ids)}
    ]}]}}}


def awaiting(app, *task_ids):
    for tid in task_ids:
        app.tasks.add_task("demo", TaskSpec(tid, tid))
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": "head"})


def verdicts(app, results, **kwargs):
    return request(app, "POST", "acceptance/apply-verdicts", {
        "merged": {"results": {tid: {"verdict": verdict} for tid, verdict in results.items()}},
        **kwargs,
    })


@pytest.mark.parametrize("verdict", ["reject", "needs_human"])
@pytest.mark.parametrize("stale", ["A", "B"])
def test_stale_verdict_uses_own_snapshot(tmp_path, verdict, stale):
    app = _make_app(tmp_path)
    awaiting(app, "A", "B")
    snapshots = app._capture_review_snapshots("demo", ["A", "B"])
    snapshots[stale]["commit_sha"] = "old"
    result = verdicts(app, {"A": verdict, "B": verdict}, reviewed_snapshots=snapshots)
    settlements = result.body["summary"]["settlements"]
    assert settlements[stale]["action"] == "skipped_stale_verdict"
    assert app.tasks.get("demo", stale).state == "awaiting_acceptance"
    other = "A" if stale == "B" else "B"
    assert settlements[other]["action"] != "skipped_stale_verdict"
    assert app.tasks.get("demo", other).state != "awaiting_acceptance"


@pytest.mark.parametrize("invalid", [False, True])
def test_unavailable_catalog_aborts_whole_batch(tmp_path, invalid):
    path = tmp_path / "catalog.json"
    if invalid:
        path.write_text("{")
    app = _make_app(tmp_path, config={"goal_catalog": {"file_path": str(path)}})
    awaiting(app, "A", "B")
    before = app.tasks.list_tasks("demo")
    result = verdicts(app, {"A": "reject", "B": "pass"})
    assert result.status == 503 and result.body["retryable"]
    assert before == app.tasks.list_tasks("demo")


@pytest.mark.parametrize("rule", ["label", "path", "manual_id", "manual_label"])
def test_bound_sibling_requires_signoff(tmp_path, monkeypatch, rule):
    cfg = catalog("A", "B")
    cfg.setdefault("review", {})["signoff"] = {"human_signoff_labels": ["protected"], "human_signoff_paths": ["ops/**"]}
    if rule == "manual_id":
        cfg.setdefault("review", {})["post_land"] = {"manual_acceptance_tasks": ["B"]}
    app = _make_app(tmp_path, config=cfg)
    awaiting(app, "A")
    labels = {"label": ("protected",), "manual_label": ("acceptance:manual",)}.get(rule, ())
    app.tasks.add_task("demo", TaskSpec("B", "Sibling", labels=labels,
                                       owned_paths=("ops/critical",) if rule == "path" else ()))
    app.tasks.mark_awaiting_acceptance("demo", "B")
    award = Mock()
    monkeypatch.setattr("dcp.server.services.reviewed_task.award_catalog_nodes_commit", award)
    result = verdicts(app, {"A": "pass"}, reviewed_snapshots=app._capture_review_snapshots("demo", ["A"]))
    assert result.body["summary"]["settlements"]["A"]["action"] == "awaiting_human_signoff"
    award.assert_not_called()


def test_split_validates_then_rolls_back_and_reuses_target(tmp_path, monkeypatch):
    app = _make_app(tmp_path, config=catalog("A"))
    awaiting(app, "A")
    app.tasks.update_task_context("demo", "A", {"rework_priority": True})
    award = Mock(return_value={"awarded": True})
    monkeypatch.setattr("dcp.server.services.task_decisions.award_catalog_nodes_commit", award)
    def split(note):
        return request(app, "POST", "tasks/A/decision", {"action": "accept_and_split_followup", "custom_note": note})
    assert split("x" * MAX_TASK_TEXT_CHARS).status == 400
    award.assert_not_called()
    with monkeypatch.context() as mp:
        mp.setattr(app.tasks, "complete_task", Mock(side_effect=ConflictError("injected failure")))
        assert split("remaining work").status == 409
    parent, = app.tasks.list_tasks("demo")
    reserved = parent.context["split_reserved_task_id"]
    assert reserved in award.call_args.kwargs["evidence"]
    assert parent.state == "awaiting_acceptance" and parent.context["rework_priority"]
    award.return_value = {"awarded": False, "reason": "already_accepted"}
    result = split("remaining work")
    assert result.status == 200
    assert result.body["followup_task"]["task_id"] == reserved
    assert result.body["task"]["state"] == "done"
    assert result.body["task"]["context"]["split_followup_task_id"] == reserved
    assert len(app.tasks.list_tasks("demo")) == 2


def external_close(board, task, now):
    return board.reconcile_external_close("demo", task.task_id, expected_state=task.state,
                                          expected_claim_token=task.claim_token, has_unaccepted_goal=False,
                                          summary={"external": True}, now=now)


def test_cancelled_task_needs_requeue(tmp_path):
    app = _make_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("A", "A"))
    board.add_task("demo", TaskSpec("B", "B", depends_on=("A",)))
    board.cancel_task("demo", "A")
    assert request(app, "POST", "tasks/A/complete").status == 409
    with pytest.raises(ConflictError):
        board.mark_awaiting_acceptance("demo", "A")
    external_close(board, board.get("demo", "A"), 100)
    board.upsert_external_task("demo", TaskSpec("A", "A"), external_state="closed")
    assert board.get("demo", "A").state == "cancelled"
    assert board.get("demo", "B").state == "pending"


@pytest.mark.parametrize("fence", ["delivery_fence", "merged_pending_settlement"])
def test_fenced_external_close_and_path_edits_preserve_leases(tmp_path, fence):
    board = _make_app(tmp_path).tasks
    board.add_task("demo", TaskSpec("A", "A", owned_paths=("src",)))
    task = board.claim_task("demo", "A", owner_thread="owner", harness="human", now=90)
    board.update_task_context("demo", "A", {fence: {"operation_id": "op", "expires_at": 110}})
    now = 100 if fence == "delivery_fence" else 120
    assert external_close(board, task, now)[1] == "delivery_protected"
    with pytest.raises(ConflictError, match=fence):
        board.update_task("demo", "A", owned_paths=[], now=now)
    assert board.get("demo", "A").claim_token == task.claim_token
    assert [lease["path_prefix"] for lease in board.active_leases("demo")] == ["src"]


@pytest.mark.parametrize("operation", ["cancel_task", "requeue_task", "complete_task"])
def test_expired_fence_allows_lifecycle(tmp_path, operation):
    board = _make_app(tmp_path).tasks
    board.add_task("demo", TaskSpec("A", "A", context={"delivery_fence": {"operation_id": "op", "expires_at": 20}}))
    with pytest.raises(ConflictError):
        getattr(board, operation)("demo", "A", now=19)
    getattr(board, operation)("demo", "A", now=20)


@pytest.mark.parametrize("recover", [False, True])
def test_create_and_recovery_preserve_concurrent_edits(tmp_path, monkeypatch, recover):
    app = github_project(tmp_path)
    app.github = Mock()
    gh = app.github
    gh.list_issues_snapshot.return_value = GitHubIssuesPageResult((), True, False, 1)
    remote = []
    def create(spec, *, title, body, labels):
        remote.append(GitHubIssue(12, title, "open", body, "", labels, ()))
        edit = request(app, "PATCH", "tasks/A", {"title": "new", "priority": 70})
        drift = edit.body["task"]["context"]["local_edit_drift"]
        assert drift["pending_issue_create"] and drift["fields"] == ["priority", "title"]
        if recover:
            raise UnavailableError("lost response")
        return {"number": 12, "body": body}
    gh.create_issue.side_effect = create
    push = Mock(side_effect=UnavailableError("offline"))
    monkeypatch.setattr(issue_sync, "sync_task_update_to_github", push)
    result = request(app, "POST", "tasks", {"task_id": "A", "title": "old", "sync_github": True})
    assert result.status == 201, result.body
    if recover:
        gh.list_issues_snapshot.return_value = GitHubIssuesPageResult(tuple(remote), True, False, 1)
        assert issue_sync.create_github_issue_for_task(app.projects, app.tasks, gh, "demo", "A")["recovered_existing"]
    push.assert_called_once()
    gh.create_issue.assert_called_once()
    bound = app.tasks.get("demo", "A")
    assert bound.context["issue_number"] == 12
    drift = bound.context["local_edit_drift"]
    assert drift["fields"] == ["priority", "title"] and not drift.get("pending_issue_create")
    app.tasks.upsert_external_task("demo", TaskSpec("A", "old", priority=100), external_state="open")
    current = app.tasks.get("demo", "A")
    assert (current.title, current.priority) == ("new", 70)


def test_rekey_jump_and_repair_capped_sequence(tmp_path):
    board = _make_app(tmp_path).tasks
    board.add_task("demo", TaskSpec("T-1", "A"))
    board.rekey_local_task("demo", "T-1", f"T-{MAX_LOCAL_TASK_NUMBER}")
    assert board.add_task("demo", TaskSpec(title="B")).task_id == "T-2"
    with board.db.write() as conn:
        board._set_local_seq_in_tx(conn, "demo", MAX_LOCAL_TASK_NUMBER, 2)
    assert "T-1" in board.get("demo", f"T-{MAX_LOCAL_TASK_NUMBER}").context["legacy_task_ids"]
    assert board.add_task("demo", TaskSpec(title="C")).task_id == "T-3"
    assert board.add_task("demo", TaskSpec(title="D")).task_id == "T-4"


@pytest.mark.parametrize(("enabled", "auto", "pref", "queued"), [
    (False, True, True, False), (True, False, None, False),
    (True, False, True, True), (True, True, None, True), (True, True, False, False),
])
def test_acceptance_queues_only_permitted_close(tmp_path, monkeypatch, enabled, auto, pref, queued):
    app = github_project(tmp_path, enabled=enabled, auto_close=auto)
    awaiting(app, "gh-1")
    if pref is not None:
        app.tasks.update_task_context("demo", "gh-1", {"sync_github_on_complete": pref})
    sync = Mock(return_value={"synced": True})
    monkeypatch.setattr("dcp.server.services.reviewed_task.sync_task_completion_best_effort", sync)
    assert verdicts(app, {"gh-1": "pass"}).status == 200
    assert bool(app.tasks.get("demo", "gh-1").context.get("github_pending_close")) == queued
    assert sync.called == queued


@pytest.mark.parametrize(("enabled", "explicit"), [(False, True), (True, False)])
def test_close_policy_checked_before_claim_and_replay(tmp_path, enabled, explicit):
    app = github_project(tmp_path, enabled=enabled)
    app.tasks.add_task("demo", TaskSpec("gh-1", "task"))
    task, _ = app.tasks.complete_task("demo", "gh-1", queue_github_close=True, github_sync_explicit=explicit)
    gh = Mock()
    result = issue_sync.sync_task_completion_best_effort(app.projects, app.tasks, gh, "demo", "gh-1")
    assert not result["synced"]
    issue_sync.replay_pending_github_closures(app.projects, app.tasks, gh, "demo")
    assert not gh.mock_calls
    assert app.tasks.get("demo", "gh-1") == task


def test_catalog_refresh_preserves_concurrent_summary(tmp_path, monkeypatch):
    app = _make_app(tmp_path, config=catalog("A"))
    awaiting(app, "A")
    original = app.tasks.list_tasks
    def snapshot(*args, **kwargs):
        rows = original(*args, **kwargs)
        app.tasks.update_task_context("demo", "A", {"completion_summary": {"commit_sha": "new", "landed_at": 123}})
        return rows
    monkeypatch.setattr(app.tasks, "list_tasks", snapshot)
    reconcile_goal_alignment(app.projects, app.tasks, "demo", promote_accepted=False)
    assert app.tasks.get("demo", "A").context["completion_summary"] == {
        "commit_sha": "new", "landed_at": 123, "awaiting_goal_items": ["G-1"]
    }


@pytest.mark.parametrize("flag", ["paths", "depends-on"])
@pytest.mark.parametrize("raw", [",", "   "])
def test_empty_normalized_csv_requires_clear(flag, raw):
    args = build_parser().parse_args(["task", "update", "--id", "A", "--" + flag, raw])
    with pytest.raises(ValidationError, match="--clear-" + flag):
        _build_task_update_payload(args)


@pytest.mark.parametrize(("value", "expected"), [("0", 0), ("1001", 1001), ("10000", 10000), ("10001", 100)])
def test_priority_numeric_range(value, expected):
    issue = GitHubIssue(1, "issue", "open", f"Priority: {value}", "", (), ())
    assert parse_issue_task_metadata(issue)["priority"] == expected


def test_edit_task_labels_roundtrip_secondary_category():
    js = Path("src/dcp/server/ui/assets/app.js").read_text()
    initialize = js[js.index("const optVals = Array.from(editCatSel.options)"):js.index("const hint =", js.index("const optVals = Array.from(editCatSel.options)"))]
    merge = js[js.index("const mergeCategoryAndLabels"):js.index("const splitIds", js.index("const mergeCategoryAndLabels"))]
    script = """
    const labelsArr = ["Primary", "Secondary", "normal"];
    const editCatSel = {options: [{value:"primary"}, {value:"secondary"}]};
    """ + initialize + merge + """
    console.log(JSON.stringify(mergeCategoryAndLabels(editCatSel.value, [...otherLabels, "extra"])));
    """
    assert json.loads(subprocess.check_output(["node", "-e", script])) == ["primary", "Secondary", "normal", "extra"]


def test_proposal_source_must_be_reviewed_and_is_persisted(tmp_path):
    app = _make_app(tmp_path)
    for tid, label in [("A", "domain:core"), ("B", "domain:pipeline")]:
        app.tasks.add_task("demo", TaskSpec(tid, tid, labels=(label,)))
    ids = app._auto_enqueue_acceptance_proposals("demo", [
        {"title": "unrelated", "source_task_id": "B", "severity": "P1"},
        {"title": "reviewed", "source_task_id": "A", "severity": "P1"},
    ], reviewed_ids=("A",), now=1)
    task, = [app.tasks.get("demo", tid) for tid in ids]
    assert task.title == "reviewed" and task.context["source_task_id"] == "A"
    assert task.context["labels"] == ["review:out-of-scope", "domain:core"]


@pytest.mark.parametrize(("enabled", "auto", "override", "queued"), [
    (True, False, None, False), (True, True, None, True),
    (True, False, True, True), (False, True, True, False),
])
def test_worker_land_respects_auto_close(tmp_path, monkeypatch, enabled, auto, override, queued):
    from test_land_fencing import _init_bare_and_work, _make_project, _push_branch_commit
    from dcp.server import WorkerPool

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "update", {"change.txt": "new"}, "update")
    app = github_project(tmp_path, enabled=enabled, auto_close=auto, config=_make_project(bare).config)
    app.tasks.add_task("demo", TaskSpec("gh-1", "Work", owned_paths=("change.txt",)))
    task = app.tasks.claim_task("demo", "gh-1", owner_thread="owner", harness="human")
    payload = {"commit_sha": head, "task_id": "gh-1", "claim_token": task.claim_token,
               "skip_ci_reason": "verified locally"}
    if override is not None:
        payload["sync_github"] = override
    sync = Mock(return_value={"synced": True})
    monkeypatch.setattr("dcp.server.worker.sync_task_completion_best_effort", sync)
    result = request(app, "POST", "land", payload)
    assert result.status == 202, result.body
    assert WorkerPool(app).run_once("worker", run_maintenance=False)
    done = app.tasks.get("demo", "gh-1")
    assert done.state == "done"
    assert bool(done.context.get("github_pending_close")) == queued
    assert sync.called == queued
