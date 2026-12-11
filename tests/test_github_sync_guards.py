"""Regression tests for GitHub bidirectional sync safety guards (PIPE-18):

1. Stale pull-snapshot guard in `upsert_external_task` & `sync_issues_to_board`
   against overwriting freshly pushed local edits.
2. Unified `resolve_github_sync_policy` shared by `dcp guide` and
   `WorkerPool._maybe_trigger_github_sync` (respecting `github_sync.enabled` and
   `task_authority`, while preserving explicit sync & pending-close replay).
3. Idempotent create-then-bind crash recovery via `dcp-task` marker.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.errors import UnavailableError
from dcp.pipeline.issue_sync import (
    _body_has_dcp_task_marker,
    create_github_issue_for_task,
    resolve_github_sync_policy,
    sync_issues_to_board,
    sync_task_update_to_github,
)
from dcp.providers.github import GitHubIssue, GitHubIssuesPageResult, GitHubProvider
from dcp.server import ControlPlaneApp, WorkerPool


def _make_project(
    pid: str = "demo",
    *,
    provider: str = "github",
    config: dict[str, Any] | None = None,
) -> ProjectSpec:
    return ProjectSpec(
        project_id=pid,
        provider=provider,
        host="github.com" if provider == "github" else "local",
        repository_id=f"repo-{pid}",
        repository_slug=f"acme/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=config if config is not None else {},
    )


def _gh_issue(
    number: int,
    title: str,
    *,
    state: str = "open",
    body: str = "",
    labels: tuple[str, ...] = (),
    updated_at: str | None = None,
) -> GitHubIssue:
    return GitHubIssue(
        number=number,
        title=title,
        state=state,
        body=body,
        html_url=f"https://github.com/acme/demo/issues/{number}",
        labels=labels,
        assignees=(),
        updated_at=updated_at,
    )


class _ControllableGitHubProvider(GitHubProvider):
    """Programmable in-memory GitHub provider supporting hooks and call counters."""

    def __init__(self) -> None:
        super().__init__(gh_exec=lambda args: [])
        self.issues_by_num: dict[int, GitHubIssue] = {}
        self.list_issues_calls: int = 0
        self.create_issue_calls: list[dict[str, Any]] = []
        self.update_issue_calls: list[dict[str, Any]] = []
        self.comment_calls: list[tuple[int, str]] = []
        self.close_calls: list[int] = []
        self.next_update_updated_at: str | None = None
        self.on_list_snapshot: Any = None
        self.fail_list: Exception | None = None
        self.fail_create: Exception | None = None

    def list_issues_snapshot(
        self,
        spec: ProjectSpec,
        *,
        state: str = "open",
        labels: tuple[str, ...] = (),
        max_pages: int = 5,
    ) -> GitHubIssuesPageResult:
        self.list_issues_calls += 1
        if self.fail_list is not None:
            raise self.fail_list
        if state == "all":
            items = tuple(self.issues_by_num.values())
        else:
            items = tuple(i for i in self.issues_by_num.values() if i.state == state)
        snap = GitHubIssuesPageResult(
            issues=items,
            complete=True,
            all_not_modified=False,
            pages_fetched=1,
        )
        if callable(self.on_list_snapshot):
            # Runs AFTER snapshot was fetched from GitHub but BEFORE caller applies it to SQLite.
            self.on_list_snapshot(snap)
        return snap

    def get_issue(self, spec: ProjectSpec, issue_number: int) -> GitHubIssue:
        if issue_number not in self.issues_by_num:
            raise UnavailableError("Not Found", http_status_code=404, error_kind="client_permanent", retryable=False)
        return self.issues_by_num[issue_number]

    def create_issue(
        self,
        spec: ProjectSpec,
        *,
        title: str,
        body: str = "",
        labels: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if self.fail_create is not None:
            raise self.fail_create
        num = max(self.issues_by_num.keys(), default=100) + 1
        rec = {
            "number": num,
            "title": title,
            "body": body,
            "state": "open",
            "labels": list(labels),
            "html_url": f"https://github.com/acme/demo/issues/{num}",
            "updated_at": "2026-11-26T05:00:00Z",
        }
        self.create_issue_calls.append(rec)
        self.issues_by_num[num] = _gh_issue(
            num, title, state="open", body=body, labels=tuple(labels), updated_at=rec["updated_at"]
        )
        return rec

    def update_issue(
        self,
        spec: ProjectSpec,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        labels: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        old = self.issues_by_num[issue_number]
        new_updated_at = self.next_update_updated_at if self.next_update_updated_at is not None else old.updated_at
        updated_issue = _gh_issue(
            issue_number,
            title if title is not None else old.title,
            state=old.state,
            body=body if body is not None else old.body,
            labels=tuple(labels) if labels is not None else old.labels,
            updated_at=new_updated_at,
        )
        self.issues_by_num[issue_number] = updated_issue
        rec = {
            "number": issue_number,
            "updated": True,
            "title": updated_issue.title,
            "body": updated_issue.body,
            "labels": list(updated_issue.labels),
            "state": updated_issue.state,
            "updated_at": new_updated_at,
            "html_url": updated_issue.html_url,
        }
        self.update_issue_calls.append(rec)
        return rec

    def comment_issue(self, spec: ProjectSpec, issue_number: int, body: str) -> dict[str, Any]:
        self.comment_calls.append((issue_number, body))
        return {"id": len(self.comment_calls), "html_url": f"https://github.com/acme/demo/issues/{issue_number}#c"}

    def list_issue_comments(
        self, spec: ProjectSpec, issue_number: int, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        return [{"body": body} for num, body in self.comment_calls if num == issue_number]

    def close_issue_only(self, spec: ProjectSpec, issue_number: int) -> dict[str, Any]:
        self.close_calls.append(issue_number)
        if issue_number in self.issues_by_num:
            old = self.issues_by_num[issue_number]
            self.issues_by_num[issue_number] = _gh_issue(
                old.number,
                old.title,
                state="closed",
                body=old.body,
                labels=old.labels,
                updated_at=old.updated_at,
            )
        return {"number": issue_number, "state": "closed"}

    def fetch_issue_counts(self, spec: ProjectSpec, *, scopes: tuple[dict[str, str], ...] = ()) -> dict[str, Any]:
        return {"open": len(self.issues_by_num), "closed": 0, "total": len(self.issues_by_num), "scopes": []}


def test_stale_pull_snapshot_rejected_after_local_push_and_newer_remote_still_applies(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "stale_guard.sqlite3")
    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(db, github=gh)
    app.projects.register(_make_project("demo"))

    u0 = "2026-11-26T01:00:00Z"
    u1 = "2026-11-26T01:05:00Z"
    u2 = "2026-11-26T02:00:00Z"

    # 1. Seed initial issue at U0
    gh.issues_by_num[10] = _gh_issue(
        10,
        "Old Title",
        body="Priority: 60\nOwned paths: src/old.py\n## Acceptance Criteria\n- [ ] Old AC\n",
        labels=("P2",),
        updated_at=u0,
    )
    rep_init = sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    assert rep_init["created"] == ["gh-10"]
    assert app.tasks.get("demo", "gh-10").title == "#10 Old Title"
    assert app.tasks.get("demo", "gh-10").context["github_updated_at"] == u0

    # 2. Local edit pushes "New Title" -> GitHub responds with U1 > U0 and clears local_edit_drift
    gh.next_update_updated_at = u1
    r_upd = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/gh-10",
        raw_body=json.dumps(
            {
                "title": "New Title",
                "priority": 10,
                "labels": ["P0"],
                "owned_paths": ["src/new.py"],
                "acceptance": ["[ ] New AC"],
                "sync_github": True,
                "reason": "local refine",
            }
        ).encode(),
    )
    assert r_upd.status == 200
    assert r_upd.body["github_sync"]["synced"] is True
    after_push = app.tasks.get("demo", "gh-10")
    assert after_push.title == "New Title"
    assert after_push.priority == 10
    assert after_push.owned_paths == ("src/new.py",)
    assert after_push.acceptance == ("[ ] New AC",)
    assert after_push.context["labels"] == ["P0"]
    assert after_push.context.get("local_edit_drift") is None
    assert after_push.context["github_updated_at"] == u1
    assert after_push.context["last_push_github_updated_at"] == u1
    assert after_push.context["github_sync_generation"] == 1

    # 3. Stale pull snapshot from T0 (U0, "Old Title") calls upsert_external_task -> MUST be rejected!
    stale_meta: dict[str, Any] = {}
    stale_spec = TaskSpec(
        task_id="gh-10",
        title="#10 Old Title",
        priority=60,
        owned_paths=("src/old.py",),
        acceptance=("[ ] Old AC",),
        context={
            "source": "github_issue",
            "issue_number": 10,
            "github_state": "open",
            "labels": ["P2"],
            "github_updated_at": u0,
        },
    )
    kept, action = app.tasks.upsert_external_task(
        "demo",
        stale_spec,
        external_state="open",
        issue_body="Old body",
        out_meta=stale_meta,
    )
    assert action == "stale_skipped"
    assert stale_meta["stale_snapshot_skipped"] is True
    assert stale_meta["stale_snapshot_reason"] == "older_github_updated_at"
    assert kept.title == "New Title"
    assert kept.priority == 10
    assert kept.owned_paths == ("src/new.py",)
    assert kept.acceptance == ("[ ] New AC",)
    assert kept.context["labels"] == ["P0"]
    assert kept.context["github_updated_at"] == u1

    # 4. Also verify snapshot_fetched_at guard rejects same-timestamp snapshot fetched BEFORE writeback!
    writeback_at = float(kept.context["last_github_writeback_at"])
    same_ts_meta: dict[str, Any] = {}
    same_ts_spec = TaskSpec(
        task_id="gh-10",
        title="#10 Stale Same Second Title",
        priority=80,
        context={
            "source": "github_issue",
            "issue_number": 10,
            "github_state": "open",
            "labels": ["P3"],
            "github_updated_at": u1,
        },
    )
    kept2, action2 = app.tasks.upsert_external_task(
        "demo",
        same_ts_spec,
        snapshot_fetched_at=writeback_at - 5.0,
        out_meta=same_ts_meta,
    )
    assert action2 == "stale_skipped"
    assert same_ts_meta["stale_snapshot_skipped"] is True
    assert same_ts_meta["stale_snapshot_reason"] == "writeback_after_snapshot"
    assert kept2.title == "New Title"

    # 5. Genuine newer remote GitHub edit (U2 > U1) with no local drift -> updates cleanly!
    fresh_meta: dict[str, Any] = {}
    fresh_spec = TaskSpec(
        task_id="gh-10",
        title="#10 Remote Newer Title",
        priority=20,
        owned_paths=("src/remote_v2.py",),
        acceptance=("[ ] Remote V2 AC",),
        context={
            "source": "github_issue",
            "issue_number": 10,
            "github_state": "open",
            "labels": ["P1"],
            "github_updated_at": u2,
        },
    )
    updated, act_fresh = app.tasks.upsert_external_task(
        "demo",
        fresh_spec,
        external_state="open",
        issue_body="Remote V2 body",
        out_meta=fresh_meta,
    )
    assert act_fresh == "updated"
    assert fresh_meta["stale_snapshot_skipped"] is False
    assert updated.title == "#10 Remote Newer Title"
    assert updated.priority == 20
    assert updated.owned_paths == ("src/remote_v2.py",)
    assert updated.context["labels"] == ["P1"]
    assert updated.context["github_updated_at"] == u2


def test_sync_issues_to_board_interleaved_push_during_fetch_does_not_overwrite(tmp_path: Path) -> None:
    """End-to-end interleaved race: push completes while `list_issues_snapshot` is in-flight."""
    db = StateDB(tmp_path / "interleaved.sqlite3")
    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(db, github=gh)
    app.projects.register(_make_project("demo"))

    u0 = "2026-11-26T03:00:00Z"
    gh.issues_by_num[22] = _gh_issue(22, "Before Race", body="Priority: 50\n", labels=("P2",), updated_at=u0)
    sync_issues_to_board(app.projects, app.tasks, gh, "demo")

    # Even if GitHub returns the SAME timestamp (same-second update), monotonic github_sync_generation fences the race!
    gh.next_update_updated_at = u0
    interleaved_ran = False

    def _push_while_pull_in_flight(_snap: GitHubIssuesPageResult) -> None:
        nonlocal interleaved_ran
        if interleaved_ran:
            return
        interleaved_ran = True
        app.tasks.update_task(
            "demo",
            "gh-22",
            title="Fresh Local Push Title",
            priority=10,
            track_github_drift_fields=frozenset({"title", "priority"}),
        )
        res = sync_task_update_to_github(app.projects, app.tasks, gh, "demo", "gh-22")
        assert res["synced"] is True
        assert app.tasks.get("demo", "gh-22").context.get("local_edit_drift") is None

    gh.on_list_snapshot = _push_while_pull_in_flight
    rep = sync_issues_to_board(app.projects, app.tasks, gh, "demo")

    assert interleaved_ran is True
    assert rep["stale_snapshot_skipped"] == 1
    assert "gh-22" not in rep["updated"]
    live = app.tasks.get("demo", "gh-22")
    assert live.title == "Fresh Local Push Title"
    assert live.priority == 10


def test_unified_github_sync_policy_aligns_guide_and_worker_pool(tmp_path: Path) -> None:
    # 1. Pure policy matrix verification
    spec_local = _make_project("p-local", provider="local")
    assert resolve_github_sync_policy(spec_local)["enabled"] is False
    assert resolve_github_sync_policy(spec_local)["auto_pull"] is False

    spec_disabled = _make_project(
        "p-disabled",
        config={"task_authority": "dcp", "github_sync": {"enabled": False, "auto_sync": True, "poll_interval_seconds": 1.0}},
    )
    pol_disabled = resolve_github_sync_policy(spec_disabled)
    assert pol_disabled["enabled"] is False
    assert pol_disabled["auto_pull"] is False

    spec_dcp_default = _make_project(
        "p-dcp-default",
        config={"task_authority": "dcp", "github_sync": {"poll_interval_seconds": 1.0}},
    )
    pol_dcp = resolve_github_sync_policy(spec_dcp_default)
    assert pol_dcp["enabled"] is True
    assert pol_dcp["auto_pull"] is False

    spec_dcp_auto = _make_project(
        "p-dcp-auto",
        config={"task_authority": "dcp", "github_sync": {"auto_sync": True, "poll_interval_seconds": 1.0}},
    )
    pol_dcp_auto = resolve_github_sync_policy(spec_dcp_auto)
    assert pol_dcp_auto["enabled"] is True
    assert pol_dcp_auto["auto_pull"] is True

    spec_gh_auth = _make_project("p-gh-auth", config={"task_authority": "github"})
    assert resolve_github_sync_policy(spec_gh_auth)["auto_pull"] is True

    spec_gh_auth_off = _make_project(
        "p-gh-auth-off", config={"task_authority": "github", "github_sync": {"auto_sync": False}}
    )
    assert resolve_github_sync_policy(spec_gh_auth_off)["auto_pull"] is False

    # 2. Integration with dcp guide AND WorkerPool._maybe_trigger_github_sync
    db = StateDB(tmp_path / "policy.sqlite3")
    gh = _ControllableGitHubProvider()
    gh.issues_by_num[88] = _gh_issue(88, "Remote issue", updated_at="2026-11-26T04:00:00Z")
    app = ControlPlaneApp(db, github=gh)
    app.projects.register(spec_disabled)
    app.projects.register(spec_dcp_default)

    g_disabled = app.dispatch("GET", "/v1/projects/p-disabled/guide")
    assert g_disabled.status == 200
    assert g_disabled.body["github_sync_enabled"] is False
    assert g_disabled.body["github_sync_auto_pull"] is False

    g_dcp = app.dispatch("GET", "/v1/projects/p-dcp-default/guide")
    assert g_dcp.status == 200
    assert g_dcp.body["github_sync_enabled"] is True
    assert g_dcp.body["github_sync_auto_pull"] is False

    pool = WorkerPool(app, concurrency=1, maintenance_tick_seconds=0.05)
    pool._maybe_trigger_github_sync(time.monotonic() + 10.0)
    time.sleep(0.15)
    # Neither `enabled=False` nor Local-First default (`task_authority="dcp"` without `auto_sync=True`) polled!
    assert gh.list_issues_calls == 0
    assert app.get_github_sync_status("p-disabled") is None
    assert app.get_github_sync_status("p-dcp-default") is None

    # 3. Committed `github_pending_close` compensation STILL runs when `enabled=True` (even with `auto_pull=False`),
    #    without triggering an implicit pull!
    app.tasks.add_task(
        "p-dcp-default",
        TaskSpec(
            task_id="CORE-5",
            title="Pending close task",
            context={"source": "dcp_local_synced", "issue_number": 88},
        ),
    )
    app.tasks.complete_task("p-dcp-default", "CORE-5", queue_github_close=True)
    assert isinstance(app.tasks.get("p-dcp-default", "CORE-5").context.get("github_pending_close"), dict)

    pool._maybe_trigger_github_sync(time.monotonic() + 20.0)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and 88 not in gh.close_calls:
        time.sleep(0.05)
    assert 88 in gh.close_calls
    assert gh.list_issues_calls == 0  # NO implicit pull happened!
    assert app.tasks.get("p-dcp-default", "CORE-5").context.get("github_pending_close") is None

    # 4. Explicit `auto_sync=True` on Local-First project DOES trigger background pull cleanly.
    app.projects.register(spec_dcp_auto)
    g_auto = app.dispatch("GET", "/v1/projects/p-dcp-auto/guide")
    assert g_auto.status == 200
    assert g_auto.body["github_sync_enabled"] is True
    assert g_auto.body["github_sync_auto_pull"] is True

    pool._maybe_trigger_github_sync(time.monotonic() + 30.0)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and app.get_github_sync_status("p-dcp-auto") is None:
        time.sleep(0.05)
    assert gh.list_issues_calls == 1
    st = app.get_github_sync_status("p-dcp-auto")
    assert st is not None and st["ok"] is True


def test_create_then_bind_crash_recovery_via_dcp_task_marker(tmp_path: Path) -> None:
    # Exact marker matching checks (no prefix or cross-project collisions)
    assert _body_has_dcp_task_marker("desc\n\n<!-- dcp-task:demo:CORE-99 -->", "demo", "CORE-99") is True
    assert _body_has_dcp_task_marker("desc\n\n<!-- dcp-task: CORE-99 -->", "demo", "CORE-99") is True
    assert _body_has_dcp_task_marker("desc\n\n<!-- dcp-task:demo:CORE-99 -->", "demo", "CORE-9") is False
    assert _body_has_dcp_task_marker("desc\n\n<!-- dcp-task:other:CORE-99 -->", "demo", "CORE-99") is False

    db = StateDB(tmp_path / "marker_recover.sqlite3")
    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(db, github=gh)
    app.projects.register(_make_project("demo"))

    # Create local task CORE-99 without issue_number (simulating crash after remote create_issue succeeded)
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-99", title="Mirror crash recovery test"))
    assert app.tasks.get("demo", "CORE-99").context.get("issue_number") is None

    # Remote GitHub already holds Issue #404 with our `dcp-task` marker from the interrupted attempt
    gh.issues_by_num[404] = _gh_issue(
        404,
        "Mirror crash recovery test",
        body="Priority: 100\n\n<!-- dcp-task:demo:CORE-99 -->",
        updated_at="2026-11-26T05:10:00Z",
    )

    res = create_github_issue_for_task(app.projects, app.tasks, gh, "demo", "CORE-99", actor="tester")
    assert res["synced"] is True
    assert res["created"] is False
    assert res["recovered_existing"] is True
    assert res["issue_number"] == 404
    assert len(gh.create_issue_calls) == 0  # MUST NOT create a duplicate issue!

    bound = app.tasks.get("demo", "CORE-99")
    assert bound.context["issue_number"] == 404
    assert bound.context["source"] == "dcp_local_synced"
    assert bound.context["github_updated_at"] == "2026-11-26T05:10:00Z"

    # Also test short marker `<!-- dcp-task: CORE-100 -->` via PATCH /tasks/<id> with sync_github=True
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-100", title="Short marker recovery"))
    app.tasks.mark_github_create_drift("demo", "CORE-100", error="simulated crash")
    gh.issues_by_num[405] = _gh_issue(
        405,
        "Short marker recovery",
        body="Details\n\n<!-- dcp-task: CORE-100 -->",
        updated_at="2026-11-26T05:15:00Z",
    )
    r_retry = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/CORE-100",
        raw_body=json.dumps({"sync_github": True}).encode(),
    )
    assert r_retry.status == 200
    assert r_retry.body["github_sync"]["synced"] is True
    assert r_retry.body["github_sync"]["recovered_existing"] is True
    assert r_retry.body["github_sync"]["issue_number"] == 405
    assert len(gh.create_issue_calls) == 0
    assert app.tasks.get("demo", "CORE-100").context["issue_number"] == 405

    # If pull (`sync_issues_to_board`) runs before retry on an unbound local task whose remote issue exists,
    # it binds the existing local task via marker instead of creating a phantom `gh-406` duplicate!
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-101", title="Pull marker dedup"))
    gh.issues_by_num[406] = _gh_issue(
        406,
        "Pull marker dedup",
        body="Priority: 100\n\n<!-- dcp-task:demo:CORE-101 -->",
        updated_at="2026-11-26T05:20:00Z",
    )
    rep_pull = sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    assert "gh-406" not in rep_pull["created"]
    assert app.tasks.get("demo", "CORE-101").context["issue_number"] == 406
    assert "gh-406" not in {t.task_id for t in app.tasks.list_tasks("demo")}

    # Graceful no-op when listing is unavailable: falls through to normal create_issue cleanly
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-102", title="Normal create when list fails"))
    gh.fail_list = UnavailableError("list unavailable")
    res_new = create_github_issue_for_task(app.projects, app.tasks, gh, "demo", "CORE-102", actor="tester")
    assert res_new["synced"] is True
    assert res_new["created"] is True
    assert len(gh.create_issue_calls) == 1
    assert app.tasks.get("demo", "CORE-102").context["issue_number"] == res_new["issue_number"]


@pytest.mark.parametrize(("path", "historical"), [
    ("import", False), ("import", True), ("update", False), ("update", True), ("missing", False),
])
def test_external_close_obeys_live_review_policy(tmp_path, path, historical):
    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"), github=gh)
    spec = _make_project()
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("downstream", "Dependent", depends_on=("gh-1",)))
    if path != "import":
        gh.issues_by_num[1] = _gh_issue(1, "Upstream")
        sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    gh.issues_by_num[1] = _gh_issue(1, "Upstream", state="closed")

    def enable_review_after_fetch(_):
        spec.config.setdefault("review", {})["post_land"] = {"review_scope": "all"}
        if historical:
            spec.config["github_sync"] = {"allow_historical_closed_import": True}
        app.projects.update_config(spec)

    gh.on_list_snapshot = enable_review_after_fetch
    report = sync_issues_to_board(
        app.projects, app.tasks, gh, "demo", state="open" if path == "missing" else "all",
    )
    task = app.tasks.get("demo", "gh-1")
    assert task.context["github_state"] == "closed"
    if path == "import" and historical:
        assert task.state == "done"
        assert app.tasks.get("demo", "downstream").state == "ready"
    else:
        assert task.state == "awaiting_acceptance"
        assert task.context["completion_summary"]["acceptance_blocker"] == "independent_review"
        assert "gh-1" not in report["completed"]
        assert app.tasks.get("demo", "downstream").state == "pending"


@pytest.mark.parametrize("changed", [False, True])
def test_closed_issue_rechecks_review_against_the_imported_contract(tmp_path, changed):
    from test_batch2_review_fixes import verdicts

    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"), github=gh)
    app.projects.register(_make_project(config={"review": {"signoff": {"require_acceptance_labels": ["review"]}}}))
    gh.issues_by_num[1] = _gh_issue(1, "Work", body="original contract", labels=("review",))
    sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("gh-1",)))
    app.tasks.mark_awaiting_acceptance("demo", "gh-1")
    app.tasks.set_evidence_wait("demo", "gh-1", reason="Waiting for run")
    review = verdicts(app, {"gh-1": "pass"}, reviewed_snapshots=app._capture_review_snapshots("demo", ["gh-1"]))
    settlement = review.body["summary"]["settlements"]["gh-1"]
    assert settlement["blockers"] == ["evidence_wait"]
    assert app.tasks.get("demo", "D").state == "pending"

    app.tasks.update_task_context("demo", "gh-1", {"evidence_wait": None})
    gh.issues_by_num[1] = _gh_issue(1, "Work", body="changed contract" if changed else "original contract",
                                    state="closed", labels=("review",))
    sync_issues_to_board(app.projects, app.tasks, gh, "demo", state="all")
    parent = app.tasks.get("demo", "gh-1")
    assert parent.context["github_state"] == "closed"
    assert parent.state == ("awaiting_acceptance" if changed else "done")
    assert app.tasks.get("demo", "D").state == ("pending" if changed else "ready")


@pytest.mark.parametrize("sync_state", ["all", "open"])
def test_external_close_preserves_reserved_split_version(tmp_path, sync_state):
    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(StateDB(tmp_path / "split.db"), github=gh)
    app.projects.register(_make_project())
    gh.issues_by_num[1] = _gh_issue(1, "Work")
    sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    app.tasks.mark_awaiting_acceptance("demo", "gh-1")
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("gh-1",)))
    reservation = {"version": 123, "followup_task_id": "T-9"}
    app.tasks.update_task_context("demo", "gh-1", {"pending_split_settlement": reservation}, now=123)
    gh.issues_by_num[1] = _gh_issue(1, "Changed while reserved", state="closed")
    sync_issues_to_board(app.projects, app.tasks, gh, "demo", state=sync_state)
    task = app.tasks.get("demo", "gh-1")
    assert task.state == "awaiting_acceptance" and task.context["github_state"] == "closed"
    assert task.context["completion_summary"]["acceptance_blocker"] == "split_reservation"
    assert task.updated_at == reservation["version"] and task.context["pending_split_settlement"] == reservation
    assert task.title == "#1 Work" and app.tasks.get("demo", "D").state == "pending"
