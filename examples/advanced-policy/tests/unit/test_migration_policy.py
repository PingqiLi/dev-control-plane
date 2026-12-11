"""The two teams may deliver unrelated changes to separate Alembic chains."""
from pathlib import Path

from dcp.core.projects import ProjectSpec
from dcp.plugins import build_generic_plugin


def test_migration_chains_use_separate_locks():
    manifest = Path(__file__).resolve().parents[2] / "project.toml"
    project = ProjectSpec.from_file(manifest)
    merge = build_generic_plugin().merge
    locks = set()
    for team in ("billing", "inventory"):
        migration = f"{team}/migrations/versions/001_initial.py"
        guarded, key = merge.resolve_lock_key(project, target_branch="main", changed_files=(migration,))
        assert guarded
        locks.add(key)
    assert len(locks) == 2
