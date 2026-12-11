"""Tests for hybrid path-leases: zero-friction sibling splits, standalone tests, and Patrol guidance."""

from __future__ import annotations

from pathlib import Path

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.tasks import (
    PathScopePolicy,
    find_paths_outside_owned,
    resolve_path_scope_policy,
)
from dcp.server import ControlPlaneApp, WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit


# ---------------------------------------------------------------------------
# Pure policy unit tests
# ---------------------------------------------------------------------------


def test_sibling_split_same_dir_and_stem_subpackage_boundaries() -> None:
    policy = PathScopePolicy()
    owned = ("src/pkg/core.py",)
    changed = (
        "src/pkg/core.py",
        "src/pkg/core_helper.py",
        "src/pkg/core/__init__.py",
        "src/pkg/core/rules.py",
        "src/pkg/other_dir/escape.py",
        "src/escape.py",
        "root_escape.py",
    )
    added = changed[1:]
    assert find_paths_outside_owned(changed, owned, added_paths=added, policy=policy) == [
        "src/pkg/other_dir/escape.py",
        "src/escape.py",
        "root_escape.py",
    ]


def test_directory_lease_and_root_file_never_allow_upward_or_root_escape() -> None:
    policy = PathScopePolicy()
    # Owning directory "src/pkg" must NOT allow adding sibling under parent "src/"
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "src/escape.py"),
        ("src/pkg",),
        added_paths=("src/pkg/a.py", "src/escape.py"),
        policy=policy,
    ) == ["src/escape.py"]
    # Owning a repo-root file must NOT allow adding other repo-root files
    assert find_paths_outside_owned(
        ("README.md", "EXTRA.md"),
        ("README.md",),
        added_paths=("EXTRA.md",),
        policy=policy,
    ) == ["EXTRA.md"]


def test_new_test_prefixes_and_config_toggles() -> None:
    default_policy = resolve_path_scope_policy({})
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "tests/test_a.py", "tests/unit/test_a_extra.py", "tests_other/test_x.py"),
        ("src/pkg/a.py",),
        added_paths=("tests/test_a.py", "tests/unit/test_a_extra.py", "tests_other/test_x.py"),
        policy=default_policy,
    ) == ["tests_other/test_x.py"]

    custom = resolve_path_scope_policy({
        "tasks": {
            "allow_new_sibling_splits": False,
            "allow_new_test_files": True,
            "new_test_prefixes": ["spec", "frontend/tests"],
        }
    })
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "src/pkg/a_helper.py", "tests/test_a.py", "spec/a_spec.py", "frontend/tests/a.test.ts"),
        ("src/pkg/a.py",),
        added_paths=("src/pkg/a_helper.py", "tests/test_a.py", "spec/a_spec.py", "frontend/tests/a.test.ts"),
        policy=custom,
    ) == ["src/pkg/a_helper.py", "tests/test_a.py"]

    disabled_tests = resolve_path_scope_policy({"tasks": {"allow_new_test_files": False}})
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "tests/test_a.py"),
        ("src/pkg/a.py",),
        added_paths=("tests/test_a.py",),
        policy=disabled_tests,
    ) == ["tests/test_a.py"]


def test_protected_paths_and_active_leases_block_auto_allow_even_without_shared_config() -> None:
    policy = resolve_path_scope_policy({
        "merge": {"migration_prefixes": ["db/migrations"]},
        "goal_catalog": {"repo_relpath": "docs/catalog.json"},
    })
    assert find_paths_outside_owned(
        ("db/migrations/README.md", "db/migrations/0001.sql", "docs/notes.md", "docs/catalog.json"),
        ("db/migrations/README.md", "docs/notes.md"),
        added_paths=("db/migrations/0001.sql", "docs/catalog.json"),
        policy=policy,
    ) == ["db/migrations/0001.sql", "docs/catalog.json"]

    # Exclusive directory or exact-file lease by another task blocks auto-allow; unrelated sibling lease does not
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "src/pkg/a_helper.py", "tests/test_a.py"),
        ("src/pkg/a.py",),
        added_paths=("src/pkg/a_helper.py", "tests/test_a.py"),
        policy=policy,
        other_exclusive_paths=("src/pkg/b.py", "tests/test_b.py"),
    ) == []
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "src/pkg/a_helper.py", "tests/test_a.py"),
        ("src/pkg/a.py",),
        added_paths=("src/pkg/a_helper.py", "tests/test_a.py"),
        policy=policy,
        other_exclusive_paths=("src/pkg", "tests/test_a.py"),
    ) == ["src/pkg/a_helper.py", "tests/test_a.py"]
    # Shared directory reservation allows new file; exact shared filename blocks collision
    assert find_paths_outside_owned(
        ("src/pkg/a.py", "tests/test_a.py", "tests/test_taken.py"),
        ("src/pkg/a.py",),
        added_paths=("tests/test_a.py", "tests/test_taken.py"),
        policy=policy,
        other_shared_paths=("tests", "tests/test_taken.py"),
    ) == ["tests/test_taken.py"]


# ---------------------------------------------------------------------------
# End-to-end dcp land + WorkerPool integration tests
# ---------------------------------------------------------------------------


def _setup_app(tmp_path: Path, bare: Path, *, extra_cfg: dict | None = None) -> ControlPlaneApp:
    spec = _make_project(bare)
    if extra_cfg:
        for k, v in extra_cfg.items():
            spec.config[k] = v
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(spec)
    return app


def _land(app: ControlPlaneApp, claim, head: str, **fields):
    return request(app, "POST", "land", {
        "task_id": claim.task_id, "claim_token": claim.claim_token, "commit_sha": head, **fields,
    })


def test_land_auto_allows_sibling_split_subpackage_and_standalone_test(tmp_path: Path) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    original_body = "\n".join(f"def helper_{i}(x):\n    return x + {i}\n" for i in range(12))
    base = _push_branch_commit(work, base, "main", {"src/pkg/core.py": original_body}, "seed core")
    # Split half of core.py into sibling + stem subpackage + standalone test (high copy similarity!)
    head = _push_branch_commit(
        work,
        base,
        "candidate",
        {
            "src/pkg/core.py": "from .core_helper import helper_0\nfrom .core.rules import RULE\n",
            "src/pkg/core_helper.py": original_body,
            "src/pkg/core/__init__.py": "from .rules import RULE\n",
            "src/pkg/core/rules.py": "RULE = 42\n",
            "tests/test_core_split.py": "def test_ok():\n    assert True\n",
        },
        "split core into sibling, subpackage, and standalone test",
    )
    app = _setup_app(tmp_path, bare)
    app.tasks.add_task("demo", TaskSpec("T-SPLIT", "Split core", owned_paths=("src/pkg/core.py",)))
    claim = app.tasks.claim_task("demo", "T-SPLIT", owner_thread="author", harness="codex")

    resp = _land(app, claim, head, skip_ci_reason="local tests passed")
    assert resp.status == 202, resp.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    assert _git(bare, "show", "main:src/pkg/core/rules.py") == "RULE = 42"
    assert _git(bare, "show", "main:tests/test_core_split.py").startswith("def test_ok")


def test_land_auto_allows_git_mv_into_stem_subpackage(tmp_path: Path) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"src/pkg/big.py": "VALUE = 1\n" * 20}, "seed big")
    _git(work, "checkout", "-b", "candidate", base)
    (work / "src/pkg/big").mkdir(parents=True, exist_ok=True)
    _git(work, "mv", "src/pkg/big.py", "src/pkg/big/__init__.py")
    (work / "src/pkg/big/part.py").write_text("PART = 2\n", encoding="utf-8")
    _git(work, "add", "src/pkg/big/part.py")
    _git(work, "commit", "-m", "convert big.py to package")
    _git(work, "push", "origin", "candidate")
    head = _git(work, "rev-parse", "HEAD")

    app = _setup_app(tmp_path, bare)
    app.tasks.add_task("demo", TaskSpec("T-PKG", "Package big", owned_paths=("src/pkg/big.py",)))
    claim = app.tasks.claim_task("demo", "T-PKG", owner_thread="author", harness="codex")
    resp = _land(app, claim, head, skip_ci_reason="local tests passed")
    assert resp.status == 202, resp.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    assert _git(bare, "show", "main:src/pkg/big/part.py") == "PART = 2"


@pytest.mark.parametrize("case", [
    "modify_existing_sibling",
    "delete_existing_sibling",
    "overwrite_existing_sibling_via_mv",
    "copy_from_unowned_into_sibling",
    "rename_from_unowned_into_sibling",
    "directory_lease_upward_escape",
    "root_file_sibling_escape",
    "protected_migration_blocked",
    "config_disabled_blocks_split_and_test",
])
def test_land_still_rejects_disallowed_out_of_scope_mutations(tmp_path: Path, case: str) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(
        work,
        base,
        "main",
        {
            "src/pkg/core.py": "CORE = 1\n" * 10,
            "src/pkg/existing.py": "EXISTING = 1\n" * 10,
            "outside/secret.py": "SECRET_LINE = 'unique_payload_for_copy_detection'\n" * 10,
            "src/pkg/migrations/README.md": "migrations\n",
            "README.md": "root\n",
        },
        "seed repo",
    )
    _git(work, "checkout", "-b", "candidate", base)
    owned: tuple[str, ...] = ("src/pkg/core.py",)
    extra_cfg: dict | None = None
    expected_outside = "src/pkg/existing.py"

    if case == "modify_existing_sibling":
        (work / "src/pkg/existing.py").write_text("MUTATED = 2\n", encoding="utf-8")
        _git(work, "add", "src/pkg/existing.py")
    elif case == "delete_existing_sibling":
        _git(work, "rm", "src/pkg/existing.py")
    elif case == "overwrite_existing_sibling_via_mv":
        _git(work, "mv", "-f", "src/pkg/core.py", "src/pkg/existing.py")
    elif case == "copy_from_unowned_into_sibling":
        (work / "src/pkg/copied.py").write_bytes((work / "outside/secret.py").read_bytes())
        _git(work, "add", "src/pkg/copied.py")
        expected_outside = "outside/secret.py"
    elif case == "rename_from_unowned_into_sibling":
        _git(work, "mv", "outside/secret.py", "src/pkg/moved.py")
        expected_outside = "outside/secret.py"
    elif case == "directory_lease_upward_escape":
        owned = ("src/pkg",)
        (work / "src/escape.py").write_text("ESCAPE = 1\n", encoding="utf-8")
        _git(work, "add", "src/escape.py")
        expected_outside = "src/escape.py"
    elif case == "root_file_sibling_escape":
        owned = ("README.md",)
        (work / "EXTRA.md").write_text("ROOT\n", encoding="utf-8")
        _git(work, "add", "EXTRA.md")
        expected_outside = "EXTRA.md"
    elif case == "protected_migration_blocked":
        owned = ("src/pkg/migrations/README.md",)
        extra_cfg = {"merge": {"migration_prefixes": ["src/pkg/migrations"], "allow_authorized_skip_ci": True}}
        (work / "src/pkg/migrations/001.sql").write_text("SELECT 1;\n", encoding="utf-8")
        _git(work, "add", "src/pkg/migrations/001.sql")
        expected_outside = "src/pkg/migrations/001.sql"
    elif case == "config_disabled_blocks_split_and_test":
        extra_cfg = {"tasks": {"allow_new_sibling_splits": False, "allow_new_test_files": False}}
        (work / "src/pkg/new_helper.py").write_text("H = 1\n", encoding="utf-8")
        (work / "tests").mkdir(exist_ok=True)
        (work / "tests/test_new.py").write_text("def test_x(): pass\n", encoding="utf-8")
        _git(work, "add", "src/pkg/new_helper.py", "tests/test_new.py")
        expected_outside = "src/pkg/new_helper.py, tests/test_new.py"

    _git(work, "commit", "-m", case)
    _git(work, "push", "origin", "candidate")
    head = _git(work, "rev-parse", "HEAD")

    app = _setup_app(tmp_path, bare, extra_cfg=extra_cfg)
    app.tasks.add_task("demo", TaskSpec("T-NEG", case, owned_paths=owned))
    claim = app.tasks.claim_task("demo", "T-NEG", owner_thread="author", harness="codex")
    resp = _land(app, claim, head, skip_ci_reason="local tests passed")
    assert resp.status == 409, resp.body
    assert expected_outside in resp.body["message"], resp.body
    assert app.ops.list(project_id="demo") == []


def test_land_blocks_auto_allowed_path_overlapping_peer_lease_preflight_and_toctou(tmp_path: Path) -> None:
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"src/pkg/a.py": "A = 1\n", "src/pkg/b.py": "B = 1\n"}, "seed")
    head = _push_branch_commit(
        work,
        base,
        "candidate",
        {"src/pkg/a.py": "A = 2\n", "src/pkg/a_helper.py": "H = 1\n", "tests/test_a.py": "def test_a(): pass\n"},
        "add helper and test",
    )

    # 1. Parallel peer owning a DIFFERENT sibling file does NOT block A's split or new test
    app = _setup_app(tmp_path, bare)
    app.tasks.add_task("demo", TaskSpec("T-A", "Task A", owned_paths=("src/pkg/a.py",)))
    app.tasks.add_task("demo", TaskSpec("T-B", "Task B", owned_paths=("src/pkg/b.py",)))
    app.tasks.add_task("demo", TaskSpec("T-TESTS", "Owns tests dir", owned_paths=("tests",)))
    claim_a = app.tasks.claim_task("demo", "T-A", owner_thread="agent-a", harness="codex")
    app.tasks.claim_task("demo", "T-B", owner_thread="agent-b", harness="codex")

    # Preflight passes while T-TESTS is still unclaimed
    resp = _land(app, claim_a, head, skip_ci_reason="local tests passed")
    assert resp.status == 202, resp.body

    # 2. TOCTOU race: before worker merges, T-TESTS claims exclusive lease on "tests"
    app.tasks.claim_task("demo", "T-TESTS", owner_thread="agent-t", harness="codex")
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", resp.body["operation"]["operation_id"])
    assert op.state == "failed"
    assert "paths outside owned_paths for demo/T-A: tests/test_a.py" in (op.error or "")
    assert _git(bare, "rev-parse", "main") == base

    # 3. Preflight immediately rejects with 409 when T-TESTS already holds "tests"
    resp2 = _land(app, claim_a, head, skip_ci_reason="retry")
    assert resp2.status == 409, resp2.body
    assert "tests/test_a.py" in resp2.body["message"]


# ---------------------------------------------------------------------------
# Patrol rule upgrade tests
# ---------------------------------------------------------------------------
