"""Regression tests for PIPE-341: sound workspace-scoped targeted lane_cache inputs and targeted fast sharding."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, StateDB
from dcp.core.errors import ValidationError
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.python_monorepo_cache import partition_targeted_fast_tests
from dcp.server import ControlPlaneApp

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.org")
    _git(repo, "config", "user.name", "CI")


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_spec(repo: Path, extra_verify: dict | None = None) -> ProjectSpec:
    return ProjectSpec(
        project_id="mono",
        provider="local",
        host="localhost",
        repository_id="mono",
        repository_slug="org/mono",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "strategy": "python_monorepo",
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "pytest_argv": [sys.executable, "-m", "pytest", "-q"],
                "frontend_prefixes": ["apps/web/"],
                **(extra_verify or {}),
            }
        },
    )


def _seed_workspace_repo(repo: Path) -> str:
    _init_repo(repo)
    return _commit(
        repo,
        {
            "pyproject.toml": '[project]\nname = "demo-workspace"\n',
            "uv.lock": "version = 1\n",
            "tests/conftest.py": "# root conftest\n",
            "tests/unit/conftest.py": "# unit conftest\n",
            "tests/integration/conftest.py": "# integration conftest\n",
            # Shared packages
            "packages/core-contracts/pyproject.toml": '[project]\nname = "core-contracts"\n',
            "packages/core-contracts/src/core_contracts/__init__.py": "",
            "packages/core-contracts/src/core_contracts/models.py": "CONTRACT_VERSION = 1\n",
            "packages/shared-utils/pyproject.toml": '[project]\nname = "shared-utils"\n',
            "packages/shared-utils/src/shared_utils/__init__.py": "",
            "packages/shared-utils/src/shared_utils/fmt.py": "FMT = 'v1'\n",
            # Independent domain: research -> core-contracts (+ external third-party dep)
            "domains/research/pyproject.toml": (
                '[project]\nname = "research-os"\n'
                'dependencies = ["core-contracts>=1.0", "pydantic>=2.0"]\n'
            ),
            "domains/research/src/research_pkg/__init__.py": "",
            "domains/research/src/research_pkg/signal.py": (
                "from core_contracts.models import CONTRACT_VERSION\n"
                "def score() -> int:\n"
                "    return CONTRACT_VERSION + 10\n"
            ),
            "domains/research/tests/test_signal.py": (
                "from research_pkg.signal import score\n"
                "def test_score():\n"
                "    assert score() == 11\n"
            ),
            "domains/research/tests/test_unrelated.py": "def test_u(): assert True\n",
            # Legacy unit test path importing research_pkg + core_contracts (NOT trading or legacy src)
            "tests/unit/research/test_signal_legacy_path.py": (
                "from research_pkg.signal import score\n"
                "from core_contracts.models import CONTRACT_VERSION\n"
                "def test_signal_legacy():\n"
                "    assert score() == CONTRACT_VERSION + 10\n"
            ),
            # Independent sibling domain: trading -> core-contracts
            "domains/trading/pyproject.toml": (
                '[project]\nname = "trading-core"\n'
                'dependencies = ["core-contracts>=1.0", "pydantic>=2.0"]\n'
            ),
            "domains/trading/src/trading_pkg/__init__.py": "",
            "domains/trading/src/trading_pkg/orders.py": (
                "from core_contracts.models import CONTRACT_VERSION\n"
                "ORDER_LIMIT = CONTRACT_VERSION * 100\n"
            ),
            "domains/trading/tests/test_orders.py": (
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def test_limit():\n"
                "    assert ORDER_LIMIT == 100\n"
            ),
            "domains/trading/tests/integration/test_orders_pg.py": (
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def test_limit_pg():\n"
                "    assert ORDER_LIMIT == 100\n"
            ),
            # Transitive domain: execution -> trading -> core-contracts
            "domains/execution/pyproject.toml": (
                '[project]\nname = "execution-engine"\n'
                'dependencies = ["trading-core>=1.0"]\n'
            ),
            "domains/execution/src/execution_pkg/__init__.py": "",
            "domains/execution/src/execution_pkg/router.py": (
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def max_notional() -> int:\n"
                "    return ORDER_LIMIT * 2\n"
            ),
            "domains/execution/tests/test_router.py": (
                "from execution_pkg.router import max_notional\n"
                "def test_router():\n"
                "    assert max_notional() == 200\n"
            ),
            # Legacy src root (not imported by pure domain tests)
            "src/legacy_app/__init__.py": "",
            "src/legacy_app/facade.py": (
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def legacy_limit() -> int:\n"
                "    return ORDER_LIMIT\n"
            ),
            "tests/unit/test_legacy_facade.py": (
                "from legacy_app.facade import legacy_limit\n"
                "def test_legacy():\n"
                "    assert legacy_limit() == 100\n"
            ),
            # Frontend app (must never invalidate Python lanes)
            "apps/web/package.json": '{"name": "demo-web"}\n',
            "apps/web/src/App.tsx": "export const App = () => null;\n",
        },
        "seed multi-domain workspace",
    )


def _pytest_targets(argv: tuple[str, ...]) -> list[str]:
    return [arg for arg in argv if arg.endswith(".py")]


def test_cross_domain_isolation_and_real_lane_cache_hits(tmp_path: Path) -> None:
    """Editing an unrelated domain, frontend app, or sibling test keeps targeted fast/integration cache warm."""
    repo = tmp_path / "repo"
    c1 = _seed_workspace_repo(repo)
    c_trading_edit = _commit(
        repo,
        {"domains/trading/src/trading_pkg/orders.py": "from core_contracts.models import CONTRACT_VERSION\nORDER_LIMIT = 999\n"},
        "concurrent main commit in unrelated trading domain",
    )
    c_frontend_edit = _commit(
        repo,
        {"apps/web/src/App.tsx": "export const App = () => 1;\n"},
        "concurrent main commit in frontend app",
    )
    c_sibling_test_edit = _commit(
        repo,
        {"domains/research/tests/test_unrelated.py": "def test_u(): assert 2 == 2\n"},
        "concurrent edit to unrelated sibling test in same domain",
    )
    c_shared_pkg_edit = _commit(
        repo,
        {"packages/core-contracts/src/core_contracts/models.py": "CONTRACT_VERSION = 2\n"},
        "edit shared core-contracts package",
    )

    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    def fast_cmd(sha: str, changed: tuple[str, ...]):
        rs = prov.build_run_spec(
            spec,
            aggregate_key="task:research",
            commit_sha=sha,
            changed_files=changed,
            source_repo_path=str(repo),
            mode="targeted",
        )
        return {c.name: c for c in rs.commands}["fast"]

    # 1. Research source change selects both member test and legacy tests/unit/research test
    f1 = fast_cmd(c1, ("domains/research/src/research_pkg/signal.py",))
    f_trading = fast_cmd(c_trading_edit, ("domains/research/src/research_pkg/signal.py",))
    f_frontend = fast_cmd(c_frontend_edit, ("domains/research/src/research_pkg/signal.py",))
    f_sibling_test = fast_cmd(c_sibling_test_edit, ("domains/research/src/research_pkg/signal.py",))
    f_shared = fast_cmd(c_shared_pkg_edit, ("domains/research/src/research_pkg/signal.py",))

    assert "domains/research/src" in f1.input_paths
    assert "packages/core-contracts/src" in f1.input_paths
    assert list(f1.input_paths) == sorted(set(f1.input_paths))
    # Unrelated broad dirs and sibling domains MUST NOT be in input_paths
    for excluded in ("domains", "packages", "apps", "domains/trading", "domains/trading/src", "domains/execution", "packages/shared-utils", "apps/web", "src"):
        assert excluded not in f1.input_paths

    h1 = ws.subtree_hash("mono", repo, c1, f1.input_paths)
    assert h1 == ws.subtree_hash("mono", repo, c_trading_edit, f_trading.input_paths)
    assert h1 == ws.subtree_hash("mono", repo, c_frontend_edit, f_frontend.input_paths)
    assert h1 == ws.subtree_hash("mono", repo, c_sibling_test_edit, f_sibling_test.input_paths)
    # Shared dependency change MUST bust cache!
    assert h1 != ws.subtree_hash("mono", repo, c_shared_pkg_edit, f_shared.input_paths)

    # 2. Transitive dependency closure: execution -> trading -> core-contracts
    exec_c1 = fast_cmd(c1, ("domains/execution/src/execution_pkg/router.py",))
    exec_trading = fast_cmd(c_trading_edit, ("domains/execution/src/execution_pkg/router.py",))
    assert "domains/execution/src" in exec_c1.input_paths
    assert "domains/trading/src" in exec_c1.input_paths
    assert "packages/core-contracts/src" in exec_c1.input_paths
    assert "domains/research/src" not in exec_c1.input_paths
    assert ws.subtree_hash("mono", repo, c1, exec_c1.input_paths) != ws.subtree_hash(
        "mono", repo, c_trading_edit, exec_trading.input_paths
    )

    # 3. End-to-end lane_cache HIT in ControlPlaneApp when unrelated trading domain changes on main,
    #    followed by cache MISS & real failure when shared core-contracts changes!
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(spec)
    plugin = app.plugins.get(spec.adapter)
    try:
        # Wire workspace src roots into root `conftest.py` (loaded by pytest for both
        # `domains/research/tests/` and `tests/unit/research/`) and restore CONTRACT_VERSION = 1.
        c_conftest = _commit(
            repo,
            {
                "conftest.py": (
                    "import sys\nfrom pathlib import Path\n"
                    "root = Path(__file__).resolve().parent\n"
                    "for rel in ('domains/research/src', 'domains/trading/src', 'packages/core-contracts/src'):\n"
                    "    p = str(root / rel)\n"
                    "    if p not in sys.path: sys.path.insert(0, p)\n"
                ),
                "packages/core-contracts/src/core_contracts/models.py": "CONTRACT_VERSION = 1\n",
            },
            "wire local_sandbox sys.path in root conftest",
        )
        c_unrelated = _commit(
            repo,
            {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 777\n"},
            "unrelated trading commit after conftest",
        )
        c_breaking = _commit(
            repo,
            {"packages/core-contracts/src/core_contracts/models.py": "CONTRACT_VERSION = 99\n"},
            "breaking core-contracts change",
        )
        r1 = app.verifier.run_for_project(
            spec,
            plugin,
            aggregate_key="task:res",
            commit_sha=c_conftest,
            changed_files=("domains/research/src/research_pkg/signal.py",),
        )
        assert r1.status == "passed", r1.error
        assert not r1.steps[0].cached

        r2 = app.verifier.run_for_project(
            spec,
            plugin,
            aggregate_key="task:res",
            commit_sha=c_unrelated,
            changed_files=("domains/research/src/research_pkg/signal.py",),
        )
        assert r2.status == "passed"
        assert r2.steps[0].cached and r2.steps[0].reuse_reason == "lane_cache"
        assert r2.steps[0].reused_from_run_id == r1.run_id

        r3 = app.verifier.run_for_project(
            spec,
            plugin,
            aggregate_key="task:res",
            commit_sha=c_breaking,
            changed_files=("domains/research/src/research_pkg/signal.py",),
        )
        assert r3.status == "failed"
        assert not r3.steps[0].cached
    finally:
        app.workspaces.close()
        db.close()


def test_cross_imported_domain_undeclared_src_import_and_legacy_src_invalidate_cache(tmp_path: Path) -> None:
    """Any direct test import, helper import, undeclared src import, or legacy src import MUST bust cache."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    c1 = _commit(
        repo,
        {
            # Case A: test in research imports trading_pkg directly even though changed_files is research-only
            "tests/unit/research/test_direct_cross.py": (
                "from research_pkg.signal import score\n"
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def test_cross(): assert score() + ORDER_LIMIT > 0\n"
            ),
            # Case B: helper imported by test imports trading_pkg
            "tests/unit/research/helper_cross.py": "from trading_pkg.orders import ORDER_LIMIT\nVAL = ORDER_LIMIT\n",
            "tests/unit/research/test_via_helper.py": (
                "from tests.unit.research.helper_cross import VAL\n"
                "def test_h(): assert VAL > 0\n"
            ),
            # Case C: pytest.importorskip("trading_pkg") literal
            "tests/unit/research/test_importorskip.py": (
                "import pytest\n"
                "orders = pytest.importorskip('trading_pkg.orders')\n"
                "def test_skip(): assert orders.ORDER_LIMIT > 0\n"
            ),
        },
        "add cross-domain test cases",
    )
    c2 = _commit(
        repo,
        {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 555\n"},
        "modify trading domain",
    )

    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    for test_path in (
        "tests/unit/research/test_direct_cross.py",
        "tests/unit/research/test_via_helper.py",
        "tests/unit/research/test_importorskip.py",
        "tests/unit/test_legacy_facade.py",
    ):
        rs1 = prov.build_run_spec(
            spec, aggregate_key="task:x", commit_sha=c1, changed_files=(test_path,), mode="targeted",
        )
        rs2 = prov.build_run_spec(
            spec, aggregate_key="task:x", commit_sha=c2, changed_files=(test_path,), mode="targeted",
        )
        fast1 = next(c for c in rs1.commands if c.name == "fast")
        fast2 = next(c for c in rs2.commands if c.name == "fast")
        assert "domains/trading/src" in fast1.input_paths, test_path
        if test_path == "tests/unit/test_legacy_facade.py":
            assert "src" in fast1.input_paths
            assert "domains/research/src" not in fast1.input_paths
        assert ws.subtree_hash("mono", repo, c1, fast1.input_paths) != ws.subtree_hash(
            "mono", repo, c2, fast2.input_paths
        ), test_path

    # Case D: undeclared import inside domains/research/src -> trading_pkg (missing from pyproject.toml!)
    c3 = _commit(
        repo,
        {
            "domains/research/src/research_pkg/signal.py": (
                "from core_contracts.models import CONTRACT_VERSION\n"
                "from trading_pkg.orders import ORDER_LIMIT\n"
                "def score() -> int: return CONTRACT_VERSION + ORDER_LIMIT\n"
            ),
        },
        "add undeclared cross-domain source import",
    )
    c4 = _commit(
        repo,
        {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 888\n"},
        "edit trading after undeclared import",
    )
    rs3 = prov.build_run_spec(
        spec,
        aggregate_key="task:undeclared",
        commit_sha=c3,
        changed_files=("domains/research/tests/test_signal.py",),
        mode="targeted",
    )
    rs4 = prov.build_run_spec(
        spec,
        aggregate_key="task:undeclared",
        commit_sha=c4,
        changed_files=("domains/research/tests/test_signal.py",),
        mode="targeted",
    )
    fast3 = next(c for c in rs3.commands if c.name == "fast")
    fast4 = next(c for c in rs4.commands if c.name == "fast")
    assert "domains/trading/src" in fast3.input_paths
    assert ws.subtree_hash("mono", repo, c3, fast3.input_paths) != ws.subtree_hash(
        "mono", repo, c4, fast4.input_paths
    )


def test_integration_lane_scopes_workspace_domains_and_keeps_migrations(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    c1 = _commit(
        repo,
        {"alembic/env.py": "from core_contracts.models import CONTRACT_VERSION\n"},
        "add alembic env",
    )
    c_research = _commit(
        repo,
        {"domains/research/src/research_pkg/signal.py": "def score(): return 42\n"},
        "edit unrelated research domain",
    )
    c_trading = _commit(
        repo,
        {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 123\n"},
        "edit trading domain",
    )
    spec = _make_spec(repo, {"migration_extra_prefixes": ["alembic/"]})
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    def integ(sha: str):
        rs = prov.build_run_spec(
            spec,
            aggregate_key="task:integ",
            commit_sha=sha,
            changed_files=("domains/trading/tests/integration/test_orders_pg.py",),
            mode="targeted",
        )
        return next(c for c in rs.commands if c.name == "integration")

    i1, i_res, i_trd = integ(c1), integ(c_research), integ(c_trading)
    assert "domains/trading/src" in i1.input_paths
    assert "packages/core-contracts/src" in i1.input_paths
    assert "alembic" in i1.input_paths
    assert "domains/research/src" not in i1.input_paths
    assert ws.subtree_hash("mono", repo, c1, i1.input_paths) == ws.subtree_hash("mono", repo, c_research, i_res.input_paths)
    assert ws.subtree_hash("mono", repo, c1, i1.input_paths) != ws.subtree_hash("mono", repo, c_trading, i_trd.input_paths)


@pytest.mark.parametrize(
    "source",
    [
        "mod = __import__('trading_pkg.orders')\ndef test_dyn(): assert mod\n",
        "import importlib\nmod = importlib.import_module('trading_pkg.orders')\ndef test_dyn(): assert mod\n",
        "import pytest\nname = 'trading_pkg'\npytest.importorskip(name)\ndef test_dyn(): assert True\n",
        "pytest_plugins = [name for name in ['a']]\ndef test_dyn(): assert True\n",
        "def broken_syntax(:\n    pass\n",
    ],
)
def test_incomplete_ast_or_dynamic_import_disables_caching(tmp_path: Path, source: str) -> None:
    """CORE-336 fail-closed invariant: dynamic imports or syntax errors MUST produce input_paths == ()."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    test_path = "domains/research/tests/test_dynamic.py"
    sha = _commit(repo, {test_path: source}, "add dynamic or broken test")

    spec = _make_spec(repo)
    rs = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="task:dyn", commit_sha=sha, changed_files=(test_path,), mode="targeted",
    )
    fast = next(c for c in rs.commands if c.name == "fast")
    assert fast.input_paths == ()


def test_broken_manifest_disables_cache_and_new_ancestor_conftest_invalidates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    c1 = _seed_workspace_repo(repo)
    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    # 1. Creating a brand-new ancestor conftest.py inside domains/research/tests invalidates cache
    f1 = next(
        c
        for c in prov.build_run_spec(
            spec,
            aggregate_key="task:conf",
            commit_sha=c1,
            changed_files=("domains/research/tests/test_signal.py",),
            mode="targeted",
        ).commands
        if c.name == "fast"
    )
    assert "domains/research/tests/conftest.py" in f1.input_paths
    c_new_conf = _commit(repo, {"domains/research/tests/conftest.py": "FIXTURE = 1\n"}, "add domain conftest")
    f2 = next(
        c
        for c in prov.build_run_spec(
            spec,
            aggregate_key="task:conf",
            commit_sha=c_new_conf,
            changed_files=("domains/research/tests/test_signal.py",),
            mode="targeted",
        ).commands
        if c.name == "fast"
    )
    assert ws.subtree_hash("mono", repo, c1, f1.input_paths) != ws.subtree_hash("mono", repo, c_new_conf, f2.input_paths)

    # 2. Broken pyproject.toml on a reached member disables caching (fail closed)
    c_broken = _commit(repo, {"domains/research/pyproject.toml": "[project\nbroken"}, "break manifest")
    f_broken = next(
        c
        for c in prov.build_run_spec(
            spec,
            aggregate_key="task:broken",
            commit_sha=c_broken,
            changed_files=("domains/research/tests/test_signal.py",),
            mode="targeted",
        ).commands
        if c.name == "fast"
    )
    assert f_broken.input_paths == ()


def test_targeted_fast_sharding_disabled_by_default_and_validates_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    extra_tests = {
        f"domains/research/tests/test_batch_{i:02d}.py": "from research_pkg.signal import score\ndef test_ok(): assert score() > 0\n"
        for i in range(12)
    }
    sha = _commit(repo, extra_tests, "add 12 research tests")
    prov = PythonMonorepoVerifyProvider()

    # Default (threshold omitted / 0): single `fast` lane, zero behavior change
    rs_default = prov.build_run_spec(
        _make_spec(repo),
        aggregate_key="task:default",
        commit_sha=sha,
        changed_files=("domains/research/src/research_pkg/signal.py",),
        mode="targeted",
    )
    assert [c.name for c in rs_default.commands] == ["fast"]
    assert len(_pytest_targets(rs_default.commands[0].argv)) == 14  # 12 batch + test_signal + legacy_path

    # Below threshold: still single `fast` lane
    rs_below = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 20}),
        aggregate_key="task:below",
        commit_sha=sha,
        changed_files=("domains/research/src/research_pkg/signal.py",),
        mode="targeted",
    )
    assert [c.name for c in rs_below.commands] == ["fast"]

    # Invalid config values rejected by validate_verify
    for bad_cfg in (
        {"targeted_fast_shard_threshold": -1},
        {"targeted_fast_shard_threshold": True},
        {"targeted_fast_shard_threshold": "10"},
        {"max_targeted_fast_shards": 0},
        {"max_targeted_fast_shards": -2},
        {"max_targeted_fast_shards": False},
    ):
        with pytest.raises(ValidationError):
            prov.build_run_spec(
                _make_spec(repo, bad_cfg),
                aggregate_key="task:bad",
                commit_sha=sha,
                changed_files=("domains/research/src/research_pkg/signal.py",),
                mode="targeted",
            )


def test_targeted_fast_sharding_multi_domain_inherits_fast_policy_and_isolates_cache(tmp_path: Path) -> None:
    """Cross-domain heavy targeted run splits into domain shards with independent cache inputs."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    files: dict[str, str] = {}
    res_tests: list[str] = []
    trd_tests: list[str] = []
    for i in range(6):
        rp = f"domains/research/tests/test_res_{i:02d}.py"
        tp = f"domains/trading/tests/test_trd_{i:02d}.py"
        files[rp] = "from research_pkg.signal import score\ndef test_r(): assert score() > 0\n"
        files[tp] = "from trading_pkg.orders import ORDER_LIMIT\ndef test_t(): assert ORDER_LIMIT > 0\n"
        res_tests.append(rp)
        trd_tests.append(tp)
    c1 = _commit(repo, files, "add 6 research + 6 trading tests")
    c_trading_only = _commit(
        repo,
        {"domains/trading/src/trading_pkg/orders.py": "from core_contracts.models import CONTRACT_VERSION\nORDER_LIMIT = 456\n"},
        "edit only trading domain",
    )

    spec = _make_spec(
        repo,
        {
            "executor": "docker_host",
            "targeted_fast_shard_threshold": 10,
            "max_targeted_fast_shards": 3,
            "lane_timeouts": {"fast": 420},
            "lane_resources": {"fast": {"cpus": "2", "memory": "4g", "pids_limit": 256}},
            "lane_images": {"fast": "demo-ci:py312"},
            "lane_stages": {"fast": 0},
        },
    )
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")
    changed = (*res_tests, *trd_tests, "domains/trading/tests/integration/test_orders_pg.py")

    rs1 = prov.build_run_spec(spec, aggregate_key="task:shard", commit_sha=c1, changed_files=changed, mode="targeted")
    rs2 = prov.build_run_spec(
        spec, aggregate_key="task:shard", commit_sha=c_trading_only, changed_files=changed, mode="targeted",
    )

    cmds1 = {c.name: c for c in rs1.commands}
    cmds2 = {c.name: c for c in rs2.commands}

    # Plain `fast` is cleanly replaced by `fast-domain-research` and `fast-domain-trading`
    assert "fast" not in cmds1
    assert {"fast-domain-research", "fast-domain-trading", "integration"} == set(cmds1)
    assert any(r.startswith("targeted_fast_sharded:2:12") for r in rs1.reasons)

    # Exact union, zero duplicates
    res_argv_tests = _pytest_targets(cmds1["fast-domain-research"].argv)
    trd_argv_tests = _pytest_targets(cmds1["fast-domain-trading"].argv)
    assert res_argv_tests == sorted(res_tests)
    assert trd_argv_tests == sorted(trd_tests)
    assert not (set(res_argv_tests) & set(trd_argv_tests))

    # Shards inherit fast's timeout, resources, image, stage, and PYTHONPATH; integration stays in stage 1
    for name in ("fast-domain-research", "fast-domain-trading"):
        cmd = cmds1[name]
        assert cmd.timeout_seconds == 420.0
        assert cmd.cpus == "2"
        assert cmd.memory == "4g"
        assert cmd.pids_limit == 256
        assert cmd.docker_image == "demo-ci:py312"
        assert cmd.stage == 0
        assert "PYTHONPATH" in cmd.env
    assert cmds1["integration"].stage == 1

    # Per-shard scoped cache inputs: editing trading busts ONLY fast-domain-trading, NOT fast-domain-research!
    assert "domains/research/src" in cmds1["fast-domain-research"].input_paths
    assert "domains/trading/src" not in cmds1["fast-domain-research"].input_paths
    assert "domains/trading/src" in cmds1["fast-domain-trading"].input_paths
    assert "domains/research/src" not in cmds1["fast-domain-trading"].input_paths

    assert ws.subtree_hash("mono", repo, c1, cmds1["fast-domain-research"].input_paths) == ws.subtree_hash(
        "mono", repo, c_trading_only, cmds2["fast-domain-research"].input_paths
    )
    assert ws.subtree_hash("mono", repo, c1, cmds1["fast-domain-trading"].input_paths) != ws.subtree_hash(
        "mono", repo, c_trading_only, cmds2["fast-domain-trading"].input_paths
    )


def test_targeted_fast_sharding_single_domain_and_legacy_subdirs_are_balanced_and_capped(tmp_path: Path) -> None:
    """Single-domain and legacy multi-subdir runs split into capped balanced `fast-shard-*` lanes."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    files: dict[str, str] = {}
    single_domain_tests: list[str] = []
    for i in range(18):
        p = f"domains/research/tests/test_heavy_{i:02d}.py"
        files[p] = "from research_pkg.signal import score\ndef test_h(): assert score() > 0\n"
        single_domain_tests.append(p)
    legacy_res: list[str] = []
    legacy_trd: list[str] = []
    for i in range(6):
        rp = f"tests/unit/research/test_leg_r_{i:02d}.py"
        tp = f"tests/unit/trading/test_leg_t_{i:02d}.py"
        files[rp] = "from research_pkg.signal import score\ndef test_lr(): assert score() > 0\n"
        files[tp] = "from trading_pkg.orders import ORDER_LIMIT\ndef test_lt(): assert ORDER_LIMIT > 0\n"
        legacy_res.append(rp)
        legacy_trd.append(tp)

    c1 = _commit(repo, files, "add single-domain heavy suite and legacy subdir tests")
    c_trd_edit = _commit(repo, {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 321\n"}, "edit trading")
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    # 1. Single-domain 18 tests with threshold=5, max_targeted_fast_shards=2 -> capped at 2 balanced shards (9 + 9)
    rs_single = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 5, "max_targeted_fast_shards": 2}),
        aggregate_key="task:single",
        commit_sha=c1,
        changed_files=tuple(single_domain_tests),
        mode="targeted",
    )
    shard_cmds = [c for c in rs_single.commands if c.name.startswith("fast-shard-")]
    assert [c.name for c in shard_cmds] == ["fast-shard-1", "fast-shard-2"]
    assert "fast" not in {c.name for c in rs_single.commands}
    all_targets = [t for c in shard_cmds for t in _pytest_targets(c.argv)]
    assert len(all_targets) == len(single_domain_tests)
    assert set(all_targets) == set(single_domain_tests)
    assert sorted(len(_pytest_targets(c.argv)) for c in shard_cmds) == [9, 9]

    # Deterministic across repeated invocations
    rs_repeat = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 5, "max_targeted_fast_shards": 2}),
        aggregate_key="task:single",
        commit_sha=c1,
        changed_files=tuple(reversed(single_domain_tests)),
        mode="targeted",
    )
    assert [(c.name, c.argv) for c in rs_repeat.commands] == [(c.name, c.argv) for c in rs_single.commands]

    # 2. Legacy multi-subdir tests stay grouped by subdir so editing trading busts ONLY the trading shard
    changed_leg = (*legacy_res, *legacy_trd)
    rs_leg1 = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 10, "max_targeted_fast_shards": 2}),
        aggregate_key="task:leg",
        commit_sha=c1,
        changed_files=changed_leg,
        mode="targeted",
    )
    rs_leg2 = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 10, "max_targeted_fast_shards": 2}),
        aggregate_key="task:leg",
        commit_sha=c_trd_edit,
        changed_files=changed_leg,
        mode="targeted",
    )
    leg1 = {c.name: c for c in rs_leg1.commands}
    leg2 = {c.name: c for c in rs_leg2.commands}
    assert list(leg1) == ["fast-shard-1", "fast-shard-2"]
    assert _pytest_targets(leg1["fast-shard-1"].argv) == sorted(legacy_res)
    assert _pytest_targets(leg1["fast-shard-2"].argv) == sorted(legacy_trd)
    assert ws.subtree_hash("mono", repo, c1, leg1["fast-shard-1"].input_paths) == ws.subtree_hash(
        "mono", repo, c_trd_edit, leg2["fast-shard-1"].input_paths
    )
    assert ws.subtree_hash("mono", repo, c1, leg1["fast-shard-2"].input_paths) != ws.subtree_hash(
        "mono", repo, c_trd_edit, leg2["fast-shard-2"].input_paths
    )

    # 3. Full mode ignores targeted_fast_shard_threshold
    rs_full = prov.build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 5, "max_targeted_fast_shards": 2}),
        aggregate_key="full",
        commit_sha=c1,
        changed_files=(),
        mode="full",
    )
    assert not any(c.name.startswith("fast-shard-") for c in rs_full.commands)


def test_partition_helper_handles_unbalanced_domains_cleanly() -> None:
    tests = [
        *[f"domains/orders/tests/test_o_{i:02d}.py" for i in range(30)],
        *[f"domains/catalog/tests/test_c_{i:02d}.py" for i in range(6)],
    ]
    # With max_shards=3 and threshold=20, oversized `orders` (30) splits into 15 + 15 while `catalog` (6) stays isolated
    shards3 = partition_targeted_fast_tests(
        tests,
        threshold=20,
        max_shards=3,
        layout_members=("domains/orders", "domains/catalog"),
    )
    assert len(shards3) == 3
    assert [name for name, _ in shards3] == ["fast-shard-1", "fast-shard-2", "fast-shard-3"]
    assert sorted(len(s) for _, s in shards3) == [6, 15, 15]
    assert {t for _, s in shards3 for t in s} == set(tests)
    # Catalog shard is 100% pure catalog
    assert all(t.startswith("domains/catalog/") for t in shards3[0][1])

    # With max_shards=2, balances 30+6 into 15+21 instead of leaving 30+6 skewed
    shards2 = partition_targeted_fast_tests(
        tests,
        threshold=20,
        max_shards=2,
        layout_members=("domains/orders", "domains/catalog"),
    )
    assert len(shards2) == 2
    assert sorted(len(s) for _, s in shards2) == [15, 21]
    assert {t for _, s in shards2 for t in s} == set(tests)


def test_python_monorepo_cache_module_is_project_agnostic() -> None:
    text = (REPO_ROOT / "src" / "dcp" / "plugins" / "python_monorepo_cache.py").read_text(encoding="utf-8").lower()
    for forbidden in ("acme", "ui_frontend", "ui_backend", "schema_ownership", "god_file"):
        assert forbidden not in text


def test_manifestless_member_with_dynamic_import_falls_back_conservatively(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    sha = _commit(
        repo,
        {
            "packages/raw-loader/src/raw_loader/__init__.py": "",
            "packages/raw-loader/src/raw_loader/loader.py": (
                "import importlib\n"
                "def load(name: str):\n"
                "    return importlib.import_module(name)\n"
            ),
            "packages/raw-loader/tests/test_loader.py": (
                "from raw_loader.loader import load\n"
                "def test_l(): assert callable(load)\n"
            ),
        },
        "add manifest-less member with dynamic import",
    )
    rs = PythonMonorepoVerifyProvider().build_run_spec(
        _make_spec(repo),
        aggregate_key="task:dyn-src",
        commit_sha=sha,
        changed_files=("packages/raw-loader/tests/test_loader.py",),
        mode="targeted",
    )
    fast = next(c for c in rs.commands if c.name == "fast")
    # Conservative fallback includes all Python workspace members & legacy src so no false hit is possible
    assert {"domains/research/src", "domains/trading/src", "packages/raw-loader/src", "src"} <= set(fast.input_paths)

