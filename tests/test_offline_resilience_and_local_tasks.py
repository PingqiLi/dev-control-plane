"""Comprehensive regression tests for GitHub-offline decoupling, CAS snapshots,
first-class local tasks/numbering/prefixes, GoalCatalog `tasks` bindings,
anti-overwrite drift protection, and generation-fenced pending-close compensation.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import main as cli_main
from dcp.core.cas import ContentStore
from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, UnavailableError, ValidationError
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.executors.acceptance_reviewer import _format_task_context_markdown
from dcp.pipeline.goal_catalog import (
    compute_goal_alignment,
    parse_goal_catalog,
    reconcile_goal_alignment,
    validate_catalog_governance_diff,
)
from dcp.pipeline.issue_sync import (
    replay_pending_github_closures,
    sync_issues_to_board,
    sync_task_completion_best_effort,
    sync_task_completion_to_github,
    sync_task_update_to_github,
)
from dcp.providers.github import (
    GitHubIssue,
    GitHubIssuesPageResult,
    GitHubProvider,
    parse_issue_task_metadata,
)
from dcp.server.app import ControlPlaneApp


def _gh_issue(
    number: int,
    title: str,
    *,
    state: str = "open",
    body: str = "",
    html_url: str = "",
    labels: tuple[str, ...] = (),
    assignees: tuple[str, ...] = (),
    updated_at: str | None = None,
) -> GitHubIssue:
    return GitHubIssue(
        number=number,
        title=title,
        state=state,
        body=body,
        html_url=html_url or f"https://github.com/acme/demo/issues/{number}",
        labels=labels,
        assignees=assignees,
        updated_at=updated_at,
    )


def _make_gh_project(
    pid: str = "demo",
    repo: str = "acme/demo",
    config: dict[str, Any] | None = None,
    *,
    provider: str = "github",
) -> ProjectSpec:
    return ProjectSpec(
        project_id=pid,
        provider=provider,
        host="github.com" if provider == "github" else "local",
        repository_id=f"repo-{pid}",
        repository_slug=repo,
        default_branch="main",
        adapter="generic.v1",
        config=config or {"delivery_mode": "local_main"},
    )


def _init_git_repo_with_catalog(tmp_path: Path, catalog: dict[str, Any]) -> tuple[Path, Path, str]:
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "tester@dcp.local"], check=True, capture_output=True)
    cat_path = work / "docs" / "acceptance-catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return bare, work, sha


class _FakeGitHubProvider(GitHubProvider):
    """Programmable in-memory GitHub provider for offline/resilience tests."""

    def __init__(self) -> None:
        super().__init__(gh_exec=lambda args: [])
        self.pages_result: GitHubIssuesPageResult = GitHubIssuesPageResult(
            issues=(), complete=True, all_not_modified=False, pages_fetched=1
        )
        self.issues_by_num: dict[int, GitHubIssue] = {}
        self.comments_by_num: dict[int, list[dict[str, Any]]] = {}
        self.comment_calls: list[tuple[int, str]] = []
        self.close_calls: list[int] = []
        self.update_calls: list[dict[str, Any]] = []
        self.fail_comment: dict[int, Exception] = {}
        self.fail_close: dict[int, Exception] = {}
        self.fail_list_comments: dict[int, Exception] = {}
        self.on_update_hook: Any = None

    def list_issues_snapshot(
        self,
        spec: ProjectSpec,
        *,
        state: str = "open",
        labels: tuple[str, ...] = (),
        max_pages: int = 5,
    ) -> GitHubIssuesPageResult:
        return self.pages_result

    def get_issue(self, spec: ProjectSpec, issue_number: int) -> GitHubIssue:
        if issue_number not in self.issues_by_num:
            raise UnavailableError("Not Found", http_status_code=404, error_kind="not_found", retryable=False)
        return self.issues_by_num[issue_number]

    def list_issue_comments(self, spec: ProjectSpec, issue_number: int, *, per_page: int = 50) -> list[dict[str, Any]]:
        if issue_number in self.fail_list_comments:
            raise self.fail_list_comments[issue_number]
        return list(self.comments_by_num.get(issue_number, []))

    def comment_issue(self, spec: ProjectSpec, issue_number: int, body: str) -> dict[str, Any]:
        if issue_number in self.fail_comment:
            err = self.fail_comment[issue_number]
            raise err
        self.comment_calls.append((issue_number, body))
        self.comments_by_num.setdefault(issue_number, []).append({"body": body})
        return {"id": len(self.comment_calls), "body": body}

    def close_issue_only(self, spec: ProjectSpec, issue_number: int) -> dict[str, Any]:
        if issue_number in self.fail_close:
            raise self.fail_close[issue_number]
        self.close_calls.append(issue_number)
        if issue_number in self.issues_by_num:
            old = self.issues_by_num[issue_number]
            self.issues_by_num[issue_number] = GitHubIssue(
                number=old.number,
                title=old.title,
                state="closed",
                body=old.body,
                html_url=old.html_url,
                labels=old.labels,
                assignees=old.assignees,
                updated_at=old.updated_at,
            )
        return {"number": issue_number, "state": "closed"}

    def update_issue(
        self,
        spec: ProjectSpec,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        labels: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, Any]:
        rec = {"issue_number": issue_number, "title": title, "body": body, "labels": labels}
        self.update_calls.append(rec)
        if callable(self.on_update_hook):
            self.on_update_hook(rec)
        if issue_number in self.issues_by_num:
            old = self.issues_by_num[issue_number]
            self.issues_by_num[issue_number] = GitHubIssue(
                number=old.number,
                title=title if title is not None else old.title,
                state=old.state,
                body=body if body is not None else old.body,
                html_url=old.html_url,
                labels=tuple(labels) if labels is not None else old.labels,
                assignees=old.assignees,
                updated_at=old.updated_at,
            )
        return {"number": issue_number, "title": title, "body": body, "labels": list(labels) if labels is not None else None}


def test_issue_body_cas_offline_cache_cross_project_isolation_and_dual_slot_gc(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "state.sqlite3", cas=cas)
    app = ControlPlaneApp(db)
    app.projects.register(_make_gh_project("alpha", "acme/alpha"))
    app.projects.register(_make_gh_project("beta", "acme/beta"))

    rich_body = (
        "## 背景\n需要支持离线缓存中文与 emoji 🚀。\n\n"
        "Owned paths: `src/core/`, `tests/core/`\n"
        "## Acceptance Criteria\n- [ ] 支持断网读取正文\n- [ ] GC 不会误删 pinned 对象\n"
    )
    fake_gh = _FakeGitHubProvider()
    issue = _gh_issue(
        number=101,
        title="离线缓存 GitHub Issue 正文",
        state="open",
        body=rich_body,
        html_url="https://github.com/acme/alpha/issues/101",
        labels=("P1", "domain:core"),
    )
    fake_gh.issues_by_num[101] = issue
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(issue,), complete=True, all_not_modified=False, pages_fetched=1
    )

    rep = sync_issues_to_board(app.projects, app.tasks, fake_gh, "alpha")
    assert rep["created"] == ["gh-101"]

    t = app.tasks.get("alpha", "gh-101")
    digest = t.context.get("issue_body_cas_sha256")
    assert isinstance(digest, str) and len(digest) == 64
    # Hot context only stores bounded excerpt, never full duplicate body key
    assert "issue_body" not in t.context
    assert "离线缓存中文与 emoji 🚀" in t.context["issue_body_excerpt"]

    # Offline reads via task context, REST API, UI detail API, and acceptance reviewer formatter
    ctx_payload = app.tasks.build_task_context("alpha", "gh-101")
    assert ctx_payload["issue_body"] == rich_body
    assert ctx_payload["issue_body_status"] == "complete"
    assert ctx_payload["issue_body_truncated"] is False

    r_get = app.dispatch("GET", "/v1/projects/alpha/tasks/gh-101")
    assert r_get.status == 200
    assert r_get.body["issue_body"] == rich_body
    assert r_get.body["issue_body_status"] == "complete"

    r_ui = app.dispatch("GET", "/ui/api/projects/alpha/tasks/gh-101/detail")
    assert r_ui.status == 200
    assert r_ui.body["issue_body"] == rich_body
    assert "GitHub Issue 离线快照" in r_ui.body["html"]

    md = _format_task_context_markdown(ctx_payload, compact=False)
    assert "离线缓存中文与 emoji 🚀" in md

    # P0-3 Security: project beta MUST NOT spoof server-reserved keys via public POST /tasks
    r_spoof = app.dispatch(
        "POST",
        "/v1/projects/beta/tasks",
        raw_body=json.dumps(
            {
                "task_id": "evil-1",
                "title": "Spoof attempt",
                "context": {"description_cas_sha256": digest, "local_number": 999},
            }
        ).encode(),
    )
    assert r_spoof.status == 400
    assert "reserved" in r_spoof.body["message"].lower()

    # Even if a rogue digest is forced into beta's SQLite row directly, cas_pins ownership check blocks cross-project read!
    app.tasks.add_task("beta", TaskSpec(task_id="evil-2", title="Direct DB spoof"))
    with db.write() as conn:
        row = conn.execute(
            "SELECT context_json FROM tasks WHERE project_id='beta' AND task_id='evil-2'"
        ).fetchone()
        raw_ctx = json.loads(row["context_json"])
        raw_ctx["description_cas_sha256"] = digest
        conn.execute(
            "UPDATE tasks SET context_json=? WHERE project_id='beta' AND task_id='evil-2'",
            (json.dumps(raw_ctx),),
        )
    leak_check = app.tasks.read_task_text("beta", "evil-2", "description")
    assert leak_check["status"] == "missing_cas"
    assert leak_check["text"] is None

    # P1-4 + P2-3 Dual-slot shared digest survives forced CAS sweep while an unpinned control blob of the same age IS deleted!
    import os
    control_blob = cas.put_text("unpinned garbage blob that must be evicted")
    app.tasks.update_task("alpha", "gh-101", description=rich_body)
    assert app.tasks.get("alpha", "gh-101").context["description_cas_sha256"] == digest
    # Clear description slot (removes description pin), issue_body pin MUST keep CAS blob alive!
    app.tasks.update_task("alpha", "gh-101", description="")
    old_ts = time.time() - 7200.0
    for f in (cas.root / "objects").rglob("*"):
        if f.is_file():
            os.utime(f, (old_ts, old_ts))
    sweep_res = cas.sweep(max_age_seconds=3600.0, min_grace_seconds=0.0, pinned_provider=db.active_cas_digests)
    assert sweep_res["removed_objects"] >= 1
    assert not cas.exists(control_blob.sha256)
    assert cas.exists(digest)
    after_gc = app.tasks.read_task_text("alpha", "gh-101", "issue_body")
    assert after_gc["status"] == "complete"
    assert after_gc["text"] == rich_body


def test_issue_sync_pagination_pr_mixed_and_multipage_304_safety(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "sync.sqlite3", cas=cas)
    projects = ProjectRegistry(db)
    tasks = TaskBoard(db)

    # Setup catalog with unaccepted node bound to #500
    catalog_inline = {
        "version": 1,
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "Core",
                "nodes": [
                    {
                        "id": "N1",
                        "code": "CORE-01",
                        "weight": 10,
                        "earned": 0,
                        "outcome": "Must pass acceptance",
                        "issues": [500],
                    }
                ],
            }
        ],
    }
    projects.register(
        _make_gh_project(
            "demo",
            "acme/demo",
            config={"delivery_mode": "local_main", "goal_catalog": {"inline": catalog_inline}},
        )
    )
    tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-999",
            title="Page 2 open issue",
            context={"source": "github_issue", "issue_number": 999},
        ),
    )

    # P0-1a: Real GitHubProvider.list_issues_snapshot with 99 issues + 1 PR on max_pages=1 -> complete MUST be False!
    mixed_rows = [
        {"number": i, "title": f"Issue {i}", "state": "open", "body": f"Body {i}"}
        for i in range(1, 100)
    ] + [
        {"number": 1000, "title": "PR 1000", "state": "open", "pull_request": {"url": "https://api.github.com/..."}}
    ]
    gh_real = GitHubProvider(gh_exec=lambda args: mixed_rows)
    snap = gh_real.list_issues_snapshot(projects.get("demo").spec, state="open", max_pages=1)
    assert len(snap.issues) == 99
    assert snap.complete is False

    rep_incomplete = sync_issues_to_board(projects, tasks, gh_real, "demo", max_pages=1)
    assert rep_incomplete["completed"] == []
    assert tasks.get("demo", "gh-999").state == "ready"  # NOT falsely closed!
    assert any("incomplete" in w for w in rep_incomplete["warnings"])

    # P0-1b: Multi-page 200 + 304 -> all_not_modified MUST be False; page-2 issues NOT falsely closed!
    gh_fake = _FakeGitHubProvider()
    gh_fake.pages_result = GitHubIssuesPageResult(
        issues=(_gh_issue(number=1, title="Issue 1", state="open", body="hello"),),
        complete=False,
        all_not_modified=False,
        pages_fetched=2,
    )
    rep_mp = sync_issues_to_board(projects, tasks, gh_fake, "demo", max_pages=2)
    assert rep_mp["not_modified"] is False
    assert tasks.get("demo", "gh-999").state == "ready"

    # P0-1c: 304 fast-path verifies healthy cached issue_body CAS blob!
    gh_fake.pages_result = GitHubIssuesPageResult(
        issues=(
            _gh_issue(number=1, title="Issue 1", state="open", body="hello"),
            _gh_issue(number=999, title="Page 2 open issue", state="open", body="body 999"),
        ),
        complete=True,
        all_not_modified=False,
        pages_fetched=1,
    )
    sync_issues_to_board(projects, tasks, gh_fake, "demo")
    # Now delete gh-1's CAS file to simulate missing CAS snapshot
    digest_1 = tasks.get("demo", "gh-1").context["issue_body_cas_sha256"]
    for f in (cas.root / "objects").rglob(f"{digest_1}*"):
        f.unlink()
    gh_fake.pages_result = GitHubIssuesPageResult(
        issues=(), complete=True, all_not_modified=True, pages_fetched=1
    )
    rep_304_unhealthy = sync_issues_to_board(projects, tasks, gh_fake, "demo")
    assert rep_304_unhealthy["not_modified"] is False
    assert any("missing cached issue_body" in w for w in rep_304_unhealthy["warnings"])

    # P0-1d: state="all" pulling closed issue #500 bound to unaccepted catalog node -> awaiting_acceptance (NOT done!)
    gh_fake.pages_result = GitHubIssuesPageResult(
        issues=(_gh_issue(number=500, title="Goal issue closed externally", state="closed", body="done?"),),
        complete=True,
        all_not_modified=False,
        pages_fetched=1,
    )
    rep_closed = sync_issues_to_board(projects, tasks, gh_fake, "demo", state="all")
    assert tasks.get("demo", "gh-500").state == "awaiting_acceptance"
    assert "gh-500" not in rep_closed["completed"]


def test_first_class_local_tasks_numbering_prefixes_optimistic_edit_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "local.sqlite3", cas=cas)
    catalog_inline = {
        "version": 1,
        "groups": [
            {
                "id": "G-RES",
                "code": "RESEARCH",
                "name": "Research Track",
                "nodes": [
                    {
                        "id": "R-01",
                        "code": "RESEARCH-01",
                        "weight": 10,
                        "earned": 0,
                        "outcome": "Budget model",
                        "tasks": [],
                    }
                ],
            }
        ],
    }
    app = ControlPlaneApp(db)
    app.projects.register(
        _make_gh_project(
            "demo",
            "local/demo",
            provider="local",
            config={"goal_catalog": {"inline": catalog_inline}},
        )
    )

    # Simulate legacy rows inserted before local_number existed (local_number IS NULL)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="research02-construction-round-budgets",
            title="RESEARCH-02 Construction Round Budgets",
            description="本地研究任务说明：支持断网开发。",
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="review-2242a0d6ce",
            title="Fix lock leak in watcher",
            labels=("review:out-of-scope",),
            context={"source": "acceptance_proposal"},
        ),
    )
    with db.write() as conn:
        for row in conn.execute("SELECT task_id, context_json FROM tasks WHERE project_id='demo'").fetchall():
            c = json.loads(row["context_json"])
            c.pop("local_number", None)
            conn.execute(
                "UPDATE tasks SET local_number=NULL, context_json=? WHERE project_id='demo' AND task_id=?",
                (json.dumps(c), row["task_id"]),
            )
        conn.execute("DELETE FROM kv_state WHERE project_id='demo' AND namespace='task_seq' AND key='local_number'")

    # Startup reconciliation backfills monotonic local numbers idempotently
    reconcile_info = app.reconcile_on_startup()
    assert reconcile_info["local_task_numbers_initialized"]["demo"] == 2
    t_res = app.tasks.get("demo", "research02-construction-round-budgets")
    t_rev = app.tasks.get("demo", "review-2242a0d6ce")
    assert {t_res.local_number, t_rev.local_number} == {1, 2}

    # Namespace conflict protection: canonical T-1 cannot hijack slug task that already holds local_number=1!
    with pytest.raises(ConflictError):
        app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Hijack attempt"))

    # Auto-assigned task_id when omitted (both v1 API and UI API), with large >256KiB UTF-8 payload!
    big_desc = ("中文规格说明 🚀\n" * 16000)[:50000]  # ~100KB+ UTF-8, tests UTF-8 lossless round-trip
    r_auto1 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps(
            {
                "title": "Auto numbered task",
                "description": big_desc,
                "labels": ["domain:ops", "env:local"],
            },
            ensure_ascii=False,
        ).encode("utf-8"),
    )
    assert r_auto1.status == 201
    assert r_auto1.body["task"]["task_id"] == "T-3"
    assert r_auto1.body["task"]["local_number"] == 3
    r_show3 = app.dispatch("GET", "/v1/projects/demo/tasks/T-3")
    assert r_show3.status == 200
    assert r_show3.body["description_status"] == "complete"
    assert r_show3.body["description"] == big_desc.strip()

    r_auto2 = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks",
        raw_body=json.dumps({"title": "UI auto task", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_auto2.status == 201
    assert r_auto2.body["task"]["task_id"] == "T-4"

    # Web UI renders clean semantic prefixes & short numbers without truncating messy slugs/hashes
    r_html = app.dispatch("GET", "/ui/projects/demo")
    assert r_html.status == 200
    page = r_html.raw_bytes.decode("utf-8")
    assert f'<span class="id-prefix">RESEARCH</span><span class="id-sep">·</span>T-{t_res.local_number}' in page
    assert f'<span class="id-prefix">REVIEW</span><span class="id-sep">·</span>T-{t_rev.local_number}' in page
    assert '<span class="id-prefix">OPS</span><span class="id-sep">·</span>T-3' in page
    assert 'title="内部编号：research02-construction-round-budgets"' in page
    assert 'data-task-id="research02-construction-round-budgets"' in page

    # Optimistic concurrency guard on description edit (409 on stale sha256)
    cur_sha = app.tasks.get("demo", "T-3").context["description_cas_sha256"]
    r_stale = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/T-3",
        raw_body=json.dumps(
            {"description": "overwrite?", "expected_description_cas_sha256": "0" * 64}
        ).encode(),
    )
    assert r_stale.status == 409

    r_ok = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/T-3",
        raw_body=json.dumps(
            {"description": "updated spec v2", "expected_description_cas_sha256": cur_sha}
        ).encode(),
    )
    assert r_ok.status == 200
    assert app.tasks.read_task_text("demo", "T-3", "description")["text"] == "updated spec v2"

    # P1-7 missing_cas safety: editing title/labels when CAS blob is missing MUST NOT wipe description_cas_sha256
    new_sha = app.tasks.get("demo", "T-3").context["description_cas_sha256"]
    for f in (cas.root / "objects").rglob(f"{new_sha}*"):
        f.unlink()
    assert app.tasks.read_task_text("demo", "T-3", "description")["status"] == "missing_cas"
    r_title_only = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/T-3",
        raw_body=json.dumps({"title": "Renamed safely", "labels": ["domain:ops", "priority:keep"]}).encode(),
    )
    assert r_title_only.status == 200
    assert app.tasks.get("demo", "T-3").context["description_cas_sha256"] == new_sha

    # Local CLI round-trip: add (no --id, --description-file, --label), show, update
    cli_db = tmp_path / "cli_home" / "state.sqlite3"
    desc_file = tmp_path / "spec.md"
    desc_file.write_text("# CLI Spec\n支持从文件读取长正文\n", encoding="utf-8")
    manifest = tmp_path / "p1.json"
    manifest.write_text(
        json.dumps(
            {
                "project_id": "p1",
                "provider": "local",
                "host": "local",
                "repository_id": "repo-p1",
                "repository_slug": "local/p1",
                "default_branch": "main",
                "adapter": "generic.v1",
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["--db", str(cli_db), "project", "register", str(manifest)]) == 0
    capsys.readouterr()
    assert (
        cli_main(
            [
                "--db",
                str(cli_db),
                "task",
                "add",
                "--project",
                "p1",
                "--title",
                "CLI offline task",
                "--description-file",
                str(desc_file),
                "--label",
                "domain:cli",
            ]
        )
        == 0
    )
    out_add = json.loads(capsys.readouterr().out)["task"]
    assert out_add["task_id"] == "T-1"
    assert out_add["local_number"] == 1

    assert cli_main(["--db", str(cli_db), "task", "show", "--project", "p1", "--id", "T-1"]) == 0
    out_show = json.loads(capsys.readouterr().out)
    assert out_show["description"] == "# CLI Spec\n支持从文件读取长正文\n"
    assert out_show["description_status"] == "complete"
    assert out_show["task"]["context"]["labels"] == ["domain:cli"]

    assert (
        cli_main(
            [
                "--db",
                str(cli_db),
                "task",
                "update",
                "--project",
                "p1",
                "--id",
                "T-1",
                "--clear-description",
                "--label",
                "domain:core",
            ]
        )
        == 0
    )
    out_upd = json.loads(capsys.readouterr().out)
    assert out_upd["changed"] is True
    assert "description" in out_upd["diff"]
    assert "labels" in out_upd["diff"]


def test_goal_catalog_tasks_binding_progress_governance_and_stale_pass_guard(tmp_path: Path) -> None:
    catalog_v1 = {
        "version": 1,
        "gate_label": "上线准入",
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "Core Capabilities",
                "nodes": [
                    {
                        "id": "N1",
                        "code": "CORE-01",
                        "weight": 10,
                        "earned": 0,
                        "outcome": "Offline local capability",
                        "issues": [101],
                        "tasks": ["gh-101", "local-core"],
                    },
                    {
                        "id": "N2",
                        "code": "CORE-02",
                        "weight": 10,
                        "earned": 0,
                        "outcome": "Second capability bound to same local task",
                        "tasks": ["local-core", "missing-local"],
                    },
                    {
                        "id": "N3",
                        "code": "CORE-03",
                        "weight": 5,
                        "earned": 0,
                        "outcome": "Dangling unaccepted local capability",
                        "tasks": ["missing-only"],
                    },
                ],
            }
        ],
    }
    bare, work, base_sha = _init_git_repo_with_catalog(tmp_path, catalog_v1)
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "goal.sqlite3", cas=cas)
    app = ControlPlaneApp(db)
    app.projects.register(
        _make_gh_project(
            "demo",
            "local/demo",
            provider="local",
            config={
                "delivery_mode": "local_main",
                "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                "goal_catalog": {
                    "repo_path": str(bare),
                    "repo_relpath": "docs/acceptance-catalog.json",
                    "ref": "refs/heads/main",
                },
                "review": {"post_land": {"human_signoff_items": ["N1"]}},
            },
        )
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-101",
            title="GH Task 101",
            context={"source": "github_issue", "issue_number": 101},
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="local-core",
            title="Local Core Task",
            description="Initial spec v1",
        ),
    )
    app.tasks.mark_awaiting_acceptance("demo", "gh-101", summary={"commit_sha": base_sha})
    app.tasks.mark_awaiting_acceptance("demo", "local-core", summary={"commit_sha": base_sha})

    # Alignment deduplicates gh-101 & #101, binds local-core to N1 & N2, and flags missing-local!
    cat = parse_goal_catalog(catalog_v1)
    al = compute_goal_alignment(cat, app.tasks.list_tasks("demo"))
    assert al["task_alignment"]["gh-101"]["track"] == "goal"
    assert al["task_alignment"]["local-core"]["track"] == "goal"
    assert al["task_alignment"]["local-core"]["remaining_weight"] == 20
    assert any(d["kind"] == "dangling_unaccepted_item" for d in al["drifts"])

    # UI top progress bar: N1 is full awaiting (10 pts, both gh-101 & local-core landed),
    # while N2 has missing-local -> MUST be partial awaiting (10 pts), NOT full awaiting 20 pts!
    r_ui = app.dispatch("GET", "/ui/projects/demo")
    assert r_ui.status == 200
    ui_html = r_ui.raw_bytes.decode("utf-8")
    assert "已合入，待验收 10 分" in ui_html
    assert "另有 10 分部分已合入" in ui_html
    # Scorecard renders both #101 and local short ID T-1 without duplicating gh-101!
    assert "#101" in ui_html
    assert "T-1" in ui_html

    # Governance diff detects `tasks` changes in catalog_v2
    catalog_v2 = json.loads(json.dumps(catalog_v1))
    catalog_v2["groups"][0]["nodes"][1]["tasks"] = ["local-core", "local-extra"]
    gov_err, gov = validate_catalog_governance_diff(catalog_v1, catalog_v2)
    assert gov_err is None
    assert "local-extra" in gov["affected_tasks"]
    assert "missing-local" in gov["affected_tasks"]

    # P0-4a: Stale PASS guard — modifying description during review MUST block awarding stale verdict!
    from dcp.core.schema import sha256_json
    from dcp.executors.acceptance_reviewer import evaluate_batch_trigger

    old_desc_sha = app.tasks.get("demo", "local-core").context["description_cas_sha256"]
    cur_ac_sha = sha256_json(list(app.tasks.get("demo", "local-core").acceptance))
    app.tasks.update_task("demo", "local-core", description="Changed spec v2 mid-review")
    r_stale_pass = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "task_ids": ["local-core"],
                "reviewed_snapshots": {
                    "local-core": {
                        "commit_sha": base_sha,
                        "description_cas_sha256": old_desc_sha,
                        "issue_body_cas_sha256": None,
                        "acceptance_sha256": cur_ac_sha,
                        "node_ids": ["N1", "N2"],
                    }
                },
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "rev_a", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "local-core", "verdict": "pass", "summary": "LGTM", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r_stale_pass.status == 200
    settlements = r_stale_pass.body["summary"]["settlements"]
    assert settlements["local-core"]["action"] == "stale_review_requeue_needed"
    assert app.tasks.get("demo", "local-core").state == "awaiting_acceptance"

    # P0-3b: Incomplete snapshot (missing issue_body_cas_sha256 / acceptance_sha256) MUST also be rejected!
    cur_desc_sha = app.tasks.get("demo", "local-core").context["description_cas_sha256"]
    r_incomplete_snap = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "task_ids": ["local-core"],
                "reviewed_snapshots": {
                    "local-core": {
                        "commit_sha": base_sha,
                        "description_cas_sha256": cur_desc_sha,
                        "node_ids": ["N1"],
                    }
                },
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "rev_a", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "local-core", "verdict": "pass", "summary": "incomplete snap", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r_incomplete_snap.status == 200
    assert r_incomplete_snap.body["summary"]["settlements"]["local-core"]["reason"] == "missing_or_incomplete_review_snapshot"
    assert app.tasks.get("demo", "local-core").state == "awaiting_acceptance"

    # P0-4b: Fresh PASS with complete 5-field snapshot on N1 (human signoff) + operator approves ONLY N1
    # -> task returns to awaiting_acceptance AND re-enters automated review trigger for remaining N2 (P1-4)!
    r_fresh = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "task_ids": ["local-core"],
                "reviewed_snapshots": {
                    "local-core": {
                        "commit_sha": base_sha,
                        "description_cas_sha256": cur_desc_sha,
                        "issue_body_cas_sha256": None,
                        "acceptance_sha256": cur_ac_sha,
                        "node_ids": ["N1"],
                    }
                },
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "rev_a", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "local-core", "verdict": "pass", "summary": "N1 verified", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r_fresh.status == 200
    assert app.tasks.get("demo", "local-core").state == "escalated"  # awaits human signoff for N1

    # P0-4c: Modifying task spec BEFORE operator clicks approve_accept MUST reject with 409 and re-queue for review!
    app.tasks.update_task("demo", "local-core", description="Changed spec v3 before signoff")
    r_approve_drifted = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/local-core/decision",
        raw_body=json.dumps({"action": "approve_accept", "custom_note": "Stale signoff"}).encode(),
    )
    assert r_approve_drifted.status == 409
    assert app.tasks.get("demo", "local-core").state == "awaiting_acceptance"

    # Re-pass on latest spec v3, then approve N1 -> task returns to awaiting_acceptance & re-enters queue for N2!
    v3_desc_sha = app.tasks.get("demo", "local-core").context["description_cas_sha256"]
    r_fresh2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "task_ids": ["local-core"],
                "reviewed_snapshots": {
                    "local-core": {
                        "commit_sha": base_sha,
                        "description_cas_sha256": v3_desc_sha,
                        "issue_body_cas_sha256": None,
                        "acceptance_sha256": cur_ac_sha,
                        "node_ids": ["N1"],
                    }
                },
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "rev_a", "cli": "agy", "model": "m1", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "local-core", "verdict": "pass", "summary": "N1 verified v3", "findings": [], "questions": []}
                            ]
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r_fresh2.status == 200
    assert app.tasks.get("demo", "local-core").state == "escalated"

    r_approve = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/local-core/decision",
        raw_body=json.dumps({"action": "approve_accept", "custom_note": "Approve N1 only"}).encode(),
    )
    assert r_approve.status == 200
    # N1 awarded, N2 still unaccepted -> local-core returns to awaiting_acceptance (NOT premature done!)
    lc_after = app.tasks.get("demo", "local-core")
    assert lc_after.state == "awaiting_acceptance"
    # P1-4: local-core MUST be eligible in evaluate_batch_trigger (NOT stranded in unclassified!)
    trig = evaluate_batch_trigger([lc_after.to_dict()], batch_size=1)
    assert "local-core" in trig["task_ids"]
    assert "local-core" not in trig["unclassified_task_ids"]


def test_local_edit_drift_protection_revision_fence_labels_deps_and_dag_guard(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "drift.sqlite3", cas=cas)
    app = ControlPlaneApp(db)
    app.projects.register(_make_gh_project("demo", "acme/demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Local upstream dep"))

    orig_body = (
        "## Background\nOriginal background must stay intact.\n\n"
        "## Acceptance Criteria\n- [ ] Old criterion\n\n"
        "## Notes\nFooter notes stay intact.\n"
    )
    fake_gh = _FakeGitHubProvider()
    orig_issue = _gh_issue(
        number=50,
        title="Remote Title v1",
        state="open",
        body=orig_body,
        html_url="https://github.com/acme/demo/issues/50",
        labels=("P2", "area:old"),
    )
    fake_gh.issues_by_num[50] = orig_issue
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(orig_issue,), complete=True, all_not_modified=False, pages_fetched=1
    )
    sync_issues_to_board(app.projects, app.tasks, fake_gh, "demo")

    # Strict bool check: sync_github="false" MUST return 400!
    r_bad_bool = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/gh-50",
        raw_body=json.dumps({"title": "Local Title", "sync_github": "false"}).encode(),
    )
    assert r_bad_bool.status == 400

    # Edit locally WITHOUT sync_github across title, labels, acceptance, depends_on (including local T-1!)
    r_local = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/gh-50",
        raw_body=json.dumps(
            {
                "title": "Local Protected Title",
                "labels": ["P1", "area:new"],
                "acceptance": ["- [ ] New local criterion"],
                "depends_on": ["T-1"],
            }
        ).encode(),
    )
    assert r_local.status == 200
    drift = app.tasks.get("demo", "gh-50").context["local_edit_drift"]
    assert drift["synced_to_github"] is False
    assert set(drift["fields"]) >= {"title", "labels", "acceptance", "depends_on"}

    # Pull stale/different remote issue -> local drifted fields MUST NOT be overwritten!
    remote_v2 = _gh_issue(
        number=50,
        title="Remote Overwrite Attempt",
        state="open",
        body=orig_body + "\nOwned paths: `src/fresh/`\n",
        html_url="https://github.com/acme/demo/issues/50",
        labels=("P2", "area:stale"),
    )
    fake_gh.issues_by_num[50] = remote_v2
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(remote_v2,), complete=True, all_not_modified=False, pages_fetched=1
    )
    rep_pull = sync_issues_to_board(app.projects, app.tasks, fake_gh, "demo")
    assert any(item["task_id"] == "gh-50" for item in rep_pull["preserved_local_drift"])
    t50 = app.tasks.get("demo", "gh-50")
    assert t50.title == "Local Protected Title"
    assert t50.context["labels"] == ["P1", "area:new"]
    assert t50.depends_on == ("T-1",)
    assert t50.acceptance == ("- [ ] New local criterion",)
    # Non-drifted field (owned_paths) STILL synced cleanly!
    assert t50.owned_paths == ("src/fresh",)

    # Concurrent edit during GitHub writeback: simulate priority edit mid-flight -> revision-fenced clear preserves priority drift!
    def _mid_flight_edit(_rec: dict[str, Any]) -> None:
        r_mid = app.dispatch(
            "PATCH",
            "/v1/projects/demo/tasks/gh-50",
            raw_body=json.dumps({"priority": 10}).encode(),
        )
        assert r_mid.status == 200

    fake_gh.on_update_hook = _mid_flight_edit
    wb = sync_task_update_to_github(
        app.projects,
        app.tasks,
        fake_gh,
        "demo",
        "gh-50",
    )
    assert wb["synced"] is True
    assert len(fake_gh.update_calls) == 1
    call = fake_gh.update_calls[0]
    assert call["title"] == "Local Protected Title"
    assert call["labels"] == ["P1", "area:new"]
    # Heading-scoped acceptance block updated while Background & Notes remain intact!
    assert "Original background must stay intact." in call["body"]
    assert "Footer notes stay intact." in call["body"]
    assert "New local criterion" in call["body"]
    assert "Old criterion" not in call["body"]

    # Revision fence: earlier fields cleared, concurrent `priority` edit preserved in drift!
    drift_after = app.tasks.get("demo", "gh-50").context["local_edit_drift"]
    assert drift_after["synced_to_github"] is False
    assert drift_after["fields"] == ["priority"]

    # Local task dependency parsing (`Depends on: T-1, #50`) + DAG cycle & path-lease guards in upsert_external_task
    meta = parse_issue_task_metadata(
        _gh_issue(number=99, title="Meta test", body="Depends on: T-1, #50, feat-alpha\nOwned paths: `src/a.py`\n")
    )
    assert set(meta["depends_on"]) == {"T-1", "gh-50", "feat-alpha"}

    # Active lease conflict & 2-node DAG cycle guards on remote update pull
    app.tasks.add_task("demo", TaskSpec(task_id="T-lock", title="Locked", owned_paths=("src/locked/",)))
    app.tasks.claim_task("demo", "T-lock", owner_thread="w1", harness="codex")
    t51_init = _gh_issue(number=51, title="Task 51", state="open", body="Initial body")
    t52_init = _gh_issue(number=52, title="Task 52", state="open", body="Depends on: #51\n")
    fake_gh.issues_by_num[51] = t51_init
    fake_gh.issues_by_num[52] = t52_init
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(remote_v2, t51_init, t52_init), complete=True, all_not_modified=False, pages_fetched=1
    )
    sync_issues_to_board(app.projects, app.tasks, fake_gh, "demo")
    assert app.tasks.get("demo", "gh-52").depends_on == ("gh-51",)

    # Now remote edits #51 to depend on #52 (2-node cycle!) AND overlap T-lock's active path lease!
    t51_bad = _gh_issue(
        number=51,
        title="Task 51",
        state="open",
        body="Owned paths: `src/locked/file.py`\nDepends on: #52\n",
    )
    fake_gh.issues_by_num[51] = t51_bad
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(remote_v2, t51_bad, t52_init), complete=True, all_not_modified=False, pages_fetched=1
    )
    rep_guard = sync_issues_to_board(app.projects, app.tasks, fake_gh, "demo")
    assert any("dependency cycle" in w and "gh-51" in w for w in rep_guard["warnings"])
    assert any("overlaps" in w and "gh-51" in w for w in rep_guard["warnings"])
    t51 = app.tasks.get("demo", "gh-51")
    assert "gh-52" not in t51.depends_on
    assert t51.owned_paths == ()


def test_github_pending_close_compensation_uncertain_receipt_rework_and_hol_isolation(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "comp.sqlite3", cas=cas)
    projects = ProjectRegistry(db)
    tasks = TaskBoard(db)

    catalog_inline = {
        "version": 1,
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "Core",
                "nodes": [
                    {
                        "id": "N-DONE",
                        "code": "CORE-01",
                        "weight": 10,
                        "earned": 10,
                        "outcome": "Already accepted",
                        "issues": [15],
                    }
                ],
            }
        ],
    }
    projects.register(
        _make_gh_project(
            "demo",
            "acme/demo",
            config={"delivery_mode": "local_main", "goal_catalog": {"inline": catalog_inline}},
        )
    )
    fake_gh = _FakeGitHubProvider()
    for n in (10, 11, 12, 13, 14, 15):
        fake_gh.issues_by_num[n] = _gh_issue(
            number=n, title=f"Issue {n}", state="open", body=f"Body {n}", html_url=f"https://github.com/acme/demo/issues/{n}"
        )
        tasks.add_task(
            "demo",
            TaskSpec(
                task_id=f"gh-{n}",
                title=f"Issue {n}",
                context={"source": "github_issue", "issue_number": n},
            ),
        )

    # First run a healthy 200 open sync so last_open_ok is recorded for 304 fast-path verification
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=tuple(fake_gh.issues_by_num.values()), complete=True, all_not_modified=False, pages_fetched=1
    )
    sync_issues_to_board(projects, tasks, fake_gh, "demo", now=500.0)

    # P0-2a: Complete gh-10 while GitHub returns transient 503 -> write-ahead `uncertain` persisted & replayed cleanly on 304 recovery!
    tasks.complete_task("demo", "gh-10", summary={"note": "done offline"}, queue_github_close=True, now=900.0)
    fake_gh.fail_comment[10] = UnavailableError("503 outage", http_status_code=503, error_kind="server_error", retryable=True)
    res_10_fail = sync_task_completion_best_effort(projects, tasks, fake_gh, "demo", "gh-10", now=1000.0)
    assert res_10_fail["synced"] is False
    # Write-ahead durability (P0-2): once comment POST is attempted, state stays `uncertain` until verified!
    assert tasks.get("demo", "gh-10").context["github_pending_close"]["state"] == "uncertain"

    # GitHub recovers -> 304 sync still replays pending closures cleanly!
    fake_gh.fail_comment.pop(10)
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=tuple(fake_gh.issues_by_num.values()), complete=True, all_not_modified=True, pages_fetched=1
    )
    rep_rec = sync_issues_to_board(projects, tasks, fake_gh, "demo", now=2000.0)
    assert rep_rec["not_modified"] is True
    assert any(r["task_id"] == "gh-10" for r in rep_rec["replayed_closures"])
    assert tasks.get("demo", "gh-10").context.get("github_pending_close") is None
    assert tasks.get("demo", "gh-10").context.get("github_synced_done") is True
    assert 10 in fake_gh.close_calls

    # P1-2: Reworking gh-10 after gen-1 close and completing again (gen-2) MUST queue a fresh pending close!
    tasks.requeue_task("demo", "gh-10", note="rework after close", now=2100.0)
    assert tasks.get("demo", "gh-10").state == "ready"
    assert tasks.get("demo", "gh-10").context.get("reopened_locally") is True
    # P0-1: Stale replay targeting gen-1 on a `ready` reworked task MUST NOT post comment or close!
    calls_before_stale = (len(fake_gh.comment_calls), len(fake_gh.close_calls))
    res_stale_replay = sync_task_completion_best_effort(
        projects, tasks, fake_gh, "demo", "gh-10", expected_generation=1, now=2150.0
    )
    assert res_stale_replay["synced"] is False
    assert (len(fake_gh.comment_calls), len(fake_gh.close_calls)) == calls_before_stale

    tasks.complete_task("demo", "gh-10", summary={"note": "done gen 2"}, queue_github_close=True, now=2200.0)
    t10_g2 = tasks.get("demo", "gh-10")
    assert t10_g2.context["completion_gen"] == 2
    assert t10_g2.context["github_pending_close"]["generation"] == 2
    rep_g2 = replay_pending_github_closures(projects, tasks, fake_gh, "demo", now=2300.0)
    assert any(r["task_id"] == "gh-10" for r in rep_g2["replayed"])
    assert tasks.get("demo", "gh-10").context["github_synced_done_gen"] == 2

    # P0-2b: Comment succeeds remotely, then close times out -> uncertain; next replay detects receipt comment and skips duplicate comment!
    tasks.complete_task("demo", "gh-11", summary={"note": "done"}, queue_github_close=True, now=2900.0)
    fake_gh.fail_close[11] = UnavailableError("timeout", error_kind="timeout", retryable=True)
    res_11_unc = sync_task_completion_best_effort(projects, tasks, fake_gh, "demo", "gh-11", now=3000.0)
    assert res_11_unc["synced"] is False
    # Simulate server crash where comment succeeded remotely but local state is `uncertain` with comment_posted=False
    pc11 = dict(tasks.get("demo", "gh-11").context["github_pending_close"])
    pc11["state"] = "uncertain"
    pc11["comment_posted"] = False
    pc11["next_attempt_at"] = 0.0
    tasks.update_task_context("demo", "gh-11", {"github_pending_close": pc11}, now=3100.0)
    assert sum(1 for num, _ in fake_gh.comment_calls if num == 11) == 1

    fake_gh.fail_close.pop(11)
    rep_11 = replay_pending_github_closures(projects, tasks, fake_gh, "demo", now=4000.0)
    assert any(r["task_id"] == "gh-11" for r in rep_11["replayed"])
    # Zero duplicate comment posted!
    assert sum(1 for num, _ in fake_gh.comment_calls if num == 11) == 1
    assert 11 in fake_gh.close_calls

    # P0-2c: Reopened / reworked task MUST invalidate stale pending close generation!
    tasks.complete_task("demo", "gh-12", summary={"note": "done"}, queue_github_close=True, now=4900.0)
    assert tasks.get("demo", "gh-12").context.get("github_pending_close") is not None
    tasks.requeue_task("demo", "gh-12", note="needs rework", now=4950.0)
    assert tasks.get("demo", "gh-12").context.get("github_pending_close") is None
    rep_12 = replay_pending_github_closures(projects, tasks, fake_gh, "demo", now=5000.0)
    assert 12 not in fake_gh.close_calls
    assert rep_12["replayed"] == []

    # P1-8: HOL isolation — permanent 404 on gh-13 MUST NOT block healthy gh-14 in the same batch!
    tasks.complete_task("demo", "gh-13", summary={"note": "done"}, queue_github_close=True, now=5900.0)
    tasks.complete_task("demo", "gh-14", summary={"note": "done"}, queue_github_close=True, now=5901.0)
    fake_gh.fail_comment[13] = UnavailableError("Not Found", http_status_code=404, error_kind="not_found", retryable=False)
    rep_hol = replay_pending_github_closures(projects, tasks, fake_gh, "demo", now=6000.0)
    assert rep_hol["permanent_errors"] == 1
    assert any(r["task_id"] == "gh-14" for r in rep_hol["replayed"])
    assert tasks.get("demo", "gh-13").context["github_pending_close"]["state"] == "permanent_error"
    assert tasks.get("demo", "gh-14").context.get("github_pending_close") is None

    # P0-2d: reconcile_goal_alignment auto-promotion atomically queues github_pending_close!
    tasks.mark_awaiting_acceptance("demo", "gh-15", summary={"note": "landed"})
    rec_goal = reconcile_goal_alignment(projects, tasks, "demo", queue_github_close=True)
    assert "gh-15" in rec_goal["reconciled"]["promoted_to_done"]
    assert tasks.get("demo", "gh-15").state == "done"
    assert tasks.get("demo", "gh-15").context.get("github_pending_close") is not None


def test_astra_review_hardening_auth_ui_cycles_metadata_and_drift_seq(tmp_path: Path) -> None:
    from dcp.core.auth import Authenticator
    from dcp.pipeline.issue_sync import _replace_or_append_acceptance_block

    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "hardening.sqlite3", cas=cas)
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "alpha-only",
                    "token_env": "ALPHA_TOK",
                    "projects": ["alpha"],
                    "scopes": ["projects:read", "tasks:read", "tasks:write", "operations:write"],
                }
            ]
        },
        environ={"ALPHA_TOK": "secret-alpha-token"},
    )
    app = ControlPlaneApp(db, auth=auth)
    app.projects.register(_make_gh_project("alpha", "acme/alpha"))
    app.projects.register(_make_gh_project("beta", "acme/beta"))
    app.tasks.add_task("alpha", TaskSpec(task_id="seed", title="Seed local task", description="Alpha secret spec"))
    app.tasks.add_task("beta", TaskSpec(task_id="beta-1", title="Beta Secret Task", description="Top secret beta body"))

    alpha_hdr = {"authorization": "Bearer secret-alpha-token"}

    # P0-5: Project-scoped Bearer token MUST NOT read another project's TaskBoard HTML or see it in sidebar!
    r_beta_ui = app.dispatch("GET", "/ui/projects/beta", headers=alpha_hdr)
    assert r_beta_ui.status == 403
    r_alpha_ui = app.dispatch("GET", "/ui/projects/alpha", headers=alpha_hdr)
    assert r_alpha_ui.status == 200
    alpha_html = r_alpha_ui.raw_bytes.decode("utf-8")
    assert "Seed local task" in alpha_html
    assert "Beta Secret Task" not in alpha_html
    assert "Top secret beta body" not in alpha_html

    # P0-7: Generic POST /v1/projects/{pid}/operations MUST reject `kind="deliver"`
    r_gen_deliv = app.dispatch(
        "POST",
        "/v1/projects/alpha/operations",
        headers=alpha_hdr,
        raw_body=json.dumps(
            {
                "operation_id": "op-bypass",
                "aggregate_key": "branch:main",
                "kind": "deliver",
                "payload": {"commit_sha": "a" * 40, "changed_files": []},
            }
        ).encode(),
    )
    assert r_gen_deliv.status == 400

    # P1-11: Public POST /tasks rejects `gh-<N>` task_id and `source` / `issue_number` context spoofing
    r_gh_id = app.dispatch(
        "POST",
        "/v1/projects/alpha/tasks",
        headers=alpha_hdr,
        raw_body=json.dumps({"task_id": "gh-888", "title": "Spoof gh id"}).encode(),
    )
    assert r_gh_id.status == 400
    r_gh_src = app.dispatch(
        "POST",
        "/v1/projects/alpha/tasks",
        headers=alpha_hdr,
        raw_body=json.dumps({"title": "Spoof source", "context": {"source": "github_issue", "issue_number": 7}}).encode(),
    )
    assert r_gh_src.status == 400

    # P1-10: Strict boolean check on /complete
    r_bad_comp = app.dispatch(
        "POST",
        "/v1/projects/alpha/tasks/seed/complete",
        headers=alpha_hdr,
        raw_body=json.dumps({"sync_github": "false"}).encode(),
    )
    assert r_bad_comp.status == 400

    # P0-6: reconcile_external_close CAS defers cleanly if task was claimed concurrently!
    app.tasks.add_task(
        "alpha",
        TaskSpec(task_id="gh-70", title="Race task", context={"source": "github_issue", "issue_number": 70}),
    )
    claimed = app.tasks.claim_task("alpha", "gh-70", owner_thread="w1", harness="codex")
    _, race_act = app.tasks.reconcile_external_close(
        "alpha",
        "gh-70",
        expected_state="ready",
        expected_claim_token=None,
        has_unaccepted_goal=False,
        summary={"closed_externally_on_github": True},
    )
    assert race_act == "state_changed"
    assert app.tasks.get("alpha", "gh-70").state == "claimed"
    assert app.tasks.get("alpha", "gh-70").claim_token == claimed.claim_token

    # P1-6: Monotonic local_edit_drift_seq never resets to 1 after clearing drift
    app.tasks.update_task(
        "alpha", "gh-70", title="Local Edit v1", track_github_drift_fields=frozenset({"title"})
    )
    d1 = app.tasks.get("alpha", "gh-70").context["local_edit_drift"]
    assert d1["revision"] == 1
    app.tasks.clear_github_drift_fields("alpha", "gh-70", synced_fields={"title"}, max_revision=1)
    assert app.tasks.get("alpha", "gh-70").context["local_edit_drift"] is None
    app.tasks.update_task(
        "alpha", "gh-70", title="Local Edit v2", track_github_drift_fields=frozenset({"title"})
    )
    d2 = app.tasks.get("alpha", "gh-70").context["local_edit_drift"]
    assert d2["revision"] >= 2
    # Late stale confirmation with max_revision=1 MUST NOT erase rev-2 drift!
    app.tasks.clear_github_drift_fields("alpha", "gh-70", synced_fields={"title"}, max_revision=1)
    assert app.tasks.get("alpha", "gh-70").context["local_edit_drift"]["fields"] == ["title"]

    # P1-7: Initial import of two mutually dependent issues MUST NOT create permanent pending cycle deadlock!
    fake_gh = _FakeGitHubProvider()
    i61 = _gh_issue(number=61, title="Cycle A", body="Depends on: #62\n")
    i62 = _gh_issue(number=62, title="Cycle B", body="Depends on: #61\n")
    fake_gh.issues_by_num[61] = i61
    fake_gh.issues_by_num[62] = i62
    fake_gh.pages_result = GitHubIssuesPageResult(
        issues=(i61, i62), complete=True, all_not_modified=False, pages_fetched=1
    )
    rep_cyc = sync_issues_to_board(app.projects, app.tasks, fake_gh, "alpha")
    assert any("cyclic" in w for w in rep_cyc["warnings"])
    assert not (
        "gh-62" in app.tasks.get("alpha", "gh-61").depends_on
        and "gh-61" in app.tasks.get("alpha", "gh-62").depends_on
    )

    # P1-8: Priority: 2 vs Priority: P2, `Depends on: seed`, and non-destructive acceptance append
    meta_num = parse_issue_task_metadata(
        _gh_issue(number=71, title="Num prio", body="Priority: 2\nDepends on: seed\n"),
        known_task_ids={"seed"},
    )
    assert meta_num["priority"] == 2
    assert meta_num["depends_on"] == ("seed",)
    meta_p2 = parse_issue_task_metadata(_gh_issue(number=72, title="Label prio", body="Priority: P2\n"))
    assert meta_p2["priority"] == 60

    unrelated_body = "## Rollout Checklist\n- [ ] Notify ops\n\n## Details\nKeep me.\n"
    patched_body = _replace_or_append_acceptance_block(unrelated_body, ("- [ ] Unit tests pass",))
    assert "- [ ] Notify ops" in patched_body
    assert "## Acceptance Criteria" in patched_body
    assert "- [ ] Unit tests pass" in patched_body
    meta_scoped = parse_issue_task_metadata(_gh_issue(number=73, title="Scoped AC", body=patched_body))
    assert meta_scoped["acceptance"] == ("[ ] Unit tests pass",)


def test_semantic_local_ids_rekey_migration_cli_and_ui_category_selectors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dcp.core.tasks import resolve_prefix_for_labels
    from dcp.server.ui import UI_JS

    prefix_rules = [
        {"label": "domain:core", "prefix": "CORE"},
        {"label": "domain:ui", "prefix": "UI"},
        {"label": "layer:L7-runtime-kernel", "prefix": "OPS"},
        {"label": "domain:gh", "prefix": "gh"},  # reserved, must be ignored
    ]

    # Pure prefix resolver respects rule order, case-insensitivity, and skips reserved/invalid prefixes
    assert resolve_prefix_for_labels(["priority:p0", "domain:ui", "domain:core"], prefix_rules) == "CORE"
    assert resolve_prefix_for_labels(["LAYER:L7-RUNTIME-KERNEL"], prefix_rules) == "OPS"
    assert resolve_prefix_for_labels(["domain:gh"], prefix_rules) is None
    assert resolve_prefix_for_labels(["priority:p0"], prefix_rules) is None
    assert resolve_prefix_for_labels(["domain:core"], []) is None

    cas = ContentStore(tmp_path / "cas")
    db = StateDB(tmp_path / "semantic.sqlite3", cas=cas)
    app = ControlPlaneApp(db)
    app.projects.register(
        _make_gh_project(
            "sem",
            "local/sem",
            provider="local",
            config={"delivery_mode": "local_main", "task_display_prefixes": prefix_rules},
        )
    )

    # 1) Auto-assign semantic <PREFIX>-<N> when labels match; fallback to T-<N> when unmatched
    r_core = app.dispatch(
        "POST",
        "/v1/projects/sem/tasks",
        raw_body=json.dumps(
            {
                "title": "Semantic core task",
                "labels": ["domain:core", "priority:p0"],
                "description": "Core semantic spec",
            }
        ).encode("utf-8"),
    )
    assert r_core.status == 201
    assert r_core.body["task"]["task_id"] == "CORE-1"
    assert r_core.body["task"]["local_number"] == 1

    r_ops = app.dispatch(
        "POST",
        "/ui/api/projects/sem/tasks",
        raw_body=json.dumps(
            {
                "title": "UI runtime kernel task",
                "labels": ["layer:L7-runtime-kernel"],
            }
        ).encode("utf-8"),
    )
    assert r_ops.status == 201
    assert r_ops.body["task"]["task_id"] == "OPS-2"
    assert r_ops.body["task"]["local_number"] == 2

    r_plain = app.dispatch(
        "POST",
        "/v1/projects/sem/tasks",
        raw_body=json.dumps(
            {
                "title": "Unclassified fallback task",
                "labels": ["priority:p2"],
            }
        ).encode("utf-8"),
    )
    assert r_plain.status == 201
    assert r_plain.body["task"]["task_id"] == "T-3"
    assert r_plain.body["task"]["local_number"] == 3

    # Reserved gh-<N> still blocked on public POST /tasks (case-insensitive)
    r_gh = app.dispatch(
        "POST",
        "/v1/projects/sem/tasks",
        raw_body=json.dumps({"task_id": "GH-99", "title": "Spoof"}).encode("utf-8"),
    )
    assert r_gh.status == 400

    # 2) Atomic rekey_local_task (rewrites depends_on, path_leases, audit_log, cas_pins)
    app.projects.register(
        _make_gh_project(
            "legacy",
            "local/legacy",
            provider="local",
            config={"delivery_mode": "local_main", "task_display_prefixes": prefix_rules},
        )
    )
    app.tasks.add_task(
        "legacy",
        TaskSpec(
            task_id="T-1",
            title="Legacy core task",
            labels=("domain:core",),
            owned_paths=("src/core/",),
            description="Legacy cold CAS body",
        ),
    )
    app.tasks.add_task(
        "legacy",
        TaskSpec(
            task_id="T-2",
            title="Legacy downstream task",
            depends_on=("T-1",),
            labels=("priority:p1",),
        ),
    )
    app.tasks.add_task(
        "legacy",
        TaskSpec(
            task_id="gh-50",
            title="Linked GitHub issue",
            labels=("domain:core",),
            context={"source": "github_issue", "issue_number": 50},
        ),
    )
    # Generate historical audit row + active path_lease on T-1
    app.tasks.update_task("legacy", "T-1", title="Legacy core task v2", actor="tester")
    app.tasks.claim_task("legacy", "T-1", owner_thread="worker-1", harness="codex")
    assert any(l["task_id"] == "T-1" for l in app.tasks.active_leases("legacy"))

    # Reject rekeying GitHub tasks, existing IDs, or reserved gh-<N>
    with pytest.raises(ValidationError):
        app.tasks.rekey_local_task("legacy", "gh-50", "CORE-50")
    with pytest.raises(ValidationError):
        app.tasks.rekey_local_task("legacy", "T-1", "gh-999")
    with pytest.raises(ConflictError):
        app.tasks.rekey_local_task("legacy", "T-1", "T-2")

    app.tasks.rekey_local_task("legacy", "T-1", "CORE-1")
    app.tasks.rekey_local_task("legacy", "T-2", "UI-2", add_labels=["domain:ui"])
    t_core1 = app.tasks.get("legacy", "CORE-1")
    t_ui2 = app.tasks.get("legacy", "UI-2")
    assert t_core1.local_number == 1
    assert t_core1.context["legacy_task_ids"] == ["T-1"]
    assert t_ui2.depends_on == ("CORE-1",)
    assert t_ui2.context["legacy_task_ids"] == ["T-2"]
    assert set(t_ui2.context["labels"]) == {"priority:p1", "domain:ui"}

    # path_leases, audit_log, and cas_pins all follow CORE-1 atomically
    leases_after = app.tasks.active_leases("legacy")
    assert len(leases_after) == 1
    assert leases_after[0]["task_id"] == "CORE-1"
    assert leases_after[0]["path_prefix"] == "src/core"
    audits = db.list_audit("legacy", entity_type="task", entity_id="CORE-1", limit=20)
    assert any(a["action"] == "task.rekey" for a in audits)
    assert any(a["action"] == "task.update" for a in audits)
    assert db.list_audit("legacy", entity_type="task", entity_id="T-1", limit=20) == []
    desc_after = app.tasks.read_task_text("legacy", "CORE-1", "description")
    assert desc_after["status"] == "complete"
    assert desc_after["text"] == "Legacy cold CAS body"

    # 3) UI rendering: CORE-1 never duplicates prefix (`CORE · CORE-1` / `CORE·CORE-1`),
    #    dialogs contain dynamic category `<select>`, optional task_id, zero inline `style=`, and valid JS
    r_ui = app.dispatch("GET", "/ui/projects/legacy")
    assert r_ui.status == 200
    html_page = r_ui.raw_bytes.decode("utf-8")
    assert 'style="' not in html_page
    assert "style='" not in html_page
    assert '<span class="id-pill id-local" title="内部编号：CORE-1">CORE-1</span>' in html_page
    assert "CORE·CORE-1" not in html_page
    assert "CORE · CORE-1" not in html_page
    assert '<span class="id-prefix">CORE</span><span class="id-sep">·</span>CORE-1' not in html_page
    assert 'id="new-task-category"' in html_page
    assert 'id="edit-task-category"' in html_page
    assert '<option value="domain:core">CORE (domain:core)</option>' in html_page
    assert '<option value="layer:L7-runtime-kernel">OPS (layer:L7-runtime-kernel)</option>' in html_page
    assert '<input name="task_id" class="text-input"' in html_page
    assert "曾用编号：<code>T-1</code>" in html_page

    js_check = subprocess.run(["node", "--check"], input=UI_JS, text=True, capture_output=True)
    assert js_check.returncode == 0, js_check.stderr
