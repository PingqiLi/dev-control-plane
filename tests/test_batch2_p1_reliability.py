"""PIPE-29 regressions through TaskBoard, API, CLI and dashboard entry points."""

import json
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from dcp.cli.main import _dispatch_task_command, build_parser
from dcp.core import ConflictError, TaskSpec, UnavailableError
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.server.app import ControlPlaneApp
from dcp.core.schema import sha256_json
from dcp.core.tasks import MAX_EXPLICIT_SEQ_JUMP
from dcp.pipeline import award_catalog_nodes_commit
from dcp.providers.github import GitHubIssue, parse_issue_task_metadata
from dcp.server import worker
from dcp.pipeline import merge
from test_rework_arbitration_ui import _init_git_repo_with_catalog, _make_app


@pytest.fixture
def app(tmp_path):
    return _make_app(tmp_path)


def request(app, method, suffix, payload=None, prefix="/v1"):
    return app.dispatch(
        method, f"{prefix}/projects/demo/{suffix}",
        headers={"content-type": "application/json"},
        raw_body=json.dumps(payload or {}).encode(),
    )


@pytest.mark.parametrize("fields", [
    {"unknown": 1}, {"priority": True}, {"priority": "1"}, {"priority": 10001},
    {"max_auto_retries": False}, {"max_auto_retries": -1}, {"depends_on": "A"},
    {"owned_paths": "some path"}, {"acceptance": {}}, {"acceptance": [1]},
    {"task_id": "T-01"}, {"task_id": "PIPE-01"},
])
def test_add_rejects_invalid_input_atomically(app, fields):
    assert request(app, "POST", "tasks", {"title": "test", **fields}).status == 400
    assert app.tasks.list_tasks("demo") == []


def test_explicit_large_id_preserves_auto_sequence(app):
    number = MAX_EXPLICIT_SEQ_JUMP + 10
    app.tasks.add_task("demo", TaskSpec(f"PIPE-{number}", "Imported"))
    assert app.tasks.add_task("demo", TaskSpec("", "Next")).task_id == "T-1"


def test_incremental_labels_category_warning_and_cas(app):
    task = request(app, "POST", "tasks", {"title": "Labels", "labels": ["domain:core", "keep"]}).body["task"]
    path = "tasks/" + task["task_id"]
    changed = request(app, "PATCH", path, {"add_labels": ["domain:pipeline", "keep"], "remove_labels": ["domain:core"]})
    assert changed.status == 200
    assert changed.body["task"]["context"]["labels"] == ["keep", "domain:pipeline"]
    assert task["task_id"] in changed.body["warnings"][0]
    assert "auto-rename" in changed.body["warnings"][0]
    for fields in ({"labels": [], "add_labels": []}, {"add_labels": ["x"], "remove_labels": ["x"]},
                   {"remove_labels": "keep"}):
        assert request(app, "PATCH", path, fields).status == 400
    assert request(app, "PATCH", path, {"description": "v1", "expected_description_cas_sha256": None}).status == 200
    assert request(app, "PATCH", path, {"description": "stale", "expected_description_cas_sha256": None}).status == 409


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
def test_cancel_releases_leases_and_requires_matching_token(app, prefix):
    app.tasks.add_task("demo", TaskSpec("A", "Active", owned_paths=("src",)))
    claimed = app.tasks.claim_task("demo", "A", owner_thread="owner", harness="human")
    path = "tasks/A/cancel"
    assert request(app, "POST", path, {"claim_token": "old"}, prefix).status == 409
    assert app.tasks.active_leases("demo")
    res = request(app, "POST", path, {"claim_token": claimed.claim_token, "reason": "obsolete"}, prefix)
    assert res.status == 200, res.body
    assert res.body["task"]["state"] == "cancelled"
    assert app.tasks.active_leases("demo") == []
    assert app.db.list_audit("demo", action="task.cancel")[0]["reason"] == "obsolete"
    assert request(app, "POST", path).status == 409
    assert request(app, "PATCH", "tasks/A", {"priority": 1}).status == 409
    with pytest.raises(ConflictError):
        app.tasks.record_failure("demo", "A", reason="late failure")


def test_unclaimed_paths_block_stale_token_requeue_cleanup(app):
    board = app.tasks
    board.add_task("demo", TaskSpec("A", "Active", owned_paths=("dir",)))
    board.claim_task("demo", "A", owner_thread="w", harness="human")
    board.add_task("demo", TaskSpec("B", "Queued"))
    assert request(app, "PATCH", "tasks/B", {"owned_paths": ["dir/file"]}).status == 200
    with pytest.raises(ConflictError):
        board.claim_task("demo", "B", owner_thread="other", harness="human")
    assert request(app, "POST", "tasks/B/block", {"reason": "wait", "claim_token": "old"}).status == 409
    board.record_failure("demo", "B", reason="test")
    keys = ("decision_questions", "human_signoff_pending", "locked_rework_findings", "rework_arbitration_meta")
    board.update_task_context("demo", "B", dict.fromkeys(keys, ["stale"]))
    for key in ("reset_failures", "force_code_rework"):
        assert request(app, "POST", "tasks/B/requeue", {key: "false"}, "/ui/api").status == 400
    result = request(app, "POST", "tasks/B/requeue", {"reset_failures": False, "force_code_rework": True}, "/ui/api")
    assert result.status == 200
    assert result.body["task"]["failure_count"] == 1
    assert "context" not in result.body["task"]
    assert not set(keys).intersection(board.get("demo", "B").context)


@pytest.mark.parametrize("fence", ["delivery_fence", "merged_pending_settlement"])
def test_fenced_lifecycle(app, fence):
    board = app.tasks
    board.add_task("demo", TaskSpec("A", "Delivering", context={fence: {"operation_id": "op", "expires_at": 9999999999}}))
    for method, kwargs in [
        (board.cancel_task, {}), (board.requeue_task, {}), (board.complete_task, {}),
        (board.block_task, {"reason": "wait"}), (board.record_failure, {"reason": "late"}),
        (board.mark_awaiting_acceptance, {}), (board.complete_task, {"operation_id": "other"}),
    ]:
        with pytest.raises(ConflictError, match=fence):
            method("demo", "A", **kwargs)
    with pytest.raises(ConflictError, match=fence):
        board.rekey_local_task("demo", "A", "T-12")
    assert board.complete_task("demo", "A", operation_id="op")[0].state == "done"


@pytest.mark.parametrize("flag", ["--depends-on", "--paths", "--ac"])
def test_bare_update_flags_rejected(flag):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["task", "update", "--id", "A", flag])


def test_cli_payloads():
    client = Mock(is_local=False)
    client.request.return_value = {}
    def invoke(arguments):
        args = build_parser().parse_args(["task", *arguments])
        _dispatch_task_command("demo", args, client)
        return client.request.call_args.args

    lists = ["--depends-on", "A,B，C", "--paths", "dir with space，b,c", "--ac", "one, criterion"]
    fields = {"depends_on": ["A", "B", "C"], "owned_paths": ["dir with space", "b", "c"], "acceptance": ["one, criterion"]}
    assert invoke(["add", "--title", "New", *lists])[2] == {"title": "New", "priority": 100, **fields}
    assert invoke(["update", "--id", "T", *lists, "--add-label", "x，y", "--remove-label", "z",
                   "--description", "body", "--expected-description-cas-sha256", "abc"])[2] == {
        **fields, "add_labels": ["x", "y"], "remove_labels": ["z"], "description": "body",
        "expected_description_cas_sha256": "abc",
    }
    assert invoke(["sync-github", "--label", "a，b,c"])[2]["labels"] == ["a", "b", "c"]
    assert invoke(["cancel", "--id", "A", "--reason", "gone", "--claim-token", "ct"]) == (
        "POST", "/v1/projects/demo/tasks/A/cancel", {"reason": "gone", "claim_token": "ct"}
    )


def github_project(tmp_path, enabled=True, *, auto_close=False, config=None):
    app = ControlPlaneApp(StateDB(tmp_path / "github.sqlite3"))
    app.projects.register(ProjectSpec(
        project_id="demo", provider="github", host="github.com", repository_id="demo",
        repository_slug="org/demo", default_branch="main", adapter="generic.v1",
        config={"github_sync": {"enabled": enabled, "auto_close_on_complete": auto_close},
                "task_display_prefixes": [{"label": "cat", "prefix": "CAT"}], **(config or {})},
    ))
    return app


def test_pure_local_mirror_and_description_roundtrip(tmp_path, monkeypatch):
    app = github_project(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "Task", description="Initial prose"))
    remote = {"body": "", "comments": []}
    def create(spec, *, title, body, labels):
        remote["body"] = body
        return {"number": 31, "html_url": "https://example.test/issues/31", "body": body}
    def read(spec, num):
        return GitHubIssue(number=num, title="Task", state="open", body=remote["body"],
                           labels=(), assignees=(), html_url="")
    def update(spec, num, *, body, **other):
        remote["body"] = body
        return {"number": num, "body": body}
    def comment(spec, num, body):
        assert app.tasks.get("demo", "A").context["local_edit_drift"] is None
        remote["comments"].append(body)
        raise UnavailableError("comment unavailable")
    monkeypatch.setattr(app.github, "list_issues_snapshot", Mock(return_value=None))
    monkeypatch.setattr(app.github, "create_issue", create)
    monkeypatch.setattr(app.github, "get_issue", read)
    monkeypatch.setattr(app.github, "update_issue", update)
    monkeypatch.setattr(app.github, "comment_issue", comment)
    created = request(app, "PATCH", "tasks/A", {"sync_github": True})
    assert created.body["github_sync"]["issue_number"] == 31
    remote["body"] += "\n\n## Fix acceptance criteria\n- [ ] First check"
    assert parse_issue_task_metadata(read(None, 31))["acceptance"] == ("[ ] First check",)
    result = request(app, "PATCH", "tasks/A", {"description": "New prose\nnext line", "sync_github": True})
    assert result.body["github_sync"]["synced"]
    assert "comment_warning" in result.body["github_sync"]
    assert "New prose\nnext line" in remote["body"] and "Initial prose" not in remote["body"]
    assert "## Fix acceptance criteria" in remote["body"]
    assert "<!-- dcp-task:demo:A -->" in remote["body"]
    request(app, "PATCH", "tasks/A", {"acceptance": ["[x] Replacement"], "sync_github": True})
    assert parse_issue_task_metadata(read(None, 31))["acceptance"] == ("[x] Replacement",)
    request(app, "PATCH", "tasks/A", {"sync_github": True})
    assert len(remote["comments"]) == 2
    assert all("<!-- dcp-update:demo:A:rev-" in body for body in remote["comments"])


def test_disabled_github_sync_and_goal_refresh(tmp_path, monkeypatch):
    app = github_project(tmp_path, enabled=False)
    refresh = Mock()
    monkeypatch.setattr(app, "_refresh_goal_alignment_best_effort", refresh)
    monkeypatch.setattr("dcp.server.services.task_workflow.refresh_goal_alignment_best_effort", refresh)
    add = request(app, "POST", "tasks", {"task_id": "A", "title": "Local", "sync_github": True})
    edit = request(app, "PATCH", "tasks/A", {"add_labels": ["x"], "sync_github": True})
    done = request(app, "POST", "tasks/A/complete", {"sync_github": True})
    for res in (add, edit, done):
        assert res.body["github_sync"]["reason"] == "github_sync_disabled"
    assert request(app, "POST", "tasks/A/requeue").status == 200
    assert request(app, "POST", "tasks/A/cancel").status == 200
    assert refresh.call_count == 5


def test_award_failure_preserves_rework_and_creates_no_followup(tmp_path, monkeypatch):
    bare, sha = _init_git_repo_with_catalog(tmp_path)
    app = _make_app(tmp_path, repo_path=bare, config={"goal_catalog": {"repo_relpath": "docs/acceptance-catalog.json"}})
    tid = "PIPE-10"
    ctx = {"rework_priority": True, "review_feedback": {"summary": "bug"}, "locked_rework_findings": ["bug"]}
    app.tasks.add_task("demo", TaskSpec(tid, "Main", labels=("post-gate", "domain:pipeline")))
    app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": sha})
    app.tasks.update_task_context("demo", tid, ctx)
    fail = Mock(return_value={"awarded": False, "reason": "git failure"})
    monkeypatch.setattr("dcp.server.services.reviewed_task.award_catalog_nodes_commit", fail)
    snap = {"commit_sha": sha, "description_cas_sha256": None, "issue_body_cas_sha256": None,
            "acceptance_sha256": sha256_json([]), "node_ids": ["G1-01"]}
    resp = request(app, "POST", "acceptance/apply-verdicts", {
        "reviewed_snapshots": {tid: snap}, "merged": {"results": {tid: {"verdict": "pass"}}},
    })
    assert resp.body["summary"]["settlements"][tid]["action"] == "award_failed"
    assert ctx.items() <= app.tasks.get("demo", tid).context.items()
    monkeypatch.setattr("dcp.server.services.task_decisions.award_catalog_nodes_commit", fail)
    path = f"tasks/{tid}/decision"
    payload = {"action": "accept_and_split_followup", "custom_note": "fix edge case"}
    assert request(app, "POST", path, payload).status == 409
    assert [task.task_id for task in app.tasks.list_tasks("demo")] == [tid]
    fail.return_value = {"awarded": False, "reason": "already_accepted"}
    result = request(app, "POST", path, payload)
    assert "post-gate" in result.body["followup_task"]["context"]["labels"]


def test_award_uses_worker_lock_and_reports_git_error(tmp_path, monkeypatch):
    app = _make_app(tmp_path, repo_path=tmp_path, config={"goal_catalog": {"repo_relpath": "catalog.json"}})
    assert worker._branch_merge_lock is merge.branch_merge_lock
    entered = []
    @contextmanager
    def lock(pid, branch, repo_path):
        entered.append((pid, branch, repo_path))
        yield
    monkeypatch.setattr(merge, "branch_merge_lock", lock)
    result = award_catalog_nodes_commit(app.projects.get("demo").spec, node_ids=["x"], evidence="checked")
    assert entered == [("demo", "main", str(tmp_path))]
    assert not result["awarded"] and result["reason"].startswith("git_commit_or_push_failed")


def test_proposal_inheritance_and_truncation(tmp_path):
    app = _make_app(
        tmp_path,
        config={
            "task_display_prefixes": [
                {"label": "domain:pipeline", "prefix": "PIPE", "description": "Pipeline tasks"},
                {"label": "domain:core", "prefix": "CORE", "description": "Core tasks"},
                {"label": "layer:data", "prefix": "DATA", "description": "Data tasks"},
            ],
        },
    )
    app.tasks.add_task("demo", TaskSpec("A", "First", labels=("domain:core", "layer:data", "ignore")))
    app.tasks.add_task("demo", TaskSpec("B", "Second", labels=("domain:pipeline",)))
    title = ("whole " * 49) + "indivisible"
    proposals = [
        {"title": title, "detail": "A complete sentence. " + "longword " * 35, "severity": "P1", "source_task_id": "A"},
        {"title": "Batch proposal", "severity": "P0"},
    ]
    ids = app._auto_enqueue_acceptance_proposals("demo", proposals[:1], reviewed_ids=("A",), now=1)
    ids += app._auto_enqueue_acceptance_proposals("demo", proposals[1:], reviewed_ids=("B",), now=1)
    first, second = [app.tasks.get("demo", tid) for tid in ids]
    assert first.title == ("whole " * 49).strip()
    assert first.acceptance == ("A complete sentence.",)
    assert first.context["labels"] == ["review:out-of-scope", "domain:core", "layer:data"]
    assert second.context["labels"] == ["review:out-of-scope", "domain:pipeline"]


def test_dashboard_edit_cancel_and_submission_guards(tmp_path):
    app = github_project(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "Local"))
    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert html.count('min="0" max="10000"') == 2
    for node in ("dlg-cancel-task", "cancel-task-error", "edit-task-category-hint"):
        assert f'id="{node}"' in html
    assert 'id="form-edit-task" data-github-provider="1"' in html
    def details():
        return request(app, "GET", "tasks/A/detail", prefix="/ui/api").body["html"]
    assert "js-quick-cancel" in details()
    app.tasks.cancel_task("demo", "A")
    assert "js-quick-cancel" not in details()
    js = app.dispatch("GET", "/ui/assets/app.js").raw_bytes.decode()
    for token in (r'/[,\s，]+/', r'.split(/\r?\n/)', r'.replace(/\r\n/g, "\n")',
                  'lockSubmission(card, "button")', 'lockSubmission(document.body, ".js-trigger-sync")',
                  'lockSubmission(formEdit)', 'lockSubmission(formNew)', 'lockSubmission(form)',
                  '.js-quick-complete', 'res.github_sync.error || res.github_sync.reason',
                  '同时创建并关联 GitHub Issue', '重试补建并关联 GitHub Issue', '同步回写 GitHub Issue #'):
        assert token in js


@pytest.mark.parametrize("padding", ["", "x" * 4096], ids=["inline", "cas"])
def test_rekey_updates_review_snapshots_project_config_and_dependencies(tmp_path, padding):
    app = _make_app(tmp_path, config={
        "milestone_views": [{"id": "m1", "anchor_tasks": ["T-1"]}],
        "review": {"post_land": {"manual_acceptance_tasks": ["T-1"]}},
    })
    app.tasks.add_task("demo", TaskSpec("T-1", "Source"))
    app.tasks.add_task("demo", TaskSpec("T-2", "Dependent", depends_on=("T-1",)))
    ns = ("demo", "acceptance_review", "in_progress")
    app.db.kv_cas_put(*ns, {"task_ids": ["T-1"], "reviewed_snapshots": {"T-1": {"ref": padding}}})
    app.tasks.rekey_local_task("demo", "T-1", "CORE-1")
    version, value = app.db.kv_get(*ns)
    assert version == 2
    assert value == {"task_ids": ["CORE-1"], "reviewed_snapshots": {"CORE-1": {"ref": padding}}}
    cfg = app.projects.get("demo").spec.config
    assert cfg["milestone_views"][0]["anchor_tasks"] == ["CORE-1"]
    assert cfg["review"]["post_land"]["manual_acceptance_tasks"] == ["CORE-1"]
    assert app.tasks.get("demo", "T-2").depends_on == ("CORE-1",)


@pytest.mark.parametrize("action", ["approve_accept", "accept_and_split_followup"])
@pytest.mark.parametrize("auto_close", [True, False])
def test_operator_acceptance_uses_project_close_policy(tmp_path, monkeypatch, action, auto_close):
    bare, sha = _init_git_repo_with_catalog(tmp_path)
    app = github_project(tmp_path, auto_close=auto_close, config={
        "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
        "goal_catalog": {"repo_relpath": "docs/acceptance-catalog.json"},
    })
    tid = "PIPE-10"
    app.tasks.add_task("demo", TaskSpec(tid, "Main", context={"issue_number": 3}))
    app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": sha})
    app.tasks.escalate_task("demo", tid, reason="decision needed", signoff_pending={
        "node_ids": ["G1-01"], "commit_sha": sha, "acceptance_sha256": sha256_json([]),
        "issue_body_cas_sha256": None, "description_cas_sha256": None,
    })
    sync = Mock(return_value={"synced": True})
    monkeypatch.setattr("dcp.server.services.task_decisions.sync_task_completion_best_effort", sync)
    res = request(app, "POST", f"tasks/{tid}/decision", {"action": action})
    assert res.status == 200, res.body
    assert res.body["task"]["state"] == "done"
    assert sync.call_count == int(auto_close)


def test_refresh_failure_does_not_undo_local_edit(app, monkeypatch):
    reconcile = Mock(side_effect=OSError("catalog offline"))
    monkeypatch.setattr("dcp.server.services.task_workflow.reconcile_goal_alignment", reconcile)
    result = request(app, "POST", "tasks", {"title": "task"})
    tid = result.body["task"]["task_id"]
    assert request(app, "PATCH", f"tasks/{tid}", {"labels": ["label"]}).status == 200
    assert app.tasks.get("demo", tid).context["labels"] == ["label"]
    assert reconcile.call_count == 2


@pytest.fixture
def worker_auth(monkeypatch):
    from dcp.core import Authenticator

    monkeypatch.setenv("DCP_TEST_WORKER", "worker-test-token")
    return Authenticator.from_dict({"principals": [{
        "token_env": "DCP_TEST_WORKER", "name": "worker",
        "projects": ["demo"], "scopes": ["tasks:write"],
    }]})


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
def test_browser_mutations_require_json_and_same_local_host(app, prefix):
    path = f"{prefix}/projects/demo/tasks"
    headers = {"host": "localhost:8080", "content-type": "application/json"}
    for overrides, client in [
        ({"content-type": "text/plain"}, None),
        ({"origin": "http://localhost:9090"}, None),
        ({"origin": "http://localhost:8080", "referer": "https://elsewhere.test"}, "127.0.0.1"),
        ({"host": "example.test", "origin": "https://example.test"}, "127.0.0.1"),
    ]:
        assert app.dispatch("POST", path, headers={**headers, **overrides}, client_host=client).status == 403
    assert app.dispatch("POST", path, client_host="127.0.0.1").status == 403
    assert app.dispatch("POST", path, headers={**headers, "origin": "http://localhost:8080"},
                        raw_body=b'{"title":"local"}', client_host="127.0.0.1").status == 201


@pytest.mark.parametrize("header", ["origin", "referer"])
def test_remote_bearer_ui_checks_same_host(tmp_path, worker_auth, header):
    app = _make_app(tmp_path, auth=worker_auth)
    path = "/ui/api/projects/demo/tasks"
    headers = {"authorization": "Bearer worker-test-token", "host": "dcp.example",
               "content-type": "application/json", header: "https://dcp.example"}
    assert app.dispatch("POST", path, headers=headers, raw_body=b'{"title":"remote"}').status == 201
    assert app.dispatch("POST", path, headers={**headers, header: "https://other.example"}).status == 403


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
@pytest.mark.parametrize("config", [{"review": {"post_land": {"review_scope": "all"}}},
                                     {"review": {"signoff": {"default_requires_acceptance": True}}}])
def test_worker_cannot_complete_reviewed_task_twice(tmp_path, worker_auth, prefix, config):
    app = _make_app(tmp_path, auth=worker_auth, config=config)
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    path = f"{prefix}/projects/demo/tasks/T/complete"
    headers = {"authorization": "Bearer worker-test-token"}
    first = app.dispatch("POST", path, headers=headers, raw_body=b"{}")
    assert first.body["task"]["state"] == "awaiting_acceptance"
    assert app.dispatch("POST", path, headers=headers, raw_body=b"{}").status == 403
    app.tasks.escalate_task("demo", "T", reason="needs operator")
    assert app.dispatch("POST", path, headers=headers, raw_body=b"{}").status == 403


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
def test_decision_executes_action_resolved_at_authorization(app, monkeypatch, prefix):
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    app.tasks.escalate_task("demo", "T", reason="choose")
    resolve = Mock(side_effect=["requeue", "approve_accept"])
    monkeypatch.setattr(app, "_resolve_decision_action", resolve)
    result = request(app, "POST", "tasks/T/decision", {}, prefix=prefix)
    assert result.status == 200 and result.body["task"]["state"] == "ready"
    resolve.assert_called_once()


def test_missing_required_catalog_blocks_completion(tmp_path):
    app = _make_app(tmp_path, config={"goal_catalog": {"require_explicit_catalog_accept": True}})
    app.tasks.add_task("demo", TaskSpec("T", "Review"))
    path = "tasks/T/complete"
    blocked = request(app, "POST", path)
    assert blocked.status == 400 and "goal_catalog" in blocked.body["message"]
    assert app.tasks.get("demo", "T").state == "ready"
    assert request(app, "POST", path, {"bypass_acceptance": True}).body["task"]["state"] == "done"


@pytest.mark.parametrize("policy", [
    {"review": {"post_land": {"review_scope": "all"}}},
    {"goal_catalog": {"inline": {"groups": []}}},
    {"review": {"signoff": {"default_requires_acceptance": True}}},
])
def test_post_merge_exception_recovers_into_acceptance(tmp_path, monkeypatch, policy):
    from test_land_fencing import _init_bare_and_work, _make_project, _push_branch_commit

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "feature", {"code.py": "x = 1\n"}, "change")
    app = ControlPlaneApp(StateDB(tmp_path / "land.sqlite3"))
    spec = _make_project(bare)
    spec.config.update(policy)
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Review", owned_paths=("code.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="w", harness="codex")
    land = request(app, "POST", "land", {"commit_sha": head, "task_id": "T",
                   "claim_token": claim.claim_token, "skip_ci_reason": "verified"})
    assert land.status == 202
    failed_check = "evaluate_task_acceptance_rule" if "signoff" in policy.get("review", {}) else "load_project_goal_catalog"
    monkeypatch.setattr(worker, failed_check, Mock(side_effect=RuntimeError("read failure")))
    assert worker.WorkerPool(app).run_once("settlement", run_maintenance=False)
    op = app.ops.get("demo", land.body["operation"]["operation_id"])
    assert op.state == "uncertain"
    assert app.tasks.get("demo", "T").context["merged_pending_settlement"]["target_state"] == "awaiting_acceptance"
    assert app.tasks.settle_pending_merged_task("demo", "T", operation_id=op.operation_id)["state"] == "awaiting_acceptance"


def apply_passes(app, tids, snapshots):
    payload = {"auto_award": True, "task_ids": tids, "reviewed_snapshots": snapshots,
               "reviewer_runs": [{"ok": True, "profile": {"id": "reviewer", "model": "m", "cli": "agy"},
                                  "payload": {"results": [{"task_id": tid, "verdict": "pass", "summary": "ok"}
                                                           for tid in tids]}}]}
    resp = request(app, "POST", "acceptance/apply-verdicts", payload, prefix="/v1")
    assert resp.status == 200, resp.body
    return resp.body["summary"]["settlements"]


def catalog_app(tmp_path, nodes, tids):
    from test_batch1_p0_hardening import _init_catalog_repo

    bare, _, head = _init_catalog_repo(tmp_path, {"groups": [{"id": "group", "nodes": nodes}]})
    app = _make_app(tmp_path, repo_path=bare, config={"goal_catalog": {"repo_relpath": "docs/catalog.json"}})
    for tid in tids:
        app.tasks.add_task("demo", TaskSpec(tid, tid))
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": head})
    return app


@pytest.mark.parametrize("drift", ["commit", "missing", "binding", "history"])
def test_sibling_pass_requires_current_snapshot_covering_node(tmp_path, drift):
    tids = ["A", "B"]
    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, "tasks": tids}], tids)
    snaps = app._capture_review_snapshots("demo", tids)
    if drift == "history":
        assert apply_passes(app, ["B"], {"B": snaps["B"]})["B"]["action"] == "passed_waiting_sibling_tasks"
        app.tasks.update_task_context("demo", "B", {"completion_summary": {"commit_sha": "new-head"}})
        tids = ["A"]
    elif drift == "commit":
        snaps["B"]["commit_sha"] = "old-head"
    elif drift == "binding":
        snaps["B"]["node_ids"] = []
    else:
        del snaps["B"]
    result = apply_passes(app, tids, snaps)
    assert result["A"]["waiting_siblings"] == {"N": ["B"]}
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"


@pytest.mark.parametrize("bindings,key", [({"tasks": ["A", "missing"]}, "missing"),
                                           ({"tasks": ["A"], "issues": [19]}, "gh-19")])
def test_unimported_sibling_blocks_auto_award(tmp_path, bindings, key):
    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, **bindings}], ["A"])
    result = apply_passes(app, ["A"], app._capture_review_snapshots("demo", ["A"]))
    assert result["A"]["waiting_siblings"] == {"N": [key]}


def test_award_prefers_node_id_over_colliding_display_code(tmp_path):
    from dcp.pipeline.goal_catalog import load_project_goal_catalog

    app = catalog_app(tmp_path, [{"id": "X", "code": "display", "tasks": ["A"], "weight": 2},
                                 {"id": "Y", "code": "X", "tasks": ["other"], "weight": 3}], ["A"])
    result = apply_passes(app, ["A"], app._capture_review_snapshots("demo", ["A"]))
    assert result["A"]["action"] == "accepted"
    nodes = load_project_goal_catalog(app.projects.get("demo").spec).all_nodes()
    assert {n.node_id: n.earned for n in nodes} == {"X": 2, "Y": 0}


@pytest.mark.parametrize("config", [{"review": {"post_land": {"manual_acceptance_tasks": ["A"]}}},
                                     {"review": {"signoff": {"human_signoff_labels": ["review:manual"]}}}])
def test_pass_without_catalog_respects_task_signoff(tmp_path, config):
    app = _make_app(tmp_path, config=config)
    app.tasks.add_task("demo", TaskSpec("A", "Review", labels=("review:manual",)))
    app.tasks.mark_awaiting_acceptance("demo", "A")
    result = apply_passes(app, ["A"], app._capture_review_snapshots("demo", ["A"]))
    assert result["A"]["action"] == "awaiting_human_signoff"
    assert app.tasks.get("demo", "A").state == "escalated"
    approved = request(app, "POST", "tasks/A/decision", {"action": "approve_accept"})
    assert approved.status == 200
    assert approved.body["task"]["state"] == "done"


def test_external_update_keeps_overlapping_unclaimed_paths_and_deduplicates(app):
    board = app.tasks
    spec = TaskSpec("A", "Holder", owned_paths=("src/a", "./src/a"))
    holder, _ = board.upsert_external_task("demo", spec)
    assert holder.owned_paths == ("src/a",)
    board.claim_task("demo", "A", owner_thread="w", harness="codex")
    board.upsert_external_task("demo", TaskSpec("B", "Overlap"))
    rec, _ = board.upsert_external_task("demo", TaskSpec("B", "Overlap", owned_paths=("./src/a", "src/a")))
    assert rec.owned_paths == ("src/a",)
    assert not board.next_ready_tasks("demo")
    with pytest.raises(ConflictError):
        board.claim_task("demo", "B", owner_thread="other", harness="codex")


def test_complete_can_opt_out_of_auto_close(tmp_path, monkeypatch):
    app = github_project(tmp_path, auto_close=True)
    sync = Mock(return_value={"synced": True})
    monkeypatch.setattr("dcp.server.services.task_workflow.sync_task_completion_best_effort", sync)
    for tid in ["gh-1", "gh-2"]:
        app.tasks.add_task("demo", TaskSpec(tid, "Close"))
    opted_out = request(app, "POST", "tasks/gh-1/complete", {"sync_github": False})
    assert opted_out.body["task"]["state"] == "done"
    assert not opted_out.body["task"]["context"].get("github_pending_close")
    sync.assert_not_called()
    assert request(app, "POST", "tasks/gh-2/complete").status == 200
    sync.assert_called_once()


def test_cli_quotes_path_segments():
    from dcp.cli.main import _dispatch_command

    client = Mock(is_local=False)
    client.request.return_value = {}
    for argv, path in [
        (["task", "show", "--id", "T# ?"], "tasks/T%23%20%3F"),
        (["schedule", "delete", "--id", "A/B%"], "schedules/A%2FB%25"),
    ]:
        args = build_parser().parse_args([*argv, "--project", "p/q"])
        _dispatch_command(args, client)
        assert client.request.call_args.args[1] == "/v1/projects/p%2Fq/" + path


@pytest.mark.parametrize("label,non_gate", [("optional-validation", True), ("scope:optional-validation", True),
                                             ("scope:non-optional-validation", False)])
def test_only_exact_optional_validation_labels_are_non_gate(label, non_gate):
    from dcp.server.ui.scorecard import _has_non_gate_label

    assert _has_non_gate_label({"context": {"labels": [label]}}) is non_gate


def test_local_webhook_uses_hmac_authentication(app):
    import hashlib
    import hmac

    app.webhook_secrets["demo"] = "hook-test"
    headers = {"origin": "https://github.example", "content-type": "text/plain"}
    path = "/v1/projects/demo/webhooks/github"
    assert app.dispatch("POST", path, headers=headers, raw_body=b"{}", client_host="127.0.0.1").status == 401
    mac = hmac.new(b"hook-test", b"{}", hashlib.sha256).hexdigest()
    headers["x-hub-signature-256"] = "sha256=" + mac
    result = app.dispatch("POST", path, headers=headers, raw_body=b"{}", client_host="127.0.0.1")
    assert result.status == 202
