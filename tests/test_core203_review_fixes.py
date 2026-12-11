"""Regression tests for CORE-203 adversarial review findings."""
from __future__ import annotations

from pathlib import Path

from dcp.cli.onboarding import _requires_pytest
from dcp.cli.workspace_guard import evaluate_session_start
from dcp.core.backup import backup, restore
from dcp.core.cas import ContentStore
from dcp.core.db import StateDB
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.core.tasks import TaskBoard, TaskSpec


def test_requires_pytest_tolerates_malformed_pyproject_and_broken_test_symlink(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.pytest\ninvalid = !!!", encoding="utf-8")
    broken = tmp_path / "test_broken.py"
    broken.symlink_to(tmp_path / "does_not_exist.py")
    assert _requires_pytest(tmp_path) is False


def test_restore_force_creates_legacy_imported_marker_preventing_spurious_legacy_scan(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    db = StateDB(src_dir / "state.sqlite3")
    ProjectRegistry(db).register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"verify": {"mode": "local_sandbox", "commands": [{"name": "t", "cmd": ["true"]}]}},
        )
    )
    TaskBoard(db).add_task("demo", TaskSpec(task_id="T-1", title="Big", description="x" * 10_000))

    backup_dir = tmp_path / "backup"
    backup(db, backup_dir)
    db.close()

    target_dir = tmp_path / "target"
    target_dir.mkdir()
    (target_dir / "cas").mkdir()
    restore(backup_dir, target_dir, force=True)

    restored_cas = ContentStore.database_root(target_dir / "state.sqlite3")
    assert (restored_cas / ".legacy-imported").is_file()


def test_evaluate_session_start_skips_ambiguous_candidate_without_dropping_other_roots(tmp_path: Path, monkeypatch) -> None:
    ambiguous = tmp_path / "ambig"
    healthy = tmp_path / "healthy"
    ambiguous.mkdir()
    healthy.mkdir()

    seen: list[Path] = []

    def fake_find(cand: Path, _guards: set[str]) -> Path:
        return cand

    def fake_match(root: Path, _projects: dict) -> tuple[str, dict] | None:
        seen.append(root)
        if root == ambiguous:
            raise ValueError("ambiguous mirror project: p1, p2")
        return ("healthy", {"project_id": "healthy", "repo_path": str(healthy)})

    monkeypatch.setattr(
        "dcp.cli.workspace_guard.load_mirrors_registry",
        lambda _path: {"healthy": {"project_id": "healthy", "repo_path": str(healthy)}},
    )
    monkeypatch.setattr("dcp.cli.workspace_guard.find_workspace_root", fake_find)
    monkeypatch.setattr("dcp.cli.workspace_guard._match_workspace_to_project", fake_match)
    monkeypatch.setattr("dcp.cli.workspace_guard._canonical_snapshot", lambda _entry: None)

    out = evaluate_session_start({"workspacePaths": [str(ambiguous), str(healthy)]})
    assert out == {}
    assert seen == [ambiguous, healthy]
