"""Tests for semantic squash/merge commit title and message synthesis in `dcp land` / `merge_local_cas`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import build_parser, main as cli_main
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.merge import (
    MAX_COMMIT_BODY_CHARS,
    MAX_EXPLICIT_COMMIT_MESSAGE_BYTES,
    MAX_SQUASH_COMMIT_LIST,
    compose_merge_commit_message,
    merge_local_cas,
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


def _init_bare_and_work(tmp_path: Path) -> tuple[Path, Path, str]:
    bare = tmp_path / "canonical.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "Dev Author")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "checkout", "-B", "main")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "chore: initial repo")
    _git(work, "push", "origin", "main")
    base_sha = _git(bare, "rev-parse", "refs/heads/main")
    return bare, work, base_sha


def _commit_file(work: Path, rel: str, content: str, message: str) -> str:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(work, "add", rel)
    _git(work, "commit", "-m", message)
    return _git(work, "rev-parse", "HEAD")


def _read_commit_message(repo: Path, sha: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%B", sha],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_single_commit_squash_preserves_subject_body_and_appends_task_id(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/nav", base_sha)
    src_sha = _commit_file(
        work,
        "src/nav.py",
        "NAV = True\n",
        "feat(ui): default personal deployment to app navigation\n\n"
        "Removes the redundant top operations bar when running in personal mode.",
    )
    _git(work, "push", "origin", "HEAD:refs/staging/feat-nav")

    res = merge_local_cas(
        bare,
        source_commit=src_sha,
        target_branch="main",
        expected_base_sha=base_sha,
        strategy="squash",
        task_id="OPS-121",
        task_title="个人部署模式默认启用应用导航栏",
        intent_id="mi:land:task:OPS-121:nav",
    )
    assert res.merged is True
    full_msg = _read_commit_message(bare, res.new_head_sha)
    lines = full_msg.splitlines()
    assert lines[0] == "feat(ui): default personal deployment to app navigation (OPS-121)"
    assert "Removes the redundant top operations bar when running in personal mode." in full_msg
    assert "Task: OPS-121 — 个人部署模式默认启用应用导航栏" in full_msg
    assert "DCP-Task: OPS-121" in full_msg
    assert f"DCP-Source-Commit: {src_sha}" in full_msg
    assert "DCP-Merge-Intent: mi:land:task:OPS-121:nav" in full_msg
    assert f"Merge {src_sha[:12]} into main" not in full_msg


def test_single_commit_does_not_duplicate_task_id_or_identical_task_title(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/id-present", base_sha)
    src_sha = _commit_file(
        work,
        "src/a.py",
        "A = 1\n",
        "PIPE-129: synthesize semantic merge commit messages",
    )
    _git(work, "push", "origin", "HEAD:refs/staging/id-present")

    res = merge_local_cas(
        bare,
        source_commit=src_sha,
        target_branch="main",
        strategy="squash",
        task_id="PIPE-129",
        task_title="synthesize semantic merge commit messages",
        intent_id="mi-129",
    )
    full_msg = _read_commit_message(bare, res.new_head_sha)
    first_line = full_msg.splitlines()[0]
    assert first_line == "PIPE-129: synthesize semantic merge commit messages"
    assert "(PIPE-129)" not in first_line
    assert "\nTask: " not in full_msg


def test_noise_subject_falls_back_to_task_title(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/wip", base_sha)
    src_sha = _commit_file(work, "src/b.py", "B = 2\n", "wip\n\ndetails kept in body")
    _git(work, "push", "origin", "HEAD:refs/staging/wip")

    res = merge_local_cas(
        bare,
        source_commit=src_sha,
        target_branch="main",
        strategy="squash",
        task_id="CORE-88",
        task_title="修复并发 lease 过期回收竞态",
        intent_id="mi-88",
    )
    full_msg = _read_commit_message(bare, res.new_head_sha)
    assert full_msg.splitlines()[0] == "修复并发 lease 过期回收竞态 (CORE-88)"
    assert "Original commit subject: wip" in full_msg
    assert "details kept in body" in full_msg
    assert "DCP-Task: CORE-88" in full_msg


def test_multi_commit_squash_summarizes_commits_with_task_title_and_without_task(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/multi", base_sha)
    c1 = _commit_file(work, "src/x.py", "X = 1\n", "feat(core): add retry backoff\n\nAdds jittered backoff.")
    c2 = _commit_file(work, "src/x.py", "X = 2\n", "fix: address pre-land review feedback")
    _git(work, "push", "origin", "HEAD:refs/staging/multi")

    # With task_title -> uses task title as subject and lists all commits
    msg_with_task = compose_merge_commit_message(
        bare,
        old_base=base_sha,
        source_commit=c2,
        target_branch="main",
        intent_id="mi-multi-1",
        task_id="PIPE-55",
        task_title="为后台同步增加退避重试机制",
    )
    assert msg_with_task.splitlines()[0] == "为后台同步增加退避重试机制 (PIPE-55)"
    assert "Commits:" in msg_with_task
    assert f"- {c1[:8]} feat(core): add retry backoff" in msg_with_task
    assert "  Adds jittered backoff." in msg_with_task
    assert f"- {c2[:8]} fix: address pre-land review feedback" in msg_with_task

    # Without task -> uses first meaningful commit subject as title
    msg_no_task = compose_merge_commit_message(
        bare,
        old_base=base_sha,
        source_commit=c2,
        target_branch="main",
        intent_id="mi-multi-2",
    )
    assert msg_no_task.splitlines()[0] == "feat(core): add retry backoff"
    assert "Commits:" in msg_no_task
    assert f"- {c2[:8]} fix: address pre-land review feedback" in msg_no_task


def test_multi_commit_list_caps_at_max_and_reports_remaining(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/many", base_sha)
    head = base_sha
    total = MAX_SQUASH_COMMIT_LIST + 3
    for i in range(total):
        head = _commit_file(work, "src/counter.txt", f"{i}\n", f"chore: step {i}")
    _git(work, "push", "origin", "HEAD:refs/staging/many")

    msg = compose_merge_commit_message(
        bare,
        old_base=base_sha,
        source_commit=head,
        target_branch="main",
        intent_id="mi-many",
    )
    assert msg.splitlines()[0] == "chore: step 3"
    assert "- ... (3 earlier commit(s) omitted)" in msg
    assert f"chore: step {total - 1}" in msg


def test_explicit_commit_message_supports_leading_dash_and_dedupes_trailers(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/explicit", base_sha)
    src_sha = _commit_file(work, "src/e.py", "E = 1\n", "wip")
    _git(work, "push", "origin", "HEAD:refs/staging/explicit")

    res = merge_local_cas(
        bare,
        source_commit=src_sha,
        target_branch="main",
        strategy="merge",
        commit_message="-m custom semantic title\n\nExplicit body explanation.\n\nSigned-off-by: Dev <dev@example.com>",
        task_id="CLI-9",
        intent_id="mi-explicit-9",
    )
    assert res.merged is True
    full_msg = _read_commit_message(bare, res.new_head_sha)
    assert full_msg.splitlines()[0] == "-m custom semantic title"
    assert "Explicit body explanation." in full_msg
    # Appended cleanly to existing trailer paragraph without double blank line
    assert "Signed-off-by: Dev <dev@example.com>\nDCP-Task: CLI-9\n" in full_msg
    assert f"DCP-Source-Commit: {src_sha}" in full_msg
    assert "DCP-Merge-Intent: mi-explicit-9" in full_msg


def test_large_commit_body_is_safely_truncated_and_written_via_stdin(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    _git(work, "checkout", "-b", "feat/huge", base_sha)
    huge_body = "detail line\n" * (MAX_COMMIT_BODY_CHARS // 4)
    src_sha = _commit_file(work, "src/huge.py", "H = 1\n", f"feat: huge body test\n\n{huge_body}")
    _git(work, "push", "origin", "HEAD:refs/staging/huge")

    res = merge_local_cas(
        bare,
        source_commit=src_sha,
        target_branch="main",
        strategy="squash",
        intent_id="mi-huge",
    )
    assert res.merged is True
    full_msg = _read_commit_message(bare, res.new_head_sha)
    assert full_msg.splitlines()[0] == "feat: huge body test"
    assert "... (truncated)" in full_msg
    assert "DCP-Merge-Intent: mi-huge" in full_msg


def _setup_app_and_project(tmp_path: Path, bare: Path) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local/demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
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
                    "repo_path": str(bare),
                    "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}],
                },
            },
        )
    )
    return app


def test_end_to_end_land_uses_semantic_commit_subject_in_git_and_taskboard(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    app = _setup_app_and_project(tmp_path, bare)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PIPE-1",
            title="实现语义化合入提交消息",
            owned_paths=("src/feature.py",),
            priority=20,
        ),
    )
    claimed = app.tasks.claim_task("demo", "PIPE-1", owner_thread="tester", harness="codex")
    claim_token = claimed.claim_token

    _git(work, "checkout", "-b", "feat/e2e", base_sha)
    src_sha = _commit_file(
        work,
        "src/feature.py",
        "VALUE = 42\n",
        "feat(merge): synthesize semantic squash commit messages\n\n"
        "Reads source commits and linked task titles instead of hardcoded merge text.",
    )
    _git(work, "push", "origin", "HEAD:refs/staging/e2e")

    # Reject non-string / oversized commit_message at API boundary
    bad_type = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": src_sha, "commit_message": 12345}).encode("utf-8"),
        headers={},
    )
    assert bad_type.status == 400
    bad_size = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps({"commit_sha": src_sha, "commit_message": "x" * (MAX_EXPLICIT_COMMIT_MESSAGE_BYTES + 10)}).encode("utf-8"),
        headers={},
    )
    assert bad_size.status == 400

    # Normal land without explicit commit_message
    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": src_sha,
                "task_id": "PIPE-1",
                "claim_token": claim_token,
                "skip_ci_reason": "unit test",
            }
        ).encode("utf-8"),
        headers={},
    )
    assert resp.status == 202, resp.body
    pool = WorkerPool(app)
    assert pool.run_once(worker_id="w0", run_maintenance=False) is True

    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    merged_sha = op.result["merge"]["new_head_sha"]

    full_msg = _read_commit_message(bare, merged_sha)
    assert full_msg.splitlines()[0] == "feat(merge): synthesize semantic squash commit messages (PIPE-1)"
    assert "Task: PIPE-1 — 实现语义化合入提交消息" in full_msg
    assert "DCP-Task: PIPE-1" in full_msg

    # TaskBoard recent_commits carries the semantic subject too
    task = app.tasks.get("demo", "PIPE-1")
    assert task.state == "done"
    recent = task.context.get("recent_commits") or []
    assert recent
    assert recent[0]["subject"] == "feat(merge): synthesize semantic squash commit messages (PIPE-1)"


def test_cli_land_and_deliver_commit_message_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    parser = build_parser()
    ns_land = parser.parse_args(
        ["land", "--project", "demo", "--commit", "a" * 40, "-m", "feat: custom land title"]
    )
    assert ns_land.commit_message == "feat: custom land title"

    ns_del = parser.parse_args(
        ["deliver", "--project", "demo", "--aggregate", "task:T-1", "--commit", "a" * 40, "--commit-message", "fix: custom"]
    )
    assert ns_del.commit_message == "fix: custom"

    # End-to-end local CLI land with -m
    bare, work, base_sha = _init_bare_and_work(tmp_path)
    db_path = tmp_path / "cli.sqlite3"
    app = _setup_app_and_project(tmp_path, bare)
    # Use a fresh DB path for CLI local mode
    app_cli = ControlPlaneApp(StateDB(db_path), workspaces=WorkspaceManager(tmp_path / "ws2"))
    app_cli.projects.register(app.projects.get("demo").spec)

    _git(work, "checkout", "-b", "feat/cli", base_sha)
    src_sha = _commit_file(work, "src/cli_flag.py", "OK = True\n", "wip")
    _git(work, "push", "origin", "HEAD:refs/staging/cli")
    monkeypatch.chdir(work)

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "land",
            "--project",
            "demo",
            "--commit",
            src_sha,
            "--no-preflight",
            "--skip-ci-reason",
            "cli test",
            "--local-checks-json",
            '[{"command":"pytest -q","result":"passed","log_ref":"logs/unit.txt"}]',
            "-m",
            "feat(cli): explicit commit message override\n\nChosen explicitly via -m.",
        ]
    )
    assert rc == 0
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert out["operation"]["payload"]["skip_ci_attestation"]["local_checks"] == [
        {"command": "pytest -q", "result": "passed", "log_ref": "logs/unit.txt", "commit_sha": src_sha},
    ]
    assert out["operation"]["payload"]["commit_message"] == (
        "feat(cli): explicit commit message override\n\nChosen explicitly via -m."
    )

    pool = WorkerPool(app_cli)
    assert pool.run_once(worker_id="w0", run_maintenance=False) is True
    merged_sha = _git(bare, "rev-parse", "refs/heads/main")
    full_msg = _read_commit_message(bare, merged_sha)
    assert full_msg.splitlines()[0] == "feat(cli): explicit commit message override"
    assert "Chosen explicitly via -m." in full_msg
