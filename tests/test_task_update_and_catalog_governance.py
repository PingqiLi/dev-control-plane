"""Tests for standard task content update, catalog governance land isolation, and post_gate_gaps stage badges."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

from dcp.cli.main import main as cli_main
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec
from dcp.providers import GitHubIssue, GitHubProvider, parse_issue_task_metadata
from dcp.server import ControlPlaneApp, TrustedProxyConfig, WorkerPool, create_http_server


def _init_protected_catalog_repo(tmp_path: Path) -> tuple[Path, Path, str, dict[str, Any]]:
    bare = tmp_path / "canonical.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "DCP Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "tester@dcp.local"], check=True, capture_output=True)

    cat_file = work / "docs/acceptance-catalog.json"
    cat_file.parent.mkdir(parents=True, exist_ok=True)
    catalog_v1: dict[str, Any] = {
        "schema_version": 1,
        "version": "1.0",
        "updated_at": "2026-11-24T00:00:00Z",
        "gate_label": "Go-Live Readiness",
        "goal_summary": "Core readiness gate",
        "groups": [
            {
                "id": "O",
                "code": "OPS",
                "name": "Operations",
                "nodes": [
                    {
                        "id": "O-01",
                        "code": "OPS-01",
                        "kind": "result",
                        "weight": 5,
                        "earned": 5,
                        "issues": [100],
                        "outcome": "Baseline monitoring accepted",
                        "evidence": "verified @ seed",
                    },
                    {
                        "id": "O-02",
                        "code": "OPS-02",
                        "kind": "result",
                        "weight": 3,
                        "earned": 0,
                        "issues": [101],
                        "outcome": "Alert pipeline verified",
                        "evidence": None,
                    },
                    {
                        "id": "O-03",
                        "code": "OPS-03",
                        "kind": "result",
                        "weight": 4,
                        "earned": 1,
                        "issues": [102],
                        "outcome": "Partially earned node for shrink guard test",
                        "evidence": "partial",
                    },
                ],
            },
            {
                "id": "F",
                "code": "LIVE",
                "name": "Live Gate",
                "nodes": [
                    {
                        "id": "F-02",
                        "code": "LIVE-02",
                        "kind": "result",
                        "weight": 5,
                        "earned": 0,
                        "issues": [202],
                        "outcome": "5-day soak window observation",
                        "evidence": None,
                    },
                ],
            },
        ],
        "post_gate_label": "红线之外：试运行与投产后演进",
        "post_gate_note": "试运行观察窗与投产后演进不计入研发准入分母。",
        "post_gate_gaps": [
            {
                "id": "GAP-01",
                "code": "TRADE-GAP-01",
                "title": "Post-launch execution tuning",
                "stage": "post_go_live",
                "issues": [301],
                "summary": "Iterative optimization after go-live",
            }
        ],
    }
    cat_file.write_text(json.dumps(catalog_v1, indent=2) + "\n", encoding="utf-8")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "seed protected catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return bare, work, base_sha, catalog_v1


def _commit_on_branch(work: Path, branch: str, files: dict[str, str | None], message: str) -> str:
    subprocess.run(["git", "-C", str(work), "checkout", "-B", branch, "origin/main"], check=True, capture_output=True)
    for rel, content in files.items():
        p = work / rel
        if content is None:
            if p.exists():
                p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", message], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-f", "origin", f"HEAD:refs/heads/{branch}"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()


def _make_project_spec(bare: Path, *, require_explicit: bool = True) -> ProjectSpec:
    return ProjectSpec(
        project_id="demo",
        provider="github",
        host="github.com",
        repository_id="9001",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
            "merge": {
                "target_branch": "main",
                "strategy": "ff-only",
                "local_only": True,
                "allow_authorized_skip_ci": True,
            },
            "goal_catalog": {
                "repo_relpath": "docs/acceptance-catalog.json",
                "repo_path": str(bare),
                "require_explicit_catalog_accept": require_explicit,
            },
        },
    )


def test_task_update_diff_audit_dag_and_lease_conflict_enforcement(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    bare, _, _, _ = _init_protected_catalog_repo(tmp_path)
    app.projects.register(_make_project_spec(bare))

    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="local-a",
            title="Initial local task A",
            priority=60,
            owned_paths=("src/a",),
            acceptance=("Step 1",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="local-b",
            title="Initial local task B",
            priority=60,
            owned_paths=("src/b",),
        ),
    )

    # 1. Update local-b: title, priority, depends_on (demotes ready -> pending), owned_paths, acceptance
    r1 = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-b",
        raw_body=json.dumps(
            {
                "title": "Refined local task B",
                "priority": 20,
                "depends_on": ["local-a"],
                "owned_paths": ["src/b", "tests/b"],
                "acceptance": ["Unit tests pass", "Audit logged"],
                "reason": "Clarify scope and dependency",
            }
        ).encode("utf-8"),
    )
    assert r1.status == 200, r1.body
    assert r1.body["changed"] is True
    assert r1.body["audit_id"] >= 1
    assert r1.body["warnings"] == []
    assert r1.body["task"]["title"] == "Refined local task B"
    assert r1.body["task"]["priority"] == 20
    assert r1.body["task"]["state"] == "pending"  # demoted because local-a is not done
    assert r1.body["task"]["depends_on"] == ["local-a"]
    assert r1.body["task"]["owned_paths"] == ["src/b", "tests/b"]
    assert r1.body["task"]["acceptance"] == ["Unit tests pass", "Audit logged"]
    assert set(r1.body["diff"].keys()) == {"title", "priority", "depends_on", "owned_paths", "acceptance", "state"}

    # Verify audit log query API
    audit_resp = app.dispatch("GET", "/v1/projects/demo/audit", query={"entity_id": "local-b"})
    assert audit_resp.status == 200
    assert [row["action"] for row in audit_resp.body["audit"]] == ["task.update", "task.add"]
    assert audit_resp.body["audit"][0]["action"] == "task.update"
    assert audit_resp.body["audit"][0]["reason"] == "Clarify scope and dependency"
    assert audit_resp.body["audit"][0]["diff"]["title"] == {
        "before": "Initial local task B",
        "after": "Refined local task B",
    }

    # 2. No-op update produces changed=False and does NOT duplicate audit entries
    r_noop = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-b",
        raw_body=json.dumps({"priority": 20}).encode("utf-8"),
    )
    assert r_noop.status == 200
    assert r_noop.body["changed"] is False
    assert r_noop.body["audit_id"] is None
    assert len(db.list_audit("demo", entity_id="local-b")) == 2

    # 3. Dependency cycle rejection (local-a cannot depend on local-b which depends on local-a)
    r_cyc = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-a",
        raw_body=json.dumps({"depends_on": ["local-b"]}).encode("utf-8"),
    )
    assert r_cyc.status == 400
    assert "cycle" in r_cyc.body["message"].lower()

    # Self-dependency rejection
    r_self = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-a",
        raw_body=json.dumps({"depends_on": ["local-a"]}).encode("utf-8"),
    )
    assert r_self.status == 400

    # Clearing depends_on promotes pending -> ready
    r_clear = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-b",
        raw_body=json.dumps({"depends_on": []}).encode("utf-8"),
    )
    assert r_clear.status == 200
    assert r_clear.body["task"]["state"] == "ready"

    # 4. Path lease conflict enforcement & atomic lease sync
    app.tasks.claim_task("demo", "local-a", owner_thread="worker-a", harness="codex")
    # Claim local-b before changing its leased paths to overlap local-a.
    app.tasks.claim_task("demo", "local-b", owner_thread="worker-b", harness="codex")
    r_conf = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-b",
        raw_body=json.dumps({"owned_paths": ["src/a/sub.py"]}).encode("utf-8"),
    )
    assert r_conf.status == 409
    assert "lease conflict" in r_conf.body["message"].lower()

    # Claimed local-a updates its own owned_paths to src/a_v2 -> succeeds & syncs active path_leases
    r_own = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-a",
        raw_body=json.dumps({"owned_paths": ["src/a_v2"]}).encode("utf-8"),
    )
    assert r_own.status == 200
    leases = app.tasks.active_leases("demo")
    assert {l["path_prefix"] for l in leases} == {"src/a_v2", "src/b", "tests/b"}

    # Now local-b can safely adopt src/a/sub.py since local-a released src/a!
    r_ok = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/local-b",
        raw_body=json.dumps({"owned_paths": ["src/a/sub.py"]}).encode("utf-8"),
    )
    assert r_ok.status == 200
    assert r_ok.body["task"]["owned_paths"] == ["src/a/sub.py"]

    # Unknown field & empty payload rejected cleanly
    assert app.dispatch("PATCH", "/v1/projects/demo/tasks/local-b", raw_body=b"{}").status == 400
    assert app.dispatch("PATCH", "/v1/projects/demo/tasks/local-b", raw_body=b'{"paths":["x"]}').status == 400


def test_task_update_github_drift_warning_and_bidirectional_sync(tmp_path: Path) -> None:
    remote_issue: dict[str, Any] = {
        "number": 101,
        "title": "Old issue title",
        "state": "open",
        "body": (
            "Context paragraph kept intact.\n\n"
            "Priority: 60\n"
            "Depends on: #90\n"
            "Owned paths: src/old/\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Old AC 1\n"
        ),
        "html_url": "https://github.com/org/demo/issues/101",
        "labels": [{"name": "P2"}],
        "assignees": [],
        "updated_at": "2026-11-24T01:00:00Z",
    }
    gh_calls: list[tuple[list[str], dict[str, Any] | None]] = []

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        body = json.loads(input_text) if input_text else None
        gh_calls.append((args, body))
        joined = " ".join(args)
        if joined.endswith("repos/org/demo/issues/101") and "--method" not in joined:
            return dict(remote_issue)
        if "--method PATCH" in joined and "repos/org/demo/issues/101" in joined:
            if isinstance(body, dict):
                if "title" in body:
                    remote_issue["title"] = body["title"]
                if "body" in body:
                    remote_issue["body"] = body["body"]
                remote_issue["updated_at"] = "2026-11-25T02:00:00Z"
            return dict(remote_issue)
        if "/issues/101/comments" in joined:
            return {"id": 501, "html_url": "https://github.com/org/demo/issues/101#issuecomment-501"}
        raise AssertionError(f"unexpected gh call: {args}")

    bare, _, _, _ = _init_protected_catalog_repo(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, github=GitHubProvider(gh_exec=fake_gh))
    app.projects.register(_make_project_spec(bare))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="gh-101",
            title="#101 Old issue title",
            priority=60,
            depends_on=("gh-90",),
            owned_paths=("src/old",),
            acceptance=("[ ] Old AC 1",),
            context={"source": "github_issue", "issue_number": 101, "issue_url": remote_issue["html_url"]},
        ),
    )

    # 1. Local edit WITHOUT sync_github -> emits anti-drift warning and marks local_edit_drift
    r_local = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/gh-101",
        raw_body=json.dumps({"priority": 30, "reason": "Bump priority locally"}).encode("utf-8"),
    )
    assert r_local.status == 200
    assert len(r_local.body["warnings"]) == 1
    assert "#101" in r_local.body["warnings"][0]
    assert "--sync-github" in r_local.body["warnings"][0]
    assert r_local.body["task"]["context"]["local_edit_drift"]["synced_to_github"] is False
    assert gh_calls == []

    # Detail HTML surfaces anti-drift reminder & edit history & Edit button
    det = app.dispatch("GET", "/ui/api/projects/demo/tasks/gh-101/detail")
    assert det.status == 200
    assert det.body["task"]["task_id"] == "gh-101"
    assert "GitHub 同步防漂移提醒" in det.body["html"]
    assert "变更审计记录" in det.body["html"]
    assert "js-edit-task" in det.body["html"]

    # 2. Edit WITH sync_github=True -> updates GitHub Issue cleanly without clobbering prose, posts comment, clears drift
    r_sync = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/gh-101",
        raw_body=json.dumps(
            {
                "title": "#101 New refined title",
                "priority": 10,
                "depends_on": ["gh-91"],
                "owned_paths": ["src/new", "tests/new"],
                "acceptance": ["[x] Done check", "Pending check"],
                "reason": "Align with split soak plan",
                "sync_github": True,
            }
        ).encode("utf-8"),
    )
    assert r_sync.status == 200, r_sync.body
    assert r_sync.body["warnings"] == ["depends_on target does not exist: gh-91"]
    assert r_sync.body["github_sync"]["synced"] is True
    assert r_sync.body["task"]["context"]["local_edit_drift"] is None

    # Verify GitHub issue title has no duplicate #101 prefix and prose is preserved
    assert remote_issue["title"] == "New refined title"
    assert "Context paragraph kept intact." in remote_issue["body"]
    # Verify round-trip parsing back through parse_issue_task_metadata matches exact updated fields!
    parsed = parse_issue_task_metadata(
        GitHubIssue(
            number=101,
            title=remote_issue["title"],
            state="open",
            body=remote_issue["body"],
            html_url=remote_issue["html_url"],
            labels=("P2",),
            assignees=(),
        )
    )
    assert parsed["priority"] == 10
    assert parsed["depends_on"] == ("gh-91",)
    assert parsed["owned_paths"] == ("src/new", "tests/new")
    assert parsed["acceptance"] == ("[x] Done check", "[ ] Pending check")
    # Audit comment was posted on Issue #101
    comment_calls = [body for args, body in gh_calls if "/comments" in " ".join(args)]
    assert len(comment_calls) == 1
    assert "Align with split soak plan" in comment_calls[0]["body"]


def test_task_update_real_http_patch_cli_rbac_and_proxy_csrf(tmp_path: Path, capsys) -> None:
    bare, _, _, _ = _init_protected_catalog_repo(tmp_path)
    db_path = tmp_path / "state.sqlite3"
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "reader",
                    "token_env": "RD_TOK",
                    "projects": ["demo"],
                    "scopes": ["tasks:read"],
                },
                {
                    "name": "editor",
                    "token_env": "ED_TOK",
                    "projects": ["demo"],
                    "scopes": ["tasks:read", "tasks:write"],
                },
            ]
        },
        environ={"RD_TOK": "reader-secret-token-1234", "ED_TOK": "editor-secret-token-5678"},
    )
    app = ControlPlaneApp(StateDB(db_path), auth=auth)
    app.projects.register(_make_project_spec(bare))
    app.tasks.add_task("demo", TaskSpec(task_id="t-http", title="Before HTTP PATCH", priority=60))

    # RBAC check: reader gets 403
    assert (
        app.dispatch(
            "PATCH",
            "/v1/projects/demo/tasks/t-http",
            headers={"authorization": "Bearer reader-secret-token-1234"},
            raw_body=b'{"title":"No"}',
        ).status
        == 403
    )

    # Real HTTP server PATCH via remote CLI `dcp --core-url ... task update`
    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        import os

        os.environ["TEST_ED_TOK"] = "editor-secret-token-5678"
        rc = cli_main(
            [
                "--core-url",
                f"http://127.0.0.1:{port}",
                "--token-env",
                "TEST_ED_TOK",
                "task",
                "update",
                "--project",
                "demo",
                "--id",
                "t-http",
                "--title",
                "After HTTP PATCH",
                "--priority",
                "15",
                "--paths",
                "src/x",
                "tests/x",
                "--ac",
                "Green CI",
                "--reason",
                "CLI remote patch test",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["changed"] is True
        assert out["task"]["title"] == "After HTTP PATCH"
        assert out["task"]["priority"] == 15
        assert out["task"]["owned_paths"] == ["src/x", "tests/x"]
        audits = app.db.list_audit("demo", entity_id="t-http")
        assert audits[0]["actor"] == "editor"
        assert audits[0]["reason"] == "CLI remote patch test"
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)

    # Proxy CSRF check on PATCH /ui/api/...
    proxy = TrustedProxyConfig.from_dict(
        {
            "enabled": True,
            "origin": "https://proxy.example.test:8448",
            "portal_url": "https://proxy.example.test/",
            "allowed_users": ["owner@example.com"],
        }
    )
    app_proxy = ControlPlaneApp(StateDB(tmp_path / "proxy.sqlite3"), proxy_access=proxy)
    app_proxy.projects.register(_make_project_spec(bare))
    app_proxy.tasks.add_task("demo", TaskSpec(task_id="t-ui", title="UI task"))
    base_hdrs = {"Host": "proxy.example.test:8448", "X-Forwarded-User": "owner@example.com"}

    # Missing Origin -> 403
    assert (
        app_proxy.dispatch(
            "PATCH",
            "/ui/api/projects/demo/tasks/t-ui",
            headers=base_hdrs,
            raw_body=b'{"title":"Blocked"}',
            client_host="127.0.0.1",
        ).status
        == 403
    )
    # Matching Origin records the authenticated proxy user as the audit actor
    ok_ui = app_proxy.dispatch(
        "PATCH",
        "/ui/api/projects/demo/tasks/t-ui",
        headers={**base_hdrs, "Origin": "https://proxy.example.test:8448"},
        raw_body=b'{"title":"Updated via UI","reason":"UI modal edit"}',
        client_host="127.0.0.1",
    )
    assert ok_ui.status == 200
    assert app_proxy.db.list_audit("demo", entity_id="t-ui")[0]["actor"] == "owner@example.com"


def test_catalog_governance_land_isolates_score_awards_and_comments_affected_issues(
    tmp_path: Path, capsys
) -> None:
    bare, work, base_sha, catalog_v1 = _init_protected_catalog_repo(tmp_path)
    posted_comments: list[tuple[int, str]] = []

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        joined = " ".join(args)
        if "/comments" in joined:
            # Extract issue number from repos/org/demo/issues/<N>/comments
            parts = joined.split("/issues/")[1].split("/")
            inum = int(parts[0])
            payload = json.loads(input_text or "{}")
            posted_comments.append((inum, str(payload.get("body") or "")))
            return {"id": 800 + inum, "html_url": f"https://github.com/org/demo/issues/{inum}#issuecomment-{800 + inum}"}
        raise AssertionError(f"unexpected gh call: {args}")

    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "worker",
                    "token_env": "WK_T",
                    "projects": ["demo"],
                    "scopes": ["deliver:submit", "deliver:skip_ci", "tasks:read", "tasks:write"],
                },
                {
                    "name": "gov-operator",
                    "token_env": "OP_T",
                    "projects": ["demo"],
                    "scopes": [
                        "deliver:submit",
                        "deliver:skip_ci",
                        "projects:read",
                        "projects:write",
                        "tasks:read",
                        "tasks:write",
                    ],
                },
            ]
        },
        environ={"WK_T": "worker-secret-token-1234", "OP_T": "operator-secret-token-5678"},
    )

    db_path = tmp_path / "gov.sqlite3"
    app = ControlPlaneApp(StateDB(db_path), auth=auth, github=GitHubProvider(gh_exec=fake_gh))
    app.projects.register(_make_project_spec(bare, require_explicit=True))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="gh-101", title="#101 Alerts", context={"source": "github_issue", "issue_number": 101}),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="gh-202", title="#202 5-day soak", context={"source": "github_issue", "issue_number": 202}),
    )
    app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/reconcile",
        headers={"authorization": "Bearer operator-secret-token-5678"},
        raw_body=b"{}",
    )
    # Before governance split, gh-202 is on goal track (bound to F-02 / LIVE-02)
    assert app.tasks.get("demo", "gh-202").context["goal_alignment"]["track"] == "goal"

    op_hdr = {"authorization": "Bearer operator-secret-token-5678"}
    wk_hdr = {"authorization": "Bearer worker-secret-token-1234"}

    # --- Attack 1: Increase earned on existing node O-02 (0 -> 3) -> MUST be blocked (403)! ---
    bad_earned = json.loads(json.dumps(catalog_v1))
    bad_earned["groups"][0]["nodes"][1]["earned"] = 3
    sha_bad_earned = _commit_on_branch(
        work, "feat/bad-earned", {"docs/acceptance-catalog.json": json.dumps(bad_earned, indent=2) + "\n"}, "sneak score"
    )
    r_bad1 = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_bad_earned,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "pretend governance",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_bad1.status == 403, r_bad1.body
    assert "earned score increase is forbidden" in r_bad1.body["message"]

    # --- Attack 2: Add brand-new node with earned > 0 -> MUST be blocked (403)! ---
    bad_new = json.loads(json.dumps(catalog_v1))
    bad_new["groups"][0]["nodes"].append(
        {"id": "O-99", "code": "OPS-99", "kind": "result", "weight": 2, "earned": 2, "issues": [999], "outcome": "fake"}
    )
    sha_bad_new = _commit_on_branch(
        work, "feat/bad-new", {"docs/acceptance-catalog.json": json.dumps(bad_new, indent=2) + "\n"}, "new earned node"
    )
    r_bad2 = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_bad_new,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "add fake node",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_bad2.status == 403, r_bad2.body
    assert "new node cannot carry earned" in r_bad2.body["message"]

    # --- Attack 3: Shrink weight on partially-earned node O-03 (earned=1/4 -> 1/1) to flip accepted -> MUST be blocked! ---
    bad_shrink = json.loads(json.dumps(catalog_v1))
    bad_shrink["groups"][0]["nodes"][2]["weight"] = 1
    sha_bad_shrink = _commit_on_branch(
        work, "feat/bad-shrink", {"docs/acceptance-catalog.json": json.dumps(bad_shrink, indent=2) + "\n"}, "shrink weight"
    )
    r_bad3 = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_bad_shrink,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "re-weight O-03",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_bad3.status == 403, r_bad3.body
    assert "flip unaccepted node to accepted" in r_bad3.body["message"]

    # --- Attack 4: Valid governance commit (move LIVE-02 -> post_gate_gaps pre_live_soak, rename OPS-02 wording) ---
    good_gov = json.loads(json.dumps(catalog_v1))
    good_gov["gate_label"] = "R&D Readiness Line"
    good_gov["groups"][0]["nodes"][1]["outcome"] = "Alert pipeline verified (refined wording)"
    # Remove F-02 (LIVE-02) from gate group and place into post_gate_gaps with stage=pre_live_soak
    good_gov["groups"][1]["nodes"] = []
    good_gov["post_gate_gaps"].insert(
        0,
        {
            "id": "F-02",
            "code": "LIVE-02",
            "title": "5-day paper soak observation",
            "stage": "pre_live_soak",
            "issues": [202],
            "summary": "Must complete 5 consecutive trading days before real capital",
        },
    )
    sha_good = _commit_on_branch(
        work,
        "feat/gov-split",
        {
            "docs/acceptance-catalog.json": json.dumps(good_gov, indent=2) + "\n",
            "docs/governance-note.md": "Split R&D readiness line from 5-day soak window.\n",
        },
        "docs(governance): split soak window to pre_live_soak",
    )

    # 4a. Legacy allow_catalog_update=True WITHOUT catalog_governance_reason -> blocked (403)!
    r_legacy = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_good,
                "expected_base_sha": base_sha,
                "allow_catalog_update": True,
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_legacy.status == 403
    assert "catalog_governance_reason" in r_legacy.body["message"]

    # 4b. Combined with task_id -> blocked (403)!
    r_with_task = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_good,
                "expected_base_sha": base_sha,
                "task_id": "gh-202",
                "catalog_governance_reason": "split soak",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_with_task.status == 403

    # 4c. Worker token without projects:write -> blocked (403)!
    r_wk = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=wk_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_good,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "split soak",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_wk.status == 403

    # 4d. Mixed code + catalog commit -> blocked (403)!
    sha_mixed = _commit_on_branch(
        work,
        "feat/gov-mixed",
        {
            "docs/acceptance-catalog.json": json.dumps(good_gov, indent=2) + "\n",
            "src/sneaky.py": "print('hi')\n",
        },
        "mixed code and catalog",
    )
    r_mixed = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_mixed,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "split soak",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_mixed.status == 403
    assert "same commit" in r_mixed.body["message"]

    # 4e. Authorized governance land WITH --comment-affected-issues succeeds end-to-end!
    r_gov = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_good,
                "expected_base_sha": base_sha,
                "catalog_governance_reason": "Plan A: split R&D readiness gate from 5-day pre-live soak window",
                "comment_affected_issues": True,
                "skip_ci_reason": "doc-only governance",
            }
        ).encode(),
    )
    assert r_gov.status == 202, r_gov.body
    assert r_gov.body["catalog_governance"]["authorized"] is True
    assert r_gov.body["catalog_governance"]["diff"]["earned_before"] == 6
    assert r_gov.body["catalog_governance"]["diff"]["earned_after"] == 6
    assert set(r_gov.body["catalog_governance"]["diff"]["affected_issues"]) == {101, 202}

    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-gov") is True

    op_id = r_gov.body["operation"]["operation_id"]
    op_done = app.ops.get("demo", op_id)
    assert op_done.state == "succeeded", op_done.error
    gov_res = op_done.result["catalog_governance"]
    assert gov_res["authorized"] is True
    assert gov_res["actor"] == "gov-operator"
    assert gov_res["audit_id"] >= 1
    assert gov_res["issue_comments"]["requested"] == 2
    assert len(gov_res["issue_comments"]["commented"]) == 2
    assert {inum for inum, _ in posted_comments} == {101, 202}
    # Check Issue #202 comment explicitly mentions pre_live_soak and governance reason
    c202 = dict(posted_comments)[202]
    assert "Plan A: split R&D readiness gate" in c202
    assert "pre_live_soak" in c202

    # Post-land auto reconcile moved gh-202 off goal track because LIVE-02 moved to post_gate_gaps!
    assert app.tasks.get("demo", "gh-202").context["goal_alignment"]["track"] == "other"
    assert app.tasks.get("demo", "gh-101").context["goal_alignment"]["track"] == "goal"

    # Audit log contains the governance commit record
    gov_audits = app.db.list_audit("demo", entity_type="goal_catalog", action="catalog.govern")
    assert len(gov_audits) == 1
    assert gov_audits[0]["actor"] == "gov-operator"
    assert gov_audits[0]["reason"] == "Plan A: split R&D readiness gate from 5-day pre-live soak window"

    # CLI `dcp --db ... land --catalog-governance-reason ...` works cleanly in local mode too
    good_gov2 = json.loads(json.dumps(good_gov))
    good_gov2["phase_summary"] = "Phase 2 governance wording polish"
    sha_good2 = _commit_on_branch(
        work,
        "feat/gov-cli",
        {"docs/acceptance-catalog.json": json.dumps(good_gov2, indent=2) + "\n"},
        "docs(governance): polish phase summary",
    )
    rc_cli = cli_main(
        [
            "--db",
            str(db_path),
            "land",
            "--project",
            "demo",
            "--commit",
            sha_good2,
            "--catalog-governance-reason",
            "Polish phase summary wording via CLI",
            "--skip-ci-reason",
            "doc-only",
        ]
    )
    assert rc_cli == 0
    cli_body = json.loads(capsys.readouterr().out)
    assert cli_body["catalog_governance"]["reason"] == "Polish phase summary wording via CLI"

    # Deleting the protected catalog file MUST be blocked (403)
    sha_delete = _commit_on_branch(
        work,
        "feat/gov-delete",
        {"docs/acceptance-catalog.json": None},
        "delete catalog",
    )
    r_del = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_delete,
                "catalog_governance_reason": "try deleting catalog",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_del.status == 403
    assert "cannot delete" in r_del.body["message"]

    # Passing catalog_governance_reason on a commit that doesn't touch the catalog -> 400
    sha_unrelated = _commit_on_branch(
        work,
        "feat/gov-unrelated",
        {"README.md": "# Updated readme only\n"},
        "readme only",
    )
    r_unrel = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        headers=op_hdr,
        raw_body=json.dumps(
            {
                "commit_sha": sha_unrelated,
                "catalog_governance_reason": "no catalog change here",
                "skip_ci_reason": "doc-only",
            }
        ).encode(),
    )
    assert r_unrel.status == 400

    # UI operations table renders the governance badge (`目录治理`)
    ui_html = app.dispatch("GET", "/ui/projects/demo", headers=op_hdr).raw_bytes.decode("utf-8")
    assert "目录治理" in ui_html
    assert 'style="' not in ui_html

    # Worker TOCTOU defense: direct queued deliver op with earned increase is rejected before CAS merge!
    cur_main = subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True).strip()
    bad_toctou = json.loads(json.dumps(good_gov))
    bad_toctou["groups"][0]["nodes"][1]["earned"] = 3
    sha_toctou = _commit_on_branch(
        work,
        "feat/toctou-earned",
        {"docs/acceptance-catalog.json": json.dumps(bad_toctou, indent=2) + "\n"},
        "toctou earned increase",
    )
    app.ops.submit(
        project_id="demo",
        operation_id="deliver:toctou-test",
        aggregate_key="commit:toctou",
        lock_key="branch:main",
        kind="deliver",
        payload={
            "commit_sha": sha_toctou,
            "expected_base_sha": cur_main,
            "changed_files": ["docs/acceptance-catalog.json"],
            "skip_ci_attestation": {
                "authorized": True,
                "commit_sha": sha_toctou,
                "reason": "bypass",
            },
            "catalog_governance": {
                "authorized": True,
                "principal": "gov-operator",
                "repo_relpath": "docs/acceptance-catalog.json",
                "reason": "forged attestation",
            },
        },
        authority={"principal": "gov-operator"},
    )
    # Drain the previously queued CLI op and then run the forged TOCTOU op
    while pool.run_once("w-toctou"):
        pass
    toctou_op = app.ops.get("demo", "deliver:toctou-test")
    assert toctou_op.state == "failed"
    assert "earned score increase is forbidden" in (toctou_op.error or "")


def test_audit_log_cas_offload_and_cli_clear_flags(tmp_path: Path, capsys) -> None:
    bare, _, _, _ = _init_protected_catalog_repo(tmp_path)
    db_path = tmp_path / "cas_audit.sqlite3"
    db = StateDB(db_path)
    app = ControlPlaneApp(db)
    app.projects.register(_make_project_spec(bare))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="t-big",
            title="Big AC task",
            depends_on=("dep-1",),
            owned_paths=("src/big",),
            acceptance=("Old AC",),
        ),
    )

    # Large acceptance list (> 2 KiB JSON diff) offloads cleanly into compressed CAS and stays pinned until aged
    big_ac = [f"Requirement {i:02d}: " + ("x" * 180) for i in range(18)]
    rec, diff, audit_id = app.tasks.update_task(
        "demo",
        "t-big",
        acceptance=big_ac,
        actor="tester",
        reason="Large AC payload CAS check",
        now=1000.0,
    )
    assert audit_id is not None
    assert len(rec.acceptance) == 18
    with db.read() as conn:
        row = conn.execute("SELECT diff_inline, diff_cas_sha256 FROM audit_log WHERE seq = ?", (audit_id,)).fetchone()
        assert row["diff_inline"] is None
        assert row["diff_cas_sha256"] is not None
        assert row["diff_cas_sha256"] in db.active_cas_digests()
    listed = db.list_audit("demo", entity_id="t-big")
    assert listed[0]["diff"]["acceptance"]["after"] == big_ac

    # CLI clear flags (--clear-depends-on / --clear-paths / --clear-ac)
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "update",
            "--project",
            "demo",
            "--id",
            "t-big",
            "--clear-depends-on",
            "--clear-paths",
            "--clear-ac",
            "--reason",
            "Reset fields via CLI",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task"]["depends_on"] == []
    assert out["task"]["owned_paths"] == []
    assert out["task"]["acceptance"] == []

    # Prune aged audit logs cleans old rows safely
    pruned = db.prune_terminal(older_than_seconds=3600, failed_older_than_seconds=3600, min_grace_seconds=0, now=10_000.0)
    assert pruned["pruned_audit_logs"] >= 1


def test_ui_post_gate_gaps_stage_badges_and_edit_modal_csp(tmp_path: Path) -> None:
    bare, work, base_sha, catalog_v1 = _init_protected_catalog_repo(tmp_path)
    # Add declarative stage_labels (catalog JSON + project config override) and an XSS probe stage
    cat_ui = json.loads(json.dumps(catalog_v1))
    cat_ui["stage_labels"] = {
        "soak_window": {
            "label": "试运行观察",
            "tooltip": "试运行观察窗（soak_window）",
            "tone": "ready",
        },
    }
    cat_ui["post_gate_gaps"] = [
        {
            "id": "F-02",
            "code": "LIVE-02",
            "title": "5-day soak window",
            "stage": "soak_window",
            "issues": [202],
            "summary": "Observe 5 consecutive sessions",
        },
        {
            "id": "GAP-01",
            "code": "TRADE-GAP-01",
            "title": "Post-release slippage model",
            "stage": "post_release",
            "issues": [301],
            "summary": "Refine friction curve",
        },
        {
            "id": "GAP-02",
            "code": "CUSTOM-01",
            "title": "Custom stage item",
            "stage": "<script>x</script>",
            "issues": [302],
            "summary": "Custom stage escaped safely",
        },
    ]
    sha_ui = _commit_on_branch(
        work,
        "main",
        {"docs/acceptance-catalog.json": json.dumps(cat_ui, indent=2) + "\n"},
        "docs: add multi-stage post_gate_gaps",
    )
    assert sha_ui != base_sha

    app = ControlPlaneApp(StateDB(tmp_path / "ui.sqlite3"))
    proj_spec = _make_project_spec(bare)
    proj_spec.config["goal_catalog"]["stage_labels"] = {
        "post_release": {
            "label": "发布后演进",
            "tooltip": "发布后演进优化（post_release）",
            "tone": "goal",
        },
    }
    app.projects.register(proj_spec)
    app.tasks.add_task("demo", TaskSpec(task_id="local-1", title="Local task"))

    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    html = resp.raw_bytes.decode("utf-8")

    # Strict CSP: zero inline style= attributes
    assert 'style="' not in html
    # Distinct stage badges rendered declaratively from catalog JSON + project config, plus escaped custom stage
    assert 'class="badge gap-stage-badge stage-tone-ready stage-soak-window" data-stage="soak_window"' in html
    assert "试运行观察" in html
    assert 'class="badge gap-stage-badge stage-tone-goal stage-post-release" data-stage="post_release"' in html
    assert "发布后演进" in html
    assert 'class="badge gap-stage-badge stage-custom"' in html
    assert "<script>x</script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    # Each stage has its own heading and item count inside the disclosure.
    assert html.count('<h3 class="score-stage">') == 3
    assert html.count('<span class="score-meta">1 项</span></h3>') == 3
    # Edit task dialog & CSS/JS hooks present
    assert 'id="dlg-edit-task"' in html
    assert 'id="form-edit-task"' in html
    assert 'id="edit-task-sync-gh"' in html

    css = app.dispatch("GET", "/ui/assets/app.css").raw_bytes.decode("utf-8")
    assert ".stage-tone-ready" in css
    assert ".stage-tone-goal" in css
    assert ".stage-post-gate" in css
    assert ".stage-custom" in css
    assert ".stage-pre-live-soak" not in css
    assert ".stage-post-go-live" not in css
    js = app.dispatch("GET", "/ui/assets/app.js").raw_bytes.decode("utf-8")
    assert "patchJson" in js
    assert "form-edit-task" in js
