"""Regression checks for ranked selection and coverage-guided narrowing."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core import ProjectSpec, StateDB
from dcp.core.errors import ValidationError
from dcp.core.test_failures import active_failure_boost, load_open_failure_files
from dcp.core.verify_policy import validate_verify
from dcp.executors import WorkspaceManager
from dcp.pipeline import VerificationService
from dcp.plugins.python_coverage_index import (
    load_coverage_index,
    load_recently_changed_tests,
    select_tests_from_coverage_index,
)
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.python_test_inputs import merge_tiered_targets

SRC = "src/pkg/calc.py"
SECOND = "src/pkg/other.py"
A = "tests/unit/test_a.py"
B = "tests/unit/test_b.py"
C = "tests/unit/test_c.py"
D = "tests/unit/test_d.py"
RECENT = "tests/unit/test_recent.py"
ADDED = "tests/unit/test_added.py"
HOP = "tests/unit/test_hop.py"
MIRROR = "tests/unit/pkg/test_calc.py"
OLD = """LIMIT = 10
def foo():
    return 1
def uncovered():
    return 2
class Box:
    size = 3
    @staticmethod
    async def bar():
        return 4
"""
NEW = OLD.replace("return 1", "return 11")


@pytest.mark.parametrize("tier", range(6))
def test_rank_each_heuristic_tier(tier):
    tiers = [[] for _ in range(6)]
    tiers[tier] = [B, A, C, A, D]
    args = ([], [], *tiers, 3, "unit")
    assert merge_tiered_targets(*args).selected == (A, B, C)
    result = merge_tiered_targets(*args, hit_counts={A: 1, B: 1, C: 1, D: 2}, failure_boost={C})
    assert result.selected == (D, C, A)
    assert result.heuristic_truncated == 1


def test_mandatory_targets_are_uncapped_and_keep_tier_and_path_order():
    result = merge_tiered_targets(
        [D, B, D], [B, C, A], [RECENT], [], [], [], [], [], 1, "unit",
        hit_counts={D: 99, C: 99, RECENT: 100}, failure_boost={C, D},
    )
    assert result.mandatory == result.selected == (B, D, A, C)


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _snapshot(repo, files, parent=None):
    for name, body in files.items():
        path = repo / name
        if body is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    parents = ["-p", parent] if parent else []
    return _git(repo, "commit-tree", _git(repo, "write-tree"), *parents, "-m", "snapshot")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    return root


def _base(repo, src=SRC, old=OLD):
    module = src.removeprefix("src/").removesuffix(".py").replace("/", ".").removesuffix(".__init__")
    direct = f"import {module}\n"
    base = _snapshot(repo, {
        src: old, SECOND: "def other(): return 1\n", "src/pkg/helper.py": direct,
        A: direct, B: direct + "import pkg.other\n", C: "", D: "", RECENT: direct,
        HOP: "import pkg.helper\n", MIRROR: "", "tests/integration/test_calc.py": "",
    })
    entry = {
        "blob_sha": _git(repo, "rev-parse", f"{base}:{src}"),
        "functions": {"foo": [C, "missing.py"], "Box": [D], "Box.bar": [B]},
    }
    return base, {"version": 1, "indexed_commit_sha": base, "files": {src: entry}}


def _spec(repo, **cfg):
    return ProjectSpec(
        project_id="p", provider="local", host="local", repository_id="1", repository_slug="org/repo",
        default_branch="main", adapter="generic.v1", config={"verify": {"repo_path": str(repo), **cfg}},
    )


def _run(repo, sha, changed=(SRC,), *, index=None, boost=None, **cfg):
    if index is not None:
        path = repo.parent / "index.json"
        path.write_text(json.dumps(index))
        cfg["coverage_index_path"] = str(path)
    return PythonMonorepoVerifyProvider().build_run_spec(
        _spec(repo, **cfg), aggregate_key="pr:1", commit_sha=sha, changed_files=changed, failure_boost=boost,
    )


def _targets(run):
    return {p for command in run.commands for p in command.argv if p.endswith(".py")}


def test_distinct_source_hit_count_precedes_failure_boost(repo):
    base, _ = _base(repo)
    run = _run(repo, base, (SRC, SECOND, SRC), max_targeted_unit_tests=1, boost={A})
    assert _targets(run) == {B}
    assert _targets(_run(repo, base, max_targeted_unit_tests=1, boost={RECENT})) == {RECENT}


def test_failure_history_scoped_to_service_call_and_project(repo, tmp_path):
    conn = sqlite3.connect(":memory:")
    assert load_open_failure_files(conn, "p") == frozenset()
    conn.close()
    db = StateDB(tmp_path / "state.db")
    with db.write() as conn:
        conn.executemany(
            """INSERT INTO test_failure_cases (
                case_id, project_id, nodeid, status, last_seen_at, error_fingerprint, phase,
                exc_type, message, traceback_excerpt, first_seen_at, first_run_id, first_commit_sha,
                last_run_id, last_commit_sha
            ) VALUES (?, ?, ?, ?, ?, 'err', 'call', '', '', '', 1, 'r', 's', 'r', 's')""",
            [
                ("1", "p", B + "::Test::case", "open", 1),
                ("2", "p", RECENT + "::case", "open", 2),
                ("3", "p", A + "::case", "resolved", 3),
                ("4", "q", A + "::case", "open", 4),
            ],
        )
        assert load_open_failure_files(conn, "p", limit=1) == {RECENT}
    base, _ = _base(repo)
    service = VerificationService(db, WorkspaceManager(tmp_path / "ws"))
    spec = _spec(repo, max_targeted_unit_tests=1)
    kwargs = dict(aggregate_key="pr:1", commit_sha=base, changed_files=(SRC,))

    def wrapper(spec, **opts):
        assert active_failure_boost.get() == {B, RECENT}
        assert "failure_boost" not in opts
        if opts["mode"] == "full":
            raise RuntimeError("provider error")
        return PythonMonorepoVerifyProvider().build_run_spec(spec, **opts)

    plugin = SimpleNamespace(verify=SimpleNamespace(build_run_spec=wrapper))
    outer = frozenset({A})
    token = active_failure_boost.set(outer)
    try:
        assert _targets(service.build_run_spec(spec, plugin, **kwargs)) == {B}
        assert active_failure_boost.get() == outer
        with pytest.raises(RuntimeError, match="provider error"):
            service.build_run_spec(spec, plugin, mode="full", **kwargs)
        assert active_failure_boost.get() == outer
    finally:
        active_failure_boost.reset(token)
        db.close()


@pytest.mark.parametrize("new,expected", [
    (NEW, {C}),
    (OLD.replace("return 4", "return 5"), {B}),
    (OLD.replace("@staticmethod", "@classmethod"), {B}),
    (OLD.replace("size = 3", "size = 5"), {D}),
    (NEW.replace("return 4", "return 5"), {C, B}),
])
def test_covered_edit_keeps_only_coverage_and_recent_direct_tests(repo, new, expected):
    base, index = _base(repo)
    head = _snapshot(repo, {
        SRC: new, ADDED: "from pkg.calc import foo\n", RECENT: "import pkg.calc as calc\n", D: "# unrelated\n",
    }, base)
    run = _run(repo, head, index=index)
    assert _targets(run) == expected | {ADDED, RECENT}
    assert "coverage_index_used:1/1" in run.reasons


def test_mandatory_and_schema_tiers_survive_narrowing(repo):
    base, index = _base(repo)
    head = _snapshot(repo, {SRC: NEW, D: "# changed\n"}, base)
    run = _run(
        repo, head, (SRC, D), index=index, ownership_map={SRC: [A]},
        schema_trigger_paths=[SRC], schema_unit_tests=[B],
    )
    assert _targets(run) == {A, B, C, D}
    assert "coverage_index_used:1/1" in run.reasons
    capped = _run(repo, head, (SRC, D), index=index, ownership_map={SRC: [A]}, max_targeted_unit_tests=1)
    assert _targets(capped) == {A, D}


def test_integration_only_coverage_skips_unit_subsystem_fallback(repo):
    integration = "tests/integration/test_calc.py"
    base, index = _base(repo)
    head = _snapshot(repo, {SRC: NEW}, base)
    index["files"][SRC]["functions"]["foo"] = [integration]
    assert _targets(_run(repo, head, index=index)) == {integration}


def test_mixed_static_and_indexed_sources_rank_together(repo):
    base, index = _base(repo)
    head = _snapshot(repo, {SRC: NEW, SECOND: "def other(): return 2\n"}, base)
    index["files"][SRC]["functions"]["foo"] = [A, B]
    run = _run(repo, head, (SRC, SECOND), index=index, max_targeted_unit_tests=1, boost={A})
    assert _targets(run) == {B}
    assert "coverage_index_used:1/2" in run.reasons


@pytest.mark.parametrize("src,old,new", [
    ("src/pkg/__init__.py", OLD, NEW),
    ("src/pkg/models.py", OLD, NEW),
    ("src/pkg/models_extra.py", OLD, NEW),
    ("src/pkg/item_models.py", OLD, NEW),
    (SRC, OLD, NEW.replace("return 11", "__tablename__ = 't'")),
    (SRC, OLD.replace("return 1", "return globals()"), NEW),
    (SRC, OLD, NEW.replace("return 11", "return locals()")),
    (SRC, OLD, NEW.replace("return 11", "exec('pass')")),
    (SRC, OLD, NEW.replace("return 11", "return eval('2')")),
    (SRC, OLD + "def __getattr__(name): pass\n", NEW + "def __getattr__(name): pass\n"),
    (SRC, OLD, NEW.replace("LIMIT = 10", "LIMIT = 11")),
    (SRC, OLD, NEW.replace("LIMIT = 10\n", "")),
    (SRC, OLD, NEW + "def added(): pass\n"),
    (SRC, OLD, NEW + "    def added(self): pass\n"),
    (SRC, OLD, NEW.replace("return 2", "return 3")),
    (SRC, OLD, NEW + "invalid python\n"),
    (SRC, OLD + "invalid python\n", NEW),
    (SRC, OLD, OLD),
    (SRC, OLD, None),
])
def test_unsafe_edit_uses_static_selection(repo, src, old, new):
    base, index = _base(repo, src, old)
    head = _snapshot(repo, {src: new}, base)
    run = _run(repo, head, (src,), index=index)
    assert {A, B, RECENT} <= _targets(run)
    assert C not in _targets(run)
    assert not any(r.startswith("coverage_index_used") for r in run.reasons)


def test_missing_stale_or_invalid_index_preserves_static_selection(repo):
    base, index = _base(repo)
    head = _snapshot(repo, {SRC: NEW}, base)
    unrelated = _snapshot(repo, {SRC: OLD, "branch.txt": "unrelated"})
    assert load_recently_changed_tests(repo, unrelated, head, {A}) is None
    static = _run(repo, head)
    assert _targets(static) == {A, B, RECENT, HOP, MIRROR}
    missing = _run(repo, head, coverage_index_path=str(repo.parent / "missing"))
    assert _targets(missing) == _targets(static)
    entry = index["files"][SRC]
    for bad in (
        dict(index, version=2), dict(index, files={}), dict(index, indexed_commit_sha=unrelated),
        dict(index, files={SRC: dict(entry, blob_sha="f" * 40)}),
        dict(index, files={SRC: dict(entry, blob_sha=_git(repo, "rev-parse", f"{base}:{SECOND}"))}),
        dict(index, files={SRC: dict(entry, functions={"foo": ["missing.py"]})}),
    ):
        run = _run(repo, head, index=bad)
        assert _targets(run) == _targets(static)
        assert run.reasons == static.reasons


def test_line_coverage_is_only_valid_for_old_blob(repo):
    base, index = _base(repo)
    entry = index["files"][SRC]
    entry["lines"] = {"3": [A], "5": [B]}
    head = _snapshot(repo, {SRC: NEW.replace("return 2", "return 22")}, base)
    assert select_tests_from_coverage_index(repo, head, SRC, index, known_tests={A, B, C}) is None
    head = _snapshot(repo, {SRC: NEW}, base)
    assert select_tests_from_coverage_index(repo, head, SRC, index, known_tests={A, B, C}) == ({A, C}, True)


def test_old_line_can_supply_coverage_for_a_deletion(repo):
    old = OLD.replace("return 2", "value = 1\n    return 2")
    base, index = _base(repo, old=old)
    head = _snapshot(repo, {SRC: OLD}, base)
    index["files"][SRC]["lines"] = {"5": [A]}
    assert _targets(_run(repo, head, index=index)) == {A}


def test_new_file_cannot_borrow_another_blob(repo):
    base, index = _base(repo)
    new_path = "src/pkg/new.py"
    head = _snapshot(repo, {new_path: NEW}, base)
    index["files"][new_path] = index["files"][SRC]
    assert select_tests_from_coverage_index(repo, head, new_path, index, known_tests={C}) is None


def test_index_input_validation(tmp_path):
    validate_verify({"coverage_index_path": None}, generic=False)
    for bad in ("", "  ", 3, []):
        with pytest.raises(ValidationError, match="coverage_index_path"):
            validate_verify({"coverage_index_path": bad}, generic=False)
    path = tmp_path / "coverage.json"
    assert load_coverage_index(None) is None
    assert load_coverage_index(str(tmp_path)) is None
    for content in ("{", "null", "[]", '{"version":1}', '{"version":1,"files":[]}'):
        path.write_text(content)
        assert load_coverage_index(str(path)) is None
