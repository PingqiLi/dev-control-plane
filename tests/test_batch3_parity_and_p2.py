"""UI-30 regressions across the CLI, board, GitHub sync worker, and rendered dashboard."""

import io
import json
import time
from dataclasses import replace
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from dcp.cli.client import _LocalAppClient, _resolve_remote_client
from dcp.cli.main import _dispatch_command, build_parser, main
from dcp.core import Authenticator, ControlPlaneError, TaskSpec, ValidationError
from dcp.core.tasks.models import SERVER_RESERVED_CONTEXT_KEYS
from dcp.pipeline.goal_catalog import compute_goal_alignment, parse_goal_catalog
from dcp.pipeline.issue_sync import pending_issue_create_due
from dcp.plugins import default_registry
from dcp.providers.github import GitHubIssuesPageResult
from dcp.server.http import parse_query
from dcp.server.ui import UI_JS
from dcp.server.ui.delivery import render_status_and_review_panel
from dcp.server.ui.scorecard import _scorecard_node
from dcp.server.worker import WorkerPool, _record_recent_commit_on_tasks
from test_rework_arbitration_ui import _make_app


@pytest.fixture
def app(tmp_path):
    return _make_app(tmp_path)


def request(app, method, path, body, **kwargs):
    return app.dispatch(method, path, raw_body=json.dumps(body).encode(), **kwargs)


def test_project_profile_remote_transport(app, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    profile = tmp_path / ".config/dcp/client.toml"
    profile.parent.mkdir(parents=True)
    profile.write_text('origin = "https://board.example"')
    paths = []

    def transport(req, *, timeout):
        parts = urlsplit(req.full_url)
        assert parts.hostname == "board.example"
        paths.append((req.method, parts.path))
        resp = app.dispatch(req.method, parts.path, raw_body=req.data or b"", query=parse_query(parts.query))
        assert resp.status < 400, resp.body
        return io.BytesIO(json.dumps(resp.body).encode())

    monkeypatch.setattr("urllib.request.urlopen", transport)
    spec = dict(app.projects.get("demo").spec.to_dict(), project_id="remote", repository_id="second")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(spec))
    for argv in (["register", str(manifest)], ["list"], ["show", "remote"], ["pause", "remote"], ["resume", "remote"]):
        assert main(["project", *argv]) == 0
    manifest.write_text(json.dumps(dict(spec, default_branch="release")))
    assert main(["project", "update", str(manifest)]) == 0
    assert app.projects.get("remote").spec.default_branch == "release"
    assert paths[-1] == ("PATCH", "/v1/projects/remote")
    assert len(paths) == 7
    assert main(["--db", str(tmp_path / "offline.sqlite3"), "project", "list"]) == 0
    assert len(paths) == 7


def test_project_patch_scope_identity_and_adapter(app):
    app.auth = Authenticator.from_dict({"principals": [
        {"name": role, "scopes": [scope], "projects": ["demo"], "token_env": role.upper()}
        for role, scope in [("reader", "projects:read"), ("writer", "projects:write")]
    ]}, environ={"READER": "r" * 20, "WRITER": "w" * 20})
    path = "/v1/projects/demo"
    spec = app.projects.get("demo").spec.to_dict()
    def patch(token, **updates):
        return request(app, "PATCH", path, {**spec, **updates}, headers={"Authorization": f"Bearer {token * 20}"})
    assert patch("r").status == 403
    assert patch("w", project_id="elsewhere").status == 400
    assert patch("w", adapter="missing").status >= 400
    assert patch("w", default_branch="release").body["project"]["default_branch"] == "release"


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("contents", [None, "[broken", 'token_env = "TOKEN"', 'origin = "missing-scheme"'])
def test_explicit_bad_profile_never_selects_local(tmp_path, monkeypatch, contents, flag):
    path = tmp_path / "client.toml"
    if contents is not None:
        path.write_text(contents)
    args = ["--config", str(path)] if flag else []
    if not flag:
        monkeypatch.setenv("DCP_CONFIG", str(path))
    parsed = build_parser().parse_args([*args, "project", "list"])
    with pytest.raises(ControlPlaneError, match="client.toml"):
        _resolve_remote_client(parsed)


def test_decision_and_reconcile_cli(tmp_path):
    answers = [{"question_id": "one", "selected": ["retry"]}]
    file = tmp_path / "answers.json"
    file.write_text(json.dumps(answers))
    client = Mock()
    client.request.return_value = {}
    parser = build_parser()
    args = parser.parse_args(["task", "decision", "--project", "demo", "--id", "A", "--action", "requeue",
                              "--note", "retry", "--answers-json", "@" + str(file)])
    assert _dispatch_command(args, client) == 0
    client.request.assert_called_with("POST", "/v1/projects/demo/tasks/A/decision",
                                      {"answers": answers, "action": "requeue", "note": "retry"})
    args = parser.parse_args(["acceptance", "reconcile", "--project", "demo", "--auto-calibrate-premature-done"])
    assert _dispatch_command(args, client) == 0
    client.request.assert_called_with("POST", "/v1/projects/demo/goal-catalog/reconcile",
                                      {"auto_calibrate_premature_done": True})


def test_runtime_context_owned_by_server(app):
    expected = set("""
        delivery_fence merged_pending_settlement completion_summary decision_questions human_decisions human_notes
        github_sync_generation github_updated_at last_push_github_updated_at synced_at review_reject_count
        locked_rework_findings rework_arbitration_meta acceptance_infra_backoff awaiting_acceptance_since
        last_settled_operation_id last_owner_thread last_owner_harness recent_commits cancel_reason cancelled_at cancelled_by
    """.split())
    assert expected <= SERVER_RESERVED_CONTEXT_KEYS
    for key in expected:
        response = request(app, "POST", "/v1/projects/demo/tasks", {"title": "bad", "context": {key: True}})
        assert response.status == 400
        assert key in response.body["message"]


def test_dependency_resolution_and_missing_warnings(app):
    api = _LocalAppClient(app)
    path = "/v1/projects/demo/tasks"
    app.tasks.add_task("demo", TaskSpec("gh-9", "Upstream"))
    app.tasks.add_task("demo", TaskSpec("UI-12", "Renamed", context={"legacy_task_ids": ["old"]}))
    for method, url, payload in [
        ("POST", path, {"title": "consumer", "task_id": "work", "depends_on": ["#9", "old", "UI-12", "later"]}),
        ("PATCH", path + "/work", {"depends_on": ["gh-9", "old", "later"]}),
    ]:
        res = api.request(method, url, payload)
        assert res["task"]["depends_on"] == ["gh-9", "UI-12", "later"]
        assert res["warnings"] == ["depends_on target does not exist: later"]
    assert request(app, "PATCH", path + "/UI-12", {"depends_on": ["old"]}).status == 400


def test_description_cas_repair_and_type_validation(app):
    board = app.tasks
    rec = board.add_task("demo", TaskSpec("A", "Repair", description="the source"))
    sha = rec.context["description_cas_sha256"]
    with app.db.write() as conn:
        conn.execute("DELETE FROM cas_pins WHERE owner_id = 'demo:A:description'")
    assert board.read_task_text("demo", "A", "description")["status"] == "missing_cas"
    board.update_task("demo", "A", description="the source", expected_description_cas_sha256=sha)
    assert board.read_task_text("demo", "A", "description")["text"] == "the source"
    with pytest.raises(ValidationError, match="expected_description"):
        board.update_task("demo", "A", priority=1, expected_description_cas_sha256=123)


def test_numeric_limits_and_multivalue_queries(app):
    board = app.tasks
    board.add_task("demo", TaskSpec("A", "First", labels=("one", "two")))
    board.add_task("demo", TaskSpec("B", "Second", labels=("two",)))
    assert not board.next_ready_tasks("demo", limit=0)
    assert not board.next_ready_tasks("demo", limit=-1)
    path = "/v1/projects/demo/tasks"
    assert [r["task_id"] for r in _LocalAppClient(app).request("GET", path + "?label=one&label=two")["tasks"]] == ["A"]
    assert request(app, "POST", path + "/A/claim", {"owner_thread": None, "harness": "human"}).status == 400
    for value in [0, -1, float("nan"), float("inf"), float("-inf")]:
        with pytest.raises(ValidationError, match="lease_seconds"):
            board.claim_task("demo", "A", owner_thread="owner", harness="human", lease_seconds=value)
        with pytest.raises(ValidationError, match="lease_seconds"):
            board.heartbeat_task("demo", "A", claim_token="token", lease_seconds=value)
    for value in [True, False, "nan", "inf", "-inf"]:
        for key in ("defer_seconds", "defer_until"):
            assert request(app, "POST", path + "/A/block", {"reason": "wait", key: value}).status == 400
    assert board.get("demo", "A").state == "ready"


def test_lifecycle_audits_authenticated_actor(app):
    app.auth = Authenticator.from_dict({"principals": [
        {"name": "editor", "scopes": ["tasks:write"], "projects": ["demo"], "token_env": "EDITOR"}
    ]}, environ={"EDITOR": "x" * 20})
    headers = {"Authorization": "Bearer " + "x" * 20}
    for suffix, payload in [("", {"title": "Task", "task_id": "A"}), ("/A/block", {"reason": "wait"}),
                            ("/A/unblock", {}), ("/A/requeue", {}), ("/A/complete", {})]:
        res = request(app, "POST", "/v1/projects/demo/tasks" + suffix, payload, headers=headers)
        assert res.status in (200, 201), res.body
    audits = app.db.list_audit("demo", entity_id="A")
    assert [(a["action"], a["actor"]) for a in reversed(audits)] == [
        ("task." + action, "editor") for action in ("add", "block", "unblock", "requeue", "complete")
    ]


@pytest.mark.parametrize(("config", "path"), [
    ({"merge": {"migration_prefixes": ["alembic/versions/"]}}, "alembic/versions/v.py"),
    ({"verify": {"migration_prefixes": ["db/"]}}, "db/v.py"),
    ({"merge": {"migration_prefixes": ["schema/"]}, "verify": {"migration_prefixes": ["db/"]}}, "schema/v.py"),
])
def test_migration_prefixes_shared_by_merge_and_verify(app, config, path):
    verify = {
        **config.get("verify", {}),
        "strategy": "python_monorepo",
        "governance_dir": "tests/governance",
        "core_governance_tests": ["tests/governance/test_schema.py"],
    }
    spec = replace(app.projects.get("demo").spec, config={**config, "verify": verify})
    plugin = default_registry().get(spec.adapter)
    run = plugin.verify.build_run_spec(spec, aggregate_key="task", commit_sha="a"*40, changed_files=(path,))
    assert f"migration:{path}" in run.reasons
    plan = plugin.merge.plan_merge(spec, aggregate_key="task", head_sha="a"*40, changed_files=(path,),
                                   verification=None, review=SimpleNamespace(status="approved"),
                                   skip_ci_authorized=True)
    assert plan.queue_lock_key == "migration-chain:main"


def test_cancelled_binding_and_semantic_commit_references(app):
    board = app.tasks
    board.add_task("demo", TaskSpec("UI-8", "Work", context={"issue_number": 22}))
    board.add_task("demo", TaskSpec("gh-22", "Mirror"))
    args = dict(commit_sha="a"*40, commit_subject="Part of #22", explicit_task_id=None, principal="owner")
    for _ in range(2):
        assert set(_record_recent_commit_on_tasks(app, "demo", **args)) == {"UI-8", "gh-22"}
    assert len(board.get("demo", "UI-8").context["recent_commits"]) == 1
    catalog = parse_goal_catalog({"groups": [{"id": "G", "nodes": [
        {"id": "cap", "weight": 1, "earned": 0, "tasks": ["UI-8"]}
    ]}]})
    assert not compute_goal_alignment(catalog, board.list_tasks("demo"))["drifts"]
    board.cancel_task("demo", "UI-8")
    assert [d["kind"] for d in compute_goal_alignment(catalog, board.list_tasks("demo"))["drifts"]] == [
        "dangling_unaccepted_item"
    ]


def test_worker_replays_only_due_creates_respecting_quota(app, monkeypatch):
    pid = "mirror"
    app.projects.register(replace(app.projects.get("demo").spec, project_id=pid, provider="github"))
    for tid in ("due", "later", "permanent"):
        app.tasks.add_task(pid, TaskSpec(tid, tid))
        app.tasks.mark_github_create_drift(pid, tid, error="failure", now=time.time() if tid == "later" else 1,
                                           retryable=tid != "permanent")
    assert not pending_issue_create_due(app.tasks.get(pid, "later"), time.time())
    app.github = Mock()
    app.github.list_issues_snapshot.return_value = GitHubIssuesPageResult((), True, False, 1)
    app.github.create_issue.return_value = {"number": 31}
    # Execute the worker's periodic job deterministically.
    monkeypatch.setattr("dcp.server.worker.threading.Thread",
                        lambda *, target, **kwargs: SimpleNamespace(start=target))
    pool = WorkerPool(app)
    app.github.can_background_poll.return_value = False
    pool._maybe_trigger_github_sync(100)
    app.github.create_issue.assert_not_called()
    app.github.can_background_poll.return_value = True
    pool._maybe_trigger_github_sync(200)
    assert app.tasks.get(pid, "due").context["issue_number"] == 31
    pool._maybe_trigger_github_sync(300)
    app.github.create_issue.assert_called_once()
    assert app.github.list_issues_snapshot.call_args.kwargs["state"] == "all"


class Elements(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.tags = []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_render_lazy_search_aliases_dialogs_and_deeplinks(app):
    board = app.tasks
    for n in range(1, 15):
        board.add_task("demo", TaskSpec(f"UI-{n}", f"Work {n}", owned_paths=(f"src/{n}.py",),
                                       context={"legacy_task_ids": [f"old-{n}"]}))
    board.cancel_task("demo", "UI-14")
    markup = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    tags = Elements(markup).tags
    cards = [attrs for tag, attrs in tags if tag == "article" and attrs.get("class") == "task-card"]
    assert len(cards) == 13
    row = next(c for c in cards if c["data-task-id"] == "UI-7")
    assert {"t-7", "old-7", "src/7.py", "p3"} <= set(row["data-search"].split())
    assert {"old-7", "T-7"} <= set(row["data-aliases"].split())
    assert 'id="header-match-count">13<' in markup
    assert "js-trigger-sync" not in markup
    for dlg in ("new-task", "edit-task", "award-node", "block-task"):
        assert ("dialog", "dlg-" + dlg) in [(tag, attrs.get("id")) for tag, attrs in tags]
    assert all(name in markup for name in ('name="blocked_reason"', 'name="defer_hours"', 'name="max_auto_retries"',
                                            'name="sync_github"', 'id="award-node-error"', 'id="block-task-error"'))
    assert "window.prompt(" not in UI_JS
    assert "revealTask(findTaskCard(urlTask))" in UI_JS
    assert "kanbanDoneExpanded = true" in UI_JS
    assert 'ancestor.tagName === "DETAILS"' in UI_JS
    assert 'url.searchParams.delete("task")' in UI_JS


def test_inspector_actions_feedback_and_escaping(app):
    b = app.tasks
    b.add_task("demo", TaskSpec("A", "Before"))
    b.add_task("demo", TaskSpec("B", "After", depends_on=("A",)))
    b.escalate_task("demo", "B", reason="Clean reason & context")
    b.update_task_context("demo", "B", {"review_feedback": {"summaries": ["Clean feedback & evidence"]}})
    detail = app.dispatch("GET", "/ui/api/projects/demo/tasks/B/detail").body["html"]
    assert 'data-jump-task-id="A"' in detail and "js-jump-task" in detail
    assert "Clean reason &amp; context" in detail and "Clean feedback &amp; evidence" in detail
    assert "复制开工指令" not in detail
    b.mark_awaiting_acceptance("demo", "A")
    b.update_task_context("demo", "A", {"last_acceptance_review": {"infra_retryable": True}})
    assert 'data-force-rework="1"' in app.dispatch("GET", "/ui/api/projects/demo/tasks/A/detail").body["html"]

    node = {"id": "a/b&c", "accepted": True}
    options = {"project": "demo", "repo": "", "signoff": set()}
    assert '#score-node-a%2Fb%26c"' in _scorecard_node(node, group_url="?g=1", **options)
    assert 'id="score-node-a/b&amp;c"' in _scorecard_node(node, **options)
    panel = render_status_and_review_panel(active_pid="demo", tasks=[], acceptance_status={}, acc_pol={}, acc_trg={},
                                            acc_ip={"runner": "host<1>"}, run_state_reported=True, trigger_reported=False,
                                            last_rep=None, reviewing_cnt=1, queued_cnt=0, manual_cnt=0, ts_now=10)
    assert "host&lt;1&gt;" in panel.review_panel_html


def test_repeated_query_runs_through_http_handler(app, monkeypatch):
    from dcp.server.http import create_http_server

    app.tasks.add_task("demo", TaskSpec("A", "Both", labels=("one", "two")))
    app.tasks.add_task("demo", TaskSpec("B", "One", labels=("two",)))
    # Run the production request parser and response writer against an in-memory byte stream.
    monkeypatch.setattr("dcp.server.http.DCPHTTPServer", lambda address, handler: handler)
    handler = create_http_server(app)
    connection = Mock()
    connection.makefile.return_value = io.BytesIO(
        b"GET /v1/projects/demo/tasks?label=one&label=two HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    )
    output = io.BytesIO()
    connection.sendall.side_effect = output.write
    handler(connection, ("127.0.0.1", 12345), Mock())
    headers, body = output.getvalue().split(b"\r\n\r\n", 1)
    assert headers.startswith(b"HTTP/1.1 200")
    assert [t["task_id"] for t in json.loads(body)["tasks"]] == ["A"]


def test_pending_issue_recovery_waits_for_confirmation_before_retry(app):
    from dcp.pipeline.issue_sync import create_github_issue_for_task
    from dcp.providers.github import GitHubIssue

    pid = "mirror"
    app.projects.register(replace(app.projects.get("demo").spec, project_id=pid, provider="github"))
    app.tasks.add_task(pid, TaskSpec("A", "First"), now=1)
    app.tasks.mark_github_create_drift(pid, "A", error="timeout", now=10)
    gh = Mock()
    gh.list_issues_snapshot.return_value = GitHubIssuesPageResult((), False, False, 3)
    result = create_github_issue_for_task(app.projects, app.tasks, gh, pid, "A", now=50, pending_only=True)
    assert not result["synced"]
    gh.create_issue.assert_not_called()
    task = app.tasks.get(pid, "A")
    assert not pending_issue_create_due(task, 109)
    assert pending_issue_create_due(task, 110)
    recovered = GitHubIssue(99, "First", "open", "<!-- dcp-task:mirror:A -->", "", (), ())
    gh.list_issues_snapshot.return_value = GitHubIssuesPageResult((recovered,), False, False, 3)
    result = create_github_issue_for_task(app.projects, app.tasks, gh, pid, "A", now=110, pending_only=True)
    assert result["recovered_existing"]
    assert not app.tasks.get(pid, "A").context.get("local_edit_drift")
    gh.create_issue.assert_not_called()


@pytest.mark.parametrize("outcome", ["success", "rejected", "changed_head"])
def test_split_fences_parent_and_reserves_number_during_award(tmp_path, monkeypatch, outcome):
    from dcp.core import ConflictError
    from test_batch2_review_fixes import catalog

    app = _make_app(tmp_path, config=catalog("A"))
    board = app.tasks
    board.add_task("demo", TaskSpec("A", "Parent"))
    board.add_task("demo", TaskSpec("B", "Other"))
    board.update_task_context("demo", "A", {"completion_summary": {"commit_sha": "first"}})
    before = board.get("demo", "A")
    def award(*args, **kwargs):
        record = board.get("demo", "A").context["pending_split_settlement"]
        assert record["parent_updated_at"] == before.updated_at and record["head_sha"] == "first"
        reserved = record["followup_task_id"]
        for target in (reserved, f'UI-{record["followup_local_number"]}'):
            with pytest.raises(ConflictError, match="reserved"):
                board.add_task("demo", TaskSpec(target, "Concurrent add"))
            with pytest.raises(ConflictError, match="reserved"):
                board.rekey_local_task("demo", "B", target)
        with pytest.raises(ConflictError, match="split"):
            board.claim_task("demo", "A", owner_thread="other", harness="human")
        with pytest.raises(ConflictError, match="split"):
            board.complete_task("demo", "A")
        with pytest.raises(ConflictError, match="split"):
            board.requeue_task("demo", "A")
        if outcome == "changed_head":
            board.update_task_context("demo", "A", {"completion_summary": {"commit_sha": "new"}}, now=record["version"])
        return {"awarded": outcome != "rejected"}

    monkeypatch.setattr("dcp.server.services.task_decisions.award_catalog_nodes_commit", award)
    resp = request(app, "POST", "/v1/projects/demo/tasks/A/decision",
                   {"action": "accept_and_split_followup", "note": "follow up"})
    parent = board.get("demo", "A")
    if outcome == "changed_head":
        assert resp.status == 409 and parent.context["completion_summary"]["commit_sha"] == "new"
    else:
        assert not parent.context.get("pending_split_settlement") and not parent.context.get("split_reserved_task_id")
        assert resp.status == (200 if outcome == "success" else 409)
    assert (parent.state == "done") == (outcome == "success")


def test_batch_override_reaches_promoted_sibling(tmp_path, monkeypatch):
    from test_batch2_p1_reliability import github_project
    from test_batch2_review_fixes import awaiting, catalog, verdicts

    config = catalog("gh-1", "gh-2")
    app = github_project(tmp_path, auto_close=True, config=config)
    awaiting(app, "gh-1", "gh-2")
    app.tasks.update_task_context("demo", "gh-2", {"sync_github_on_complete": True})
    def award(*args, **kwargs):
        spec = app.projects.get("demo").spec
        spec.config["goal_catalog"]["inline"]["groups"][0]["nodes"][0]["earned"] = 1
        app.projects.update_config(spec)
        return {"awarded": True}
    monkeypatch.setattr("dcp.server.services.reviewed_task.award_catalog_nodes_commit", award)
    resp = verdicts(app, {"gh-1": "pass", "gh-2": "pass"}, sync_github=False,
                    reviewed_snapshots=app._capture_review_snapshots("demo", ["gh-1", "gh-2"]))
    assert resp.status == 200
    for task in app.tasks.list_tasks("demo"):
        assert task.state == "done" and not task.context.get("github_pending_close")


def test_malformed_sync_policy_fails_before_git_merge(tmp_path):
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp
    from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit

    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "feature", {"change": "new"}, "change")
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    spec = _make_project(bare)
    spec.config["github_sync"] = {"poll_interval_seconds": "bad"}
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("A", "Work"))
    claim = app.tasks.claim_task("demo", "A", owner_thread="session", harness="human")
    resp = request(app, "POST", "/v1/projects/demo/land", {"commit_sha": head, "task_id": "A",
                   "claim_token": claim.claim_token, "skip_ci_reason": "test"})
    assert resp.status == 202
    WorkerPool(app, concurrency=1).run_once("worker", run_maintenance=False)
    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "failed" and "github_sync" in op.error
    assert _git(bare, "rev-parse", "refs/heads/main") == base
    assert not app.tasks.get("demo", "A").context.get("delivery_fence")


def test_create_claim_excludes_independent_process_and_guards_bind(tmp_path):
    import subprocess
    import sys
    from dcp.core import ConflictError
    from dcp.pipeline.issue_sync import create_github_issue_for_task
    from test_batch2_p1_reliability import github_project

    app = github_project(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "Work"), now=1)
    app.tasks.mark_github_create_drift("demo", "A", error="retry", now=1)
    github = Mock()
    github.list_issues_snapshot.return_value = GitHubIssuesPageResult((), True, False, 1)
    def post(*args, **kwargs):
        script = """
import sys
from unittest.mock import Mock
from dcp.core import StateDB
from dcp.server import ControlPlaneApp
from dcp.pipeline.issue_sync import create_github_issue_for_task
app = ControlPlaneApp(StateDB(sys.argv[1]))
github = Mock()
res = create_github_issue_for_task(app.projects, app.tasks, github, "demo", "A", now=51, pending_only=True)
assert res["reason"] == "issue_create_in_flight", res
github.create_issue.assert_not_called()
"""
        subprocess.run([sys.executable, "-c", script, str(app.db.path)], check=True, timeout=15)
        for token in (None, "stale"):
            with pytest.raises(ConflictError):
                app.tasks.bind_github_issue("demo", "A", claim_token=token, issue_number=9, issue_url="", now=51)
        return {"number": 22}
    github.create_issue.side_effect = post
    assert create_github_issue_for_task(app.projects, app.tasks, github, "demo", "A", now=50)["created"]
    with pytest.raises(ConflictError):
        app.tasks.bind_github_issue("demo", "A", issue_number=9, issue_url="")
    pulled, action = app.tasks.upsert_external_task(
        "demo", TaskSpec("A", "conflicting remote", context={"issue_number": 9}), external_state="open",
    )
    assert action == "stale_skipped" and pulled.context["issue_number"] == 22


@pytest.mark.parametrize("expired", [False, True])
def test_explicit_sync_reconciles_legacy_pending_create(tmp_path, expired):
    from test_batch2_p1_reliability import github_project
    app = github_project(tmp_path)
    ctx = {"local_edit_drift": {"pending_issue_create": True}}
    if expired:
        ctx["issue_create_claim"] = {"token": "old", "expires_at": 2, "claimed_at": 1}
    app.tasks.add_task("demo", TaskSpec("A", "work", context=ctx), now=1)
    app.github = Mock()
    app.github.list_issues_snapshot.return_value = GitHubIssuesPageResult((), False, False, 1)
    resp = request(app, "PATCH", "/v1/projects/demo/tasks/A", {"title": "changed", "sync_github": True})
    assert resp.status == 200 and "incomplete" in str(resp.body["github_sync"])
    app.github.create_issue.assert_not_called()


@pytest.mark.parametrize("explicit,reopen", [(True, False), (False, False), (True, True)])
def test_deferred_issue_bind_preserves_completion_generation(tmp_path, explicit, reopen):
    from test_batch2_p1_reliability import github_project
    app = github_project(tmp_path, auto_close=not explicit)
    app.tasks.add_task("demo", TaskSpec("A", "Work", context={"local_edit_drift": {"pending_issue_create": True}}))
    resp = request(app, "POST", "/v1/projects/demo/tasks/A/complete", {"sync_github": True} if explicit else {})
    assert resp.status == 200
    gen = app.tasks.get("demo", "A").context["completion_gen"]
    if reopen:
        app.tasks.requeue_task("demo", "A")
        app.tasks.complete_task("demo", "A")
    bound = app.tasks.bind_github_issue("demo", "A", issue_number=22, issue_url="")
    assert "pending_close_after_bind" not in bound.context
    if reopen:
        assert not bound.context.get("github_pending_close")
    else:
        intent = bound.context["github_pending_close"]
        assert (intent["issue_number"], intent["generation"], intent["close_issue"], intent["sync_explicit"]) == (
            22, gen, True, explicit)


def test_dependency_issue_reference_resolves_semantic_binding(app):
    app.tasks.add_task("demo", TaskSpec("UI-8", "upstream"))
    app.tasks.bind_github_issue("demo", "UI-8", issue_number=22, issue_url="")
    path = "/v1/projects/demo/tasks"
    resp = request(app, "POST", path, {"task_id": "A", "title": "consumer", "depends_on": ["#22"]})
    assert resp.body["task"]["depends_on"] == ["UI-8"] and not resp.body.get("warnings")
    app.tasks.complete_task("demo", "UI-8")
    resp = request(app, "PATCH", path + "/A", {"depends_on": ["gh-22"]})
    assert resp.body["task"]["state"] == "ready"
    assert resp.body["task"]["depends_on"] == ["UI-8"]


def test_number_recovery_skips_semantic_alias_suffix(app):
    from dcp.core.tasks.models import MAX_LOCAL_TASK_NUMBER
    app.tasks.add_task("demo", TaskSpec("UI-9", "Renamed", context={"legacy_task_ids": ["OPS-1", "T-2"]}))
    with app.db.write() as conn:
        app.tasks._set_local_seq_in_tx(conn, "demo", MAX_LOCAL_TASK_NUMBER, 1)
    assert app.tasks.add_task("demo", TaskSpec(title="new")).task_id == "T-3"


def test_stale_project_patch_rejected(app):
    path = "/v1/projects/demo"
    base = app.projects.get("demo")
    body = {**base.spec.to_dict(), "expected_updated_at": base.updated_at}
    first = {**body, "config": {"review": {"signoff": {}}}}
    assert request(app, "PATCH", path, first).status == 200
    assert request(app, "PATCH", path, {**body, "config": {"milestone_views": []}}).status == 409
    assert app.projects.get("demo").spec.config == first["config"]


def test_complete_decision_from_cli(app):
    app.tasks.add_task("demo", TaskSpec("A", "work"))
    args = build_parser().parse_args(["task", "decision", "--project", "demo", "--id", "A", "--action", "complete"])
    assert _dispatch_command(args, _LocalAppClient(app)) == 0
    assert app.tasks.get("demo", "A").state == "done"


def test_unknown_user_in_dcp_config(monkeypatch, capsys):
    monkeypatch.setenv("DCP_CONFIG", "~nonexistent_dcp_user_12345/profile.toml")
    assert main(["project", "list"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "validation_error"


@pytest.mark.parametrize("extra", [0, 15])
def test_full_owned_path_search_on_small_and_large_boards(app, extra):
    paths = [f"src/{'p' * 75}/{n}.py" for n in range(30)]
    app.tasks.add_task("demo", TaskSpec("A", "work", owned_paths=tuple(paths)))
    for n in range(extra):
        app.tasks.add_task("demo", TaskSpec(title=f"other-{n}"))
    markup = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    card = next(a for _, a in Elements(markup).tags if a.get("data-task-id") == "A" and "data-search" in a)
    assert set(paths) <= set(card["data-search"].split())


def test_project_commands_exact_stdout_parity(tmp_path, monkeypatch, capsys):
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp
    server = ControlPlaneApp(StateDB(tmp_path / "server.db"))
    def transport(req, *, timeout):
        if req.method == "PATCH":
            assert json.loads(req.data)["expected_updated_at"] == server.projects.get("demo").updated_at
        resp = server.dispatch(req.method, urlsplit(req.full_url).path, raw_body=req.data or b"")
        assert resp.status < 400, resp.body
        return io.BytesIO(json.dumps(resp.body).encode())
    monkeypatch.setattr("urllib.request.urlopen", transport)
    monkeypatch.setattr("dcp.core.projects.time.time", lambda: 1000)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"project_id": "demo"}))
    for command in (["register", str(manifest)], ["list"], ["show", "demo"], ["pause", "demo"],
                    ["resume", "demo"], ["update", "--project", "demo", "--milestone-views-json", "[]"]):
        assert main(["--db", str(tmp_path / "local.db"), "project", *command]) == 0
        local = capsys.readouterr().out
        assert main(["--core-url", "https://board.example", "project", *command]) == 0
        assert capsys.readouterr().out == local
        parsed = json.loads(local)
        assert (parsed[0] if command == ["list"] else parsed)["project_id"] == "demo"


def test_sync_button_unlock_and_dialog_reload_lifecycle():
    import subprocess
    # Drive the shipped handlers with deterministic timers and two independently open dialogs.
    code = UI_JS[UI_JS.index("  let reloadTimer"):UI_JS.index("  // Keep sidebar")]
    lock = UI_JS[UI_JS.index("  function lockSubmission"):UI_JS.index("  // Multi-Question")]
    sync = UI_JS[UI_JS.index("  async function runSyncGithub"):UI_JS.index('  for (const btn', UI_JS.index("  async function runSyncGithub"))]
    subprocess.run(["node", "-e", """
const assert = require('node:assert/strict');
const dialogs = [{open:false}, {open:false}], button = {disabled:false};
const document = {body:{dataset:{}, querySelectorAll:()=>[button]}, querySelectorAll:()=>dialogs,
                  querySelector:()=>dialogs.find(d=>d.open)};
const MutationObserver = class {constructor(cb){this.cb=cb} observe(d){d.notify=this.cb}};
let timer, reloads=0, draftsSaved=false;
const decisionDrafts = restore => {assert.equal(restore,false); draftsSaved=true};
const setTimeout = cb => (timer=cb), clearTimeout = () => { timer=null };
const window = {location:{reload:()=>{assert(draftsSaved);reloads++}}}, topbarMenu=null;
const showToast=()=>{}, postJson=async()=>({});
""" + code + lock + sync + """
(async()=>{
  const promise=runSyncGithub('demo');
  assert.equal(button.disabled,true);
  await promise;
  assert.equal(button.disabled,false);
  assert.equal(document.body.dataset.inFlight,undefined);
  for (const d of dialogs){d.open=true;d.notify()}
  assert.equal(timer,null);
  dialogs[0].open=false;dialogs[0].notify();
  assert.equal(timer,null);
  dialogs[1].open=false;dialogs[1].notify();
  timer();
  assert.equal(reloads,1);
})().catch(e=>{console.error(e);process.exitCode=1});
"""], check=True)


def test_focus_attention_reveals_target_before_scrolling():
    import subprocess
    focus = UI_JS[UI_JS.index("  function focusAttentionTarget"):UI_JS.index("  function buildKanbanCard")]
    subprocess.run(["node", "-e", """
const assert = require('node:assert/strict');
const statusSelect={value:'manual_acceptance'}, scopeSelect={value:'goal'}, searchInput={value:'hidden'};
let hidden=true, focused=false;
const el={classList:{contains:()=>hidden},scrollIntoView:()=>assert.equal(hidden,false),
          querySelector:()=>({focus:()=>{focused=true}})};
const document={getElementById:()=>el};
const applyFilters=()=>{hidden=statusSelect.value!=='all'||scopeSelect.value!=='all'||searchInput.value!==''};
""" + focus + """
assert.equal(focusAttentionTarget('attention-task-A'),true);
assert.ok(focused);
"""], check=True)
