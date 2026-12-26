"""Tests for GitHub Issues <-> TaskBoard bidirectional sync, Readable Web UI,
Trusted proxy access and portal navigation, single-command `dcp land`, and HostCapacityGate.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.errors import ConflictError, UnavailableError
from dcp.executors import HostBudget, HostCapacityGate
from dcp.providers import GitHubIssue, GitHubProvider, parse_issue_task_metadata
from dcp.server import ControlPlaneApp, TrustedProxyConfig, WorkerPool, create_http_server


def _init_git_repo_with_branch(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create a bare repo + working clone with a base commit and a candidate feature commit."""
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    for k, v in [("user.name", "DCP Test"), ("user.email", "test@dcp.local")]:
        subprocess.run(["git", "-C", str(work), "config", k, v], check=True)
    (work / "README.md").write_text("# base\n")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "base"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat/doc"], check=True, capture_output=True)
    (work / "docs.md").write_text("updated doc\n")
    subprocess.run(["git", "-C", str(work), "add", "docs.md"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "update docs"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "feat/doc"], check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return bare, work, base_sha, head_sha


def _make_project_spec(
    pid: str = "demo",
    *,
    repo_path: Path | None = None,
    allow_skip_ci: bool = False,
    local_only: bool = False,
    repo_id: str = "999999",
    repo_slug: str = "org/demo",
) -> ProjectSpec:
    cfg: dict[str, Any] = {
        "merge": {
            "target_branch": "main",
            "strategy": "ff-only",
            "local_only": local_only,
            "allow_authorized_skip_ci": allow_skip_ci,
        },
        "github_sync": {"auto_close_on_complete": False},
    }
    if repo_path is not None:
        cfg["verify"] = {"repo_path": str(repo_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}
    return ProjectSpec(
        project_id=pid,
        provider="github",
        host="github.com",
        repository_id=repo_id,
        repository_slug=repo_slug,
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def test_parse_issue_metadata_extracts_priority_deps_paths_and_ac() -> None:
    issue = GitHubIssue(
        number=42,
        title="Harden cache eviction",
        state="open",
        body=(
            "Depends on: #10, #11\n"
            "Owned paths: src/cache/, tests/cache/, ../unsafe/escape\n"
            "\n"
            "## Acceptance\n"
            "- [x] Add unit test\n"
            "- [ ] Verify bounded disk usage\n"
        ),
        html_url="https://github.com/org/demo/issues/42",
        labels=("P1", "backend"),
        assignees=("operator",),
    )
    meta = parse_issue_task_metadata(issue)
    assert meta["priority"] == 30
    assert meta["depends_on"] == ("gh-10", "gh-11")
    assert meta["owned_paths"] == ("src/cache", "tests/cache")
    assert meta["acceptance"] == ("[x] Add unit test", "[ ] Verify bounded disk usage")
    assert meta["checklist_progress"] == {"checked": 1, "total": 2}


def test_github_issues_bidirectional_sync_and_idempotency(tmp_path: Path) -> None:
    calls: list[tuple[list[str], str | None]] = []
    remote_issues = [
        {
            "number": 101,
            "title": "Build storage layer",
            "state": "open",
            "body": "Owned paths: src/store/\n- [ ] SQLite WAL enabled\n",
            "html_url": "https://github.com/org/demo/issues/101",
            "labels": [{"name": "P0"}],
            "assignees": [],
            "updated_at": "2026-11-22T01:00:00Z",
        },
        {
            "number": 102,
            "title": "Build API over storage",
            "state": "open",
            "body": "Depends on: #101\nOwned paths: src/api/\n- [ ] Endpoint green\n",
            "html_url": "https://github.com/org/demo/issues/102",
            "labels": [{"name": "P1"}],
            "assignees": [],
            "updated_at": "2026-11-22T01:05:00Z",
        },
        {
            # Pull requests returned by GitHub /issues endpoint must be ignored
            "number": 103,
            "title": "PR should be skipped",
            "state": "open",
            "body": "",
            "html_url": "https://github.com/org/demo/pull/103",
            "pull_request": {"url": "https://api.github.com/repos/org/demo/pulls/103"},
            "labels": [],
            "assignees": [],
        },
    ]

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        calls.append((args, input_text))
        joined = " ".join(args)
        if "repos/org/demo/issues?" in joined:
            return list(remote_issues)
        if "/comments" in joined:
            return {"id": 777, "html_url": "https://github.com/org/demo/issues/101#issuecomment-777"}
        if "--method PATCH" in joined:
            return {"number": 101, "state": "closed", "html_url": "https://github.com/org/demo/issues/101"}
        raise AssertionError(f"unexpected gh call: {args}")

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    app.projects.register(_make_project_spec("demo"))

    # 1. Initial pull sync
    resp = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert resp.status == 200
    assert resp.body["sync"]["fetched"] == 2
    assert set(resp.body["sync"]["created"]) == {"gh-101", "gh-102"}

    t101 = app.tasks.get("demo", "gh-101")
    t102 = app.tasks.get("demo", "gh-102")
    assert t101.state == "ready"
    assert t101.priority == 10
    assert t102.state == "pending"  # waits on gh-101

    # 2. Claim gh-101, then re-sync: must NOT clobber active claim or lease!
    app.tasks.claim_task("demo", "gh-101", owner_thread="codex-worker-1", harness="codex")
    resp2 = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert resp2.status == 200
    assert app.tasks.get("demo", "gh-101").state == "claimed"
    assert len(app.tasks.active_leases("demo")) == 1

    # 3. Complete gh-101 with sync_github=True -> posts comment, closes issue, unblocks gh-102
    comp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/gh-101/complete",
        raw_body=json.dumps({"sync_github": True, "summary": {"note": "all tests passed"}}).encode(),
    )
    assert comp.status == 200
    assert comp.body["unblocked"] == ["gh-102"]
    assert comp.body["github_sync"]["synced"] is True
    assert comp.body["github_sync"]["closed"] is True
    assert app.tasks.get("demo", "gh-102").state == "ready"

    # 4. Re-completing is idempotent for GitHub push (no duplicate comment/close)
    prev_call_count = len(calls)
    comp2 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/gh-101/complete",
        raw_body=b'{"sync_github": true}',
    )
    assert comp2.status == 200
    assert comp2.body["github_sync"]["already_synced"] is True
    assert len(calls) == prev_call_count

    # 5. External GitHub closure on gh-102 marks local task done during sync
    remote_issues[1]["state"] = "closed"
    resp3 = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"all"}')
    assert resp3.status == 200
    assert "gh-102" in resp3.body["sync"]["completed"]
    assert app.tasks.get("demo", "gh-102").state == "done"


def test_claim_harness_follows_current_owner_on_task_card(tmp_path: Path, monkeypatch, capsys) -> None:
    from dcp.cli import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    db_path = tmp_path / "state.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(_make_project_spec())
    app.tasks.add_task("demo", TaskSpec("t1", "Claim harness"))
    server = create_http_server(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    remote = ["--core-url", f"http://127.0.0.1:{server.server_port}"]
    local = ["--db", str(db_path)]
    claim = ["task", "claim", "--project", "demo", "--id", "t1"]
    try:
        monkeypatch.setenv("DCP_HARNESS", "codex")
        codex_id = "018ed598-7b32-72ab-9e50-a39cf6c9cd85"
        agy_id = "6faec7ea-1110-4bb7-8f21-c0c95067138e"
        monkeypatch.setenv("CODEX_THREAD_ID", codex_id)
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", agy_id)
        cases = [
            (remote, codex_id, [], "Codex"),
            (local, agy_id, ["--harness", "antigravity"], "Antigravity"),
            (local, codex_id, ["--owner", codex_id], "Codex"),
            (remote, "three", ["--harness", "claude-code", "--owner", "three"], "Claude Code"),
            (remote, "four", ["--harness", "Other & Co", "--owner", "four"], "Other &amp; Co"),
        ]
        for target, owner, flags, label in cases:
            assert main([*target, *claim, *flags]) == 0
            capsys.readouterr()
            html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
            assert f"执行者：{label} · <code>{owner}</code>" in html
            assert f'data-harness="{label}"' in html
            app.tasks.requeue_task("demo", "t1")

        for target, harness, var, actual_id in (
            (local, "Codex", "CODEX_THREAD_ID", codex_id),
            (remote, "Antigravity", "ANTIGRAVITY_CONVERSATION_ID", agy_id),
        ):
            for value, flags, error in (
                (actual_id, ["--owner", "worker-1"], "--owner conflicts"),
                (actual_id, ["--owner", "5bfd5343-150c-4241-9900-ca730a91dc12"], "--owner conflicts"),
                ("invalid", [], var),
                (None, [], var),
                (None, ["--owner", actual_id], var),
            ):
                with monkeypatch.context() as env:
                    if value is None:
                        env.delenv(var)
                    else:
                        env.setenv(var, value)
                    assert main([*target, *claim, "--harness", harness, *flags]) == 1
                assert error in json.loads(capsys.readouterr().err)["message"]
                assert app.tasks.get("demo", "t1").state == "ready"

        assert main([*local, *claim, "--harness", "human"]) == 1
        assert "--owner is required" in json.loads(capsys.readouterr().err)["message"]

        # Omitting both --harness and DCP_HARNESS MUST be rejected with suggested options!
        monkeypatch.delenv("DCP_HARNESS", raising=False)
        for target in (remote, local):
            rc = main([*target, *claim, "--owner", "no-harness-worker"])
            assert rc == 1
            err_body = json.loads(capsys.readouterr().err)
            assert err_body["code"] == "validation_error"
            assert "codex" in err_body["message"]
            assert "antigravity" in err_body["message"]
            assert "claude-code" in err_body["message"]
            assert app.tasks.get("demo", "t1").state == "ready"

        # Direct API call without harness or with blank harness MUST also return 400
        for bad_payload in ({"owner_thread": "api-w"}, {"owner_thread": "api-w", "harness": "   "}):
            resp = app.dispatch("POST", "/v1/projects/demo/tasks/t1/claim", raw_body=json.dumps(bad_payload).encode())
            assert resp.status == 400
            assert "suggested options" in resp.body["message"]
            assert "codex" in resp.body["message"]
            assert "antigravity" in resp.body["message"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_taskboard_ui_portal_navigation_xss_and_proxy_access_boundaries(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    proxy_cfg = TrustedProxyConfig.from_dict(
        {
            "enabled": True,
            "app_id": "local.dcp",
            "origin": "https://portal.example.test:8448",
            "portal_url": "https://portal.example.test/",
            "allowed_users": ["operator@example.com"],
        }
    )
    app = ControlPlaneApp(db, proxy_access=proxy_cfg)
    app.projects.register(_make_project_spec("demo"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="xss-1",
            title="<script>alert('xss')</script> Check UI",
            priority=10,
            owned_paths=("src/ui",),
            acceptance=("Mobile readable",),
        ),
    )
    app.tasks.escalate_task("demo", "xss-1", reason="<img src=x onerror=alert(1)> retry exhausted")

    good_headers = {
        "Host": "portal.example.test:8448",
        "X-Forwarded-User": "operator@example.com",
    }

    # 1. Loopback /health is exempt; non-loopback /health without identity is rejected
    assert app.dispatch("GET", "/health", client_host="127.0.0.1").status == 200
    assert app.dispatch("HEAD", "/health", client_host="127.0.0.1").status == 200
    assert app.dispatch("GET", "/health", client_host="10.0.0.9").status == 403
    # Loopback Bearer API call to /v1/ MUST NOT bypass trusted proxy when auth is disabled (auth=None),
    # and only passes through to Bearer auth when an Authenticator is configured (while UI / stays 403).
    assert (
        app.dispatch(
            "GET",
            "/v1/projects",
            headers={"Host": "127.0.0.1:8780", "Authorization": "Bearer dummy"},
            client_host="127.0.0.1",
        ).status
        == 403
    )
    from dcp.core.auth import Authenticator
    auth_app = ControlPlaneApp(
        db,
        auth=Authenticator.from_dict(
            {"principals": [{"name": "cli", "token_env": "TEST_PROXY_CLI_TOK", "projects": ["*"], "scopes": ["projects:read"]}]},
            environ={"TEST_PROXY_CLI_TOK": "valid-loopback-cli-token-123456"},
        ),
        proxy_access=proxy_cfg,
    )
    assert (
        auth_app.dispatch(
            "GET",
            "/v1/projects",
            headers={"Host": "127.0.0.1:8780", "Authorization": "Bearer valid-loopback-cli-token-123456"},
            client_host="127.0.0.1",
        ).status
        == 200
    )
    assert (
        auth_app.dispatch(
            "GET",
            "/v1/projects",
            headers={"Host": "127.0.0.1:8780", "Authorization": "Bearer dummy"},
            client_host="127.0.0.1",
        ).status
        == 401
    )
    assert (
        auth_app.dispatch(
            "GET",
            "/",
            headers={"Host": "127.0.0.1:8780", "Authorization": "Bearer valid-loopback-cli-token-123456"},
            client_host="127.0.0.1",
        ).status
        == 403
    )

    # 2. Bad Host, missing user, tagged device, wrong user -> 403 HTML STILL containing fixed Portal link
    for bad_hdrs in (
        {"Host": "proxy.example.test:8448", "X-Forwarded-User": "operator@example.com"},
        {"Host": "portal.example.test:8448"},
        {"Host": "portal.example.test:8448", "X-Forwarded-User": "tag:server"},
        {"Host": "portal.example.test:8448", "X-Forwarded-User": "other@example.com"},
    ):
        r = app.dispatch("GET", "/", headers=bad_hdrs, client_host="127.0.0.1")
        assert r.status == 403
        assert "text/html" in r.content_type
        page = r.raw_bytes.decode("utf-8")
        assert 'href="https://portal.example.test/"' in page
        assert "Portal" in page

    # 3. Authorized GET / and HEAD / succeed with strict CSP, configured portal link, and escaped XSS
    r_ok = app.dispatch("GET", "/", headers=good_headers, client_host="127.0.0.1")
    assert r_ok.status == 200
    assert "text/html" in r_ok.content_type
    assert "script-src 'self'" in r_ok.headers["Content-Security-Policy"]
    assert "'unsafe-inline'" not in r_ok.headers["Content-Security-Policy"]
    html_text = r_ok.raw_bytes.decode("utf-8")
    assert 'href="https://portal.example.test/"' in html_text
    assert "Portal" in html_text
    assert "history.back" not in html_text
    assert "<script>alert" not in html_text
    assert "&lt;script&gt;alert" in html_text
    assert "<img src=x onerror=" not in html_text

    # 4. Mutating UI POST requires exact Origin match (CSRF boundary)
    r_no_origin = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/xss-1/requeue",
        raw_body=b'{"note":"try again"}',
        headers=good_headers,
        client_host="127.0.0.1",
    )
    assert r_no_origin.status == 403

    r_bad_origin = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/xss-1/requeue",
        raw_body=b'{"note":"try again"}',
        headers={**good_headers, "Origin": "https://evil.example"},
        client_host="127.0.0.1",
    )
    assert r_bad_origin.status == 403

    r_good_post = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/xss-1/requeue",
        raw_body=b'{"note":"use cache v2"}',
        headers={**good_headers, "Origin": "https://portal.example.test:8448"},
        client_host="127.0.0.1",
    )
    assert r_good_post.status == 200
    assert r_good_post.body["task"]["state"] == "ready"
    assert "context" not in r_good_post.body["task"]
    assert "claim_token" not in r_good_post.body["task"]
    assert app.tasks.get("demo", "xss-1").context["human_notes"][0]["note"] == "use cache v2"

    # 5. Real HTTP HEAD / and static asset serving
    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/", method="HEAD", headers=good_headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "text/html; charset=utf-8"
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.headers.get("Content-Length") is None
            assert resp.read() == b""
        icon = re.search(r'<link rel="icon"[^>]*href="([^"]+)"', html_text)
        assert icon
        icon_req = urllib.request.Request(f"http://127.0.0.1:{port}{icon[1]}", headers=good_headers)
        with urllib.request.urlopen(icon_req, timeout=5) as resp:
            assert resp.headers.get_content_type() == "image/png"
            assert resp.read().startswith(b"\x89PNG\r\n\x1a\n")
        assert 'href="/app.webmanifest"' in html_text
        manifest_req = urllib.request.Request(f"http://127.0.0.1:{port}/app.webmanifest", headers=good_headers)
        with urllib.request.urlopen(manifest_req, timeout=5) as resp:
            assert resp.headers.get_content_type() == "application/manifest+json"
            manifest = json.load(resp)
            assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
        touch_icon = re.search(r'<link rel="apple-touch-icon"[^>]*href="([^"]+)"', html_text)
        assert touch_icon
        touch_req = urllib.request.Request(f"http://127.0.0.1:{port}{touch_icon[1]}", headers=good_headers)
        with urllib.request.urlopen(touch_req, timeout=5) as resp:
            assert resp.headers.get_content_type() == "image/png"
            data = resp.read()
            assert data[:8] == b"\x89PNG\r\n\x1a\n"
            assert data[16:24] == (180).to_bytes(4, "big") * 2
        css_req = urllib.request.Request(f"http://127.0.0.1:{port}/ui/assets/app.css", headers=good_headers)
        with urllib.request.urlopen(css_req, timeout=5) as resp:
            assert resp.status == 200
            assert "portal-back-link" in resp.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()




def test_single_command_declarative_land_with_authorized_skip_ci_and_task_unblock(tmp_path: Path) -> None:
    bare, _work, base_sha, head_sha = _init_git_repo_with_branch(tmp_path)
    closed_issues: list[int] = []

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        joined = " ".join(args)
        if "/comments" in joined:
            return {"id": 1, "html_url": "https://github.com/org/demo/issues/55#issuecomment-1"}
        if "--method PATCH" in joined:
            closed_issues.append(55)
            return {"number": 55, "state": "closed"}
        raise AssertionError(f"unexpected gh call: {args}")

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))

    # First verify fail-closed when project does NOT allow skip_ci_reason
    app.projects.register(
        _make_project_spec(
            "strict", repo_path=bare, allow_skip_ci=False, local_only=True, repo_id="1001", repo_slug="org/strict"
        )
    )
    denied = app.dispatch(
        "POST",
        "/v1/projects/strict/land",
        raw_body=json.dumps(
            {"commit_sha": head_sha, "expected_base_sha": base_sha, "skip_ci_reason": "docs only"}
        ).encode(),
    )
    assert denied.status == 403

    # Now register a project allowing authorized skip-CI + local CAS merge
    app.projects.register(
        _make_project_spec(
            "fast", repo_path=bare, allow_skip_ci=True, local_only=True, repo_id="1002", repo_slug="org/demo"
        )
    )
    app.tasks.add_task(
        "fast",
        TaskSpec(task_id="gh-55", title="Doc update", owned_paths=("docs.md",), context={"issue_number": 55}),
    )
    app.tasks.add_task(
        "fast",
        TaskSpec(task_id="gh-56", title="Follow-up", depends_on=("gh-55",)),
    )
    assert app.tasks.get("fast", "gh-56").state == "pending"

    land_resp = app.dispatch(
        "POST",
        "/v1/projects/fast/land",
        raw_body=json.dumps(
            {
                "commit_sha": head_sha,
                "expected_base_sha": base_sha,
                "task_id": "gh-55",
                "skip_ci_reason": "docs-only update verified locally",
                "sync_github": True,
            }
        ).encode(),
    )
    assert land_resp.status == 202
    op_id = land_resp.body["operation"]["operation_id"]

    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-land") is True

    op = app.ops.get("fast", op_id)
    assert op.state == "succeeded"
    assert op.result["ci_mode"] == "skip_ci_authorized"
    assert op.result["merge"]["new_head_sha"] == head_sha
    assert app.tasks.get("fast", "gh-55").state == "done"
    assert app.tasks.get("fast", "gh-56").state == "ready"
    assert closed_issues == [55]


def test_host_capacity_gate_enforces_cpu_ram_disk_and_cleanup_audit(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    archive = tmp_path / "archive"
    gate = HostCapacityGate(
        tmp_path / "host-capacity.sqlite3",
        HostBudget(
            host_id="host-test",
            max_cpu_cores=8.0,
            max_memory_mb=16384,
            min_free_scratch_mb=1,
            scratch_dir=scratch,
            archive_dir=archive,
        ),
    )

    l1 = gate.acquire("run-1", owner="runner-a", cpu_cores=6.0, memory_mb=10000)
    assert l1.cpu_cores == 6.0

    # Exceeding CPU budget fails closed
    with pytest.raises(ConflictError):
        gate.acquire("run-2", owner="runner-b", cpu_cores=4.0, memory_mb=2000)

    # Exceeding RAM budget fails closed
    with pytest.raises(ConflictError):
        gate.acquire("run-3", owner="runner-c", cpu_cores=1.0, memory_mb=8000)

    # Releasing with cleanup_verified=True frees capacity cleanly
    gate.release("run-1", cleanup_verified=True)
    l2 = gate.acquire("run-2", owner="runner-b", cpu_cores=4.0, memory_mb=8000)
    assert l2.lease_id == "run-2"
    summ = gate.summary()
    assert summ["active_leases"] == 1
    assert summ["unclean_releases"] == 0
    assert summ["disk"]["scratch_free_mb"] >= 1

    # Impossible disk requirement fails closed with UnavailableError
    tight_gate = HostCapacityGate(
        tmp_path / "host-capacity.sqlite3",
        HostBudget(
            host_id="host-tight",
            max_cpu_cores=8.0,
            max_memory_mb=16384,
            min_free_scratch_mb=10**12,
            scratch_dir=scratch,
        ),
    )
    with pytest.raises(UnavailableError):
        tight_gate.acquire("run-tight", owner="runner-z", cpu_cores=1.0, memory_mb=512)


def test_acme_optional_review_mode_approves_clean_and_blocks_unresolved() -> None:
    from dcp.plugins.generic import DeclarativeReviewGate

    gate = DeclarativeReviewGate()
    spec = ProjectSpec(
        project_id="acme",
        provider="github",
        host="github.com",
        repository_id="1234387914",
        repository_slug="org/acme",
        default_branch="main",
        adapter="generic.v1",
        config={"review": {"mode": "optional"}},
    )
    sha = "a" * 40
    ok = gate.evaluate(spec, aggregate_key="task:gh-1876", head_sha=sha, review_input={}, now=1000.0)
    assert ok.status == "approved"
    assert ok.reason == "optional_review_clear"

    blocked = gate.evaluate(
        spec,
        aggregate_key="task:gh-1876",
        head_sha=sha,
        review_input={"findings": [{"id": "f1", "severity": "P1", "resolved": False, "summary": "bug"}]},
        now=1000.0,
    )
    assert blocked.status == "blocked"
    assert blocked.reason == "unresolved_review_findings"


def test_github_https_transport_etag_304_zero_quota_and_rate_limit_guard() -> None:
    import io
    import urllib.error

    seen_headers: list[dict[str, str]] = []
    call_idx = 0

    class _FakeResp:
        def __init__(self, body: bytes, hdrs: dict[str, str]) -> None:
            self._body = body
            self.headers = hdrs

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    def fake_opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        nonlocal call_idx
        call_idx += 1
        seen_headers.append({k.lower(): v for k, v in req.header_items()})
        if call_idx == 1:
            return _FakeResp(
                json.dumps([{"number": 7, "title": "First", "state": "open", "body": "", "labels": [], "assignees": []}]).encode(),
                {
                    "ETag": 'W/"etag-v1"',
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4999",
                    "X-RateLimit-Reset": "9999999999",
                },
            )
        if call_idx == 2:
            assert req.get_header("If-none-match") == 'W/"etag-v1"'
            raise urllib.error.HTTPError(
                req.full_url,
                304,
                "Not Modified",
                hdrs={"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "9999999999"},  # type: ignore[arg-type]
                fp=io.BytesIO(b""),
            )
        return _FakeResp(
            b"[]",
            {
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Remaining": "50",
                "X-RateLimit-Reset": "9999999999",
            },
        )

    gh = GitHubProvider(token="ghp_testtoken123", opener=fake_opener)
    spec = _make_project_spec("demo")

    first = gh.list_issues(spec, state="open")
    assert len(first) == 1 and first[0].number == 7
    assert seen_headers[0]["authorization"] == "Bearer ghp_testtoken123"
    assert gh.rate_limit_snapshot()["api_calls"] == 1
    assert gh.rate_limit_snapshot()["etag_304_hits"] == 0

    # Second identical GET hits 304 Not Modified -> 0 extra API calls!
    second = gh.list_issues(spec, state="open")
    assert len(second) == 1 and second[0].number == 7
    snap = gh.rate_limit_snapshot()
    assert snap["api_calls"] == 1
    assert snap["etag_304_hits"] == 1
    assert snap["last_not_modified"] is True
    assert gh.can_background_poll(min_remaining=200, now=1000.0) is True

    # Low remaining quota triggers background poll guard until reset
    gh.list_issues(spec, state="closed")
    assert gh.can_background_poll(min_remaining=200, now=1000.0) is False
    assert gh.can_background_poll(min_remaining=200, now=10_000_000_000.0) is True


def test_open_sync_reconciles_external_closures_and_cjk_deps_without_extra_calls(tmp_path: Path) -> None:
    open_list = [
        {
            "number": 200,
            "title": "Upstream feature",
            "state": "open",
            "body": "- [ ] Ship base",
            "html_url": "https://github.com/org/demo/issues/200",
            "labels": [{"name": "priority:P1"}],
            "assignees": [],
        },
        {
            "number": 201,
            "title": "Downstream experiment",
            "state": "open",
            "body": "- 依赖：上游 #200的可用输出与已关闭历史 #99。其他 #88 不被重做。\n- [ ] Verify",
            "html_url": "https://github.com/org/demo/issues/201",
            "labels": [{"name": "priority:P1"}, {"name": "work:blocked"}],
            "assignees": [],
        },
    ]

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        return list(open_list)

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    app.projects.register(_make_project_spec("demo"))

    r1 = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert r1.status == 200
    t201 = app.tasks.get("demo", "gh-201")
    # CJK-adjacent #200 parsed; already-closed #99 filtered out; second sentence #88 ignored!
    assert t201.depends_on == ("gh-200",)
    assert t201.state == "pending"

    # Now #200 is closed externally on GitHub -> disappears from open list -> zero extra API calls!
    open_list.pop(0)
    r2 = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert r2.status == 200
    assert "gh-200" in r2.body["sync"]["completed"]
    assert app.tasks.get("demo", "gh-200").state == "done"
    assert app.tasks.get("demo", "gh-201").state == "ready"


def test_direct_land_without_task_links_commit_to_referenced_task_and_renders_in_ui(tmp_path: Path) -> None:
    bare, work, base_sha, _ = _init_git_repo_with_branch(tmp_path)
    # Create a commit mentioning #305 in its subject
    (work / "feature.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(work), "add", "feature.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "fix(core): partial progress (#305)"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/feat/305"], check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_project_spec("demo", repo_path=bare, allow_skip_ci=True, local_only=True))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-305",
            title="#305 Partial multi-commit task",
            priority=30,
            context={"source": "github_issue", "issue_number": 305, "labels": ["priority:P1", "work:active"]},
        ),
    )

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {"commit_sha": head_sha, "expected_base_sha": base_sha, "skip_ci_reason": "local pytest ok"}
        ).encode(),
    )
    assert resp.status == 202
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-land") is True

    # Task stays ready (not prematurely closed!) while recording the landed commit receipt
    t305 = app.tasks.get("demo", "gh-305")
    assert t305.state == "ready"
    commits = t305.context.get("recent_commits") or []
    assert len(commits) == 1
    assert commits[0]["commit_sha"] == head_sha
    assert "partial progress (#305)" in commits[0]["subject"]

    # UI renders the commit subject and recent-land badge
    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert "partial progress (#305)" in html
    assert "最近合入" in html
    assert "work:active" in html


def test_worker_pool_periodic_github_sync_runs_and_records_status(tmp_path: Path) -> None:
    import time as _time

    sync_calls = 0

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        nonlocal sync_calls
        if args[:2] == ["api", "graphql"]:
            return {"data": {"repository": {"all_open": {"totalCount": 1}, "all_closed": {"totalCount": 9}}}}
        sync_calls += 1
        return [
            {
                "number": 501,
                "title": "Auto-synced issue",
                "state": "open",
                "body": "- [ ] Synced automatically",
                "html_url": "https://github.com/org/demo/issues/501",
                "labels": [{"name": "priority:P0"}],
                "assignees": [],
            }
        ]

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    spec = _make_project_spec("demo")
    spec = ProjectSpec(
        **{
            **spec.to_dict(),
            "config": {
                **spec.config,
                "github_sync": {"auto_sync": True, "poll_interval_seconds": 60.0},
            },
        }
    )
    app.projects.register(spec)
    pool = WorkerPool(app, concurrency=1, maintenance_tick_seconds=0.05)
    pool._coordinator_tick()

    # Wait briefly for the single-flight daemon thread to complete
    deadline = _time.monotonic() + 3.0
    while _time.monotonic() < deadline and app.get_github_sync_status("demo") is None:
        _time.sleep(0.05)

    status = app.get_github_sync_status("demo")
    assert status is not None and status["ok"] is True
    assert sync_calls == 1
    assert app.tasks.get("demo", "gh-501").state == "ready"
    assert app.tasks.get("demo", "gh-501").priority == 10


def test_overall_progress_includes_github_historical_closed_without_double_counting(tmp_path: Path) -> None:
    gql_calls = 0

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        nonlocal gql_calls
        if args[:2] == ["api", "graphql"]:
            gql_calls += 1
            return {
                "data": {
                    "repository": {
                        "all_open": {"totalCount": 10},
                        "all_closed": {"totalCount": 90},
                        "s0_open": {"totalCount": 4},
                        "s0_closed": {"totalCount": 36},
                    }
                }
            }
        return [
            {
                "number": 10,
                "title": "Done locally, still open on GH",
                "state": "open",
                "body": "- [ ] Done",
                "html_url": "https://github.com/org/demo/issues/10",
                "labels": [{"name": "P1"}],
                "assignees": [],
            },
            {
                "number": 11,
                "title": "Ready issue",
                "state": "open",
                "body": "- [ ] Ready",
                "html_url": "https://github.com/org/demo/issues/11",
                "labels": [{"name": "P1"}],
                "assignees": [],
            },
        ]

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    spec = _make_project_spec("demo")
    spec = ProjectSpec(
        **{
            **spec.to_dict(),
            "config": {
                **spec.config,
                "github_sync": {
                    "auto_close_on_complete": False,
                    "progress_scopes": [{"label": "roadmap", "name": "Roadmap"}],
                },
            },
        }
    )
    app.projects.register(spec)

    # Mark gh-10 done locally before sync (still open on GitHub)
    app.tasks.add_task("demo", TaskSpec(task_id="gh-10", title="#10 local", priority=30))
    app.tasks.complete_task("demo", "gh-10")

    resp = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert resp.status == 200
    assert gql_calls == 1

    prog = app.dispatch("GET", "/v1/projects/demo/progress").body
    assert prog["total"] == 2  # hot TaskBoard stays lean
    assert prog["overall"]["github_closed"] == 90
    assert prog["overall"]["github_open"] == 10
    assert prog["overall"]["local_done_pending_close"] == 1
    assert prog["overall"]["done"] == 91
    assert prog["overall"]["total"] == 100
    assert prog["overall"]["completion_pct"] == 91.0
    assert prog["overall"]["scopes"][0]["name"] == "Roadmap"
    assert prog["overall"]["scopes"][0]["completion_pct"] == 90.0

    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert "91.0%" in html
    assert "91 / 100 整体完成（含历史已关闭 90）" in html
    assert "Roadmap:" in html
    assert "90.0%" in html


def test_goal_catalog_mechanical_alignment_awaiting_acceptance_drift_and_promotion(tmp_path: Path) -> None:
    bare, work, _, _ = _init_git_repo_with_branch(tmp_path)
    subprocess.run(["git", "-C", str(work), "checkout", "main"], check=True, capture_output=True)

    # 1. Commit versioned acceptance-catalog.json on canonical main (60/100 = 60.0%)
    cat_path = work / "docs" / "acceptance-catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_v1 = {
        "schema_version": 1,
        "version": "scope/v1",
        "goal_summary": "Capability-proved autonomous trading product",
        "groups": [
            {
                "id": "B",
                "name": "Base",
                "nodes": [{"id": "B-00", "kind": "baseline", "weight": 60, "earned": 60, "issues": [1], "outcome": "Base"}],
            },
            {
                "id": "T",
                "name": "Execution",
                "nodes": [
                    {"id": "T-01", "kind": "result", "weight": 20, "earned": 0, "issues": [10], "outcome": "Unattended order execution"},
                    {"id": "T-02", "kind": "result", "weight": 20, "earned": 0, "issues": [11], "outcome": "Multi-day recovery"},
                ],
            },
        ],
    }
    cat_path.write_text(json.dumps(catalog_v1, indent=2), encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "docs/acceptance-catalog.json"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "docs: add goal catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    # Prepare a code candidate for #10 (does NOT edit catalog)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat/t01"], check=True, capture_output=True)
    (work / "src/exec").mkdir(parents=True, exist_ok=True)
    (work / "src/exec/exec.py").write_text("ok = True\n")
    subprocess.run(["git", "-C", str(work), "add", "src/exec/exec.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "feat(exec): implement order loop (#10)"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "feat/t01"], check=True, capture_output=True)
    code_head = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    spec = _make_project_spec("demo", repo_path=bare, allow_skip_ci=True, local_only=True)
    spec = ProjectSpec(
        **{
            **spec.to_dict(),
            "config": {
                **spec.config,
                "goal_catalog": {"repo_relpath": "docs/acceptance-catalog.json"},
            },
        }
    )
    app.projects.register(spec)

    # Add P0 evolution task (#99), P1 goal task (#10), and prematurely-done goal task (#11)
    app.tasks.add_task("demo", TaskSpec(task_id="gh-99", title="#99 P0 refactor backlog", priority=10, context={"source": "github_issue", "issue_number": 99}))
    app.tasks.add_task("demo", TaskSpec(task_id="gh-10", title="#10 Execution loop", priority=30, owned_paths=("src/exec",), context={"source": "github_issue", "issue_number": 10}))
    app.tasks.add_task("demo", TaskSpec(task_id="gh-11", title="#11 Recovery", priority=30, context={"source": "github_issue", "issue_number": 11}))
    app.tasks.complete_task("demo", "gh-11")  # simulate premature done drift!

    # Reconcile without auto-calibration: detects premature_done drift on gh-11
    rec1 = app.dispatch("POST", "/v1/projects/demo/goal-catalog/reconcile", raw_body=b"{}")
    assert rec1.status == 200
    assert any(d["kind"] == "premature_done" and d["task_id"] == "gh-11" for d in rec1.body["drifts"])

    board = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert board.count('class="acceptance-row"') == 1
    assert "将 1 个任务改为待验收" in board
    assert "查看验收项提醒（1）" in board
    assert 'id="attention-remaining-count"' not in board

    # Goal-track task gh-10 (P1) MUST outrank Evolution task gh-99 (P0) in next_ready_tasks!
    nxt = app.tasks.next_ready_tasks("demo", limit=2)
    assert [t.task_id for t in nxt] == ["gh-10", "gh-99"]

    # Context packet includes goal_alignment & awaiting_acceptance completion rule
    ctx = app.tasks.build_task_context("demo", "gh-10")
    assert ctx["goal_alignment"]["track"] == "goal"
    assert ctx["goal_alignment"]["remaining_weight"] == 20
    assert ctx["goal_alignment"]["unaccepted_items"][0]["id"] == "T-01"

    # Auto-calibrate premature_done -> gh-11 becomes awaiting_acceptance, drift disappears!
    rec2 = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/reconcile",
        raw_body=b'{"auto_calibrate_premature_done": true}',
    )
    assert rec2.status == 200
    assert rec2.body["reconciled"]["calibrated_to_awaiting_acceptance"] == ["gh-11"]
    assert app.tasks.get("demo", "gh-11").state == "awaiting_acceptance"
    assert rec2.body["drifts"] == []

    # Claim gh-10 and land code -> transitions to awaiting_acceptance (releases lease, does NOT mark done!)
    app.tasks.claim_task("demo", "gh-10", owner_thread="worker-1", harness="codex")
    assert len(app.tasks.active_leases("demo")) == 1
    land_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": code_head,
                "expected_base_sha": base_sha,
                "task_id": "gh-10",
                "skip_ci_reason": "unit tests ok",
            }
        ).encode(),
    )
    assert land_resp.status == 202
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-goal") is True
    assert app.tasks.get("demo", "gh-10").state == "awaiting_acceptance"
    assert app.tasks.active_leases("demo") == []  # lease released!

    # UI shows 60.0% capability score (NOT inflated!) + scorecard + awaiting_acceptance group
    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert "60.0%" in html
    assert "已验收 60 / 100 分" in html
    assert "验收记录待核对" not in html
    assert "待 AI 代码复审" in html
    assert "准入必做" in html
    assert "准入必做项：T-01（占 20 分）" in html

    # Now land a commit recording verified acceptance for T-01 -> gh-10 auto-promotes to `done` & score becomes 80%!
    catalog_v2 = json.loads(json.dumps(catalog_v1))
    catalog_v2["groups"][1]["nodes"][0]["earned"] = 20
    catalog_v2["groups"][1]["nodes"][0]["evidence"] = "real broker drill passed"
    cat_path.write_text(json.dumps(catalog_v2, indent=2), encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "docs/acceptance-catalog.json"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "docs(acceptance): accept T-01"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:refs/heads/feat/accept-t01"], check=True, capture_output=True)
    acc_head = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    land2 = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": acc_head,
                "expected_base_sha": code_head,
                "skip_ci_reason": "verified T-01 acceptance evidence",
            }
        ).encode(),
    )
    assert land2.status == 202
    assert pool.run_once("w-accept") is True
    assert app.tasks.get("demo", "gh-10").state == "done"
    prog_after = app.dispatch("GET", "/v1/projects/demo/progress").body
    assert prog_after["goal_catalog"]["completion_pct"] == 80.0
    assert prog_after["goal_catalog"]["earned_weight"] == 80


def test_goal_catalog_gate_label_and_post_gate_gaps_excluded_from_denominator(tmp_path: Path) -> None:
    """Verify gate_label and post_gate_gaps render cleanly and never inflate gate denominator or goal track."""
    from dcp.pipeline.goal_catalog import compute_goal_alignment, parse_goal_catalog
    from dcp.core.tasks import TaskRecord
    from dcp.server.ui import render_board_page

    raw = {
        "schema_version": 1,
        "version": "go-live-line/test",
        "gate_label": "生产准入进度（Go-Live Line）",
        "goal_summary": "主进度条锚定生产准入红线",
        "groups": [
            {
                "id": "A",
                "name": "核心基线",
                "nodes": [
                    {"id": "A-01", "kind": "result", "weight": 80, "earned": 80, "issues": [1], "outcome": "已验"},
                    {"id": "A-02", "kind": "result", "weight": 47, "earned": 0, "issues": [2], "outcome": "待验"},
                ],
            }
        ],
        "post_gate_label": "红线之外：投产后 Gap 池",
        "post_gate_note": "不阻塞上线，投产后推进。",
        "post_gate_gaps": [
            {"id": "Gap-1", "title": "投产后策略换代", "stage": "post_go_live", "issues": [392], "summary": "平滑接管"},
            {"id": "Gap-2", "title": "真实摩擦校准", "stage": "post_go_live", "issues": [1886], "summary": "滑点回填"},
        ],
    }
    cat = parse_goal_catalog(raw, source_commit="deadbeef1234", source_path="docs/acceptance-catalog.json")
    assert cat.total_weight == 127
    assert cat.earned_weight == 80
    assert cat.completion_pct == 63.0
    assert cat.gate_label == "生产准入进度（Go-Live Line）"
    assert len(cat.post_gate_gaps) == 2

    tasks_list = [
        TaskRecord(
            project_id="demo", task_id="gh-2", title="红线任务", state="ready",
            priority=30, depends_on=(), owned_paths=(), acceptance=(),
            owner_thread=None, pr_aggregate=None, context={"issue_number": 2},
            failure_count=0, max_auto_retries=3, escalation_reason=None,
            created_at=1.0, updated_at=1.0,
        ),
        TaskRecord(
            project_id="demo", task_id="gh-392", title="红线外 Gap 任务", state="ready",
            priority=60, depends_on=(), owned_paths=(), acceptance=(),
            owner_thread=None, pr_aggregate=None, context={"issue_number": 392},
            failure_count=0, max_auto_retries=3, escalation_reason=None,
            created_at=1.0, updated_at=1.0,
        ),
    ]
    report = compute_goal_alignment(cat, tasks_list)
    assert report["task_alignment"]["gh-2"]["track"] == "goal"
    # Post-gate gap issue #392 MUST remain on other track and NOT hijack goal scheduling!
    assert report["task_alignment"]["gh-392"]["track"] == "other"
    assert report["drifts"] == []

    html = render_board_page(
        projects=[{"project_id": "demo", "state": "active", "spec": {"repository_slug": "org/demo", "adapter": "generic", "config": {}}}],
        active_project={"project_id": "demo", "state": "active", "spec": {"repository_slug": "org/demo", "adapter": "generic", "config": {}}},
        tasks=[
            {
                "task_id": "gh-2", "title": "红线任务", "state": "ready", "priority": 30,
                "depends_on": [], "owned_paths": [], "acceptance": [], "owner_thread": None,
                "context": {"issue_number": 2, "goal_alignment": report["task_alignment"]["gh-2"]},
                "updated_at": 1.0,
            }
        ],
        progress={
            "total": 2, "done": 0, "completion_pct": 0.0, "counts": {"ready": 2},
            "active_leases": [], "escalations": [],
            "goal_catalog": report["catalog"], "alignment_drifts": [],
        },
        ready_next_ids={"gh-2"},
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
    )
    assert "生产准入进度（Go-Live Line）" in html
    assert "80 / 127 分" in html
    assert "后续事项" in html and "2 项 · 不计入准入评分" in html
    assert "红线之外：投产后 Gap 池" not in html
    assert "不阻塞上线，投产后推进。" in html
    assert "Gap-1" in html
    assert "投产后策略换代" in html
    assert "#392" in html


def test_anti_self_grading_land_guard_wip_freeze_and_hard_gates(tmp_path: Path) -> None:
    """Mechanically block self-grading catalog edits, prioritize Go-Live tasks first, and show hard gates."""
    from dcp.pipeline.goal_catalog import parse_goal_catalog, validate_land_catalog_guard
    from dcp.server.ui import render_board_page

    spec = ProjectSpec(
        project_id="demo",
        provider="github",
        host="github.com",
        repository_id="org/demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic",
        config={
            "goal_catalog": {
                "repo_relpath": "docs/manual/concepts/acceptance-catalog.json",
                "require_explicit_catalog_accept": True,
            }
        },
    )

    # Rule 1: feature task land touching catalog is ALWAYS blocked
    err1 = validate_land_catalog_guard(
        spec,
        ["docs/manual/concepts/acceptance-catalog.json"],
        task_id="gh-10",
    )
    assert err1 is not None and "self-grading blocked" in err1

    # Rule 2: bundling code + catalog even without task_id is ALWAYS blocked
    err2 = validate_land_catalog_guard(
        spec,
        ["src/mod.py", "docs/manual/concepts/acceptance-catalog.json"],
        task_id=None,
    )
    assert err2 is not None and "same commit" in err2

    # Rule 3: standalone catalog update without explicit flag blocked when require_explicit_catalog_accept=True
    err3 = validate_land_catalog_guard(
        spec,
        ["docs/manual/concepts/acceptance-catalog.json"],
        task_id=None,
        allow_catalog_update=False,
    )
    assert err3 is not None and "explicit acceptance authority" in err3

    # Authorized standalone catalog acceptance update passes
    assert (
        validate_land_catalog_guard(
            spec,
            ["docs/manual/concepts/acceptance-catalog.json"],
            task_id=None,
            allow_catalog_update=True,
        )
        is None
    )

    # Normal code-only feature commit passes
    assert validate_land_catalog_guard(spec, ["src/mod.py", "tests/test_mod.py"], task_id="gh-10") is None

    # Priority ordering: Go-Live Line (goal) tasks ALWAYS outrank normal (other) tasks even if normal has higher numeric P0
    db = StateDB(tmp_path / "wip.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(spec)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-goal",
            title="红线任务",
            priority=30,
            context={"goal_alignment": {"track": "goal", "remaining_weight": 5}},
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-other",
            title="常规优化特性",
            priority=10,
            context={"goal_alignment": {"track": "other", "remaining_weight": 0}},
        ),
    )
    nxt = app.tasks.next_ready_tasks("demo", limit=5)
    assert [t.task_id for t in nxt] == ["gh-goal", "gh-other"]

    # Hard gates strip renders when key gates are 0
    cat = parse_goal_catalog(
        {
            "version": "v1",
            "gate_label": "生产准入进度（Go-Live Line）",
            "hard_gate_targets": ["R-02", "T"],
            "groups": [
                {"id": "R", "name": "研究", "nodes": [{"id": "R-02", "weight": 4, "earned": 0, "issues": [2151], "outcome": "x"}]},
                {"id": "T", "name": "执行", "nodes": [{"id": "T-01", "weight": 3, "earned": 0, "issues": [2040], "outcome": "y"}]},
            ],
        }
    ).to_summary_dict()
    assert cat["hard_gates"]["all_passed"] is False
    assert len(cat["hard_gates"]["blocking"]) == 2
    html = render_board_page(
        projects=[{"project_id": "demo", "state": "active", "spec": spec.to_dict()}],
        active_project={"project_id": "demo", "state": "active", "spec": spec.to_dict()},
        tasks=[],
        progress={"total": 0, "done": 0, "completion_pct": 0.0, "counts": {}, "active_leases": [], "escalations": [], "goal_catalog": cat, "alignment_drifts": []},
        ready_next_ids=set(),
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
    )
    assert "未达生产准入门槛" in html
    assert "WIP 冻结" not in html
    assert "R-02 (0/4)" in html
    assert "T (0/3)" in html
    assert 'href="/ui/projects/demo?view=scorecard&amp;group=R#goal-scorecard"' in html
    assert 'href="/ui/projects/demo?view=scorecard&amp;group=T#goal-scorecard"' in html


def test_acceptance_batch_trigger_profiles_prompt_and_deterministic_merger(tmp_path: Path) -> None:
    from dcp.executors import (
        DEFAULT_REVIEWER_PROFILES,
        ReviewerProfile,
        acceptance_batch_policy,
        build_batch_acceptance_prompt,
        build_reviewer_command,
        evaluate_batch_trigger,
        merge_batch_verdicts,
    )

    now = 1_700_000_000.0
    # 1. Batch trigger: empty -> False, 3 fresh -> False, 4 fresh -> True, 1 waited 6.1h -> True
    assert evaluate_batch_trigger([], batch_size=4, max_wait_hours=6.0, now=now)["should_trigger"] is False
    three_fresh = [{"task_id": f"gh-{i}", "updated_at": now - 3600, "context": {}} for i in range(1, 4)]
    t3 = evaluate_batch_trigger(three_fresh, batch_size=4, max_wait_hours=6.0, now=now)
    assert t3["should_trigger"] is False and t3["pending_count"] == 3
    four_fresh = [*three_fresh, {"task_id": "gh-4", "updated_at": now - 600, "context": {}}]
    t4 = evaluate_batch_trigger(four_fresh, batch_size=4, max_wait_hours=6.0, now=now)
    assert t4["should_trigger"] is True and t4["pending_count"] == 4
    one_old = [{"task_id": "gh-9", "updated_at": now - (6.1 * 3600), "context": {}}]
    t_old = evaluate_batch_trigger(one_old, batch_size=4, max_wait_hours=6.0, now=now)
    assert t_old["should_trigger"] is True and t_old["oldest_wait_hours"] >= 6.0

    # Manual long-horizon acceptance tasks are excluded from auto batch count; already-reviewed SHAs are deduped
    mixed = [
        {"task_id": "gh-1882", "updated_at": now - 7200, "context": {}},
        {"task_id": "gh-old-reviewed", "updated_at": now - 3600, "context": {"completion_summary": {"commit_sha": "abc1234"}, "last_acceptance_review": {"commit_sha": "abc1234", "verdict": "reject"}}},
        {"task_id": "gh-new-1", "updated_at": now - 600, "context": {"completion_summary": {"commit_sha": "def5678", "landed_at": now - 100}}},
        {"task_id": "gh-new-2", "updated_at": now - 900, "context": {"completion_summary": {"commit_sha": "fed9876", "landed_at": now - 500}}},
    ]
    t_mix = evaluate_batch_trigger(mixed, batch_size=4, max_wait_hours=6.0, manual_task_ids={"gh-1882"}, now=now)
    assert t_mix["pending_count"] == 2
    assert t_mix["manual_excluded_count"] == 1
    assert t_mix["task_ids"] == ["gh-new-1", "gh-new-2"]  # newest landed first

    # 2. Policy defaults & CLI command builders (agy for Claude/Gemini, codex for GPT)
    pol = acceptance_batch_policy({})
    assert pol["batch_size"] == 4
    assert pol["max_wait_hours"] == 6.0
    assert pol["default_reviewers"] == ["claude_opus_high", "gemini_neon_high"]
    assert set(DEFAULT_REVIEWER_PROFILES.keys()) >= {"claude_opus_high", "gemini_neon_high", "codex_astra_high"}

    schema_p = tmp_path / "schema.json"
    out_p = tmp_path / "out.json"
    settings_p = tmp_path / "settings.json"
    p_agy = ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", binary="/usr/local/bin/agy")
    cmd_agy = build_reviewer_command(
        p_agy, prompt="audit", schema_path=schema_p, workdir=tmp_path, output_file=out_p, settings_path=settings_p
    )
    assert cmd_agy[:5] == ["/usr/local/bin/agy", "--sandbox", "--disable-slash-commands", "--settings", str(settings_p)]
    assert "--model" in cmd_agy and "claude-opus-5-5-high" in cmd_agy
    assert "--effort" not in cmd_agy  # effort already embedded in model id
    assert "--json-schema" in cmd_agy
    assert cmd_agy[-2] == "--print"
    assert cmd_agy[-1].startswith("audit")
    assert "<communication_style>" in cmd_agy[-1]
    assert "沿用用户和参考资料里的用词" in cmd_agy[-1]
    assert "600s" in cmd_agy

    p_codex = ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", binary="/usr/local/bin/codex")
    cmd_codex = build_reviewer_command(p_codex, prompt="audit", schema_path=schema_p, workdir=tmp_path, output_file=out_p)
    assert cmd_codex[:4] == ["/usr/local/bin/codex", "exec", "--sandbox", "read-only"]
    assert "gpt-6.2-astra" in cmd_codex
    assert 'model_reasoning_effort="high"' in cmd_codex
    assert "--output-schema" in cmd_codex
    assert cmd_codex[-1] == "audit"  # codex already inherits ~/.codex/config.toml developer_instructions

    # 3. High-signal community-calibrated prompt structure + full <batch_context>
    pkt1 = {"task_id": "gh-1", "title": "Wire risk gate", "acceptance": ["Real history passed"], "owned_paths": ["src/risk"], "author_family": "gpt"}
    pkt2 = {"task_id": "gh-2", "title": "Fix calendar authority", "acceptance": ["Cover 2027"], "owned_paths": ["src/cal"], "author_family": "gemini"}
    prompt = build_batch_acceptance_prompt(
        "demo",
        [pkt1],
        batch_context_packets=[pkt1, pkt2],
        project_rubric_notes=["Never allow empty account_history on live path"],
    )
    for tag in ("<role>", "<verification_protocol>", "<severity_and_verdict_rubric>", "<anti_false_positive_rules>", "<project_rubric>", "<batch_context>"):
        assert tag in prompt
    assert "Never allow empty account_history on live path" in prompt
    assert "Fix calendar authority" in prompt  # sibling task full batch context included!

    # 3b. Automatic heterogeneous reviewer routing by developing model family
    from dcp.executors import infer_task_author_family, resolve_reviewer_profiles, select_reviewers_for_author_family

    all_profs = resolve_reviewer_profiles({})
    assert [p.profile_id for p in select_reviewers_for_author_family("gemini", all_profs)] == ["claude_opus_high", "codex_astra_high"]
    assert [p.profile_id for p in select_reviewers_for_author_family("gpt", all_profs)] == ["claude_opus_high", "gemini_neon_high"]
    assert [p.profile_id for p in select_reviewers_for_author_family("claude", all_profs)] == ["gemini_neon_high", "codex_astra_high"]
    assert [
        p.profile_id for p in select_reviewers_for_author_family("gpt", all_profs, disabled_profiles=["claude_opus_high"])
    ] == ["gemini_neon_high"]

    fam_g, _ = infer_task_author_family({"owner_thread": "gemini-4-neon-worker"}, default_author_family="gpt")
    assert fam_g == "gemini"
    fam_c, _ = infer_task_author_family({"context": {"author_model": "gpt-6.2-astra"}}, default_author_family="gemini")
    assert fam_c == "gpt"

    # Per-task heterogeneous expected_reviewers_by_task: 3 distinct profiles across batch, 2 per task -> non-degraded PASS
    hetero_runs = [
        {"ok": True, "profile": {"id": "claude_opus_high", "model": "claude-opus-5-5-high", "effort": "high"}, "payload": {"results": [{"task_id": "t-gpt", "verdict": "pass", "summary": "ok", "findings": [], "questions": []}, {"task_id": "t-gem", "verdict": "pass", "summary": "ok", "findings": [], "questions": []}], "out_of_scope_proposals": []}},
        {"ok": True, "profile": {"id": "gemini_neon_high", "model": "gemini-4-neon-high", "effort": "high"}, "payload": {"results": [{"task_id": "t-gpt", "verdict": "pass", "summary": "ok", "findings": [], "questions": []}], "out_of_scope_proposals": []}},
        {"ok": True, "profile": {"id": "codex_astra_high", "model": "gpt-6.2-astra", "effort": "high"}, "payload": {"results": [{"task_id": "t-gem", "verdict": "pass", "summary": "ok", "findings": [], "questions": []}], "out_of_scope_proposals": []}},
    ]
    hetero_m = merge_batch_verdicts(
        hetero_runs,
        task_ids=["t-gpt", "t-gem"],
        expected_reviewers_by_task={"t-gpt": ["claude_opus_high", "gemini_neon_high"], "t-gem": ["claude_opus_high", "codex_astra_high"]},
    )
    assert hetero_m["results"]["t-gpt"]["verdict"] == "pass" and hetero_m["results"]["t-gpt"]["degraded_pass"] is False
    assert hetero_m["results"]["t-gem"]["verdict"] == "pass" and hetero_m["results"]["t-gem"]["degraded_pass"] is False

    # 4. Deterministic fail-closed merger: pass / grounded reject veto / ungrounded nitpick intercept / needs_human / reviewer error
    runs = [
        {
            "ok": True,
            "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "elapsed_s": 12.1,
            "payload": {
                "results": [
                    {"task_id": "t-pass", "verdict": "pass", "summary": "Verified end-to-end", "findings": [], "questions": []},
                    {
                        "task_id": "t-rej",
                        "verdict": "reject",
                        "summary": "Orphan module not wired",
                        "findings": [
                            {
                                "severity": "blocker",
                                "confidence": 0.95,
                                "location": "src/live.py:42",
                                "evidence_quote": "account_history=[]",
                                "detail": "Live caller passes empty history",
                            }
                        ],
                        "questions": [],
                    },
                    {
                        "task_id": "t-nit",
                        "verdict": "reject",
                        "summary": "Naming preference",
                        "findings": [
                            {
                                "severity": "minor",
                                "confidence": 0.6,
                                "location": "src/util.py:3",
                                "evidence_quote": "x = 1",
                                "detail": "Prefer clearer variable name",
                            }
                        ],
                        "questions": [],
                    },
                    {
                        "task_id": "t-human",
                        "verdict": "needs_human",
                        "summary": "Need threshold confirmation",
                        "findings": [],
                        "questions": [
                            {
                                "id": "q1",
                                "question": "是否放宽回撤阈值？",
                                "multi_select": False,
                                "options": [{"label": "维持严格 10%", "detail": "推荐", "recommended": True}],
                            }
                        ],
                    },
                ],
                "out_of_scope_proposals": [{"severity": "P0", "title": "Calendar expires 2026-12-31", "detail": "Upgrade dep"}],
            },
        },
        {
            "ok": True,
            "profile": {"id": "gemini_neon_high", "cli": "agy", "model": "gemini-4-neon-high", "effort": "high"},
            "elapsed_s": 10.4,
            "payload": {
                "results": [
                    {"task_id": "t-pass", "verdict": "pass", "summary": "Clean", "findings": [], "questions": []},
                    {"task_id": "t-rej", "verdict": "pass", "summary": "Looks ok", "findings": [], "questions": []},
                    {"task_id": "t-nit", "verdict": "pass", "summary": "Clean", "findings": [], "questions": []},
                    {"task_id": "t-human", "verdict": "pass", "summary": "Clean", "findings": [], "questions": []},
                ],
                "out_of_scope_proposals": [],
            },
        },
    ]
    merged = merge_batch_verdicts(runs, task_ids=["t-pass", "t-rej", "t-nit", "t-human"])
    assert merged["results"]["t-pass"]["verdict"] == "pass"
    assert merged["results"]["t-rej"]["verdict"] == "reject"  # grounded veto wins
    assert merged["results"]["t-nit"]["verdict"] == "needs_human"  # ungrounded minor-only reject intercepted fail-closed
    assert merged["results"]["t-human"]["verdict"] == "needs_human"
    assert len(merged["results"]["t-human"]["questions"]) == 1
    assert len(merged["out_of_scope_proposals"]) == 1

    # Single-side reviewer failure (e.g., quota/timeout):
    # - Default (`allow_partial_pass=True`): degrades gracefully and passes with audit trail when >=1 valid reviewer passed
    degraded = merge_batch_verdicts(
        [runs[0], {"ok": False, "profile": {"id": "gemini_neon_high"}, "error": "quota exhausted", "payload": None}],
        task_ids=["t-pass"],
    )
    assert degraded["results"]["t-pass"]["verdict"] == "pass"
    assert degraded["results"]["t-pass"]["degraded_pass"] is True
    assert any("容错降级放行" in s for s in degraded["results"]["t-pass"]["summaries"])

    # - Strict mode (`allow_partial_pass=False`): still fails closed to needs_human
    strict_err = merge_batch_verdicts(
        [runs[0], {"ok": False, "profile": {"id": "gemini_neon_high"}, "error": "timeout", "payload": None}],
        task_ids=["t-pass"],
        allow_partial_pass=False,
    )
    assert strict_err["results"]["t-pass"]["verdict"] == "needs_human"

    # - All reviewers failed (0 valid verdicts): ALWAYS fails closed to needs_human (never blind-pass)
    all_err = merge_batch_verdicts(
        [
            {"ok": False, "profile": {"id": "claude_opus_high"}, "error": "quota exhausted", "payload": None},
            {"ok": False, "profile": {"id": "gemini_neon_high"}, "error": "timeout", "payload": None},
        ],
        task_ids=["t-pass"],
    )
    assert all_err["results"]["t-pass"]["verdict"] == "needs_human"


def test_acceptance_apply_verdicts_catalog_award_rework_decisions_and_env_filter(tmp_path: Path) -> None:
    bare, work, _base, head_sha = _init_git_repo_with_branch(tmp_path)
    subprocess.run(["git", "-C", str(work), "checkout", "main"], check=True, capture_output=True)
    cat_path = work / "docs/catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(
        json.dumps(
            {
                "version": "v1",
                "gate_label": "Go-Live",
                "groups": [
                    {
                        "id": "A",
                        "name": "Core",
                        "nodes": [
                            {"id": "A-01", "weight": 3, "earned": 0, "issues": [1], "outcome": "normal item"},
                            {"id": "R-02", "weight": 4, "earned": 0, "issues": [2], "outcome": "high-risk signoff item"},
                            {"id": "B-01", "weight": 2, "earned": 0, "issues": [3], "outcome": "rework item"},
                            {"id": "C-01", "weight": 2, "earned": 0, "issues": [4], "outcome": "decision item"},
                        ],
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(work), "add", "docs/catalog.json"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "add catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)

    spec = _make_project_spec("demo", repo_path=bare, local_only=True)
    spec.config["goal_catalog"] = {"repo_relpath": "docs/catalog.json", "require_explicit_catalog_accept": True}
    spec.config.setdefault("review", {})["post_land"] = {
        "batch_size": 4,
        "max_wait_hours": 6.0,
        "max_auto_rejects": 2,
        "human_signoff_items": ["R-02"],
    }
    db = StateDB(tmp_path / "acc.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(spec)

    for idx, (tid, title, labels) in enumerate(
        [
            ("gh-1", "Normal task", []),
            ("gh-2", "High risk signoff task", []),
            ("gh-3", "Needs rework task", []),
            ("gh-4", "Needs human decision task", []),
            ("gh-5", "Mac-only UI task", ["env:mac-ewealth"]),
            ("gh-6", "Generic Linux/Mac task", []),
        ],
        1,
    ):
        app.tasks.add_task(
            "demo",
            TaskSpec(
                task_id=tid,
                title=title,
                priority=30,
                context={"issue_number": idx, "labels": labels, "completion_summary": {"commit_sha": head_sha}},
            ),
        )
    for tid in ("gh-1", "gh-2", "gh-3", "gh-4"):
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": head_sha})

    # Environment tag filtering on next_ready_tasks
    mac_only = app.dispatch("GET", "/v1/projects/demo/tasks/next", query={"env": "mac-ewealth"})
    assert [t["task_id"] for t in mac_only.body["tasks"]] == ["gh-5"]
    no_mac = app.dispatch("GET", "/v1/projects/demo/tasks/next", query={"exclude_env": "mac-ewealth"})
    assert [t["task_id"] for t in no_mac.body["tasks"]] == ["gh-6"]

    # Apply batch verdicts via single reviewer run
    rev_runs = [
        {
            "ok": True,
            "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "elapsed_s": 5.0,
            "payload": {
                "results": [
                    {"task_id": "gh-1", "verdict": "pass", "summary": "Verified A-01", "findings": [], "questions": []},
                    {"task_id": "gh-2", "verdict": "pass", "summary": "Verified R-02", "findings": [], "questions": []},
                    {
                        "task_id": "gh-3",
                        "verdict": "reject",
                        "summary": "Missing live caller",
                        "findings": [
                            {
                                "severity": "blocker",
                                "confidence": 0.95,
                                "location": "src/b.py:12",
                                "evidence_quote": "pass",
                                "detail": "Wire into runtime",
                            }
                        ],
                        "questions": [],
                    },
                    {
                        "task_id": "gh-4",
                        "verdict": "needs_human",
                        "summary": "Choose behavior",
                        "findings": [],
                        "questions": [
                            {
                                "id": "q1",
                                "question": "选择重试策略",
                                "multi_select": False,
                                "options": [
                                    {"label": "指数退避", "detail": "稳健", "recommended": True},
                                    {"label": "立即失败", "detail": "快速暴露", "recommended": False},
                                ],
                            }
                        ],
                    },
                ],
                "out_of_scope_proposals": [{"severity": "P1", "title": "Extra check", "detail": "Check later"}],
            },
        }
    ]
    # Freeze server-side review snapshots at batch start (exact production workflow)
    start_res = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "running", "run_id": "test-run-1", "task_ids": ["gh-1", "gh-2", "gh-3", "gh-4"]}).encode(),
    )
    assert start_res.status == 200
    res = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps({"run_id": "test-run-1", "task_ids": ["gh-1", "gh-2", "gh-3", "gh-4"], "reviewer_runs": rev_runs}).encode(),
    )
    assert res.status == 200
    settles = res.body["summary"]["settlements"]
    assert settles["gh-1"]["action"] == "accepted"
    assert settles["gh-2"]["action"] == "awaiting_human_signoff"
    assert settles["gh-3"]["action"] == "requeued_for_rework"
    assert settles["gh-4"]["action"] == "escalated_needs_human"

    # gh-1 is done and A-01 earned=3 is committed to bare repo
    assert app.tasks.get("demo", "gh-1").state == "done"
    cat_after_1 = json.loads(subprocess.check_output(["git", "--git-dir", str(bare), "show", "main:docs/catalog.json"], text=True))
    a01 = [n for n in cat_after_1["groups"][0]["nodes"] if n["id"] == "A-01"][0]
    r02 = [n for n in cat_after_1["groups"][0]["nodes"] if n["id"] == "R-02"][0]
    assert a01["earned"] == 3
    assert r02["earned"] == 0  # still waiting for operator signoff!

    # gh-3 has rework_priority=True -> sorted ahead of gh-6
    nxt = app.tasks.next_ready_tasks("demo", limit=5, exclude_env_tags=("mac-ewealth",))
    assert nxt[0].task_id == "gh-3"

    # 2nd rejection of gh-3 escalates to human arbitration
    app.tasks.mark_awaiting_acceptance("demo", "gh-3", summary={"commit_sha": head_sha})
    res2 = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "task_ids": ["gh-3"],
                "reviewed_snapshots": app._capture_review_snapshots("demo", ["gh-3"]),
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
                        "payload": {
                            "results": [
                                {
                                    "task_id": "gh-3",
                                    "verdict": "reject",
                                    "summary": "Still broken",
                                    "findings": [
                                        {
                                            "severity": "blocker",
                                            "confidence": 0.9,
                                            "location": "src/b.py:12",
                                            "evidence_quote": "pass",
                                            "detail": "Still stubbed",
                                        }
                                    ],
                                    "questions": [],
                                }
                            ],
                            "out_of_scope_proposals": [],
                        },
                    }
                ],
            }
        ).encode(),
    )
    assert res2.body["summary"]["settlements"]["gh-3"]["action"] == "escalated_max_rejects"
    assert app.tasks.get("demo", "gh-3").state == "escalated"

    # Operator approves high-risk signoff on gh-2 -> awards R-02 (4 pts) and closes gh-2
    signoff_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/gh-2/decision",
        raw_body=json.dumps({"action": "approve_accept", "custom_note": "人工复核通过"}).encode(),
    )
    assert signoff_resp.status == 200
    assert app.tasks.get("demo", "gh-2").state == "done"
    cat_after_2 = json.loads(subprocess.check_output(["git", "--git-dir", str(bare), "show", "main:docs/catalog.json"], text=True))
    r02_after = [n for n in cat_after_2["groups"][0]["nodes"] if n["id"] == "R-02"][0]
    assert r02_after["earned"] == 4

    # Operator answers gh-4 structured decision -> requeued to ready with rework_priority & context preserved
    dec_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/gh-4/decision",
        raw_body=json.dumps(
            {
                "action": "requeue",
                "answers": [{"question_id": "q1", "question": "选择重试策略", "selected": ["指数退避"], "custom": "最多3次"}],
                "custom_note": "按方案一落地",
            }
        ).encode(),
    )
    assert dec_resp.status == 200
    assert dec_resp.body["task"]["state"] == "ready"
    ctx4 = app.tasks.build_task_context("demo", "gh-4")
    assert ctx4["rework_priority"] is True
    assert ctx4["human_decisions"][0]["custom_note"] == "按方案一落地"


def test_upgraded_ui_renders_dual_progress_decision_cards_and_strict_csp(tmp_path: Path) -> None:
    from dcp.pipeline.goal_catalog import parse_goal_catalog
    from dcp.server.ui import UI_CSS, UI_JS, render_board_page

    spec = _make_project_spec("demo")
    cat = parse_goal_catalog(
        {
            "version": "v1",
            "gate_label": "Go-Live",
            "groups": [
                {
                    "id": "A",
                    "name": "Core",
                    "nodes": [
                        {"id": "A-01", "weight": 6, "earned": 6, "issues": [1], "outcome": "done item"},
                        {"id": "A-02", "weight": 4, "earned": 0, "issues": [2], "outcome": "awaiting item"},
                    ],
                }
            ],
        }
    ).to_summary_dict()
    tasks = [
        {
            "task_id": "gh-2",
            "title": "Awaiting independent review",
            "state": "awaiting_acceptance",
            "priority": 20,
            "depends_on": [],
            "owned_paths": ["src/a.py"],
            "acceptance": ["Real wiring"],
            "context": {
                "labels": ["env:mac-ewealth"],
                "goal_alignment": {
                    "track": "goal",
                    "remaining_weight": 4,
                    "unaccepted_items": [{"id": "A-02", "remaining_weight": 4, "outcome": "awaiting item"}],
                },
            },
        },
        {
            "task_id": "gh-signoff",
            "title": "High-risk signoff item",
            "state": "escalated",
            "priority": 10,
            "depends_on": [],
            "owned_paths": [],
            "acceptance": [],
            "escalation_reason": "全部 PASS 等待人工批准",
            "context": {
                "human_signoff_pending": {
                    "node_ids": ["R-02"],
                    "summaries": ["[claude_opus_high] Verified end-to-end"],
                }
            },
        },
        {
            "task_id": "gh-q",
            "title": "Multi-question architecture decision",
            "state": "escalated",
            "priority": 20,
            "depends_on": [],
            "owned_paths": [],
            "acceptance": [],
            "escalation_reason": "需要人工拍板",
            "context": {
                "rework_priority": True,
                "decision_questions": [
                    {
                        "id": "q1",
                        "question": "选择缓存策略",
                        "multi_select": False,
                        "options": [
                            {"label": "本地 SQLite", "detail": "零外部依赖", "recommended": True},
                            {"label": "Redis", "detail": "跨进程共享", "recommended": False},
                        ],
                    }
                ],
            },
        },
    ]
    acc_status = {
        "review": {"post_land": {
            "batch_size": 4,
            "max_wait_hours": 6.0,
            "default_reviewers": ["claude_opus_high", "gemini_neon_high"],
            "profiles": {
                "claude_opus_high": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
                "gemini_neon_high": {"id": "gemini_neon_high", "cli": "agy", "model": "gemini-4-neon-high", "effort": "high"},
            },
        }},
        "in_progress": None,
        "trigger": {
            "pending_count": 1,
            "batch_size": 4,
            "max_wait_hours": 6.0,
            "oldest_wait_hours": 1.0,
            "should_trigger": False,
            "reason": "已有 1 个任务，满 4 个或最早一项等满 6 小时可启动",
            "task_ids": ["gh-2"],
            "manual_task_ids": [],
            "in_progress_task_ids": [],
            "unclassified_task_ids": [],
        },
        "last_report": {
            "applied_at": 1_700_000_000.0,
            "reviewers": [{"id": "claude_opus_high", "model": "claude-opus-5-5-high", "effort": "high"}],
            "settlements": {"gh-1": {"action": "accepted"}},
            "out_of_scope_proposals": [{"severity": "P0", "source": "claude_opus_high", "title": "Calendar expiry", "detail": "Fix soon"}],
        },
    }
    html = render_board_page(
        projects=[{"project_id": "demo", "state": "active", "spec": spec.to_dict()}],
        active_project={"project_id": "demo", "state": "active", "spec": spec.to_dict()},
        tasks=tasks,
        progress={
            "total": 3,
            "done": 0,
            "completion_pct": 0.0,
            "counts": {"awaiting_acceptance": 1, "escalated": 2},
            "active_leases": [],
            "escalations": [],
            "goal_catalog": cat,
            "alignment_drifts": [],
        },
        ready_next_ids=set(),
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        acceptance_status=acc_status,
    )
    # Zero inline style attributes (strict CSP style-src 'self' compliance)
    assert 'style="' not in html
    assert 'data-pct="60.00"' in html
    assert 'data-pct="40.00"' in html
    assert "seg-awaiting" in html
    assert "已合入，待验收 4 分，尚未计入 60.0%" in html
    assert "批准并核销得分" in html
    assert "提交决策并放回待开发" in html
    assert "选择缓存策略" in html
    assert "AI 代码复审" in html
    assert "等待凑批" in html
    assert "复审方式：按开发模型自动选择其他模型复审" in html
    assert "范围外发现建议" in html
    assert "返工高优" in html
    assert "env:mac-ewealth" in html
    assert "kpi-grid" not in html  # redundant 5-box KPI grid removed
    assert 'id="acceptance-preset"' not in html  # zero manual model picker dropdown
    assert 'id="filter-status"' in html
    assert 'id="filter-scope"' in html
    assert '<span class="score-meta">1 组</span>' in html  # dynamic group count, never hardcoded 8
    assert "标记任务完成" in html
    assert "collapsible-card" in html
    assert "btn-attention-refresh" in html
    assert "@media (max-width: 640px)" in UI_CSS
    assert "resolveAttentionCard" in UI_JS
    assert "js-decision-form" in UI_JS
    assert "js-signoff-action" in UI_JS
    assert "data-pct" in UI_JS


def test_acceptance_run_state_lifecycle_and_four_way_classification(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "runstate.sqlite3")
    app = ControlPlaneApp(db)
    spec = _make_project_spec("demo")
    spec.config.setdefault("review", {})["post_land"] = {
        "batch_size": 4,
        "max_wait_hours": 6.0,
        "manual_acceptance_tasks": ["gh-manual"],
    }
    app.projects.register(spec)

    for tid, ctx in [
        ("gh-running", {"completion_summary": {"commit_sha": "aaa1111"}}),
        ("gh-queued", {"completion_summary": {"commit_sha": "bbb2222"}}),
        ("gh-manual", {"completion_summary": {"commit_sha": "ccc3333"}}),
        (
            "gh-reviewed",
            {
                "completion_summary": {"commit_sha": "ddd4444"},
                "last_acceptance_review": {"commit_sha": "ddd4444", "verdict": "reject"},
            },
        ),
    ]:
        app.tasks.add_task("demo", TaskSpec(task_id=tid, title=f"Task {tid}", context=ctx))
        app.tasks.mark_awaiting_acceptance("demo", tid, summary=ctx["completion_summary"])

    # 1. Start running batch for gh-running -> excluded from queued pending_count
    r_start = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps(
            {"status": "running", "run_id": "run-1", "task_ids": ["gh-running"], "runner": "macbook", "ttl_sec": 600}
        ).encode(),
    )
    assert r_start.status == 200
    st1 = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
    assert st1["in_progress"]["status"] == "running"
    assert st1["in_progress"]["stale"] is False
    assert st1["trigger"]["in_progress_task_ids"] == ["gh-running"]
    assert st1["trigger"]["task_ids"] == ["gh-queued"]
    assert st1["trigger"]["pending_count"] == 1
    assert st1["trigger"]["manual_task_ids"] == ["gh-manual"]
    assert st1["trigger"]["unclassified_task_ids"] == ["gh-reviewed"]

    # 2. Expired TTL marks in_progress stale and returns gh-running to eligible queue
    started_at = float(st1["in_progress"]["started_at"])
    st_stale = app._acceptance_status_dict("demo", now=started_at + 700.0)
    assert st_stale["in_progress"]["stale"] is True
    assert set(st_stale["trigger"]["task_ids"]) == {"gh-running", "gh-queued"}
    assert st_stale["trigger"]["in_progress_task_ids"] == []

    # 3. Mismatched run_id idle update is ignored; matching run_id clears to idle
    r_ign = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "stale-other-run"}).encode(),
    )
    assert r_ign.status == 200 and r_ign.body.get("ignored") is True
    r_end = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/run-state",
        raw_body=json.dumps({"status": "idle", "run_id": "run-1"}).encode(),
    )
    assert r_end.status == 200 and not r_end.body.get("ignored")
    st_after = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
    assert st_after["in_progress"] is None


def test_ui_title_cleaning_dedupe_and_six_state_review_copy() -> None:
    from dcp.server.ui import _clean_display_title, _dedupe_notes, render_board_page

    # Title cleaning rules
    assert _clean_display_title("#2266 Roadmap: [P0] 修复结算路径", issue_number=2266, priority_label="P0") == "修复结算路径"
    assert _clean_display_title("#2250 [P1] 保留不同编号和优先级", issue_number=2266, priority_label="P0") == "#2250 [P1] 保留不同编号和优先级"
    assert _clean_display_title("[LIVE] 保留业务方括号", issue_number=10, priority_label="P0") == "[LIVE] 保留业务方括号"
    assert _clean_display_title("#10 [P0]", issue_number=10, priority_label="P0") == "#10 [P0]"

    # Duplicate notes merging
    merged_notes = _dedupe_notes([{"at": 100.0, "note": "重复提醒"}, {"at": 200.0, "note": "重复提醒"}, {"at": 150.0, "note": "另一条"}])
    assert len(merged_notes) == 2
    assert merged_notes[0]["count"] == 2 and merged_notes[0]["latest_at"] == 200.0

    spec = _make_project_spec("demo").to_dict()
    base_tasks = [
        {
            "task_id": "gh-1879",
            "title": "#1879 Roadmap: [P1] 将运行告警送达 operator",
            "state": "awaiting_acceptance",
            "priority": 30,
            "depends_on": [],
            "owned_paths": ["src/notify/"],
            "acceptance": ["[ ] 补齐实际送达与确认记录"],
            "context": {
                "issue_number": 1879,
                "issue_url": "https://github.com/org/demo/issues/1879",
                "labels": ["roadmap", "work:blocked"],
            },
            "updated_at": 1000.0,
        }
    ]
    base_prog = {"total": 1, "done": 0, "completion_pct": 0.0, "counts": {"awaiting_acceptance": 1}, "active_leases": [], "escalations": []}

    def _render_with_acc(acc: dict[str, Any]) -> str:
        return render_board_page(
            projects=[{"project_id": "demo", "state": "active", "spec": spec}],
            active_project={"project_id": "demo", "state": "active", "spec": spec},
            tasks=base_tasks,
            progress=base_prog,
            ready_next_ids=set(),
            operations=[],
            health={"writer_epoch": 1, "storage": {}},
            acceptance_status=acc,
            now=1600.0,
        )

    pol = {"batch_size": 4, "max_wait_hours": 6.0, "auto_route_by_author": True}
    # State 1: Active non-stale in_progress
    h_run = _render_with_acc({
        "review": {"post_land": pol},
        "in_progress": {"status": "running", "task_ids": ["gh-1879"], "started_at": 1000.0, "stale": False},
        "trigger": {"pending_count": 0, "batch_size": 4, "max_wait_hours": 6.0, "task_ids": [], "manual_task_ids": [], "in_progress_task_ids": ["gh-1879"]},
    })
    assert "AI 正在复审" in h_run and "本批 1 个任务" in h_run and "已运行 10 分钟" in h_run

    # State 2: Stale in_progress
    h_stale = _render_with_acc({
        "review": {"post_land": pol},
        "in_progress": {"status": "running", "task_ids": ["gh-1879"], "started_at": 100.0, "stale": True},
        "trigger": {"pending_count": 0, "batch_size": 4, "max_wait_hours": 6.0, "task_ids": [], "manual_task_ids": ["gh-1879"]},
    })
    assert "运行状态待确认" in h_stale

    # State 3: Idle empty + 1 manual task shortcut + cleaned title + searchable #1879 & gh-1879
    h_idle = _render_with_acc({
        "review": {"post_land": pol},
        "in_progress": None,
        "trigger": {"pending_count": 0, "batch_size": 4, "max_wait_hours": 6.0, "oldest_wait_hours": 0.0, "task_ids": [], "manual_task_ids": ["gh-1879"]},
    })
    assert "AI 复审空闲" in h_idle and "当前没有排队任务" in h_idle
    assert "0/4" not in h_idle
    assert "待实跑或人工验收" in h_idle and "1 个任务 ›" in h_idle
    assert "需人工验证：补齐实际送达与确认记录" in h_idle
    assert "待补证" not in h_idle
    assert '<h3 class="task-title">将运行告警送达 operator</h3>' in h_idle
    assert "gh-1879 #1879" in h_idle

    # State 4: Idle batch threshold reached
    h_ready = _render_with_acc({
        "review": {"post_land": pol},
        "in_progress": None,
        "trigger": {"pending_count": 4, "batch_size": 4, "max_wait_hours": 6.0, "oldest_wait_hours": 1.0, "task_ids": ["gh-1879"], "manual_task_ids": []},
    })
    assert "可启动复审" in h_ready and "达到批量门槛" in h_ready

    # State 5: Idle max-wait reached
    h_wait = _render_with_acc({
        "review": {"post_land": pol},
        "in_progress": None,
        "trigger": {"pending_count": 2, "batch_size": 4, "max_wait_hours": 6.0, "oldest_wait_hours": 6.5, "task_ids": ["gh-1879"], "manual_task_ids": []},
    })
    assert "可启动复审" in h_wait and "最早一项已等 6.5 小时" in h_wait

    # State 6: Unreported run-state (no `in_progress` key)
    h_unrep = _render_with_acc({
        "review": {"post_land": pol},
        "trigger": {"pending_count": 0, "batch_size": 4, "max_wait_hours": 6.0, "task_ids": [], "manual_task_ids": ["gh-1879"]},
    })
    assert "运行状态未上报" in h_unrep


def test_review_scope_all_sends_non_goal_land_to_awaiting_acceptance_and_settles_via_review(tmp_path: Path) -> None:
    bare, work, base_sha, head_sha = _init_git_repo_with_branch(tmp_path)
    closed_issues: list[int] = []

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        joined = " ".join(args)
        if "/comments" in joined:
            return {"id": 9, "html_url": "https://github.com/org/demo/issues/77#issuecomment-9"}
        if "--method PATCH" in joined:
            closed_issues.append(77)
            return {"number": 77, "state": "closed"}
        if "repos/org/demo/issues?" in joined:
            return []  # simulate #77 already closed externally on GitHub
        if args[:2] == ["api", "graphql"]:
            return {"data": {"repository": {"all_open": {"totalCount": 0}, "all_closed": {"totalCount": 1}}}}
        raise AssertionError(f"unexpected gh call: {args}")

    db = StateDB(tmp_path / "all_scope.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    spec = _make_project_spec("demo", repo_path=bare, allow_skip_ci=True, local_only=True)
    spec.config.setdefault("review", {})["post_land"] = {"review_scope": "all", "batch_size": 4, "max_wait_hours": 6.0}
    app.projects.register(spec)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-77",
            title="#77 Non-goal backlog task",
            priority=60,
            owned_paths=("docs.md",),
            acceptance=("Verify docs",),
            context={"source": "github_issue", "issue_number": 77, "goal_alignment": {"track": "other"}},
        ),
    )
    app.tasks.claim_task("demo", "gh-77", owner_thread="codex-worker", harness="codex")

    # Task context tells worker that landing enters awaiting_acceptance
    ctx_resp = app.dispatch("GET", "/v1/projects/demo/tasks/gh-77/context")
    assert "awaiting_acceptance" in ctx_resp.body["context"]["goal_alignment"]["completion_rule"]

    # Landing does NOT mark done or close GitHub issue prematurely; enters awaiting_acceptance!
    land_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": head_sha,
                "expected_base_sha": base_sha,
                "task_id": "gh-77",
                "skip_ci_reason": "local tests ok",
                "sync_github": True,
            }
        ).encode(),
    )
    assert land_resp.status == 202
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-all") is True

    t77 = app.tasks.get("demo", "gh-77")
    assert t77.state == "awaiting_acceptance"
    assert closed_issues == []  # NOT closed before independent review!
    assert app.tasks.active_leases("demo") == []

    # Now independent review passes -> completes task AND closes GitHub issue cleanly
    pass_run = [
        {
            "ok": True,
            "profile": {"id": "claude_opus_high", "cli": "agy", "model": "claude-opus-5-5-high", "effort": "high"},
            "payload": {
                "results": [{"task_id": "gh-77", "verdict": "pass", "summary": "Verified evolution delivery", "findings": [], "questions": []}],
                "out_of_scope_proposals": [],
            },
        }
    ]
    res = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps({"task_ids": ["gh-77"], "reviewer_runs": pass_run}).encode(),
    )
    assert res.status == 200
    assert res.body["summary"]["settlements"]["gh-77"]["action"] == "accepted"
    assert app.tasks.get("demo", "gh-77").state == "done"
    assert closed_issues == [77]

    # Guard: if a previously-closed issue is retroactively rejected back to rework, open sync won't auto-close it
    app.tasks.update_task_context("demo", "gh-77", {"github_state": "closed", "rework_priority": True})
    app.tasks.requeue_task("demo", "gh-77", note="retroactive reject")
    app.tasks.update_task_context("demo", "gh-77", {"rework_priority": True})
    sync_r = app.dispatch("POST", "/v1/projects/demo/tasks/sync-github", raw_body=b'{"state":"open"}')
    assert sync_r.status == 200
    assert app.tasks.get("demo", "gh-77").state == "ready"


def test_legacy_db_schema_upgrade_twice_preserves_tasks_and_leases(tmp_path: Path) -> None:
    import sqlite3
    from dcp.core.db import APPLICATION_ID, SCHEMA_VERSION

    for variant in ("pre_awaiting_check", "pre_blocking_cols"):
        db_path = tmp_path / f"legacy_{variant}.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute(
            """
            CREATE TABLE projects (
                project_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                host TEXT NOT NULL,
                repository_id TEXT NOT NULL,
                repository_slug TEXT NOT NULL,
                default_branch TEXT NOT NULL,
                adapter TEXT NOT NULL,
                state TEXT NOT NULL,
                config_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        states = (
            "'pending', 'ready', 'claimed', 'verifying', 'done', 'blocked', 'escalated', 'cancelled'"
            if variant == "pre_awaiting_check"
            else "'pending', 'ready', 'claimed', 'verifying', 'awaiting_acceptance', 'done', 'blocked', 'escalated', 'cancelled'"
        )
        conn.execute(
            f"""
            CREATE TABLE tasks (
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                task_id TEXT NOT NULL,
                title TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 100,
                state TEXT NOT NULL CHECK (state IN ({states})),
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                owned_paths_json TEXT NOT NULL DEFAULT '[]',
                acceptance_json TEXT NOT NULL DEFAULT '[]',
                context_json TEXT NOT NULL DEFAULT '{{}}',
                owner_thread TEXT,
                pr_aggregate TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                max_auto_retries INTEGER NOT NULL DEFAULT 3,
                escalation_reason TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (project_id, task_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE path_leases (
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                path_prefix TEXT NOT NULL,
                task_id TEXT NOT NULL,
                owner_thread TEXT NOT NULL,
                acquired_at REAL NOT NULL,
                PRIMARY KEY (project_id, path_prefix, task_id),
                FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, task_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO projects VALUES ('p','github','github.com','1','o/p','main','generic.v1','active','{}',1.0,1.0)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('p','t1','Legacy task',30,'claimed','[]','[\"src/\"]','[]','{}','w1',NULL,0,3,NULL,1.0,1.0)"
        )
        conn.execute("INSERT INTO path_leases VALUES ('p','src/','t1','w1',1.0)")
        conn.commit()
        conn.close()

        # Open StateDB TWICE consecutively -> must upgrade cleanly without error or data loss!
        db1 = StateDB(db_path)
        db2 = StateDB(db_path)
        from dcp.core.tasks import TaskBoard

        tb = TaskBoard(db2)
        rec = tb.get("p", "t1")
        assert rec.title == "Legacy task"
        assert rec.state == "claimed"
        assert len(tb.active_leases("p")) == 1
        # Newly migrated DB supports awaiting_acceptance and blocked_reason/claim_token
        tb.mark_awaiting_acceptance("p", "t1")
        assert tb.get("p", "t1").state == "awaiting_acceptance"
        del db1


def test_task_blocking_state_machine_fencing_lease_expiry_and_generic_labels(tmp_path: Path) -> None:
    from dcp.core.errors import StaleClaimError

    db = StateDB(tmp_path / "sched.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_project_spec("demo"))

    # Add goal execution task, goal research task, normal research task, and upstream dep
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="t-exec",
            title="Execution task",
            priority=30,
            owned_paths=("src/exec/",),
            context={"labels": ["layer:L7-runtime-kernel", "env:mac-ewealth"], "goal_alignment": {"track": "goal", "remaining_weight": 5}},
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="t-goal-res",
            title="Goal research task",
            priority=30,
            owned_paths=("src/research/",),
            context={"labels": ["layer:L2-research-os"], "goal_alignment": {"track": "goal", "remaining_weight": 4}},
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="t-evo-res",
            title="Evolution research task",
            priority=60,
            owned_paths=("scripts/research/",),
            context={"labels": ["layer:L2-research-os"], "goal_alignment": {"track": "other", "remaining_weight": 0}},
        ),
    )

    # 1. Generic label filtering via HTTP API + natural layered priority (goal -> normal) without hard freeze
    r_no_exec = app.dispatch("GET", "/v1/projects/demo/tasks/next", query={"exclude_label": "layer:L7-runtime-kernel"})
    assert [t["task_id"] for t in r_no_exec.body["tasks"]] == ["t-goal-res", "t-evo-res"]
    r_list_res = app.dispatch("GET", "/v1/projects/demo/tasks", query={"label": "layer:L2-research-os"})
    assert {t["task_id"] for t in r_list_res.body["tasks"]} == {"t-goal-res", "t-evo-res"}

    # 2. External blocking exits next queue (preserving failure_count on unblock); next stays pure-read!
    app.tasks.record_failure("demo", "t-goal-res", reason="transient err")
    assert app.tasks.get("demo", "t-goal-res").failure_count == 1
    blk_r = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/t-goal-res/block",
        raw_body=json.dumps({"reason": "等待真实 Paper 账本", "defer_until": 5000.0}).encode(),
    )
    assert blk_r.status == 200
    assert blk_r.body["task"]["state"] == "blocked"
    assert blk_r.body["task"]["blocked_reason"] == "等待真实 Paper 账本"

    # Next is pure read (does NOT mutate state) and naturally yields t-evo-res when t-goal-res is blocked!
    r_after_blk = app.dispatch("GET", "/v1/projects/demo/tasks/next", query={"exclude_label": "layer:L7-runtime-kernel"})
    assert [t["task_id"] for t in r_after_blk.body["tasks"]] == ["t-evo-res"]
    assert app.tasks.get("demo", "t-goal-res").state == "blocked"

    # UI renders 等待外部条件 group and unblock action
    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert "等待外部条件" in html
    assert "等待真实 Paper 账本" in html
    assert "解除外部阻塞" in html

    # Unblock preserves failure_count and clears blocked_reason/defer_until
    ub_r = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/t-goal-res/unblock",
        raw_body=json.dumps({"note": "账本已补齐"}).encode(),
    )
    assert ub_r.status == 200
    t_ub = app.tasks.get("demo", "t-goal-res")
    assert t_ub.state == "ready"
    assert t_ub.failure_count == 1
    assert t_ub.blocked_reason is None and t_ub.defer_until is None

    # Timed defer_until wakes atomically via unblock_due_tasks (not via next_ready_tasks)
    app.tasks.block_task("demo", "t-goal-res", reason="等开盘", defer_until=1000.0, now=500.0)
    assert app.tasks.unblock_due_tasks(project_id="demo", now=999.0) == []
    woke = app.tasks.unblock_due_tasks(project_id="demo", now=1000.0)
    assert len(woke) == 1 and woke[0]["task_id"] == "t-goal-res"
    assert app.tasks.get("demo", "t-goal-res").state == "ready"

    # 3. Strict state-machine guard: cannot block awaiting_acceptance or escalated tasks!
    app.tasks.mark_awaiting_acceptance("demo", "t-evo-res")
    with pytest.raises(ConflictError):
        app.tasks.block_task("demo", "t-evo-res", reason="try bypass review")
    app.tasks.escalate_task("demo", "t-evo-res", reason="need human")
    with pytest.raises(ConflictError):
        app.tasks.block_task("demo", "t-evo-res", reason="try bypass escalation")

    # 4. Claim lease expiry + stale worker claim_token fencing (never clobbers new worker's leases!)
    claim_a = app.tasks.claim_task("demo", "t-exec", owner_thread="worker-A", harness="codex", lease_seconds=60.0, now=100.0)
    tok_a = claim_a.claim_token
    assert tok_a is not None and claim_a.claim_lease_until == 160.0
    assert len(app.tasks.active_leases("demo")) == 1

    # Lease expires -> returns to ready and releases A's path leases
    exp = app.tasks.expire_task_leases(project_id="demo", now=161.0)
    assert len(exp) == 1 and exp[0]["task_id"] == "t-exec"
    assert app.tasks.get("demo", "t-exec").state == "ready"
    assert app.tasks.active_leases("demo") == []

    # Worker B claims the task -> gets fresh token_B and holds path_leases
    claim_b = app.tasks.claim_task("demo", "t-exec", owner_thread="worker-B", harness="antigravity", lease_seconds=60.0, now=170.0)
    tok_b = claim_b.claim_token
    assert tok_b is not None and tok_b != tok_a

    # Late Worker A tries to complete, fail, block, or heartbeat with stale tok_a -> ALL rejected, B's lease stays!
    with pytest.raises(StaleClaimError):
        app.tasks.complete_task("demo", "t-exec", expected_claim_token=tok_a)
    with pytest.raises(StaleClaimError):
        app.tasks.record_failure("demo", "t-exec", reason="late err", expected_claim_token=tok_a)
    with pytest.raises(StaleClaimError):
        app.tasks.block_task("demo", "t-exec", reason="late block", expected_claim_token=tok_a)
    with pytest.raises(StaleClaimError):
        app.tasks.heartbeat_task("demo", "t-exec", claim_token=tok_a, lease_seconds=60.0, now=180.0)
    assert app.tasks.get("demo", "t-exec").state == "claimed"
    assert app.tasks.get("demo", "t-exec").owner_thread == "worker-B"
    assert len(app.tasks.active_leases("demo")) == 1

    # Worker B renews lease and completes with tok_b -> succeeds!
    hb_b = app.tasks.heartbeat_task("demo", "t-exec", claim_token=tok_b, lease_seconds=120.0, now=180.0)
    assert hb_b.claim_lease_until == 300.0
    done_b, _ = app.tasks.complete_task("demo", "t-exec", expected_claim_token=tok_b, now=200.0)
    assert done_b.state == "done" and done_b.claim_token is None
    assert app.tasks.active_leases("demo") == []

    # 5. dispatch_ready claims BEFORE launch and rolls back lease cleanly if launcher throws!
    from dataclasses import replace
    from dcp.harnesses import HarnessRegistry
    registry = HarnessRegistry()
    class FailingWorker:
        def run(self, *, prompt, **kwargs):
            assert json.loads(prompt).get("claim_token")
            assert len(app.tasks.active_leases("demo")) == 1
            raise RuntimeError("spawn failed")

    registry.register(replace(registry.resolve("codex"), headless_run=FailingWorker()))
    with pytest.raises(RuntimeError, match="spawn failed"):
        from dcp.cli.client import _LocalAppClient
        app.tasks.dispatch_ready("demo", request=_LocalAppClient(app).request, registry=registry, max_concurrent=1)
    assert app.tasks.get("demo", "t-goal-res").state == "ready"
    assert app.tasks.active_leases("demo") == []


def test_semantic_catalog_codes_and_task_display_prefixes(tmp_path: Path) -> None:
    import subprocess
    from dcp.core.tasks import TaskRecord
    from dcp.pipeline.goal_catalog import (
        award_catalog_nodes_commit,
        compute_goal_alignment,
        parse_goal_catalog,
    )
    from dcp.server.ui import render_board_page

    raw_catalog = {
        "version": "v-semantic",
        "gate_label": "准入红线",
        "groups": [
            {
                "id": "F",
                "code": "LIVE",
                "name": "最终验收",
                "nodes": [
                    {
                        "id": "F-01",
                        "code": "LIVE-01",
                        "kind": "result",
                        "weight": 1,
                        "earned": 0,
                        "issues": [2251, 1879, 1882],
                        "outcome": "前置阈值定稿",
                    },
                    {
                        "id": "F-05",
                        "code": "UI-05",
                        "kind": "result",
                        "weight": 2,
                        "earned": 0,
                        "issues": [2251],
                        "outcome": "客户端工作台视觉走查",
                    },
                ],
            },
            {
                "id": "O",
                "code": "OPS",
                "name": "运维告警",
                "nodes": [
                    {
                        "id": "O-02",
                        "code": "OPS-02",
                        "kind": "result",
                        "weight": 2,
                        "earned": 0,
                        "issues": [1879],
                        "outcome": "外部邮件告警送达",
                    },
                ],
            },
        ],
        "post_gate_gaps": [
            {
                "id": "Gap-1",
                "code": "TRADE-GAP-1",
                "title": "实盘滑点校准",
                "stage": "post_go_live",
                "issues": [1886],
                "summary": "回写执行成本",
            }
        ],
        "hard_gate_targets": ["F", "O-02"],
    }
    cat = parse_goal_catalog(raw_catalog)
    hg = cat.evaluate_hard_gates()
    assert [it["code"] for it in hg["items"]] == ["LIVE", "OPS-02"]

    def _mk(tid: str, title: str, state: str, prio: int, ctx: dict[str, Any]) -> TaskRecord:
        return TaskRecord(
            project_id="demo",
            task_id=tid,
            title=title,
            state=state,
            priority=prio,
            depends_on=(),
            owned_paths=(),
            acceptance=(),
            owner_thread=None,
            pr_aggregate=None,
            failure_count=0,
            max_auto_retries=2,
            escalation_reason=None,
            created_at=100.0,
            updated_at=100.0,
            context=ctx,
        )

    tasks = [
        _mk("gh-2251", "#2251 客户端验收", "awaiting_acceptance", 30, {"issue_number": 2251, "issue_url": "https://github.com/org/demo/issues/2251", "labels": []}),
        _mk("gh-1879", "#1879 邮件告警", "awaiting_acceptance", 30, {"issue_number": 1879, "labels": []}),
        _mk("gh-1886", "#1886 滑点校准", "ready", 50, {"issue_number": 1886, "labels": []}),
        _mk("gh-1779", "#1779 数据公式映射", "ready", 50, {"issue_number": 1779, "labels": ["layer:data"]}),
    ]
    al_rep = compute_goal_alignment(cat, tasks)
    ta = al_rep["task_alignment"]
    # Exclusive single-issue UI-05 beats shared umbrella LIVE-01 for gh-2251!
    assert ta["gh-2251"]["domain_prefix"] == "UI"
    assert ta["gh-1879"]["domain_prefix"] == "OPS"
    # Post-gate gap code drives prefix for gh-1886
    assert ta["gh-1886"]["domain_prefix"] == "TRADE"
    assert ta["gh-1779"]["domain_prefix"] == ""

    # Render UI with generic project label fallback rules
    spec_dict = _make_project_spec("demo").to_dict()
    spec_dict["config"]["task_display_prefixes"] = [{"label": "layer:data", "prefix": "DATA"}]
    task_dicts = []
    for t in tasks:
        d = t.to_dict()
        d["context"] = {**d["context"], "goal_alignment": ta[t.task_id]}
        task_dicts.append(d)
    html = render_board_page(
        projects=[{"project_id": "demo", "state": "active", "spec": spec_dict}],
        active_project={"project_id": "demo", "state": "active", "spec": spec_dict},
        tasks=task_dicts,
        progress={
            "total": 4,
            "done": 0,
            "completion_pct": 0.0,
            "counts": {"ready": 2, "awaiting_acceptance": 2},
            "active_leases": [],
            "escalations": [],
            "goal_catalog": al_rep["catalog"],
        },
        ready_next_ids=set(),
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        now=1000.0,
    )
    assert '<span class="id-prefix">UI</span><span class="id-sep">·</span>#2251 ↗' in html
    assert '<span class="id-prefix">OPS</span><span class="id-sep">·</span>#1879' in html
    assert '<span class="id-prefix">TRADE</span><span class="id-sep">·</span>#1886' in html
    assert '<span class="id-prefix">DATA</span><span class="id-sep">·</span>#1779' in html
    assert "<code>LIVE</code>" in html and "<code>OPS</code>" in html
    assert "UI-05" in html and "OPS-02" in html and "TRADE-GAP-1" in html
    assert "(F-05)" not in html and "(O-02)" not in html and "原编号：" not in html
    # Both semantic code and legacy id remain searchable
    assert "f-05 ui-05" in html

    # Verify award_catalog_nodes_commit accepts semantic `code` ("UI-05") as well as legacy `id`
    bare = tmp_path / "repo.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "main"], check=True, capture_output=True)
    (work / "catalog.json").write_text(json.dumps(raw_catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(work), "add", "catalog.json"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True)
    spec_obj = _make_project_spec("demo")
    spec_obj.config["goal_catalog"] = {"repo_relpath": "catalog.json", "repo_path": str(bare)}
    res = award_catalog_nodes_commit(spec_obj, node_ids=["UI-05"], evidence="verified via UI-05")
    assert res["awarded"] is True and res["node_ids"] == ["F-05"]


def test_multi_project_linear_sidebar_summaries_and_theme_support(tmp_path: Path) -> None:
    """Multi-project UI lists all registered projects with live open/active/escalated counts & strict CSP."""
    from dcp.server.ui import UI_CSS, UI_JS

    db = StateDB(tmp_path / "multi_ui.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_project_spec("proj-a", repo_id="101", repo_slug="org/proj-a"))
    app.projects.register(_make_project_spec("proj-b", repo_id="102", repo_slug="org/proj-b"))

    app.tasks.add_task("proj-a", TaskSpec(task_id="a-1", title="Active task in A", priority=10))
    app.tasks.claim_task("proj-a", "a-1", owner_thread="w-a", harness="codex")
    app.tasks.add_task("proj-a", TaskSpec(task_id="a-2", title="Done task in A", priority=30))
    app.tasks.complete_task("proj-a", "a-2")

    app.tasks.add_task("proj-b", TaskSpec(task_id="b-1", title="Escalated task in B", priority=10))
    app.tasks.escalate_task("proj-b", "b-1", reason="Needs operator choice")
    app.tasks.add_task("proj-b", TaskSpec(task_id="b-2", title="Ready task in B", priority=30))

    counts = app.tasks.project_state_counts()
    assert counts["proj-a"]["claimed"] == 1 and counts["proj-a"]["done"] == 1
    assert counts["proj-b"]["escalated"] == 1 and counts["proj-b"]["ready"] == 1

    esc_preview = app.tasks.escalated_preview_by_project()
    assert "proj-a" not in esc_preview
    assert len(esc_preview["proj-b"]) == 1
    assert esc_preview["proj-b"][0]["task_id"] == "b-1"

    # Also register a paused project with an uncertain op to verify independent badges
    app.projects.register(_make_project_spec("proj-c", repo_id="103", repo_slug="org/proj-c"))
    app.ops.submit(
        project_id="proj-c",
        operation_id="op-unc-c",
        aggregate_key="branch:main",
        kind="deliver",
        payload={},
        authority={"actor": "test"},
        now=100.0,
    )
    app.ops.claim_next(worker_id="w-c", lease_seconds=10.0, kinds={"deliver"}, project_id="proj-c", now=105.0)
    app.ops.expire_leases(now=120.0)
    app.projects.set_state("proj-c", "paused")

    html_a = app.dispatch("GET", "/ui/projects/proj-a").raw_bytes.decode("utf-8")
    assert 'style="' not in html_a
    assert "sb-projects-section" in html_a
    assert 'href="/ui/projects/proj-a"' in html_a
    assert 'href="/ui/projects/proj-b"' in html_a
    assert 'href="/ui/projects/proj-c"' in html_a
    assert "1 项需决策" in html_a
    assert "1 决策" in html_a
    assert "1 项执行中" in html_a
    assert "sb-proj-paused" in html_a
    assert "1 核实" in html_a
    assert "cross-project-inbox" in html_a
    assert "/ui/projects/proj-b?view=inbox&amp;task=b-1" in html_a
    assert 'id="inbox-nudge"' in html_a
    assert 'id="filter-popover"' in html_a
    assert 'id="filter-active-count"' in html_a
    assert 'id="list-empty-state"' in html_a
    assert 'id="sidebar-inbox-count"' in html_a
    assert "进度概览" in html_a
    assert "inspector-pane" in html_a
    assert "kanban-board" in html_a
    assert "js-toggle-theme" in html_a
    assert "#fafafb" in UI_CSS and "#0e1013" in UI_CSS
    assert "font-synthesis-weight: none" in UI_CSS
    assert 'grid-template-areas: "prio id title meta"' in UI_CSS
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in UI_CSS
    assert ".row-status-dot {\n  width:" not in UI_CSS
    assert "dcp_ui_theme" in UI_JS
    assert "dcp_ui_layout_v2" in UI_JS
    assert "kanban-subfold" in UI_JS
    assert "toggleInspectorForCard" in UI_JS
    assert "js-goto-attention" in UI_JS
    assert "dcp_ui_grp:" in UI_JS


def test_mobile_responsive_overflow_and_interaction_guards(tmp_path: Path) -> None:
    """Prevent mobile viewport horizontal blowouts, sticky-header overlap, and inaccessible filter resets."""
    from dcp.server.ui import UI_CSS, UI_JS

    db = StateDB(tmp_path / "mobile_ui.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(_make_project_spec("mob-proj", repo_id="201", repo_slug="org/mob-proj"))
    app.tasks.add_task(
        "mob-proj",
        TaskSpec(
            task_id="MOB-1",
            title="Verify mobile filter reset and responsive wrapping",
            priority=20,
        ),
    )
    html = app.dispatch("GET", "/ui/projects/mob-proj").raw_bytes.decode("utf-8")

    # Mobile filter reset footer is no longer hard-hidden via desktop-only; visibility is driven by active filters
    assert '<div class="filter-popover-foot">' in html
    assert '<div class="filter-popover-foot desktop-only">' not in html

    # Grid & fieldset anti-blowout invariants (prevent 500-900px overflow under overflow-x: clip)
    assert "grid-template-columns: minmax(0, 1fr);" in UI_CSS
    assert ".slot-overview { display: grid; grid-template-columns: minmax(0, 1fr);" in UI_CSS
    assert "min-inline-size: 0;" in UI_CSS
    assert ".view-slot { min-width: 0; max-width: 100%; }" in UI_CSS
    assert ".score-sections { display: grid; grid-template-columns: minmax(0, 1fr);" in UI_CSS

    # Long code paths, URLs, and operation IDs wrap cleanly across mobile drawers & decision cards
    assert ".oos-box {" in UI_CSS and "overflow-wrap: anywhere;" in UI_CSS
    assert ".ac-list code {" in UI_CSS and "white-space: normal; overflow-wrap: anywhere;" in UI_CSS
    assert ".attention-item code { white-space: normal; overflow-wrap: anywhere;" in UI_CSS

    # Sticky 2-row mobile header anchor clearance, scorecard drill-down focus, and scrollable modal/menu safety
    assert "scroll-margin-top: 112px;" in UI_CSS
    assert 'body[data-view="scorecard"]:has(.score-detail) .slot-overview' in UI_CSS
    assert "max-height: calc(100dvh - 72px);" in UI_CSS
    assert "max-height: calc(100dvh - 24px);" in UI_CSS
    assert ".workspace-bar:not(.has-active-filters) .filter-popover-foot { display: none; }" in UI_CSS

    # JS keeps mobile workspace active-filter class in sync and clears hiding filters on task chip jumps
    assert 'taskWorkspaceEl.classList.toggle("has-active-filters"' in UI_JS
    assert 'if (card.classList.contains("hidden"))' in UI_JS
















@pytest.mark.parametrize("blocker", [
    {"human_signoff_pending": {"task_only": True}},
    {"evidence_wait": {"reason": "Collect runtime measurements"}},
    {"split_reserved_task_id": "followup"},
    {"pending_split_settlement": {"followup_task_id": "followup"}},
    {"decision_questions": [{"question": "Approve?"}]},
])
def test_catalog_award_clears_only_catalog_obligation(tmp_path, blocker):
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment

    app = ControlPlaneApp(StateDB(tmp_path / "catalog.db"))
    spec = _make_project_spec()
    node = {"id": "N", "weight": 1, "earned": 0, "tasks": ["T"]}
    spec.config["goal_catalog"] = {"inline": {"groups": [{"id": "G", "nodes": [node]}]}}
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Needs acceptance"))
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("T",)))
    app.tasks.mark_awaiting_acceptance("demo", "T", summary={"awaiting_goal_items": ["N"]})
    app.tasks.update_task_context("demo", "T", blocker)
    node["earned"] = 1
    app.projects.update_config(spec)
    report = reconcile_goal_alignment(app.projects, app.tasks, "demo")
    assert not report["reconciled"]["promoted_to_done"]
    task = app.tasks.get("demo", "T")
    assert task.context["goal_alignment"]["all_bound_accepted"]
    assert not task.context["completion_summary"].get("awaiting_goal_items")
    assert all(task.context[key] == value for key, value in blocker.items())
    assert task.state == "awaiting_acceptance" and app.tasks.get("demo", "D").state == "pending"


def test_full_score_siblings_settle_after_both_current_reviews(tmp_path):
    from test_batch2_review_fixes import awaiting, catalog, verdicts

    app = ControlPlaneApp(StateDB(tmp_path / "siblings.db"))
    spec = _make_project_spec()
    spec.config.update(catalog("A", "B"))
    spec.config["goal_catalog"]["inline"]["groups"][0]["nodes"][0]["earned"] = 1
    spec.config.setdefault("review", {})["post_land"] = {"review_scope": "all"}
    app.projects.register(spec)
    awaiting(app, "A", "B")
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("A", "B")))
    first = verdicts(app, {"A": "pass"}, reviewed_snapshots=app._capture_review_snapshots("demo", ["A"]))
    assert first.body["summary"]["settlements"]["A"]["blockers"] == ["waiting_siblings"]
    assert app.tasks.get("demo", "D").state == "pending"
    second = verdicts(app, {"B": "pass"}, reviewed_snapshots=app._capture_review_snapshots("demo", ["B"]))
    assert second.body["summary"]["settlements"]["B"]["action"] == "accepted"
    assert [app.tasks.get("demo", tid).state for tid in ("A", "B", "D")] == ["done", "done", "ready"]


@pytest.mark.parametrize("path", ["closed_import", "explicit_close", "absent_from_open"])
def test_issue_closure_retries_only_the_stale_board_write(tmp_path, monkeypatch, path):
    from dcp.pipeline.issue_sync import sync_issues_to_board
    from test_batch1_p0_hardening import _init_catalog_repo
    from test_github_sync_guards import _ControllableGitHubProvider, _gh_issue
    from test_partial_goal_award import watch_catalog_io
    from test_task_track_contract import _inline_catalog

    gh = _ControllableGitHubProvider()
    app = ControlPlaneApp(StateDB(tmp_path / "sync.sqlite3"), github=gh)
    spec = _make_project_spec()
    bare, _, _ = _init_catalog_repo(tmp_path, _inline_catalog("gh-1"))
    spec.config["goal_catalog"] = {"inline": {"groups": []}}
    app.projects.register(spec)
    for number in (1, 2):
        gh.issues_by_num[number] = _gh_issue(number, f"Issue {number}")
    if path != "closed_import":
        sync_issues_to_board(app.projects, app.tasks, gh, "demo")
    for number in (1, 2):
        gh.issues_by_num[number] = _gh_issue(number, f"Issue {number}", state="closed")

    fetches = []
    gh.on_list_snapshot = fetches.append
    changed = False
    def change_before_close(calls):
        nonlocal changed
        if not changed and calls["loads"]:
            changed = True
            spec.config["goal_catalog"] = {"repo_relpath": "docs/catalog.json", "repo_path": str(bare)}
            app.projects.update_config(spec)

    with watch_catalog_io(monkeypatch, app.db, before_write=change_before_close) as calls:
        sync_issues_to_board(app.projects, app.tasks, gh, "demo", state="open" if path == "absent_from_open" else "all")
        assert changed and calls["git"]
    assert len(fetches) == 1
    task = app.tasks.get("demo", "gh-1")
    assert task.state == "awaiting_acceptance"
    assert task.context["completion_summary"]["awaiting_goal_items"] == ["OPS-01"]
    assert app.tasks.get("demo", "gh-2").state == "done"


def test_board_returns_while_storage_scan_is_pending(tmp_path, monkeypatch):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    entered = threading.Event()
    release = threading.Event()
    calls = []
    stats = app.db.cas.stats

    def delayed_stats():
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return stats()

    monkeypatch.setattr(app.db.cas, "stats", delayed_stats)
    try:
        page = app.dispatch("GET", "/")
        assert page.status == 200
        assert entered.wait(2)
        assert app.dispatch("HEAD", "/").status == 200
        assert len(calls) == 1
    finally:
        release.set()
    assert app._cached_storage_metrics()["cas_objects"] == 0
    assert len(calls) == 1


def test_board_version_endpoint_and_detail_live_metadata(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "board-ver.sqlite3"))
    app.projects.register(_make_project_spec())
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Live sync target", priority=10))

    board = app.dispatch("GET", "/ui/projects/demo")
    assert board.status == 200
    html = board.raw_bytes.decode("utf-8")
    m = re.search(r'data-board-revision="([0-9a-f]{16})"', html)
    assert m is not None
    rev_initial = m.group(1)

    ver_resp = app.dispatch("GET", "/ui/api/projects/demo/board-version")
    assert ver_resp.status == 200
    assert ver_resp.body["project_id"] == "demo"
    assert ver_resp.body["revision"] == rev_initial

    assert app.dispatch("GET", "/ui/api/projects/missing/board-version").status == 404

    claim_rec = app.tasks.claim_task("demo", "T-1", owner_thread="worker-1", harness="codex")
    rev_claimed = app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"]
    assert rev_claimed != rev_initial

    # Task lease heartbeats must NOT churn board revision.
    app.tasks.heartbeat_task("demo", "T-1", claim_token=claim_rec.claim_token, lease_seconds=900)
    assert app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"] == rev_claimed

    detail = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert detail.status == 200
    assert detail.body["state"] == "claimed"
    assert detail.body["bucket_key"] == "active"
    assert detail.body["bucket_label"] == "执行中"
    assert detail.body["bucket_cls"] == "st-claimed"
    assert detail.body["board_revision"] == rev_claimed

    app.tasks.complete_task("demo", "T-1", summary={"commit_sha": "a" * 40})
    rev_done = app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"]
    assert rev_done != rev_claimed

    from dcp.core.db import PRE_LAND_QUEUE

    app.db.kv_cas_put(
        "demo",
        PRE_LAND_QUEUE,
        "f" * 64,
        {
            "fingerprint": "f" * 64,
            "task_id": "T-1",
            "operation_id": "op1",
            "commit_sha": "b" * 40,
            "status": "claimed",
            "mode": "shadow",
            "created_at": 100.0,
            "updated_at": 100.0,
        },
        now=100.0,
    )
    rev_preland = app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"]
    assert rev_preland != rev_done

    # Pre-land queue heartbeat (same task_id/status/commit_sha, bumped updated_at/lease) must NOT churn revision.
    app.db.kv_cas_put(
        "demo",
        PRE_LAND_QUEUE,
        "f" * 64,
        {
            "fingerprint": "f" * 64,
            "task_id": "T-1",
            "operation_id": "op1",
            "commit_sha": "b" * 40,
            "status": "claimed",
            "mode": "shadow",
            "created_at": 100.0,
            "updated_at": 250.0,
            "lease_until": 850.0,
        },
        now=250.0,
    )
    assert app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"] == rev_preland

    # Acceptance review in_progress heartbeat (same status & task_ids, bumped expires_at/version) must NOT churn revision.
    app.db.kv_cas_put(
        "demo",
        "acceptance_review",
        "in_progress",
        {"status": "running", "run_id": "r1", "task_ids": ["T-1"], "expires_at": 500.0, "updated_at": 100.0},
        now=100.0,
    )
    rev_acc_running = app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"]
    assert rev_acc_running != rev_preland

    app.db.kv_cas_put(
        "demo",
        "acceptance_review",
        "in_progress",
        {"status": "running", "run_id": "r1", "task_ids": ["T-1"], "expires_at": 900.0, "updated_at": 400.0},
        now=400.0,
    )
    assert app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"] == rev_acc_running

    # Switching acceptance review to idle (real semantic change) DOES change revision.
    app.db.kv_cas_put(
        "demo",
        "acceptance_review",
        "in_progress",
        {"status": "idle", "run_id": "r1", "finished_at": 450.0, "updated_at": 450.0},
        now=450.0,
    )
    rev_acc_idle = app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"]
    assert rev_acc_idle != rev_acc_running

    # Routine patrol event_seq ticks and patrol operations must NOT churn revision.
    app.db.kv_cas_put("demo", "patrol", "event_seq", {"seq": 42}, now=500.0)
    app.ops.submit(
        project_id="demo",
        operation_id="op-patrol-1",
        aggregate_key="patrol:demo",
        kind="patrol",
        payload={},
        authority={"actor": "test"},
        now=500.0,
    )
    assert app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"] == rev_acc_idle

    # Non-patrol active operation DOES advance board revision.
    app.ops.submit(
        project_id="demo",
        operation_id="op-land-1",
        aggregate_key="land:demo",
        kind="land",
        payload={},
        authority={"actor": "test"},
        now=505.0,
    )
    assert app.dispatch("GET", "/ui/api/projects/demo/board-version").body["revision"] != rev_acc_idle
