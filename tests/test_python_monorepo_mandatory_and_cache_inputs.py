"""Regression tests for PIPE-334: mandatory target protection & AST test helper cache inputs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from dcp.core import ProjectSpec, StateDB
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins.python_monorepo import (
    DEFAULT_MONOREPO_PRESET,
    PythonMonorepoVerifyProvider,
    _discover_targets_from_repo,
    _inspect_workspace,
    classify_monorepo_changes,
)
from dcp.plugins.python_test_inputs import collect_test_cache_inputs, merge_tiered_targets
from dcp.server import ControlPlaneApp


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "DCP CI")


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_spec(repo: Path, verify: dict | None = None) -> ProjectSpec:
    return ProjectSpec(
        project_id="demo-mono",
        provider="local",
        host="localhost",
        repository_id="demo-mono",
        repository_slug="org/demo-mono",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "strategy": "python_monorepo",
                "executor": "local_sandbox",
                "repo_path": str(repo),
                **(verify or {}),
            }
        },
    )


def _extract_selected_tests(argv: tuple[str, ...]) -> set[str]:
    return {arg for arg in argv if arg.endswith(".py")}


def test_ownership_map_mandatory_integration_test_never_truncated_by_20_edited_tests(tmp_path: Path) -> None:
    """Mixed truncation counterexample: 20 edited integration tests must NEVER evict ownership_map target."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    files: dict[str, str] = {
        "pyproject.toml": '[project]\nname = "demo-mono"\n',
        "pkg/__init__.py": "",
        "pkg/binding.py": "def bind() -> int:\n    return 1\n",
        "pkg/runner.py": "def run() -> int:\n    return 2\n",
        "tests/integration/test_binding.py": "def test_binding():\n    assert True\n",
        "tests/integration/test_runner_heuristic_1.py": "from runner import run\ndef test_r1(): assert run() == 2\n",
        "tests/integration/test_runner_heuristic_2.py": "from runner import run\ndef test_r2(): assert run() == 2\n",
    }
    edited_unrelated: list[str] = []
    for idx in range(20):
        rel = f"tests/integration/test_unrelated_{idx:02d}.py"
        files[rel] = f"def test_u_{idx:02d}():\n    assert True\n"
        edited_unrelated.append(rel)

    sha = _commit_files(repo, files, "seed binding + runner + 20 integration tests")
    spec = _make_spec(
        repo,
        {
            "legacy_src_roots": ["pkg"],
            "ownership_map": {
                "pkg/binding.py": ["tests/integration/test_binding.py"],
            },
            # Default cap is 20; keep explicit default to match 60/20 contract.
            "max_targeted_integration_tests": 20,
        },
    )
    prov = PythonMonorepoVerifyProvider()
    rs = prov.build_run_spec(
        spec,
        aggregate_key="pr:mixed-cap",
        commit_sha=sha,
        changed_files=("pkg/binding.py", "pkg/runner.py", *edited_unrelated),
        mode="targeted",
    )

    integ = next(c for c in rs.commands if c.name == "integration")
    selected = _extract_selected_tests(integ.argv)

    # 1. ownership_map contract test is 100% preserved even with 20 edited integration tests.
    assert "tests/integration/test_binding.py" in selected
    # 2. All 20 directly edited integration tests are preserved (21 mandatory total).
    assert set(edited_unrelated) <= selected
    assert len(selected) == 21
    # 3. Heuristic reverse-importers of pkg/runner.py are truncated when remaining budget is 0.
    assert "tests/integration/test_runner_heuristic_1.py" not in selected
    assert "tests/integration/test_runner_heuristic_2.py" not in selected
    # 4. Diagnostics clearly distinguish mandatory/ownership counts vs heuristic truncation.
    assert any("targeted_integration_tiers:mandatory=21,t0=20,ownership=1," in r for r in rs.reasons)
    assert "targeted_integration_capped:21/23" in rs.reasons
    assert "targeted_integration_heuristic_truncated:2" in rs.reasons
    assert "targeted_integration_direct_truncated:2" in rs.reasons


def test_mandatory_selection_is_monotonic_under_union_of_changes(tmp_path: Path) -> None:
    """Verify mandatory(A ∪ B) ⊇ mandatory(A) ∪ mandatory(B) and 100% survival in final RunSpec."""
    repo = tmp_path / "repo-mono"
    _init_git_repo(repo)

    files: dict[str, str] = {
        "pyproject.toml": '[project]\nname = "demo-mono"\n',
        "src/pkg/__init__.py": "",
        "src/pkg/binding.py": "def bind(): return 1\n",
        "src/pkg/engine.py": "def eng(): return 2\n",
        "tests/unit/test_binding_unit.py": "def test_bu(): assert True\n",
        "tests/unit/test_u_edit_1.py": "def test_u1(): assert True\n",
        "tests/unit/test_u_edit_2.py": "def test_u2(): assert True\n",
        "tests/unit/test_engine_heuristic.py": "from pkg.engine import eng\ndef test_eh(): assert eng() == 2\n",
        "tests/integration/test_binding_pg.py": "def test_bp(): assert True\n",
        "tests/integration/test_engine_pg.py": "def test_ep(): assert True\n",
    }
    extra_integs: list[str] = []
    for idx in range(5):
        rel = f"tests/integration/test_other_pg_{idx}.py"
        files[rel] = f"def test_op_{idx}(): assert True\n"
        extra_integs.append(rel)
    sha = _commit_files(repo, files, "seed monotonicity repo")

    omap = {
        "src/pkg/binding.py": ["tests/unit/test_binding_unit.py", "tests/integration/test_binding_pg.py"],
        "src/pkg/engine.py": ["tests/integration/test_engine_pg.py"],
    }
    verify_cfg = {
        "ownership_map": omap,
        "max_targeted_unit_tests": 2,
        "max_targeted_integration_tests": 3,
    }
    spec = _make_spec(repo, verify_cfg)
    prov = PythonMonorepoVerifyProvider()
    layout = _inspect_workspace(repo, sha, DEFAULT_MONOREPO_PRESET.workspace_roots)

    def plan_for(changed: tuple[str, ...]):
        disc = _discover_targets_from_repo(
            repo,
            sha,
            changed,
            ownership_map=omap,
            max_unit_tests=2,
            max_integration_tests=3,
            layout=layout,
            workspace_roots=DEFAULT_MONOREPO_PRESET.workspace_roots,
        )
        plan = classify_monorepo_changes(
            changed,
            ownership_map=omap,
            discovered_unit_tests=disc.unit_targets,
            discovered_integration_tests=disc.integ_targets,
            discovered_mandatory_unit_tests=disc.mandatory_unit_tests,
            discovered_mandatory_integration_tests=disc.mandatory_integ_tests,
            discovered_core_governance_tests=disc.gov_targets,
            discovered_frontend_tests=disc.fe_targets,
            existing_tests_checked=disc.index_ok,
            extra_full_recommended=disc.full_recommended,
            extra_reasons=disc.reasons,
        )
        rs = prov.build_run_spec(spec, aggregate_key="pr:m", commit_sha=sha, changed_files=changed, mode="targeted")
        return plan, rs

    changes_a = ("src/pkg/binding.py", "tests/unit/test_u_edit_1.py")
    changes_b = ("src/pkg/engine.py", "tests/unit/test_u_edit_2.py", *extra_integs)
    changes_ab = (*changes_a, *changes_b)

    plan_a, _ = plan_for(changes_a)
    plan_b, _ = plan_for(changes_b)
    plan_ab, rs_ab = plan_for(changes_ab)

    # Monotonicity on both unit and integration mandatory sets:
    assert set(plan_ab.mandatory_tests) >= (set(plan_a.mandatory_tests) | set(plan_b.mandatory_tests))
    assert set(plan_ab.mandatory_integration_tests) >= (
        set(plan_a.mandatory_integration_tests) | set(plan_b.mandatory_integration_tests)
    )
    # Every mandatory test survives into the executed RunSpec argv despite tiny caps (2 / 3).
    cmds_ab = {c.name: c for c in rs_ab.commands}
    assert set(plan_ab.mandatory_tests) <= _extract_selected_tests(cmds_ab["fast"].argv)
    assert set(plan_ab.mandatory_integration_tests) <= _extract_selected_tests(cmds_ab["integration"].argv)
    # Specifically verify all ownership_map targets survived in A ∪ B.
    assert "tests/unit/test_binding_unit.py" in _extract_selected_tests(cmds_ab["fast"].argv)
    assert {"tests/integration/test_binding_pg.py", "tests/integration/test_engine_pg.py"} <= _extract_selected_tests(
        cmds_ab["integration"].argv
    )


def test_heuristics_without_ownership_map_remain_strictly_capped(tmp_path: Path) -> None:
    """Without ownership_map or directly edited tests, heuristic candidates remain capped at 60/20 (or configured)."""
    repo = tmp_path / "repo-cap"
    _init_git_repo(repo)

    files: dict[str, str] = {
        "pyproject.toml": '[project]\nname = "demo-mono"\n',
        "src/pkg/__init__.py": "",
        "src/pkg/core.py": "VALUE = 1\n",
    }
    for idx in range(8):
        files[f"tests/unit/test_core_u_{idx:02d}.py"] = "from pkg.core import VALUE\ndef test_u(): assert VALUE == 1\n"
    for idx in range(6):
        files[f"tests/integration/test_core_i_{idx:02d}.py"] = (
            "from pkg.core import VALUE\ndef test_i(): assert VALUE == 1\n"
        )
    sha = _commit_files(repo, files, "seed heuristic cap repo")

    spec = _make_spec(
        repo,
        {
            "max_targeted_unit_tests": 4,
            "max_targeted_integration_tests": 3,
        },
    )
    rs = PythonMonorepoVerifyProvider().build_run_spec(
        spec,
        aggregate_key="pr:cap-heuristics",
        commit_sha=sha,
        changed_files=("src/pkg/core.py",),
        mode="targeted",
    )
    cmds = {c.name: c for c in rs.commands}
    unit_sel = _extract_selected_tests(cmds["fast"].argv)
    integ_sel = _extract_selected_tests(cmds["integration"].argv)

    assert len(unit_sel) == 4
    assert len(integ_sel) == 3
    assert "targeted_unit_capped:4/8" in rs.reasons
    assert "targeted_unit_heuristic_truncated:4" in rs.reasons
    assert "targeted_integration_capped:3/6" in rs.reasons
    assert "targeted_integration_heuristic_truncated:3" in rs.reasons


def test_merge_tiered_targets_dedupes_overlap_and_reports_exact_counts() -> None:
    res = merge_tiered_targets(
        t0=["tests/unit/test_a.py", "tests/unit/test_b.py"],
        ownership=["tests/unit/test_b.py", "tests/unit/test_c.py"],
        schema_t1=["tests/unit/test_schema.py"],
        direct_same=["tests/unit/test_d1.py", "tests/unit/test_d2.py"],
        direct_cross=[],
        hop_same=["tests/unit/test_h1.py"],
        hop_cross=[],
        stem_mirrors=[],
        cap=4,
        label="unit",
    )
    # Mandatory = 3 (t0=2 + unique ownership=1), remaining heuristic budget = 1 -> keeps test_schema.py only.
    assert res.mandatory == ("tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_c.py")
    assert res.selected == (
        "tests/unit/test_a.py",
        "tests/unit/test_b.py",
        "tests/unit/test_c.py",
        "tests/unit/test_schema.py",
    )
    assert res.heuristic_truncated == 3
    assert res.direct_truncated == 2
    assert res.full_recommended is True
    assert "targeted_unit_tiers:mandatory=3,t0=2,ownership=1,t1=2,direct=2,hop=1,stem=0" in res.reasons
    assert "targeted_unit_heuristic_truncated:3" in res.reasons


def test_cache_inputs_include_imported_test_helpers_and_ancestor_conftest_and_bust_on_helper_edit(
    tmp_path: Path,
) -> None:
    """Editing an imported in-repo test helper MUST invalidate the lane cache input digest."""
    repo = tmp_path / "repo-cache"
    _init_git_repo(repo)

    c1 = _commit_files(
        repo,
        {
            "pyproject.toml": '[project]\nname = "demo-mono"\n',
            "uv.lock": "version = 1\n",
            "src/pkg/__init__.py": "",
            "src/pkg/mod.py": "def compute(x: int) -> int:\n    return x + 1\n",
            "tests/conftest.py": "ROOT_FIXTURE = 1\n",
            "tests/unit/helpers_a.py": "EXPECTED = 2\n",
            "tests/unit/test_a.py": (
                "from pkg.mod import compute\n"
                "from tests.unit.helpers_a import EXPECTED\n"
                "\n"
                "def test_compute():\n"
                "    assert compute(1) == EXPECTED\n"
            ),
        },
        "initial commit with test_a importing helpers_a and tests/conftest.py",
    )
    # Second commit modifies ONLY tests/unit/helpers_a.py!
    c2 = _commit_files(repo, {"tests/unit/helpers_a.py": "EXPECTED = 999\n"}, "edit test helper only")

    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    rs1 = prov.build_run_spec(
        spec,
        aggregate_key="task:cache",
        commit_sha=c1,
        changed_files=("src/pkg/mod.py",),
        mode="targeted",
    )
    rs2 = prov.build_run_spec(
        spec,
        aggregate_key="task:cache",
        commit_sha=c2,
        changed_files=("src/pkg/mod.py",),
        mode="targeted",
    )

    fast1 = next(c for c in rs1.commands if c.name == "fast")
    fast2 = next(c for c in rs2.commands if c.name == "fast")

    assert "tests/unit/helpers_a.py" in fast1.input_paths
    assert "tests/conftest.py" in fast1.input_paths
    assert list(fast1.input_paths) == sorted(set(fast1.input_paths))

    hash1 = ws.subtree_hash("demo-mono", repo, c1, fast1.input_paths)
    hash2 = ws.subtree_hash("demo-mono", repo, c2, fast2.input_paths)
    assert hash1 != hash2


def test_ast_test_input_collector_handles_relative_recursive_cycles_conftest_and_syntax_errors(
    tmp_path: Path,
) -> None:
    """Cover relative imports, local imports, package __init__, transitive helpers, cycles, conftest & syntax errors."""
    repo = tmp_path / "repo-ast"
    _init_git_repo(repo)

    c1 = _commit_files(
        repo,
        {
            "pyproject.toml": '[project]\nname = "demo-mono"\n',
            "conftest.py": "TOP_CONFTEST = True\n",
            "tests/conftest.py": "from tests.shared_conftest_util import SHARED\n",
            "tests/shared_conftest_util.py": "SHARED = 'v1'\n",
            "tests/unit/sub/conftest.py": "SUB_CONFTEST = True\n",
            "tests/unit/sub/helpers_rel.py": "from .cycle_a import A_VAL\nREL = A_VAL\n",
            "tests/unit/sub/cycle_a.py": "from .cycle_b import B_VAL\nA_VAL = 1\n",
            "tests/unit/sub/cycle_b.py": "from .cycle_a import A_VAL\nB_VAL = 2\n",
            "tests/unit/sub/local_helper.py": "LOCAL = 3\n",
            "tests/unit/pkg_helper/__init__.py": "from ._impl import IMPL\n",
            "tests/unit/pkg_helper/_impl.py": "IMPL = 4\n",
            "tests/unit/test_base_fixture.py": "BASE_CONST = 5\n",
            "tests/unit/helper_broken.py": "def broken(:\n",
            "tests/unit/sub/test_complex.py": (
                "from .helpers_rel import REL\n"
                "from local_helper import LOCAL\n"
                "from tests.unit.pkg_helper import IMPL\n"
                "from tests.unit.test_base_fixture import BASE_CONST\n"
                "from tests.unit import helper_broken\n"
                "def test_ok(): assert REL + LOCAL + IMPL + BASE_CONST > 0\n"
            ),
            "tests/unit/sub/test_syntax_err.py": "def invalid_syntax(:\n    pass\n",
            "tests/integration/live/conftest.py": "LIVE_CONF = 1\n",
            "tests/integration/live/helper_live.py": "LIVE_HELPER = 'v1'\n",
            "tests/integration/live/test_live_pg.py": (
                "from . import helper_live\n"
                "def test_live(): assert helper_live.LIVE_HELPER\n"
            ),
            "src/pkg/__init__.py": "",
            "src/pkg/live.py": "def run_live(): return 1\n",
        },
        "seed ast collector edge cases",
    )

    # 1. Complex test with relative, local, package re-export, cyclic, and broken helper imports
    deps = collect_test_cache_inputs(repo, c1, ("tests/unit/sub/test_complex.py",))
    assert list(deps) == sorted(set(deps))
    expected = {
        "conftest.py",
        "tests/conftest.py",
        "tests/shared_conftest_util.py",
        "tests/unit/sub/conftest.py",
        "tests/unit/sub/helpers_rel.py",
        "tests/unit/sub/cycle_a.py",
        "tests/unit/sub/cycle_b.py",
        "tests/unit/sub/local_helper.py",
        "tests/unit/pkg_helper/__init__.py",
        "tests/unit/pkg_helper/_impl.py",
        "tests/unit/test_base_fixture.py",
        "tests/unit/helper_broken.py",
    }
    assert expected <= set(deps)

    # 2. Test file with SyntaxError degrades gracefully and still keeps ancestor conftest.py files
    broken_deps = collect_test_cache_inputs(repo, c1, ("tests/unit/sub/test_syntax_err.py",))
    assert {"conftest.py", "tests/conftest.py", "tests/unit/sub/conftest.py"} <= set(broken_deps)

    # 3. Integration lane picks up nested conftest.py and helper_live.py, and editing helper busts hash
    c2 = _commit_files(repo, {"tests/integration/live/helper_live.py": "LIVE_HELPER = 'v2'\n"}, "edit live helper")
    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    rs1 = prov.build_run_spec(
        spec,
        aggregate_key="task:integ-cache",
        commit_sha=c1,
        changed_files=("tests/integration/live/test_live_pg.py",),
        mode="targeted",
    )
    rs2 = prov.build_run_spec(
        spec,
        aggregate_key="task:integ-cache",
        commit_sha=c2,
        changed_files=("tests/integration/live/test_live_pg.py",),
        mode="targeted",
    )
    integ1 = next(c for c in rs1.commands if c.name == "integration")
    integ2 = next(c for c in rs2.commands if c.name == "integration")
    assert "tests/integration/live/helper_live.py" in integ1.input_paths
    assert "tests/integration/live/conftest.py" in integ1.input_paths
    assert ws.subtree_hash("demo-mono", repo, c1, integ1.input_paths) != ws.subtree_hash(
        "demo-mono", repo, c2, integ2.input_paths
    )


def test_truncated_import_chain_reruns_only_affected_lane(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    files = {
        "src/pkg/mod.py": "VALUE = 1\n",
        "tests/__init__.py": "",
        "tests/unit/__init__.py": "",
        "tests/unit/test_mod.py": (
            "from pkg.mod import VALUE\nfrom tests.unit.helper0 import EXPECTED\n"
            "def test_value(): assert VALUE == EXPECTED\n"
        ),
        "tests/unit/helper9.py": "EXPECTED = 1\n",
        "tests/governance/test_policy.py": "def test_policy(): assert True\n",
    }
    for i in range(9):
        files[f"tests/unit/helper{i}.py"] = f"from tests.unit.helper{i + 1} import EXPECTED\n"
    first = _commit_files(repo, files, "deep dependency")
    moved = _commit_files(repo, {"tests/unit/helper9.py": "EXPECTED = 2\n"}, "advance beyond scan depth")
    spec = _make_spec(repo, {
        "pytest_argv": [sys.executable, "-m", "pytest", "-q"],
        "governance_dir": "tests/governance",
        "core_governance_tests": ["tests/governance/test_policy.py"],
    })
    db = StateDB(tmp_path / "cache.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(spec)
    plugin = app.plugins.get(spec.adapter)

    def verify(sha):
        return app.verifier.run_for_project(
            spec, plugin, aggregate_key="task:cache", commit_sha=sha, changed_files=("src/pkg/mod.py",),
        )

    try:
        initial = verify(first)
        assert initial.status == "passed", initial.error
        result = verify(moved)
        steps = {s.name: s for s in result.steps}
        assert result.status == "failed"
        assert not steps["fast"].cached and steps["fast"].exit_code == 1
        assert steps["governance"].cached
    finally:
        app.workspaces.close()
        db.close()
