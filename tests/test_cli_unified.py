"""Tests for unified CLI local/remote transport, `project update`, repeatable list flags, and `--project` auto-inference."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.client import _LocalAppClient, _LocalAppError, _resolve_project_id
from dcp.cli.main import build_parser, main as cli_main
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec, UnavailableError, ValidationError
from dcp.pipeline import compute_overall_progress, sync_issues_to_board
from dcp.providers.github import GitHubIssue, GitHubProvider, parse_issue_task_metadata
from dcp.server import ControlPlaneApp, create_http_server


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def _write_manifest(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_manifest(
    project_id: str = "demo",
    *,
    provider: str = "local",
    host: str = "localhost",
    repository_id: str | None = None,
    repository_slug: str | None = None,
    default_branch: str = "main",
    repo_path: str | None = None,
) -> dict[str, Any]:
    slug = repository_slug or f"org/{project_id}"
    cfg: dict[str, Any] = {}
    if repo_path:
        cfg["verify"] = {"repo_path": repo_path, "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}
    return {
        "project_id": project_id,
        "provider": provider,
        "host": host,
        "repository_id": repository_id or slug,
        "repository_slug": slug,
        "default_branch": default_branch,
        "adapter": "generic.v1",
        "config": cfg,
    }


def test_unified_local_and_remote_transport_parity(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    monkeypatch.setenv("DCP_HARNESS", "human")
    db_path = tmp_path / "state.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict(_make_manifest("demo")))

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()

    local = ["--db", str(db_path)]
    remote = ["--core-url", f"http://127.0.0.1:{port}"]
    try:
        # 1. status (health & project status)
        for prefix in (local, remote):
            assert cli_main([*prefix, "status"]) == 0
            assert json.loads(capsys.readouterr().out)["status"] == "ok"
            assert cli_main([*prefix, "status", "--project", "demo"]) == 0
            assert json.loads(capsys.readouterr().out)["project"]["project_id"] == "demo"

        # 2. task add/list/next/context/claim/heartbeat/block/unblock/requeue/show/progress
        assert cli_main([*local, "task", "add", "--project", "demo", "--id", "T-1", "--title", "Local task"]) == 0
        out_l_add = json.loads(capsys.readouterr().out)
        assert out_l_add["task"]["task_id"] == "T-1"

        assert cli_main([*remote, "task", "add", "--project", "demo", "--id", "T-2", "--title", "Remote task"]) == 0
        out_r_add = json.loads(capsys.readouterr().out)
        assert out_r_add["task"]["task_id"] == "T-2"  # remote preserves API envelope

        assert cli_main([*local, "task", "list", "--project", "demo"]) == 0
        out_l_list = json.loads(capsys.readouterr().out)["tasks"]
        assert isinstance(out_l_list, list) and len(out_l_list) == 2

        assert cli_main([*remote, "task", "list", "--project", "demo"]) == 0
        out_r_list = json.loads(capsys.readouterr().out)
        assert len(out_r_list["tasks"]) == 2

        assert cli_main([*local, "task", "next", "--project", "demo", "--limit", "1"]) == 0
        assert len(json.loads(capsys.readouterr().out)["tasks"]) == 1
        assert cli_main([*remote, "task", "next", "--project", "demo", "--limit", "1"]) == 0
        assert len(json.loads(capsys.readouterr().out)["tasks"]) == 1

        assert cli_main([*local, "task", "context", "--project", "demo", "--id", "T-1"]) == 0
        assert json.loads(capsys.readouterr().out)["context"]["task_id"] == "T-1"
        assert cli_main([*remote, "task", "context", "--project", "demo", "--id", "T-1"]) == 0
        assert json.loads(capsys.readouterr().out)["context"]["task_id"] == "T-1"

        # claim -> heartbeat -> block -> unblock -> requeue via unified path
        assert cli_main([*local, "task", "claim", "--project", "demo", "--id", "T-1", "--owner", "w1", "--raw"]) == 0
        ct = json.loads(capsys.readouterr().out)["task"]["claim_token"]
        assert ct

        assert cli_main([*remote, "task", "heartbeat", "--project", "demo", "--id", "T-1", "--claim-token", ct]) == 0
        assert json.loads(capsys.readouterr().out)["task"]["state"] == "claimed"

        assert (
            cli_main(
                [
                    *local,
                    "task",
                    "block",
                    "--project",
                    "demo",
                    "--id",
                    "T-1",
                    "--reason",
                    "waiting upstream",
                    "--defer-hours",
                    "1",
                    "--claim-token",
                    ct,
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["task"]["state"] == "blocked"

        assert cli_main([*remote, "task", "unblock", "--project", "demo", "--id", "T-1", "--note", "ready"]) == 0
        assert json.loads(capsys.readouterr().out)["task"]["state"] == "ready"

        assert cli_main([*local, "task", "progress", "--project", "demo"]) == 0
        assert json.loads(capsys.readouterr().out)["total"] == 2
        assert cli_main([*remote, "task", "progress", "--project", "demo"]) == 0
        assert json.loads(capsys.readouterr().out)["total"] == 2

        # 3. schedule upsert/list/delete + acceptance status
        assert (
            cli_main(
                [
                    *local,
                    "schedule",
                    "upsert",
                    "--project",
                    "demo",
                    "--id",
                    "nightly",
                    "--interval-seconds",
                    "3600",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["schedule"]["schedule_id"] == "nightly"
        assert cli_main([*remote, "schedule", "list", "--project", "demo"]) == 0
        assert len(json.loads(capsys.readouterr().out)["schedules"]) == 1
        assert cli_main([*remote, "schedule", "delete", "--project", "demo", "--id", "nightly"]) == 0
        assert json.loads(capsys.readouterr().out)["deleted"] is True

        for prefix in (local, remote):
            assert cli_main([*prefix, "acceptance", "status", "--project", "demo"]) == 0
            assert "post_land" in json.loads(capsys.readouterr().out)["review"]

        # 4. Error parity: 404 returns exit code 1 with structured JSON error in both modes
        for prefix in (local, remote):
            assert cli_main([*prefix, "task", "show", "--project", "demo", "--id", "T-404"]) == 1
            err = json.loads(capsys.readouterr().err)
            assert err["code"] == "not_found"

        # Direct _LocalAppClient error surface
        local_client = _LocalAppClient(app)
        with pytest.raises(_LocalAppError) as exc_info:
            local_client.request("GET", "/v1/projects/demo/tasks/T-404")
        assert exc_info.value.status == 404
        assert exc_info.value.code == "not_found"
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)


def test_project_update_cli_updates_config_and_guards_immutable_identity(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "proj.sqlite3"
    m_v1 = _write_manifest(tmp_path / "m_v1.json", _make_manifest("demo", default_branch="main", repo_path="/tmp/r1.git"))
    assert cli_main(["--db", str(db_path), "project", "register", str(m_v1)]) == 0
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out["default_branch"] == "main"

    # Re-registering with changed config conflicts as expected
    m_v2 = _write_manifest(
        tmp_path / "m_v2.json",
        _make_manifest("demo", default_branch="develop", repository_slug="org/demo-renamed", repo_path="/tmp/r2.git"),
    )
    m_v2_data = json.loads(m_v2.read_text(encoding="utf-8"))
    m_v2_data["repository_id"] = "org/demo"  # keep immutable repo identity
    _write_manifest(m_v2, m_v2_data)

    assert cli_main(["--db", str(db_path), "project", "register", str(m_v2)]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "conflict"

    # `dcp project update <manifest>` updates mutable config cleanly
    assert cli_main(["--db", str(db_path), "project", "update", str(m_v2)]) == 0
    upd_out = json.loads(capsys.readouterr().out)
    assert upd_out["default_branch"] == "develop"
    assert upd_out["repository_slug"] == "org/demo-renamed"
    assert upd_out["config"]["verify"]["repo_path"] == "/tmp/r2.git"

    # Attempting to mutate immutable repository_id fails with conflict
    m_bad = _write_manifest(tmp_path / "m_bad.json", _make_manifest("demo", repository_id="different/id"))
    assert cli_main(["--db", str(db_path), "project", "update", str(m_bad)]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "conflict"

    # Updating non-existent project fails with not_found
    m_missing = _write_manifest(tmp_path / "m_missing.json", _make_manifest("ghost"))
    assert cli_main(["--db", str(db_path), "project", "update", str(m_missing)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "not_found"


def test_repeatable_list_flags_ac_paths_depends_on(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "flags.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict(_make_manifest("demo")))

    # Create dependency tasks first
    assert cli_main(["--db", str(db_path), "task", "add", "--project", "demo", "--id", "T-1", "--title", "Dep 1"]) == 0
    assert cli_main(["--db", str(db_path), "task", "add", "--project", "demo", "--id", "T-2", "--title", "Dep 2"]) == 0
    capsys.readouterr()

    # Mix repeated flags and multi-value flags on `task add`
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "add",
            "--project",
            "demo",
            "--id",
            "T-3",
            "--title",
            "Repeatable flags task",
            "--ac",
            "AC one",
            "AC two",
            "--ac",
            "AC three",
            "--paths",
            "src/a.py",
            "--paths",
            "src/b.py",
            "tests/test_a.py",
            "--depends-on",
            "T-1",
            "--depends-on",
            "T-2",
        ]
    )
    assert rc == 0
    added = json.loads(capsys.readouterr().out)["task"]
    assert added["acceptance"] == ["AC one", "AC two", "AC three"]
    assert added["owned_paths"] == ["src/a.py", "src/b.py", "tests/test_a.py"]
    assert added["depends_on"] == ["T-1", "T-2"]

    # Repeated flags on `task update` accumulate instead of overwriting
    rc_upd = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "update",
            "--project",
            "demo",
            "--id",
            "T-3",
            "--ac",
            "Updated AC 1",
            "--ac",
            "Updated AC 2",
            "--paths",
            "src/c.py",
            "--paths",
            "src/d.py",
            "--depends-on",
            "T-1",
        ]
    )
    assert rc_upd == 0
    updated = json.loads(capsys.readouterr().out)["task"]
    assert updated["acceptance"] == ["Updated AC 1", "Updated AC 2"]
    assert updated["owned_paths"] == ["src/c.py", "src/d.py"]
    assert updated["depends_on"] == ["T-1"]

    # Omitting list flags in `task update` leaves existing values untouched
    rc_title = cli_main(
        ["--db", str(db_path), "task", "update", "--project", "demo", "--id", "T-3", "--title", "New Title"]
    )
    assert rc_title == 0
    unchanged = json.loads(capsys.readouterr().out)["task"]
    assert unchanged["title"] == "New Title"
    assert unchanged["acceptance"] == ["Updated AC 1", "Updated AC 2"]

    # Combining --ac with --clear-ac still rejected
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "update",
                "--project",
                "demo",
                "--id",
                "T-3",
                "--ac",
                "foo",
                "--clear-ac",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"


def test_auto_infer_project_id_all_five_priority_paths(tmp_path: Path, monkeypatch, capsys) -> None:
    db_path = tmp_path / "infer.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest(
                "proj-git",
                provider="github",
                host="github.com",
                repository_slug="AcmeOrg/Control-Plane",
                repo_path="/mnt/repos/control-plane.git",
            )
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest(
                "proj-cfg",
                repository_slug="other/cfg-repo",
            )
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest(
                "proj-env",
                repository_slug="other/env-repo",
            )
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest(
                "proj-explicit",
                repository_slug="other/explicit-repo",
            )
        )
    )
    app.tasks.add_task("proj-git", TaskSpec("T-1", "Git inferred task"))
    client = _LocalAppClient(app)
    parser = build_parser()

    # Build a git repo with nested subdir and GitHub SSH remote
    repo = tmp_path / "workrepo"
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "remote", "add", "origin", "git@github.com:acmeorg/control-plane.git")

    # Path 5: Outside git repo, no env, no .dcp.toml, no --project -> ValidationError (exit 1)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    with pytest.raises(ValidationError, match="project is required"):
        _resolve_project_id(parser.parse_args(["task", "list"]), client)
    assert cli_main(["--db", str(db_path), "task", "list"]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "validation_error"
    assert "DCP_PROJECT" in err["message"] and ".dcp.toml" in err["message"]

    # Path 4a: Inside nested subdir of git repo -> auto-matched by git remote slug (case-insensitive)
    monkeypatch.chdir(sub)
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-git"
    assert cli_main(["--db", str(db_path), "task", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)["tasks"]
    assert len(listed) == 1 and listed[0]["task_id"] == "T-1"

    # Path 4b: Remote SCP path matching verify.repo_path / basename
    _git(repo, "remote", "set-url", "origin", "repo-host:/mnt/repos/control-plane.git")
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-git"

    # Path 4c: HTTPS URL with no .git suffix
    _git(repo, "remote", "set-url", "origin", "https://github.com/AcmeOrg/Control-Plane")
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-git"

    # Path 3: .dcp.toml at git root overrides git remote match (discovered walking upward from nested subdir)
    (repo / ".dcp.toml").write_text('project = "proj-cfg"\n', encoding="utf-8")
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-cfg"

    # Also test .dcp.json with project_id
    (repo / ".dcp.toml").unlink()
    (repo / ".dcp.json").write_text(json.dumps({"project_id": "proj-cfg"}), encoding="utf-8")
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-cfg"

    # Path 2: DCP_PROJECT overrides .dcp.json and git remote
    monkeypatch.setenv("DCP_PROJECT", "proj-env")
    assert _resolve_project_id(parser.parse_args(["task", "list"]), client) == "proj-env"

    # Path 1: Explicit --project overrides DCP_PROJECT, .dcp.json, and git remote
    assert _resolve_project_id(parser.parse_args(["task", "list", "--project", "proj-explicit"]), client) == "proj-explicit"


def test_auto_infer_project_id_ambiguity_and_remote_http(tmp_path: Path, monkeypatch, capsys) -> None:
    db_path = tmp_path / "ambig.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest("p-alpha", repository_id="r1", repository_slug="team/shared-repo", repo_path="/srv/a.git")
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest("p-beta", repository_id="r2", repository_slug="team/shared-repo", repo_path="/srv/b.git")
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest("p-unique", repository_id="r3", repository_slug="other/unique-repo")
        )
    )

    repo = tmp_path / "ambig_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "remote", "add", "origin", "git@github.com:team/shared-repo.git")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("DCP_PROJECT", raising=False)

    # Ambiguous match lists both candidates and exits 1
    assert cli_main(["--db", str(db_path), "task", "list"]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "validation_error"
    assert "p-alpha" in err["message"] and "p-beta" in err["message"]

    # Remote HTTP mode auto-infers project via GET /v1/projects without passing --project
    _git(repo, "remote", "set-url", "origin", "https://github.com/other/unique-repo.git")
    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        assert cli_main(["--core-url", f"http://127.0.0.1:{port}", "task", "list"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out == {"tasks": []}
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)


def test_guide_endpoint_and_cli_markdown_and_json(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    db_path = tmp_path / "guide.sqlite3"
    manifest = _make_manifest(
        "acme-svc",
        provider="github",
        host="github.com",
        repository_slug="acme/service",
        default_branch="main",
    )
    manifest["config"] = {
        "task_authority": "dcp",
        "delivery_mode": "local_main",
        "github_sync": {"enabled": True},
        "task_display_prefixes": [
            {"label": "domain:cli", "prefix": "CLI"},
            {"label": "domain:ops", "prefix": "OPS"},
        ],
    }
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "reader", "token_env": "TOK_READ", "projects": ["acme-svc"], "scopes": ["tasks:read"]},
                {"name": "limited", "token_env": "TOK_NONE", "projects": ["acme-svc"], "scopes": ["projects:read"]},
            ]
        },
        environ={
            "TOK_READ": "tok-read-secret-0123456789",
            "TOK_NONE": "tok-none-secret-0123456789",
        },
    )
    app = ControlPlaneApp(StateDB(db_path), auth=auth)
    app.projects.register(ProjectSpec.from_dict(manifest))

    # RBAC: requires tasks:read
    r_denied = app.dispatch(
        "GET", "/v1/projects/acme-svc/guide", headers={"Authorization": "Bearer tok-none-secret-0123456789"}
    )
    assert r_denied.status == 403
    r_ok = app.dispatch(
        "GET", "/v1/projects/acme-svc/guide", headers={"Authorization": "Bearer tok-read-secret-0123456789"}
    )
    assert r_ok.status == 200
    body = r_ok.body
    assert body["project_id"] == "acme-svc"
    assert body["repository_slug"] == "acme/service"
    assert body["default_branch"] == "main"
    assert body["provider"] == "github"
    assert body["task_authority"] == "dcp"
    assert body["github_sync_enabled"] is True
    assert body["delivery_mode"] == "local_main"
    assert body["category_labels"] == [
        {"label": "domain:cli", "prefix": "CLI"},
        {"label": "domain:ops", "prefix": "OPS"},
    ]
    assert "codex" in body["harness_options"] and "antigravity" in body["harness_options"]
    assert "dcp task add --project acme-svc" in body["commands"]["add"]
    assert "catalog_governance" not in body["commands"]

    md = body["markdown"]
    assert isinstance(md, str) and len(md.splitlines()) <= 30
    assert "acme-svc" in md
    assert "domain:cli" in md and "CLI" in md
    assert "domain:ops" in md and "OPS" in md
    assert "--sync-github" in md
    assert "NEVER" in md

    # CLI local mode: default outputs clean Markdown, --json outputs full JSON
    assert cli_main(["--db", str(db_path), "guide", "--project", "acme-svc"]) == 0
    md_out = capsys.readouterr().out.strip()
    assert md_out == md

    assert cli_main(["--db", str(db_path), "guide", "--project", "acme-svc", "--json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["project_id"] == "acme-svc"
    assert json_out["category_labels"] == body["category_labels"]


def test_project_init_writes_anchor_and_enables_auto_inference(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    db_path = tmp_path / "init.sqlite3"
    manifest = _make_manifest("acme-app", default_branch="release", repository_slug="acme/app")
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict(manifest))
    app.tasks.add_task("acme-app", TaskSpec("T-1", "Anchored task"))

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()

    try:
        # Configure default client profile via DCP_CONFIG (no --db passed -> remote validation!)
        client_cfg = tmp_path / "client.toml"
        client_cfg.write_text(f'core_url = "http://127.0.0.1:{port}"\n', encoding="utf-8")
        monkeypatch.setenv("DCP_CONFIG", str(client_cfg))

        repo = tmp_path / "myrepo"
        nested = repo / "pkg" / "sub"
        nested.mkdir(parents=True)
        _git(repo, "init")
        monkeypatch.chdir(nested)

        # Unregistered project fails cleanly via remote check
        assert cli_main(["project", "init", "--project", "does-not-exist"]) == 1
        assert json.loads(capsys.readouterr().err)["code"] == "not_found"

        # Valid project writes .dcp.toml at git root (not nested subdir)
        assert cli_main(["project", "init", "--project", "acme-app"]) == 0
        res1 = json.loads(capsys.readouterr().out)
        anchor = (repo / ".dcp.toml").resolve()
        assert Path(res1["path"]).resolve() == anchor
        assert res1["project_id"] == "acme-app"
        assert res1["task_authority"] == "dcp"
        assert res1["written"] is True
        toml_text = anchor.read_text(encoding="utf-8")
        assert 'project = "acme-app"' in toml_text
        assert 'task_authority = "dcp"' in toml_text
        assert 'default_branch = "release"' in toml_text

        # Idempotent re-run reports written=False without modifying file
        assert cli_main(["project", "init"]) == 0
        res2 = json.loads(capsys.readouterr().out)
        assert res2["written"] is False
        assert res2["status"] == "unchanged"

        # Different authority without --force preserves existing file safely
        assert cli_main(["project", "init", "--task-authority", "github_mirror"]) == 0
        res3 = json.loads(capsys.readouterr().out)
        assert res3["written"] is False
        assert res3["status"] == "exists"
        assert 'task_authority = "dcp"' in anchor.read_text(encoding="utf-8")

        # With --force overwrites cleanly
        assert cli_main(["project", "init", "--task-authority", "github_mirror", "--force"]) == 0
        res4 = json.loads(capsys.readouterr().out)
        assert res4["written"] is True
        assert res4["task_authority"] == "github_mirror"
        assert 'task_authority = "github_mirror"' in anchor.read_text(encoding="utf-8")

        # Subsequent commands without --project automatically resolve acme-app from .dcp.toml
        assert cli_main(["task", "list"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed["tasks"]) == 1 and listed["tasks"][0]["task_id"] == "T-1"

        assert cli_main(["guide", "--json"]) == 0
        guide_out = json.loads(capsys.readouterr().out)
        assert guide_out["project_id"] == "acme-app"
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)


def test_task_add_blocked_reason_and_defer_hours(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "blocked.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict(_make_manifest("demo")))

    before = time.time()
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "add",
            "--project",
            "demo",
            "--title",
            "Wait for upstream release",
            "--blocked-reason",
            "waiting for vendor API freeze",
            "--defer-hours",
            "24",
        ]
    )
    assert rc == 0
    task = json.loads(capsys.readouterr().out)["task"]
    assert task["state"] == "blocked"
    assert task["blocked_reason"] == "waiting for vendor API freeze"
    assert task["defer_until"] is not None
    assert before + 23.9 * 3600 <= task["defer_until"] <= time.time() + 24.1 * 3600

    # Validation guards must reject invalid inputs without leaving orphan tasks
    count_before = len(app.tasks.list_tasks("demo"))
    for bad_argv in (
        ["--db", str(db_path), "task", "add", "--project", "demo", "--title", "Bad 1", "--blocked-reason", "   "],
        ["--db", str(db_path), "task", "add", "--project", "demo", "--title", "Bad 2", "--defer-hours", "4"],
        [
            "--db",
            str(db_path),
            "task",
            "add",
            "--project",
            "demo",
            "--title",
            "Bad 3",
            "--blocked-reason",
            "x",
            "--defer-hours",
            "-2",
        ],
    ):
        assert cli_main(bad_argv) == 2
        assert json.loads(capsys.readouterr().err)["code"] == "usage_error"
    assert len(app.tasks.list_tasks("demo")) == count_before


def test_task_add_sync_github_dedup_and_local_first_fallback(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "sync_gh.sqlite3"
    created_issues: list[dict[str, Any]] = []
    fail_create = {"flag": False}

    def fake_gh(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> Any:
        # POST repos/{slug}/issues
        if "--method" in args and "POST" in args and any("/issues" in a and "/comments" not in a for a in args):
            if fail_create["flag"]:
                raise UnavailableError(
                    "GitHub HTTP 503: upstream unavailable",
                    http_status_code=503,
                    error_kind="server_error",
                    retryable=True,
                )
            payload = json.loads(input_text or "{}")
            num = 77 + len(created_issues)
            issue_obj = {
                "number": num,
                "title": payload["title"],
                "body": payload.get("body", ""),
                "state": "open",
                "labels": [{"name": lbl} for lbl in (payload.get("labels") or [])],
                "assignees": [],
                "html_url": f"https://github.com/acme/repo/issues/{num}",
                "updated_at": "2026-11-26T04:00:00Z",
            }
            created_issues.append(issue_obj)
            return issue_obj
        # GET repos/{slug}/issues?...
        if any("repos/acme/repo/issues?" in a for a in args):
            return list(created_issues)
        # GraphQL issue counts
        if "graphql" in args:
            return {
                "data": {
                    "repository": {
                        "all_open": {"totalCount": len(created_issues)},
                        "all_closed": {"totalCount": 0},
                    }
                }
            }
        raise AssertionError(f"unexpected gh_exec call: {args}")

    gh = GitHubProvider(gh_exec=fake_gh)
    app = ControlPlaneApp(StateDB(db_path), github=gh)
    manifest = _make_manifest("demo", provider="github", host="github.com", repository_slug="acme/repo")
    manifest["config"] = {
        "task_authority": "dcp",
        "task_display_prefixes": [{"label": "domain:ops", "prefix": "OPS"}],
    }
    app.projects.register(ProjectSpec.from_dict(manifest))
    # Pre-create a dependency task
    app.tasks.add_task("demo", TaskSpec("OPS-1", "Prerequisite", labels=("domain:ops",)))

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()

    try:
        # 1. Success path: creates semantic local task OPS-2 AND linked GitHub Issue #77
        rc = cli_main(
            [
                "--core-url",
                f"http://127.0.0.1:{port}",
                "task",
                "add",
                "--project",
                "demo",
                "--title",
                "Automate backup rotation",
                "--label",
                "domain:ops",
                "--priority",
                "20",
                "--depends-on",
                "OPS-1",
                "--paths",
                "src/ops.py",
                "tests/test_ops.py",
                "--ac",
                "Daily rotation verified",
                "Zero orphaned snapshots",
                "--description",
                "Keep last 7 daily backups.",
                "--sync-github",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        task = out["task"]
        assert task["task_id"] == "OPS-2"
        assert task["context"]["issue_number"] == 77
        assert task["context"]["issue_url"] == "https://github.com/acme/repo/issues/77"
        assert task["context"]["github_state"] == "open"
        assert task["context"]["source"] == "dcp_local_synced"
        assert out["github_sync"]["synced"] is True
        assert out["github_sync"]["issue_number"] == 77
        assert out["warnings"] == []

        # Verify formatted GitHub Issue body round-trips cleanly via parse_issue_task_metadata
        posted = created_issues[0]
        parsed = parse_issue_task_metadata(
            GitHubIssue(
                number=posted["number"],
                title=posted["title"],
                state="open",
                body=posted["body"],
                html_url=posted["html_url"],
                labels=("domain:ops",),
                assignees=(),
            )
        )
        assert parsed["priority"] == 20
        assert parsed["depends_on"] == ("OPS-1",)
        assert parsed["owned_paths"] == ("src/ops.py", "tests/test_ops.py")
        assert parsed["acceptance"] == ("[ ] Daily rotation verified", "[ ] Zero orphaned snapshots")

        # Audit log recorded the creation sync
        audits = app.db.list_audit("demo", entity_type="task", entity_id="OPS-2", action="task.sync_github_create")
        assert len(audits) == 1

        # 2. Dedup guard: running sync_issues_to_board MUST NOT create duplicate `gh-77`!
        sync_rep = sync_issues_to_board(app.projects, app.tasks, gh, "demo")
        assert "gh-77" not in sync_rep["created"]
        all_ids = [t.task_id for t in app.tasks.list_tasks("demo")]
        assert "OPS-2" in all_ids
        assert "gh-77" not in all_ids
        assert len(all_ids) == 2

        # Overall progress must not double-count `dcp_local_synced` tasks
        overall = compute_overall_progress(app.tasks.list_tasks("demo"), {"open": 1, "closed": 0})
        assert overall is not None
        assert overall["total"] == 2  # 1 github issue (OPS-2) + 1 local-only (OPS-1)

        # 3. Local-First fallback: GitHub failure must NOT block local task creation!
        fail_create["flag"] = True
        rc_fail = cli_main(
            [
                "--core-url",
                f"http://127.0.0.1:{port}",
                "task",
                "add",
                "--project",
                "demo",
                "--title",
                "Resilient local task",
                "--label",
                "domain:ops",
                "--sync-github",
            ]
        )
        assert rc_fail == 0
        out_fail = json.loads(capsys.readouterr().out)
        t_local = out_fail["task"]
        assert t_local["task_id"] == "OPS-3"
        assert t_local["state"] == "ready"
        assert out_fail["github_sync"]["synced"] is False
        assert "503" in out_fail["github_sync"]["error"]
        assert len(out_fail["warnings"]) == 1
        drift = t_local["context"].get("local_edit_drift")
        assert isinstance(drift, dict)
        assert drift["synced_to_github"] is False
        assert drift["pending_issue_create"] is True
        assert "503" in drift["last_error"]
        # Persisted cleanly in DB
        assert app.tasks.get("demo", "OPS-3").title == "Resilient local task"
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)




def test_cli_task_ack_and_release_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "state.sqlite3"
    manifest = tmp_path / "proj.toml"
    manifest.write_text('[project]\nid = "demo"\nprovider = "local"\nrepo = "org/demo"\n', encoding="utf-8")
    assert cli_main(["--db", str(db_path), "project", "register", str(manifest)]) == 0
    capsys.readouterr()
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "add",
                "--project",
                "demo",
                "--id",
                "T-1",
                "--title",
                "Two paths",
                "--paths",
                "src/a.py",
                "src/b.py",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "claim",
                "--project",
                "demo",
                "--id",
                "T-1",
                "--owner",
                "w1",
                "--harness",
                "human",
                "--raw",
            ]
        )
        == 0
    )
    ct = json.loads(capsys.readouterr().out)["task"]["claim_token"]
    assert cli_main(["--db", str(db_path), "task", "update", "--project", "demo", "--id", "T-1", "--title", "Updated title"]) == 0
    capsys.readouterr()
    assert cli_main(["--db", str(db_path), "task", "heartbeat", "--project", "demo", "--id", "T-1", "--claim-token", ct]) == 0
    hb = json.loads(capsys.readouterr().out)
    assert hb["spec_changed"] is True
    assert hb["spec_rev"] == 2
    assert cli_main(["--db", str(db_path), "task", "ack", "--project", "demo", "--id", "T-1", "--rev", "2", "--claim-token", ct]) == 0
    ack_out = json.loads(capsys.readouterr().out)
    assert ack_out["spec_changed"] is False
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "release-paths",
                "--project",
                "demo",
                "--id",
                "T-1",
                "--paths",
                "src/a.py",
                "--claim-token",
                ct,
            ]
        )
        == 0
    )
    rel_out = json.loads(capsys.readouterr().out)
    assert rel_out["released_paths"] == ["src/a.py"]
    assert rel_out["task"]["owned_paths"] == ["src/b.py"]
    assert rel_out["spec_changed"] is False


def test_status_project_resolution_parity_and_diagnostics(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    db_path = tmp_path / "status_resolve.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict(_make_manifest("proj-a", repository_slug="org/repo-a")))
    app.projects.register(ProjectSpec.from_dict(_make_manifest("proj-b", repository_slug="org/repo-b")))
    app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest("proj-git", provider="github", host="github.com", repository_slug="AcmeOrg/Status-Repo")
        )
    )
    app.projects.register(
        ProjectSpec.from_dict(_make_manifest("p-alpha", repository_id="r-a", repository_slug="team/ambig-status"))
    )
    app.projects.register(
        ProjectSpec.from_dict(_make_manifest("p-beta", repository_id="r-b", repository_slug="team/ambig-status"))
    )
    app.ops.submit(project_id="proj-b", operation_id="op-b-1", aggregate_key="agg:b", kind="verify", payload={}, authority={})

    # 1. Anchor checkout (proj-a): DCP_PROJECT=proj-b overrides anchor (matching task/land), --project overrides DCP_PROJECT
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    _git(repo_a, "init")
    (repo_a / ".dcp.toml").write_text('project = "proj-a"\n', encoding="utf-8")
    monkeypatch.chdir(repo_a)

    assert cli_main(["--db", str(db_path), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["project"]["project_id"] == "proj-a"

    monkeypatch.setenv("DCP_PROJECT", "proj-b")
    assert cli_main(["--db", str(db_path), "status"]) == 0
    out_env = json.loads(capsys.readouterr().out)
    assert out_env["project"]["project_id"] == "proj-b"
    assert out_env["project_overview"]["project_id"] == "proj-b"

    assert cli_main(["--db", str(db_path), "status", "--operation", "op-b-1"]) == 0
    assert json.loads(capsys.readouterr().out)["operation"]["operation_id"] == "op-b-1"

    assert cli_main(["--db", str(db_path), "status", "--project", "proj-a"]) == 0
    assert json.loads(capsys.readouterr().out)["project"]["project_id"] == "proj-a"
    monkeypatch.delenv("DCP_PROJECT", raising=False)

    # 2. Git-remote-only checkout (no .dcp.toml) resolves via git remote in both local and remote HTTP modes
    repo_git = tmp_path / "repo_git"
    repo_git.mkdir()
    _git(repo_git, "init")
    _git(repo_git, "remote", "add", "origin", "git@github.com:acmeorg/status-repo.git")
    monkeypatch.chdir(repo_git)

    assert cli_main(["--db", str(db_path), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["project"]["project_id"] == "proj-git"

    server = create_http_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        assert cli_main(["--core-url", f"http://127.0.0.1:{port}", "status"]) == 0
        assert json.loads(capsys.readouterr().out)["project"]["project_id"] == "proj-git"
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)

    # 3. No-project global health fallback: outside git repo & inside unrelated git repo
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert cli_main(["--db", str(db_path), "status"]) == 0
    out_global = json.loads(capsys.readouterr().out)
    assert out_global["status"] == "ok"
    assert "project" not in out_global and "project_overview" not in out_global

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    _git(unrelated, "init")
    _git(unrelated, "remote", "add", "origin", "https://github.com/nobody/unregistered.git")
    monkeypatch.chdir(unrelated)
    assert cli_main(["--db", str(db_path), "status"]) == 0
    out_unrel = json.loads(capsys.readouterr().out)
    assert out_unrel["status"] == "ok"
    assert "project" not in out_unrel and "project_overview" not in out_unrel

    # 4. Preserved diagnostics: explicit missing project, ambiguous remote, and auth failure
    assert cli_main(["--db", str(db_path), "status", "--project", "missing-proj"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "not_found"

    ambig = tmp_path / "ambig"
    ambig.mkdir()
    _git(ambig, "init")
    _git(ambig, "remote", "add", "origin", "git@github.com:team/ambig-status.git")
    monkeypatch.chdir(ambig)
    assert cli_main(["--db", str(db_path), "status"]) == 1
    ambig_err = json.loads(capsys.readouterr().err)
    assert ambig_err["code"] == "validation_error"
    assert "p-alpha" in ambig_err["message"] and "p-beta" in ambig_err["message"]

    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "reader",
                    "token_env": "STATUS_TOK",
                    "projects": ["proj-git"],
                    "scopes": ["projects:read", "operations:read"],
                }
            ]
        },
        environ={"STATUS_TOK": "status-secret-token-1234"},
    )
    auth_app = ControlPlaneApp(StateDB(tmp_path / "auth_status.sqlite3"), auth=auth)
    auth_app.projects.register(
        ProjectSpec.from_dict(
            _make_manifest("proj-git", provider="github", host="github.com", repository_slug="AcmeOrg/Status-Repo")
        )
    )
    auth_srv = create_http_server(auth_app, host="127.0.0.1", port=0)
    auth_port = auth_srv.server_address[1]
    auth_th = threading.Thread(target=auth_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    auth_th.start()
    try:
        monkeypatch.chdir(repo_git)
        assert cli_main(["--core-url", f"http://127.0.0.1:{auth_port}", "status"]) == 3
        assert json.loads(capsys.readouterr().err)["http_status"] == 401
        assert cli_main(["--core-url", f"http://127.0.0.1:{auth_port}", "status", "--project", "proj-git"]) == 3
        assert json.loads(capsys.readouterr().err)["http_status"] == 401
    finally:
        auth_srv.shutdown()
        auth_srv.server_close()
        auth_th.join(timeout=3)
