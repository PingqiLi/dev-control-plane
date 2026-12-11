"""Author-facing contracts, shared path reservations, and audited acceptance evidence."""

import json

import pytest

from dcp.cli.main import main
from dcp.core.auth import Authenticator
from dcp.core.db import StateDB
from dcp.core.errors import ConflictError
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.core.tasks.models import is_shared_non_exclusive_path, resolve_shared_non_exclusive_paths
from dcp.server.app import ControlPlaneApp


PID = "demo"
BASE = "/v1/projects/demo/tasks"
SHA = "a" * 40
SHARING = {
    "tasks": {"shared_non_exclusive_paths": ["docs", "src/common.py"]},
    "goal_catalog": {"repo_relpath": "docs/goal.json"},
    "merge": {"migration_prefixes": ["docs/schema/"]},
}


def make_app(tmp_path, config=None):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(ProjectSpec(PID, "local", "localhost", PID, "org/demo", "main", "generic.v1", config or {}))
    return app


def add(board, tid, *paths, **kwargs):
    return board.add_task(PID, TaskSpec(task_id=tid, title=tid, owned_paths=paths, **kwargs))


def claim(board, tid):
    return board.claim_task(PID, tid, owner_thread=tid, harness="human")


def post(app, path, payload, **kwargs):
    return app.dispatch("POST", path, raw_body=json.dumps(payload).encode(), **kwargs)


def test_guide_and_opt_in_author_context(tmp_path, capsys):
    rules = [{"path_prefix": prefix, "note": note} for prefix, note in [
        ("src/abc", "unrelated"), ("src/a/", "verify outputs"), ("src/a/main.py", "verify inputs"),
        ("src", "third match"),
    ]]
    review = {"rubric_notes": ["first red line", "second red line"], "path_rubrics": rules}
    app = make_app(tmp_path, {"review": {"post_land": {**review, "unrelated_setting": "private"}}})
    guide = app.dispatch("GET", "/v1/projects/demo/guide").body
    assert guide["review"]["post_land"] == review
    assert main(["--db", str(app.db.path), "guide", "--project", PID]) == 0
    markdown = capsys.readouterr().out
    assert all(note in markdown for note in review["rubric_notes"] + [r["note"] for r in rules])
    assert "private" not in markdown

    desc = "contract marker " + "x" * 2000
    add(app.tasks, "T-a", "src/a/main.py", description=desc, acceptance=("expected output",))
    app.tasks.clear_github_drift_fields(PID, "T-a", synced_fields=(), max_revision=0, issue_body=desc)
    app.tasks.update_task_context(PID, "T-a", {
        "review_reject_count": 1, "review_feedback": {"findings": [{"detail": "obsolete"}]},
        "locked_rework_findings": [{"finding_id": "closed", "detail": "previous defect"}],
        "last_acceptance_review": {"verdict": "reject", "open_finding_ids": ["open"],
                                   "findings": [{"finding_id": "open", "detail": "missed case", "ac_ref": "AC-1"}]},
    })
    url = BASE + "/T-a/context"
    full = app.tasks.build_task_context(PID, "T-a")
    assert full["issue_body"] == full["description"] == desc
    assert "notes" in full and "rework_guidance" in full
    assert app.dispatch("GET", url).body["context"] == full
    expanded = app.dispatch("GET", url, query={"view": "author", "full": "true"}).body["context"]
    assert full.items() <= expanded.items()
    author = app.dispatch("GET", url, query={"view": "author"}).body["context"]
    assert author.items() <= expanded.items()
    assert {"issue_body", "review_feedback", "rework_guidance", "notes"}.isdisjoint(author)
    assert json.dumps(author).count("contract marker") == 1
    assert author["description"] == desc
    assert author["description_status"] == "complete"
    assert author["description_truncated"] is False
    assert "full_contract_hint" not in author
    assert app.dispatch("GET", BASE + "/T-a").body["description"] == desc
    assert author["matched_rubrics"] == rules[1:3]
    assert author["acceptance_criteria"] == ["expected output"]
    assert [(f["finding_id"], f["ac_ref"]) for f in author["open_findings"]] == [("open", "AC-1")]
    assert author["rebuttal_endpoint"].endswith("/T-a/rebuttals") and author["recheck_hint"]
    assert "obsolete" not in json.dumps(author)
    app.tasks.clear_github_drift_fields(PID, "T-a", synced_fields=(), max_revision=0, issue_body="distinct external issue notes")
    author_distinct = app.tasks.build_task_context(PID, "T-a", author_view=True)
    assert author_distinct["description"] == desc
    assert "full_contract_hint" not in author_distinct
    assert "distinct external issue notes" not in json.dumps(author_distinct)
    app.tasks.update_task_context(PID, "T-a", {"last_acceptance_review": {"verdict": "reject", "open_finding_ids": []}})
    assert "open_findings" not in app.tasks.build_task_context(PID, "T-a", author_view=True)
    add(app.tasks, "T-b", "src2/a/main.py")
    assert "matched_rubrics" not in app.tasks.build_task_context(PID, "T-b", author_view=True)


@pytest.mark.parametrize(("count", "body", "warn"), [(5, "x" * 399, True), (5, "界" * 134, False),
                                                      (5, "x" * 400, False), (4, "", False)])
def test_thin_spec_is_only_a_soft_byte_based_warning(tmp_path, count, body, warn):
    app = make_app(tmp_path)
    paths = [f"part{i}" for i in range(count)]
    resp = post(app, BASE, {"title": "one task", "owned_paths": paths, "description": body})
    assert resp.status == 201 and resp.body["task"]["owned_paths"] == paths
    assert ("spec_thin_warning" in resp.body) == warn
    author = app.tasks.build_task_context(PID, resp.body["task"]["task_id"], author_view=True)
    assert ("spec_thin_warning" in author) == warn
    assert "matched_rubrics" not in author


def test_shared_paths_in_selection_claim_and_update(tmp_path):
    board = make_app(tmp_path, SHARING).tasks
    common = "src/common.py"
    add(board, "T-a", common, "docs/note", "code/a")
    add(board, "T-b", common, "docs/note", "code/b")
    assert {t.task_id for t in board.next_ready_tasks(PID)} == {"T-a", "T-b"}
    assert claim(board, "T-a").owned_paths == (common, "docs/note", "code/a")
    assert [t.task_id for t in board.next_ready_tasks(PID)] == ["T-b"]
    claim(board, "T-b")
    updated, changes, audit_id = board.update_task(PID, "T-b", owned_paths=(common, "code/c", "docs/other"))
    assert updated.owned_paths == (common, "code/c", "docs/other")
    assert changes["owned_paths"]["after"] == list(updated.owned_paths) and audit_id
    assert [r["path_prefix"] for r in board.active_leases(PID)] == ["code/a", "code/c"]
    with pytest.raises(ConflictError):
        board.update_task(PID, "T-b", owned_paths=(common, "code/a"))
    assert board.get(PID, "T-b").owned_paths == updated.owned_paths
    assert [r["path_prefix"] for r in board.active_leases(PID)] == ["code/a", "code/c"]


@pytest.mark.parametrize(("first", "second"), [("src", "src/common.py"), ("src/common.py", "src")])
def test_exclusive_parent_and_shared_child_conflict_in_both_orders(tmp_path, first, second):
    board = make_app(tmp_path, SHARING).tasks
    add(board, "T-first", first, priority=10)
    add(board, "T-second", second)
    assert [t.task_id for t in board.next_ready_tasks(PID)] == ["T-first"]
    claim(board, "T-first")
    assert not board.next_ready_tasks(PID)
    with pytest.raises(ConflictError, match="held by task T-first"):
        claim(board, "T-second")
    add(board, "T-third", "scratch")
    claim(board, "T-third")
    with pytest.raises(ConflictError):
        board.update_task(PID, "T-third", owned_paths=[second])
    assert board.get(PID, "T-third").owned_paths == ("scratch",)


@pytest.mark.parametrize(("config", "path"), [
    ({}, "src/common.py"), (SHARING, "src/common.pyc"), (SHARING, "docs/goal.json"),
    (SHARING, "docs/schema/step"), (SHARING, "docs"), (SHARING, "."),
])
def test_unconfigured_neighbors_and_protected_paths_stay_exclusive(tmp_path, config, path):
    shared, protected = resolve_shared_non_exclusive_paths(config)
    assert not is_shared_non_exclusive_path(path, shared_patterns=shared, protected_paths=protected)
    board = make_app(tmp_path, config).tasks
    add(board, "T-one", path)
    add(board, "T-two", path)
    assert len(board.next_ready_tasks(PID)) == 1
    claim(board, "T-one")
    assert [r["path_prefix"] for r in board.active_leases(PID)] == [path]
    assert not board.next_ready_tasks(PID)
    with pytest.raises(ConflictError):
        claim(board, "T-two")


def test_evidence_wait_is_audited_atomic_post_landing_metadata(tmp_path):
    app = make_app(tmp_path)
    board = app.tasks
    add(board, "T-wait", "one")
    claim(board, "T-wait")
    add(board, "T-other", "two")
    claim(board, "T-other")
    url = BASE + "/T-wait/evidence-wait"
    payload = {"reason": "wait for next observation", "earliest_check_at": 900, "evidence_refs": ["logs/1"]}
    assert post(app, url, {**payload, "commit_sha": SHA}).status == 409
    assert len(board.active_leases(PID)) == 2
    board.mark_awaiting_acceptance(PID, "T-wait", summary={"commit_sha": SHA})
    with app.db.write() as conn:
        conn.execute("INSERT INTO path_leases VALUES (?, ?, ?, ?, ?)", (PID, "one", "T-wait", "old", 1))
    for data in [{"commit_sha": "b" * 40}, {"earliest_check_at": True}, {"evidence_refs": "bad"}, {"reason": ""}]:
        assert post(app, url, {**payload, **data}).status in (400, 409)
    assert len(board.active_leases(PID)) == 2
    resp = post(app, url, payload)
    assert resp.status == 200
    task = resp.body["task"]
    assert task["state"] == "awaiting_acceptance" and task["owned_paths"] == ["one"]
    wait = task["context"]["evidence_wait"]
    assert wait == {**payload, "commit_sha": SHA, "actor": "local", "set_at": wait["set_at"]}
    assert board.get(PID, "T-wait").context["evidence_wait"] == wait
    assert [r["task_id"] for r in board.active_leases(PID)] == ["T-other"]
    audit, = app.db.list_audit(PID, entity_id="T-wait", action="task.evidence_wait")
    assert audit["diff"]["released_paths"] == ["one"] and audit["actor"] == "local"
    assert post(app, url, {"reason": "new observation"}).status == 200
    board.requeue_task(PID, "T-wait", force_code_rework=True)
    assert "evidence_wait" not in board.get(PID, "T-wait").context
    board.complete_task(PID, "T-wait", summary={"commit_sha": SHA})
    assert board.set_evidence_wait(PID, "T-wait", reason="post-merge check", now=20).state == "done"


def test_rebuttals_bind_to_finding_and_commit_and_are_bounded(tmp_path):
    app = make_app(tmp_path)
    board = app.tasks
    add(board, "T-fix")
    url = BASE + "/T-fix/rebuttals"
    data = {"commit_sha": SHA, "finding_id": "F-1", "evidence": {"run": "r1"}, "summary": "rechecked"}
    for invalid in [{"commit_sha": "main"}, {"finding_id": ""}, {"evidence": " "}, {"evidence": "x" * 4097}]:
        assert post(app, url, {**data, **invalid}).status == 400
    assert "rework_rebuttals" not in board.get(PID, "T-fix").context
    assert post(app, url, data).status == 200
    assert post(app, url, {**data, "evidence": ["run2"]}).status == 200
    board.record_rework_rebuttal(PID, "T-fix", **{**data, "commit_sha": "b" * 40}, actor="dev", now=10)
    entries = board.get(PID, "T-fix").context["rework_rebuttals"]
    assert [(r["commit_sha"], r["evidence"], r["actor"]) for r in entries] == [
        (SHA, ["run2"], "local"), ("b" * 40, {"run": "r1"}, "dev")]
    for i in range(16):
        board.record_rework_rebuttal(PID, "T-fix", **{**data, "finding_id": f"new-{i}"})
    retained = board.get(PID, "T-fix").context["rework_rebuttals"]
    assert [r["finding_id"] for r in retained] == [f"new-{i}" for i in range(16)]
    assert len(app.db.list_audit(PID, entity_id="T-fix", action="task.rework_rebuttal")) == 19


@pytest.mark.parametrize(("endpoint", "key"), [("evidence-wait", "evidence_wait"), ("rebuttals", "rework_rebuttals")])
def test_new_metadata_requires_project_write_and_cannot_be_seeded_on_add(tmp_path, endpoint, key):
    app = make_app(tmp_path)
    assert post(app, BASE, {"title": "spoof", "context": {key: []}}).status == 400
    app.auth = Authenticator.from_dict({"principals": [
        {"name": "reader", "token_env": "READ_TOKEN", "projects": [PID], "scopes": ["tasks:read"]},
    ]}, environ={"READ_TOKEN": "read-only-token-string"})
    target = BASE + "/T-fix/" + endpoint
    assert post(app, target, {}).status == 401
    assert post(app, target, {}, headers={"Authorization": "Bearer read-only-token-string"}).status == 403


def test_local_cli_task_add_displays_advisory(tmp_path, capsys):
    app = make_app(tmp_path)
    result = main(["--db", str(app.db.path), "task", "add", "--project", PID,
                   "--title", "short spec", "--paths", "a", "b", "c", "d", "e"])
    assert result == 0
    assert json.loads(capsys.readouterr().out)["spec_thin_warning"]


def test_issue_only_contract_and_prefix_mapping(tmp_path):
    config = {"review": {"post_land": {"path_rubrics": {"pkg": ["one", "two", "three"], "pkg-old": "obsolete"}}}}
    app = make_app(tmp_path, config)
    app.tasks.upsert_external_task(PID, TaskSpec(task_id="gh-1", title="external", owned_paths=("pkg/item",)),
                                   issue_body="from the linked issue")
    author = app.tasks.build_task_context(PID, "gh-1", author_view=True)
    assert author["description"] == "from the linked issue" and "issue_body" not in author
    assert [r["rubric"] for r in author["matched_rubrics"]] == ["one", "two"]


def test_wait_and_rebuttal_roll_back_with_audit_failure(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    board = app.tasks
    add(board, "T-a", "one")
    board.mark_awaiting_acceptance(PID, "T-a", summary={"commit_sha": SHA})
    with app.db.write() as conn:
        conn.execute("INSERT INTO path_leases VALUES (?, ?, ?, ?, ?)", (PID, "one", "T-a", "old", 1))

    def fail_audit(**kwargs):
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(app.db, "append_audit", fail_audit)
    with pytest.raises(RuntimeError, match="audit write failed"):
        board.set_evidence_wait(PID, "T-a", reason="pending sample")
    with pytest.raises(RuntimeError, match="audit write failed"):
        board.record_rework_rebuttal(PID, "T-a", finding_id="open", commit_sha=SHA, evidence="run result")
    assert [r["path_prefix"] for r in board.active_leases(PID)] == ["one"]
    assert {"evidence_wait", "rework_rebuttals"}.isdisjoint(board.get(PID, "T-a").context)
