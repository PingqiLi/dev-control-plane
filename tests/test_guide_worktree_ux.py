"""Tests for `dcp guide` worktree-first claim recommendation and real worktree claim flow."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from dcp.cli.main import build_parser, main as cli_main
from dcp.cli.workspace_guard import read_local_claim_state, register_local_mirror
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from test_docs_as_caller import argv, examples


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_bare_and_mirror(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "canonical.git"
    mirror = tmp_path / "mirror"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(mirror)], check=True, capture_output=True)
    _git(mirror, "config", "user.name", "DCP Test")
    _git(mirror, "config", "user.email", "test@example.com")
    (mirror / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(mirror, "add", "README.md")
    _git(mirror, "commit", "-m", "initial")
    _git(mirror, "push", "-u", "origin", "main")
    return bare, mirror


@pytest.mark.parametrize("provider", ["local", "github"])
def test_guide_exposes_claim_worktree_and_updates_full_and_compact_markdown(tmp_path: Path, provider: str) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / f"{provider}.db"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider=provider,
            host="localhost",
            repository_id="local:demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    full = app.dispatch("GET", "/v1/projects/demo/guide").body
    compact = app.dispatch("GET", "/v1/projects/demo/guide", query={"compact": "true"}).body
    parser = build_parser()

    expected_legacy_claim = "dcp task claim --project demo --id <TASK_ID> --harness <HARNESS> --author-model <model>"
    expected_worktree_claim = (
        "dcp task claim --project demo --id <TASK_ID> --harness <HARNESS> --worktree --author-model <model>"
    )

    for guide in (full, compact):
        cmds = guide["commands"]
        # Harness-neutral non-worktree claim command for backward-compatible callers
        assert cmds["claim"] == expected_legacy_claim
        assert "--harness codex" not in cmds["claim"]
        # New harness-neutral worktree claim command
        assert cmds["claim_worktree"] == expected_worktree_claim
        assert "--harness <HARNESS> --worktree" in cmds["claim_worktree"]
        assert "--harness codex" not in cmds["claim_worktree"]

        md = guide["markdown"]
        assert expected_worktree_claim in md
        assert expected_legacy_claim not in md
        assert "worktree_path" in md
        assert "`cd`" in md

        for cmd in (*cmds.values(), *examples(md)):
            parser.parse_args(argv(cmd))

    # Full Markdown's Standard Commands section explicitly uses claim_worktree
    std_section = full["markdown"].split("## Standard Commands", 1)[1].split("```", 2)[1]
    assert expected_worktree_claim in std_section
    assert expected_legacy_claim not in std_section

    # Compact Markdown's bash block explicitly uses claim_worktree (not legacy claim)
    compact_bash = compact["markdown"].split("```bash", 1)[1].split("```", 1)[0]
    assert expected_worktree_claim in compact_bash
    assert expected_legacy_claim not in compact_bash

    # Escalate and block commands in guide are harness-neutral and require the owner binding
    assert "--harness codex" not in full["commands"]["escalate"]
    assert "--harness <HARNESS>" in full["commands"]["escalate"]
    for action in ("escalate", "block"):
        assert parser.parse_args(argv(full["commands"][action])).bound
    assert "CLAUDE_CODE_SESSION_ID" in full["markdown"]
    assert "DCP_THREAD_ID" in full["markdown"]
    assert "human --worktree" in full["markdown"]
    assert ("refs/staging/<TASK_ID>" in full["markdown"]) == (provider == "local")


def test_cli_help_grouping_and_session_start_claim_worktree_guidance() -> None:
    from dcp.cli.guard_session import build_session_start_message

    help_text = build_parser().format_help()
    help_flat = " ".join(help_text.split())
    for snippet in (
        "Command groups (start with `dcp guide`",
        "Daily agent workflow",
        "Subagents & A2A coord",
        "prefer 'land' for tasks",
        "prefer 'agent' for subagents",
    ):
        assert snippet in help_flat

    msg = build_session_start_message(
        [
            {
                "project_id": "demo",
                "canonical_ref": "origin/main",
                "mirror_repo_path": "/tmp/demo-mirror",
                "root": "/tmp/demo-stale",
                "missing_files": [],
                "stale_files": ["AGENTS.md"],
                "broken_git": False,
                "behind_count": 25,
                "behind_warn_commits": 10,
                "ws_head": "1234567890abcdef",
            }
        ],
        {"demo": ("fedcba0987654321", {"AGENTS.md": (b"# latest\n", "sha")})},
    )
    assert msg is not None
    assert "dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree" in msg
    assert "dcp worktree create <name>" in msg


def test_guide_claim_worktree_executes_and_binds_real_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, mirror = _init_bare_and_mirror(tmp_path)
    registry = tmp_path / "local_mirrors.json"
    register_local_mirror("demo", mirror, registry_path=registry)

    db = tmp_path / "tasks.db"
    app = ControlPlaneApp(StateDB(db))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local:demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Worktree guided task", owned_paths=("README.md",)))

    guide = app.dispatch("GET", "/v1/projects/demo/guide").body
    claim_wt_cmd = guide["commands"]["claim_worktree"]
    wt_root = tmp_path / "worktrees"

    monkeypatch.chdir(mirror)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    monkeypatch.delenv("DCP_CONFIG", raising=False)

    cli_args = [
        "--db",
        str(db),
        *argv(claim_wt_cmd, TASK_ID="T-1", HARNESS="human", model="test-model"),
        "--owner",
        "guide-tester",
        "--worktree-dir",
        str(wt_root),
        "--mirrors-file",
        str(registry),
    ]
    assert cli_main(cli_args) == 0
    receipt = json.loads(capsys.readouterr().out)

    assert receipt["claim_bound"] is True
    wt_path = Path(receipt["worktree_path"])
    assert wt_path.is_dir()
    assert (wt_path / ".git").exists()
    assert str(wt_path) in receipt["cd_command"]
    assert receipt["context"]["task_id"] == "T-1"

    pointer = read_local_claim_state(wt_path)
    assert pointer is not None
    assert pointer["project_id"] == "demo"
    assert pointer["task_id"] == "T-1"
    assert pointer["claim_token"] == app.tasks.get("demo", "T-1").claim_token
    assert pointer["claim_token"] not in json.dumps(receipt)
    # Primary mirror checkout remains unbound
    assert read_local_claim_state(mirror) is None
    block_args = ["--db", str(db), *argv(guide["commands"]["block"])]
    assert cli_main(block_args) != 0
    assert "no matching local claim" in capsys.readouterr().err
    assert app.tasks.get("demo", "T-1").state == "claimed"
    monkeypatch.chdir(wt_path)
    assert cli_main(block_args) == 0
    blocked = capsys.readouterr()
    assert pointer["claim_token"] not in blocked.out + blocked.err
    assert app.tasks.get("demo", "T-1").state == "blocked"
