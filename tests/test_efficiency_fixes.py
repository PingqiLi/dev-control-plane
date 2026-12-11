"""Regression tests for DCP v2 core efficiency & reliability fixes.

Covers:
1. Acceptance batch wait-timer immunity against `update_task_context` (`updated_at` bumps).
2. Durable `out_of_scope_proposals` storage, promote-to-task, dismiss, and CSP-clean UI panel.
3. HTTP server `request_queue_size = 128` backlog + concurrent non-conflicting squash/merge CAS.
4. GitHub HTTPS transient network/TLS/502-504 retry strictly limited to idempotent GET/HEAD.
"""

from __future__ import annotations

import io
import json
import ssl
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ConflictError, ProjectSpec, StateDB, TaskSpec, UnavailableError
from dcp.core.contracts import CheckCommand
from dcp.executors import DockerHostExecutor, WorkspaceManager, evaluate_batch_trigger
from dcp.pipeline.merge import merge_local_cas
from dcp.providers import GitHubProvider
from dcp.server import ControlPlaneApp, WorkerPool, create_http_server
from dcp.server.proxy_access import TrustedProxyConfig
from dcp.server.ui import UI_JS


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _make_spec(pid: str = "demo", *, repo_path: Path | None = None, strategy: str = "squash") -> ProjectSpec:
    cfg: dict[str, Any] = {
        "review": {
            "mode": "none",
            "post_land": {
                "batch_size": 4,
                "max_wait_hours": 6.0,
            },
        },
        "merge": {
            "auto_merge": True,
            "strategy": strategy,
            "local_only": True,
            "allow_authorized_skip_ci": True,
        },
    }
    if repo_path is not None:
        cfg["verify"] = {"executor": "local_sandbox", "repo_path": str(repo_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}
    return ProjectSpec(
        project_id=pid,
        provider="local",
        host="localhost",
        repository_id=f"R_{pid}",
        repository_slug=f"org/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def test_acceptance_wait_timer_not_reset_by_update_context(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "timer.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_spec("demo"))

    t0 = 1_700_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="gh-101", title="Landed feature"), now=t0 - 300.0)
    rec = app.tasks.mark_awaiting_acceptance(
        "demo",
        "gh-101",
        summary={"commit_sha": "a" * 40},
        now=t0,
    )
    assert rec.context["awaiting_acceptance_since"] == t0

    # Simulate github_sync or goal-catalog/reconcile bumping updated_at 7 hours later
    t_later = t0 + 7.0 * 3600.0
    bumped = app.tasks.update_task_context(
        "demo",
        "gh-101",
        {"goal_alignment": {"track": "goal", "remaining_weight": 5}},
        now=t_later,
    )
    assert bumped.updated_at == t_later
    assert bumped.context["awaiting_acceptance_since"] == t0

    status = app._acceptance_status_dict("demo", now=t_later)
    assert status["trigger"]["oldest_wait_hours"] == 7.0
    assert status["trigger"]["should_trigger"] is True

    # Legacy awaiting task without awaiting_acceptance_since must still honor landed_at over updated_at
    legacy_tasks = [
        {
            "task_id": "gh-legacy-comp",
            "state": "awaiting_acceptance",
            "updated_at": t_later,
            "context": {"completion_summary": {"commit_sha": "b" * 40, "landed_at": t0 + 1800.0}},
        },
        {
            "task_id": "gh-legacy-commit",
            "state": "awaiting_acceptance",
            "updated_at": t_later,
            "context": {
                "completion_summary": {"commit_sha": "c" * 40},
                "recent_commits": [{"commit_sha": "c" * 40, "landed_at": t0}],
            },
        },
    ]
    legacy_trg = evaluate_batch_trigger(legacy_tasks, batch_size=4, max_wait_hours=6.0, now=t_later)
    assert legacy_trg["oldest_wait_hours"] == 7.0
    assert legacy_trg["should_trigger"] is True

    # Re-entering awaiting_acceptance after rework updates awaiting_acceptance_since to the new entry timestamp
    t_reentry = t0 + 10.0 * 3600.0
    app.tasks.requeue_task("demo", "gh-101", now=t_reentry - 600.0)
    reentered = app.tasks.mark_awaiting_acceptance(
        "demo",
        "gh-101",
        summary={"commit_sha": "d" * 40},
        now=t_reentry,
    )
    assert reentered.context["awaiting_acceptance_since"] == t_reentry
    status2 = app._acceptance_status_dict("demo", now=t_reentry + 1800.0)
    assert status2["trigger"]["oldest_wait_hours"] == 0.5
    assert status2["trigger"]["should_trigger"] is False


def test_durable_out_of_scope_proposals_persistence_promote_dismiss_and_ui(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "proposals.sqlite3")
    proxy = TrustedProxyConfig.from_dict(
        {
            "enabled": True,
            "origin": "https://proxy.example.test",
            "allowed_users": ["alice@example.com"],
        }
    )
    app = ControlPlaneApp(db, proxy_access=proxy)
    app.projects.register(_make_spec("demo"))
    app.tasks.add_task("demo", TaskSpec(task_id="gh-1", title="Reviewed task"))
    app.tasks.mark_awaiting_acceptance("demo", "gh-1", summary={"commit_sha": "1" * 40})

    proxy_get_hdrs = {
        "host": "proxy.example.test",
        "x-forwarded-user": "alice@example.com",
    }
    proxy_post_hdrs = {
        **proxy_get_hdrs,
        "origin": "https://proxy.example.test",
    }

    # Batch 1 produces P1, P0, and P2 out-of-scope proposals -> P0/P1 auto-enqueue directly into unified task queue!
    r1 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        client_host="127.0.0.1", headers=proxy_post_hdrs,
        raw_body=json.dumps(
            {
                "task_ids": ["gh-1"],
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "rev_a", "cli": "agy", "model": "model-a", "effort": "high"},
                        "payload": {
                            "results": [
                                {"task_id": "gh-1", "verdict": "pass", "summary": "ok", "findings": [], "questions": []}
                            ],
                            "out_of_scope_proposals": [
                                {"severity": "P1", "title": "Cleanup legacy flag", "detail": "Unused setting in config"},
                                {"severity": "P0", "title": "Fix lock leak", "detail": "Missing finally release"},
                                {"severity": "P2", "title": "Cosmetic rename", "detail": "Minor naming nit"},
                            ],
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert r1.status == 200
    enqueued = r1.body["summary"]["auto_enqueued_proposals"]
    assert len(enqueued) == 2  # P0 & P1 auto-enqueued; P2 stays in report only

    tasks_by_title = {t.title: t for t in app.tasks.list_tasks("demo")}
    assert "Fix lock leak" in tasks_by_title
    assert tasks_by_title["Fix lock leak"].priority == 10
    assert tasks_by_title["Fix lock leak"].state == "ready"
    assert "detail" not in tasks_by_title["Fix lock leak"].context
    assert tasks_by_title["Fix lock leak"].context["description_excerpt"] == "Missing finally release"
    desc_info = app.tasks.read_task_text("demo", tasks_by_title["Fix lock leak"].task_id, "description")
    assert desc_info["status"] == "complete"
    assert desc_info["text"] == "Missing finally release"
    assert "Cleanup legacy flag" in tasks_by_title
    assert tasks_by_title["Cleanup legacy flag"].priority == 30
    assert "Cosmetic rename" not in tasks_by_title

    # No separate proposals approval panel in TaskBoard HTML — unified single task queue!
    html = app.dispatch("GET", "/ui/projects/demo", client_host="127.0.0.1", headers=proxy_get_hdrs).raw_bytes.decode("utf-8")
    assert "越界发现 / 建议跟进" not in html
    assert "Fix lock leak" in html
    assert "Cleanup legacy flag" in html

    # Marking an auto-enqueued task done and re-reporting the same proposal MUST NOT re-create it (idempotent!)
    lock_tid = tasks_by_title["Fix lock leak"].task_id
    app.tasks.complete_task("demo", lock_tid)
    r2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        client_host="127.0.0.1", headers=proxy_post_hdrs,
        raw_body=json.dumps(
            {
                "merged": {
                    "reviewers": [],
                    "results": {},
                    "out_of_scope_proposals": [
                        {"source": "rev_a", "severity": "P0", "title": "fix lock leak", "detail": "repeat"},
                        {"source": "rev_a", "severity": "P1", "title": "CLEANUP LEGACY FLAG", "detail": "repeat"},
                        {"source": "rev_b", "severity": "P1", "title": "New bug 1", "detail": "d1"},
                        {"source": "rev_b", "severity": "P1", "title": "New bug 2", "detail": "d2"},
                        {"source": "rev_b", "severity": "P1", "title": "New bug 3", "detail": "d3"},
                        {"source": "rev_b", "severity": "P1", "title": "New bug 4", "detail": "d4"},
                    ],
                }
            }
        ).encode(),
    )
    assert r2.status == 200
    # Dedupe preserves completed/existing tasks, and per-batch cap limits new creations to 3!
    assert len(r2.body["summary"]["auto_enqueued_proposals"]) == 3
    assert app.tasks.get("demo", lock_tid).state == "done"


def test_github_sync_keeps_unaccepted_goal_task_in_awaiting_acceptance(tmp_path: Path) -> None:
    """When GitHub closes an issue still holding unaccepted catalog items, sync keeps awaiting_acceptance (zero drift)."""
    from dcp.pipeline.issue_sync import sync_issues_to_board

    db = StateDB(tmp_path / "sync_unacc.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=lambda args, **kw: []))
    app.projects.register(_make_spec("demo"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-2260",
            title="#2260 Cash reconciliation",
            priority=30,
            context={
                "source": "github_issue",
                "issue_number": 2260,
                "github_state": "open",
                "goal_alignment": {
                    "track": "goal",
                    "unaccepted_items": [{"id": "T-08", "code": "TRADE-08", "remaining_weight": 2}],
                },
            },
        ),
    )
    app.tasks.mark_awaiting_acceptance("demo", "gh-2260", summary={"commit_sha": "c" * 40})
    original_since = app.tasks.get("demo", "gh-2260").context["awaiting_acceptance_since"]

    # Also add a ready unaccepted goal task whose GitHub issue was closed externally
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-2040",
            title="#2040 Unattended execution",
            priority=30,
            context={
                "source": "github_issue",
                "issue_number": 2040,
                "github_state": "open",
                "goal_alignment": {
                    "track": "goal",
                    "unaccepted_items": [{"id": "T-01", "code": "TRADE-01", "remaining_weight": 3}],
                },
            },
        ),
    )

    # Full open snapshot returns [] (both issues closed on GitHub)
    sync_issues_to_board(app.projects, app.tasks, app.github, "demo", state="open")

    t2260 = app.tasks.get("demo", "gh-2260")
    assert t2260.state == "awaiting_acceptance"
    assert t2260.context["github_state"] == "closed"
    assert t2260.context["awaiting_acceptance_since"] == original_since

    t2040 = app.tasks.get("demo", "gh-2040")
    assert t2040.state == "awaiting_acceptance"
    assert t2040.context["github_state"] == "closed"
    assert t2040.context["completion_summary"]["closed_externally_on_github"] is True


def test_http_backlog_and_concurrent_non_conflicting_squash_merge(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "merge.sqlite3")
    bare = tmp_path / "repo.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "init.py").write_text("INIT = 1\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "origin", "main")
    base_sha = _git(work, "rev-parse", "HEAD")

    # Concurrent branch A: adds a.py
    _git(work, "checkout", "-b", "feat-a", base_sha)
    (work / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(work, "add", "a.py")
    _git(work, "commit", "-m", "add a")
    sha_a = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-a")

    # Concurrent branch B from SAME base_sha: adds b.py (non-conflicting!)
    _git(work, "checkout", "-b", "feat-b", base_sha)
    (work / "b.py").write_text("B = 2\n", encoding="utf-8")
    _git(work, "add", "b.py")
    _git(work, "commit", "-m", "add b")
    sha_b = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-b")

    # Concurrent branch C from SAME base_sha: adds c.py (to test strict explicit expected_base_sha)
    _git(work, "checkout", "-b", "feat-c", base_sha)
    (work / "c.py").write_text("C = 3\n", encoding="utf-8")
    _git(work, "add", "c.py")
    _git(work, "commit", "-m", "add c")
    sha_c = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-c")

    # Conflicting branch D from SAME base_sha: writes conflicting a.py
    _git(work, "checkout", "-b", "feat-conflict", base_sha)
    (work / "a.py").write_text("A = 999\n", encoding="utf-8")
    _git(work, "add", "a.py")
    _git(work, "commit", "-m", "conflicting a")
    sha_conflict = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "feat-conflict")

    app = ControlPlaneApp(db)
    app.projects.register(_make_spec("demo", repo_path=bare, strategy="squash"))

    # 1. Verify HTTP server backlog is 128 (not default 5)
    srv = create_http_server(app, host="127.0.0.1", port=0)
    try:
        assert srv.request_queue_size == 128
        assert srv.allow_reuse_address is True
        assert srv.lifecycle is app.lifecycle
    finally:
        srv.server_close()

    # 2. Land branch A via /land omitting expected_base_sha -> main advances to include a.py
    pool = WorkerPool(app, concurrency=1)
    r_a = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": sha_a, "skip_ci_reason": "local tests ok"}).encode(),
    )
    assert r_a.status == 202
    assert r_a.body["operation"]["payload"]["expected_base_sha"] is None
    assert r_a.body["changed_files"] == ["a.py"]
    assert pool.run_once("w1") is True
    op_a = app.ops.get("demo", r_a.body["operation"]["operation_id"])
    assert op_a.state == "succeeded"
    main_after_a = _git(bare, "rev-parse", "refs/heads/main")
    assert main_after_a != base_sha

    # 3. Land concurrent non-conflicting branch B omitting expected_base_sha -> clean 3-way squash merge!
    r_b = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": sha_b, "skip_ci_reason": "local tests ok"}).encode(),
    )
    assert r_b.status == 202
    assert r_b.body["operation"]["payload"]["expected_base_sha"] is None
    assert r_b.body["changed_files"] == ["b.py"]
    assert pool.run_once("w1") is True
    op_b = app.ops.get("demo", r_b.body["operation"]["operation_id"])
    assert op_b.state == "succeeded"
    main_after_b = _git(bare, "rev-parse", "refs/heads/main")
    assert main_after_b != main_after_a
    files_on_main = set(_git(bare, "ls-tree", "-r", "--name-only", main_after_b).splitlines())
    assert files_on_main == {"init.py", "a.py", "b.py"}
    assert _git(bare, "show", f"{main_after_b}:a.py") == "A = 1"
    assert _git(bare, "show", f"{main_after_b}:b.py") == "B = 2"

    # 4. Explicit stale expected_base_sha MUST still fail strictly with ConflictError (exact-head CAS)
    with pytest.raises(ConflictError, match="base branch moved"):
        merge_local_cas(
            bare,
            source_commit=sha_c,
            target_branch="main",
            expected_base_sha=base_sha,
            strategy="squash",
        )

    # 5. Conflicting branch without expected_base_sha MUST fail cleanly without mutating main
    with pytest.raises(ConflictError, match="merge conflict"):
        merge_local_cas(
            bare,
            source_commit=sha_conflict,
            target_branch="main",
            expected_base_sha=None,
            strategy="squash",
        )
    assert _git(bare, "rev-parse", "refs/heads/main") == main_after_b

    # 6. strategy="merge" with expected_base_sha=None also cleanly merges concurrent branch C
    mres = merge_local_cas(
        bare,
        source_commit=sha_c,
        target_branch="main",
        expected_base_sha=None,
        strategy="merge",
    )
    assert mres.merged is True
    assert mres.old_base_sha == main_after_b
    files_after_c = set(_git(bare, "ls-tree", "-r", "--name-only", mres.new_head_sha).splitlines())
    assert files_after_c == {"init.py", "a.py", "b.py", "c.py"}


def test_github_https_transient_retry_and_no_retry_on_4xx_or_mutations() -> None:
    class _FakeResp:
        def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
            self._body = body
            self.headers = headers or {}

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    spec = _make_spec("demo")

    # 1. GET succeeds after transient SSLError + URLError with exact (0.5, 1.5) backoffs
    sleeps: list[float] = []
    attempts = 0

    def flaky_tls_opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ssl.SSLError("EOF occurred in violation of protocol")
        if attempts == 2:
            raise urllib.error.URLError("temporary DNS failure")
        return _FakeResp(b'[{"number": 12, "title": "Recovered", "state": "open", "body": "", "labels": [], "assignees": []}]')

    gh = GitHubProvider(token="ghp_test", opener=flaky_tls_opener, sleep_fn=sleeps.append)
    issues = gh.list_issues(spec, state="open")
    assert len(issues) == 1 and issues[0].number == 12
    assert attempts == 3
    assert sleeps == [0.5, 1.5]

    # 2. GET succeeds after HTTP 503 + TimeoutError
    sleeps2: list[float] = []
    attempts2 = 0

    def flaky_503_opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        nonlocal attempts2
        attempts2 += 1
        if attempts2 == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", hdrs={}, fp=io.BytesIO(b"busy"))  # type: ignore[arg-type]
        if attempts2 == 2:
            raise TimeoutError("timed out")
        return _FakeResp(b"[]")

    gh2 = GitHubProvider(token="ghp_test", opener=flaky_503_opener, sleep_fn=sleeps2.append)
    assert gh2.list_issues(spec, state="open") == []
    assert attempts2 == 3
    assert sleeps2 == [0.5, 1.5]

    # 3. GET hitting 4xx (403 rate limit / 404) MUST NOT retry
    for code in (403, 404, 429):
        sleeps_4xx: list[float] = []
        attempts_4xx = 0

        def fail_4xx(req: urllib.request.Request, timeout: float = 30.0, *, _code: int = code) -> Any:
            nonlocal attempts_4xx
            attempts_4xx += 1
            raise urllib.error.HTTPError(req.full_url, _code, "Client Error", hdrs={}, fp=io.BytesIO(b"nope"))  # type: ignore[arg-type]

        gh_4xx = GitHubProvider(token="ghp_test", opener=fail_4xx, sleep_fn=sleeps_4xx.append)
        with pytest.raises(UnavailableError, match=f"GitHub HTTP {code}"):
            gh_4xx.list_issues(spec, state="open")
        assert attempts_4xx == 1
        assert sleeps_4xx == []

    # 4. Mutating POST/PUT/PATCH/DELETE MUST NEVER retry even on transient URLError / 503
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        sleeps_mut: list[float] = []
        attempts_mut = 0

        def fail_mut(req: urllib.request.Request, timeout: float = 30.0) -> Any:
            nonlocal attempts_mut
            attempts_mut += 1
            raise urllib.error.URLError("connection reset")

        gh_mut = GitHubProvider(token="ghp_test", opener=fail_mut, sleep_fn=sleeps_mut.append)
        with pytest.raises(UnavailableError, match="GitHub HTTPS request failed"):
            gh_mut.gh_exec(["api", "-X", method, "repos/org/demo/issues/1"])
        assert attempts_mut == 1
        assert sleeps_mut == []


def test_docker_host_argv_mounts_worktree_gitdir_ro_and_sets_git_env(tmp_path: Path) -> None:
    # Create a real repo and ephemeral worktree via WorkspaceManager
    src_repo = tmp_path / "origin"
    src_repo.mkdir()
    _git(src_repo, "init", "-b", "main")
    _git(src_repo, "config", "user.email", "dev@example.com")
    _git(src_repo, "config", "user.name", "Dev")
    (src_repo / "hello.py").write_text("x = 1\n", encoding="utf-8")
    _git(src_repo, "add", ".")
    _git(src_repo, "commit", "-m", "init")
    sha = _git(src_repo, "rev-parse", "HEAD")

    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=0)
    db = StateDB(tmp_path / "d.sqlite3")
    dex = DockerHostExecutor(ws, db.cas)
    cmd = CheckCommand(name="unit", argv=("pytest", "-q"))

    # 1. Real Git worktree: mounts shared bare mirror read-only and injects GIT_CONFIG_* env vars
    with ws.ephemeral_checkout(project_id="proj", source_repo=src_repo, commit_sha=sha) as prep:
        argv = dex.build_docker_argv(
            image="python:3.12-slim",
            source_dir=prep.source_dir,
            shared_cache_dir=None,
            cmd=cmd,
            container_name="dcp-test-wt",
            run_id="vr-wt",
        )
        mirror = ws.bare_mirror_path("proj")
        ro_mount = f"{mirror}:{mirror}:ro"
        assert argv.count(ro_mount) == 1
        assert "GIT_CONFIG_GLOBAL=/dev/null" in argv
        assert "GIT_CONFIG_COUNT=1" in argv
        assert "GIT_CONFIG_KEY_0=safe.directory" in argv
        assert "GIT_CONFIG_VALUE_0=*" in argv
        assert "/dcp-pytest-tmp:rw,nosuid,nodev,exec,size=4g" in argv
        assert "/tmp:rw,nosuid,nodev,exec,size=512m" in argv
        assert "HOME=/dcp-pytest-tmp" in argv
        assert "TMPDIR=/dcp-pytest-tmp" in argv
        # Worktree sub-gitdir lives under mirror, so only the mirror root is mounted (not duplicated)
        v_mounts = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-v"]
        assert v_mounts == [f"{prep.source_dir}:/workspace:rw", ro_mount]

    # 2. Disjoint gitdir outside commondir -> both common_git_dir and gitdir are mounted :ro
    ext_common = (tmp_path / "ext-common.git").resolve()
    ext_gitdir = (tmp_path / "ext-gitdir").resolve()
    ext_wt = (tmp_path / "ext-wt").resolve()
    ext_common.mkdir()
    ext_gitdir.mkdir()
    ext_wt.mkdir()
    (ext_gitdir / "commondir").write_text(f"{ext_common}\n", encoding="utf-8")
    (ext_wt / ".git").write_text(f"gitdir: {ext_gitdir}\n", encoding="utf-8")
    argv_ext = dex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=ext_wt,
        shared_cache_dir=None,
        cmd=cmd,
        container_name="dcp-test-ext",
        run_id="vr-ext",
    )
    v_mounts_ext = [argv_ext[i + 1] for i in range(len(argv_ext) - 1) if argv_ext[i] == "-v"]
    assert v_mounts_ext == [
        f"{ext_wt}:/workspace:rw",
        f"{ext_common}:{ext_common}:ro",
        f"{ext_gitdir}:{ext_gitdir}:ro",
    ]

    # 3. Non-worktree repo (.git directory) -> no extra git -v mounts, still injects GIT_CONFIG_* env vars
    argv_plain = dex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=src_repo,
        shared_cache_dir=None,
        cmd=cmd,
        container_name="dcp-test-plain",
        run_id="vr-plain",
    )
    v_mounts_plain = [argv_plain[i + 1] for i in range(len(argv_plain) - 1) if argv_plain[i] == "-v"]
    assert v_mounts_plain == [f"{src_repo}:/workspace:rw"]
    assert "GIT_CONFIG_GLOBAL=/dev/null" in argv_plain
    assert "GIT_CONFIG_VALUE_0=*" in argv_plain


def test_http_gzip_compression_and_lazy_task_details(tmp_path: Path) -> None:
    import gzip
    import threading
    from dcp.server.http import create_http_server
    from dcp.server.ui import UI_JS

    db = StateDB(tmp_path / "ui_perf.sqlite3")
    app = ControlPlaneApp(db=db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="1",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    # Create 15 tasks (> 12 threshold) with rich acceptance criteria & completion summaries
    for idx in range(1, 16):
        tid = f"gh-{100 + idx}"
        app.tasks.add_task(
            "demo",
            TaskSpec(
                task_id=tid,
                title=f"#{100 + idx} Task item {idx}",
                priority=30,
                acceptance=(f"AC line {idx}-A very detailed criterion", f"AC line {idx}-B verification step"),
                owned_paths=tuple(f"src/pkg/mod_{idx}_{j}.py" for j in range(6)),
                context={"issue_number": 100 + idx, "completion_summary": {"commit_sha": "a" * 40, "notes": "done" * 40}},
            ),
        )
        if idx <= 10:
            app.tasks.complete_task("demo", tid, summary={"commit_sha": "a" * 40, "notes": "done" * 40})

    # 1. Lazy details on board page (>12 tasks) omit verbose inline details & serve via /detail endpoint
    board_resp = app.dispatch("GET", "/ui/projects/demo")
    assert board_resp.status == 200
    board_html = (board_resp.raw_bytes or b"").decode("utf-8")
    assert 'data-lazy-detail="1"' in board_html
    assert "AC line 1-A very detailed criterion" not in board_html
    assert "完成回执" not in board_html

    detail_resp = app.dispatch("GET", "/ui/api/projects/demo/tasks/gh-101/detail")
    assert detail_resp.status == 200
    detail_html = str(detail_resp.body["html"])
    assert "AC line 1-A very detailed criterion" in detail_html
    assert "完成回执" in detail_html
    assert "js-copy-worker-cmd" not in detail_html  # done tasks cannot be claimed

    # 2. HTTP server compresses responses >= 512B when Accept-Encoding: gzip is sent
    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req_gz = urllib.request.Request(
            f"http://127.0.0.1:{port}/ui/projects/demo",
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        with urllib.request.urlopen(req_gz, timeout=10) as r:
            assert r.status == 200
            assert r.headers.get("Content-Encoding") == "gzip"
            assert "Accept-Encoding" in (r.headers.get("Vary") or "")
            raw_gz = r.read()
            assert len(raw_gz) == int(r.headers["Content-Length"])
            decompressed = gzip.decompress(raw_gz).decode("utf-8")
            assert len(raw_gz) < len(decompressed) // 2
            assert 'data-lazy-detail="1"' in decompressed

        req_plain = urllib.request.Request(
            f"http://127.0.0.1:{port}/ui/projects/demo",
            headers={"Accept-Encoding": "identity"},
        )
        with urllib.request.urlopen(req_plain, timeout=10) as r:
            assert r.status == 200
            assert r.headers.get("Content-Encoding") is None
            plain = r.read().decode("utf-8")
            assert plain == decompressed
    finally:
        server.shutdown()
        server.server_close()

    assert "data-lazy-detail" in UI_JS


