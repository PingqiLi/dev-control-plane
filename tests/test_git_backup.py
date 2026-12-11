"""Tests for declarative one-way canonical->remote Git backup sync."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import main as cli_main
from dcp.core.db import StateDB
from dcp.core.errors import ValidationError
from dcp.core.projects import (
    ProjectRegistry,
    ProjectSpec,
    is_git_backup_enabled,
    resolve_git_backup_config,
    validate_git_backup_config,
)
from dcp.core.tasks import TaskSpec
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.git_backup import (
    _git_auth_env,
    _redact_secret,
    get_git_backup_status,
    sync_project_git_backup,
)
from dcp.server.app import ControlPlaneApp
from dcp.server.worker import WorkerPool


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_canonical_and_backup_bares(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    canonical = tmp_path / "canonical.git"
    backup = tmp_path / "backup.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(canonical)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--bare", "-b", "main", str(backup)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(canonical), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "Dev")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "checkout", "-B", "main")
    (work / "README.md").write_text("# Canonical\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "chore: initial commit")
    _git(work, "push", "origin", "main")
    base_sha = _git(canonical, "rev-parse", "refs/heads/main")
    return canonical, backup, work, base_sha


def _commit_file(work: Path, rel: str, content: str, message: str) -> str:
    p = work / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    _git(work, "add", rel)
    _git(work, "commit", "-m", message)
    return _git(work, "rev-parse", "HEAD")


def _make_project_spec(
    canonical: Path,
    backup_cfg: dict[str, Any] | None = None,
    *,
    provider: str = "local",
    host: str = "localhost",
    slug: str = "local/demo",
) -> ProjectSpec:
    cfg: dict[str, Any] = {
        "delivery_mode": "local_main",
        "merge": {
            "local_only": True,
            "strategy": "squash",
            "target_branch": "main",
            "allow_authorized_skip_ci": True,
        },
        "review": {"mode": "optional"},
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(canonical),
            "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}],
        },
    }
    if backup_cfg is not None:
        cfg["git_backup"] = backup_cfg
    return ProjectSpec(
        project_id="demo",
        provider=provider,
        host=host,
        repository_id=slug,
        repository_slug=slug,
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def test_validate_and_resolve_git_backup_config(tmp_path: Path) -> None:
    # Derives https remote_url automatically for GitHub projects
    gh_spec = _make_project_spec(
        tmp_path,
        {"enabled": True, "token_env": "GITHUB_TOKEN", "interval_seconds": 600},
        provider="github",
        host="github.com",
        slug="org/repo",
    )
    resolved = resolve_git_backup_config(gh_spec)
    assert resolved["enabled"] is True
    assert resolved["remote_url"] == "https://github.com/org/repo.git"
    assert resolved["branch"] == "main"
    assert resolved["remote_branch"] == "main"
    assert resolved["token_env"] == "GITHUB_TOKEN"
    assert resolved["push_on_land"] is True
    assert resolved["interval_seconds"] == 600
    assert is_git_backup_enabled(gh_spec.config) is True

    # Accepts SCP-style SSH and absolute local paths
    valid_scp = validate_git_backup_config({"enabled": True, "remote_url": "git@github.com:org/repo.git"})
    assert valid_scp["remote_url"] == "git@github.com:org/repo.git"
    valid_local = validate_git_backup_config({"enabled": True, "remote_url": str(tmp_path / "backup.git")})
    assert valid_local["remote_url"] == str(tmp_path / "backup.git")

    # Rejects plaintext credential keys
    for key in ("token", "password", "secret", "api_key", "authorization"):
        with pytest.raises(ValidationError):
            validate_git_backup_config({"enabled": True, key: "ghp_leak"})

    # Rejects embedded credentials in URL and option injection
    with pytest.raises(ValidationError):
        validate_git_backup_config({"enabled": True, "remote_url": "https://user:pass@github.com/org/repo.git"})
    with pytest.raises(ValidationError):
        validate_git_backup_config({"enabled": True, "remote_url": "--upload-pack=evil"})

    # Rejects invalid intervals / token_env / branch
    with pytest.raises(ValidationError):
        validate_git_backup_config({"enabled": True, "interval_seconds": 30})
    with pytest.raises(ValidationError):
        validate_git_backup_config({"enabled": True, "token_env": "bad env!"})
    with pytest.raises(ValidationError):
        validate_git_backup_config({"enabled": True, "branch": "../escape"})


def test_sync_pushes_fast_forward_and_skips_when_up_to_date(tmp_path: Path) -> None:
    canonical, backup, work, base_sha = _init_canonical_and_backup_bares(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    spec = _make_project_spec(
        canonical,
        {"enabled": True, "remote_url": str(backup), "interval_seconds": 300},
    )
    ProjectRegistry(db).register(spec)

    # Initial sync pushes main to empty backup bare repo
    res1 = sync_project_git_backup(db, spec, reason="initial")
    assert res1.ok is True
    assert res1.status == "pushed"
    assert res1.local_head_sha == base_sha
    assert res1.pushed_sha == base_sha
    assert _git(backup, "rev-parse", "refs/heads/main") == base_sha

    st = get_git_backup_status(db, spec)
    assert st["in_sync"] is True
    assert st["last_pushed_sha"] == base_sha
    assert st["consecutive_failures"] == 0

    # Fast-skip when local HEAD unchanged and force_check=False
    res2 = sync_project_git_backup(db, spec, force_check=False, reason="repeat")
    assert res2.ok is True
    assert res2.status == "up_to_date"

    # Force check confirms remote matches via ls-remote
    res3 = sync_project_git_backup(db, spec, force_check=True, reason="periodic")
    assert res3.ok is True
    assert res3.status == "up_to_date"

    # Advance canonical main and verify backup catches up
    next_sha = _commit_file(work, "a.txt", "hello\n", "feat: add a.txt")
    _git(work, "push", "origin", "main")
    assert get_git_backup_status(db, spec)["in_sync"] is False

    res4 = sync_project_git_backup(db, spec, force_check=False, reason="catchup")
    assert res4.ok is True
    assert res4.status == "pushed"
    assert _git(backup, "rev-parse", "refs/heads/main") == next_sha
    assert get_git_backup_status(db, spec)["in_sync"] is True


def test_sync_refuses_force_push_on_diverged_remote(tmp_path: Path) -> None:
    canonical, backup, work, base_sha = _init_canonical_and_backup_bares(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    spec = _make_project_spec(canonical, {"enabled": True, "remote_url": str(backup)})
    ProjectRegistry(db).register(spec)

    assert sync_project_git_backup(db, spec).ok is True

    # Create an independent diverged commit directly on backup remote
    other_work = tmp_path / "other"
    subprocess.run(["git", "clone", str(backup), str(other_work)], check=True, capture_output=True)
    _git(other_work, "config", "user.name", "Other")
    _git(other_work, "config", "user.email", "other@example.com")
    _git(other_work, "checkout", "-B", "main", "origin/main")
    remote_only_sha = _commit_file(other_work, "remote.txt", "remote change\n", "remote: diverge")
    _git(other_work, "push", "origin", "main")

    # Advance canonical independently
    _commit_file(work, "local.txt", "local change\n", "local: diverge")
    _git(work, "push", "origin", "main")

    res = sync_project_git_backup(db, spec, force_check=True, reason="periodic")
    assert res.ok is False
    assert res.status == "non_fast_forward"
    assert res.error
    # Remote must NEVER be force-overwritten
    assert _git(backup, "rev-parse", "refs/heads/main") == remote_only_sha
    st = get_git_backup_status(db, spec)
    assert st["in_sync"] is False
    assert st["consecutive_failures"] == 1


def test_askpass_helper_keeps_secret_off_disk_and_redacts_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "ghp_SuperSecretTokenValue1234567890"
    with _git_auth_env("https://github.com/org/repo.git", token=secret, username="x-access-token") as env:
        askpass = Path(env["GIT_ASKPASS"])
        assert askpass.exists()
        assert stat.S_IMODE(askpass.stat().st_mode) == 0o700
        # Disk script contains zero plaintext credentials
        content = askpass.read_text(encoding="utf-8")
        assert secret not in content
        # Invoking askpass returns username/password via env
        u = subprocess.run([str(askpass), "Username for 'https://github.com':"], env=env, capture_output=True, text=True, check=True)
        p = subprocess.run([str(askpass), "Password for 'https://x-access-token@github.com':"], env=env, capture_output=True, text=True, check=True)
        assert u.stdout.strip() == "x-access-token"
        assert p.stdout.strip() == secret
    assert not askpass.exists()

    # Secret redaction removes raw token, URL-encoded token, and URL credentials
    raw_err = f"fatal: unable to access 'https://x-access-token:{secret}@github.com/org/repo.git': {secret}"
    redacted = _redact_secret(raw_err, secret)
    assert secret not in redacted
    assert "<REDACTED>" in redacted

    # Missing credential env var fails cleanly without invoking git push
    canonical, _backup, _work, _base = _init_canonical_and_backup_bares(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    monkeypatch.delenv("MISSING_BACKUP_TOKEN_XYZ", raising=False)
    gh_spec = _make_project_spec(
        canonical,
        {"enabled": True, "token_env": "MISSING_BACKUP_TOKEN_XYZ"},
        provider="github",
        host="github.com",
        slug="org/repo",
    )
    ProjectRegistry(db).register(gh_spec)
    res = sync_project_git_backup(db, gh_spec, reason="manual")
    assert res.ok is False
    assert res.status == "missing_credentials"
    assert "MISSING_BACKUP_TOKEN_XYZ" in (res.error or "")


def test_post_land_async_push_and_failure_isolation(tmp_path: Path) -> None:
    canonical, backup, work, base_sha = _init_canonical_and_backup_bares(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(
        _make_project_spec(
            canonical,
            {"enabled": True, "remote_url": str(backup), "push_on_land": True, "interval_seconds": 900},
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="PIPE-10", title="测试合入后自动备份", owned_paths=("src/x.py",)))
    claimed = app.tasks.claim_task("demo", "PIPE-10", owner_thread="agent-1", harness="codex")

    _git(work, "checkout", "-b", "feat/auto-backup", base_sha)
    src_sha = _commit_file(work, "src/x.py", "X = 1\n", "feat: trigger post-land backup")
    _git(work, "push", "origin", "HEAD:refs/staging/auto-backup")

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": src_sha,
                "task_id": "PIPE-10",
                "claim_token": claimed.claim_token,
                "skip_ci_reason": "test",
            }
        ).encode("utf-8"),
        headers={},
    )
    assert resp.status == 202, resp.body
    pool = WorkerPool(app)
    assert pool.run_once(worker_id="w0", run_maintenance=False) is True
    assert app.wait_for_git_backup("demo", timeout=10.0) is True

    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    merged_sha = op.result["merge"]["new_head_sha"]

    # Remote backup automatically received the landed semantic commit!
    assert _git(backup, "rev-parse", "refs/heads/main") == merged_sha
    backup_subj = _git(backup, "show", "-s", "--format=%s", merged_sha)
    assert backup_subj == "feat: trigger post-land backup (PIPE-10)"

    # Now point git_backup to a broken path: local dcp land must STILL succeed!
    broken_spec = _make_project_spec(
        canonical,
        {"enabled": True, "remote_url": str(tmp_path / "nonexistent-remote.git"), "push_on_land": True},
    )
    app.projects.update_config(broken_spec)
    _git(work, "fetch", "origin", "main")
    _git(work, "checkout", "-b", "feat/broken-backup", merged_sha)
    src_sha2 = _commit_file(work, "src/y.py", "Y = 2\n", "feat: land succeeds even if backup fails")
    _git(work, "push", "origin", "HEAD:refs/staging/broken-backup")

    resp2 = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": src_sha2, "skip_ci_reason": "test"}).encode("utf-8"),
        headers={},
    )
    assert resp2.status == 202
    assert pool.run_once(worker_id="w0", run_maintenance=False) is True
    assert app.wait_for_git_backup("demo", timeout=10.0) is True

    op2 = app.ops.get("demo", resp2.body["operation"]["operation_id"])
    assert op2.state == "succeeded"
    st2 = get_git_backup_status(db, app.projects.get("demo").spec)
    assert st2["in_sync"] is False
    assert st2["consecutive_failures"] >= 1
    assert st2["last_error"]


def test_coordinator_tick_periodic_backup_and_backoff(tmp_path: Path) -> None:
    canonical, backup, _work, base_sha = _init_canonical_and_backup_bares(tmp_path)
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(
        _make_project_spec(
            canonical,
            {
                "enabled": True,
                "remote_url": str(backup),
                "push_on_land": False,
                "interval_seconds": 60,
                "retry_backoff_seconds": 60,
            },
        )
    )
    pool = WorkerPool(app)
    pool._maybe_trigger_git_backup(time.monotonic())
    assert app.wait_for_git_backup("demo", timeout=10.0) is True
    assert _git(backup, "rev-parse", "refs/heads/main") == base_sha
    st = get_git_backup_status(db, app.projects.get("demo").spec)
    assert st["in_sync"] is True
    assert st["last_reason"] == "catchup"


def test_api_status_sync_and_cli_project_backup(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    canonical, backup, _work, base_sha = _init_canonical_and_backup_bares(tmp_path)
    db_path = tmp_path / "cli_backup.sqlite3"
    app = ControlPlaneApp(StateDB(db_path), workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(_make_project_spec(canonical))

    # Enable git_backup declaratively via CLI `dcp project update --git-backup-json`
    gb_json = json.dumps({"enabled": True, "remote_url": str(backup), "interval_seconds": 300})
    rc_upd = cli_main(["--db", str(db_path), "project", "update", "--project", "demo", "--git-backup-json", gb_json])
    assert rc_upd == 0
    upd_out = json.loads(capsys.readouterr().out)
    assert upd_out["config"]["git_backup"]["enabled"] is True

    # Status via HTTP API includes git_backup
    status_resp = app.dispatch("GET", "/v1/projects/demo/status", headers={})
    assert status_resp.status == 200
    assert status_resp.body["git_backup"]["enabled"] is True
    assert status_resp.body["git_backup"]["in_sync"] is False

    # Status via CLI `dcp project backup --status`
    rc_st = cli_main(["--db", str(db_path), "project", "backup", "--project", "demo", "--status"])
    assert rc_st == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["git_backup"]["local_head_sha"] == base_sha
    assert st_out["git_backup"]["in_sync"] is False

    # Manual sync via CLI `dcp project backup`
    rc_sync = cli_main(["--db", str(db_path), "project", "backup", "--project", "demo"])
    assert rc_sync == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["result"]["ok"] is True
    assert sync_out["result"]["status"] == "pushed"
    assert sync_out["git_backup"]["in_sync"] is True
    assert _git(backup, "rev-parse", "refs/heads/main") == base_sha
