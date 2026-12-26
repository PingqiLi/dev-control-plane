"""Regression tests for PIPE-341: sound workspace-scoped targeted lane_cache inputs and targeted fast sharding."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, StateDB
from dcp.core.errors import ValidationError
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.python_monorepo_cache import partition_targeted_fast_tests, read_git_blob_sizes
from dcp.plugins.python_test_inputs import (
    _parse_static_import_call,
    analyze_test_cache_inputs,
    collect_test_cache_inputs,
)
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
    ("expr", "expected"),
    [
        ("__import__('hashlib')", ("hashlib", ())),
        ("__import__('trading_pkg.orders')", ("trading_pkg.orders", ())),
        ("__import__('trading_pkg', fromlist=['orders'])", ("trading_pkg", ("orders",))),
        ("__import__('tests', fromlist=['unit.helper'])", ("tests", ("unit.helper",))),
        ("__import__('trading_pkg', None, None, ('orders',), 0)", ("trading_pkg", ("orders",))),
        ("builtins.__import__('pkg.mod', level=0)", ("pkg.mod", ())),
        ("importlib.import_module('trading_pkg.orders')", ("trading_pkg.orders", ())),
        ("importlib.import_module(name='trading_pkg.orders')", ("trading_pkg.orders", ())),
        ("importlib.import_module('.orders', package='trading_pkg')", ("trading_pkg.orders", ())),
        ("import_module('..sub', 'pkg.a.b')", ("pkg.a.sub", ())),
        # Dynamic / invalid forms -> None (trigger fallback or strict fail-closed)
        ("__import__(var)", None),
        ("__import__('pkg', fromlist=names)", None),
        ("__import__('pkg', fromlist=['*'])", None),
        ("__import__('pkg', fromlist=['bad..name'])", None),
        ("__import__('pkg', level=1)", None),
        ("__import__('pkg', level=True)", None),
        ("__import__('pkg', **opts)", None),
        ("importlib.import_module(var)", None),
        ("importlib.import_module('.orders', package=__package__)", None),
        ("importlib.import_module('....oob', package='pkg')", None),
        ("importlib.import_module('pkg', name='dup')", None),
        ("importlib.import_module(*args)", None),
    ],
)
def test_parse_static_import_call_ast_cases(expr: str, expected: tuple[str, tuple[str, ...]] | None) -> None:
    call = ast.parse(expr, mode="eval").body
    assert isinstance(call, ast.Call)
    assert _parse_static_import_call(call) == expected


def test_incomplete_ast_source_syntax_error_and_invalid_workspace_dep_fail_closed(tmp_path: Path) -> None:
    """Syntax errors (test or source), bad relative imports, and invalid manifests MUST return input_paths == ()."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()

    def fast_inputs(sha: str, changed: tuple[str, ...]) -> tuple[str, ...]:
        rs = prov.build_run_spec(spec, aggregate_key="task:fc", commit_sha=sha, changed_files=changed, mode="targeted")
        return next(c for c in rs.commands if c.name == "fast").input_paths

    # 1. Broken test syntax, missing/oob relative import, and co-scheduled dynamic + syntax error
    for bad in ("def broken(:\n", "from .missing import X\n", "from ........oob import X\n"):
        sha = _commit(repo, {"domains/research/tests/test_bad.py": bad}, "bad test")
        assert fast_inputs(sha, ("domains/research/tests/test_bad.py",)) == ()
    sha_mixed = _commit(
        repo,
        {
            "domains/research/tests/test_dyn.py": "import importlib\nmod = importlib.import_module(x)\n",
            "domains/research/tests/test_bad.py": "def broken(:\n",
        },
        "dynamic + broken sibling",
    )
    assert fast_inputs(sha_mixed, ("domains/research/tests/test_dyn.py", "domains/research/tests/test_bad.py")) == ()

    # 2. Source file syntax error matched by import scan MUST fail closed (both normal & dynamic test paths)
    sha_src_bad = _commit(
        repo,
        {
            "domains/research/tests/test_bad.py": "def test_ok(): assert True\n",
            "domains/research/src/research_pkg/broken.py": "from trading_pkg.orders import ORDER_LIMIT\ndef bad(:\n",
        },
        "source syntax error",
    )
    assert fast_inputs(sha_src_bad, ("domains/research/tests/test_signal.py",)) == ()
    assert fast_inputs(sha_src_bad, ("domains/research/tests/test_dyn.py",)) == ()

    # 3. Invalid uv workspace source ref fails closed when all members have known manifests
    sha_clean = _commit(
        repo,
        {"domains/research/src/research_pkg/broken.py": "OK = 1\n"},
        "restore valid source",
    )
    assert fast_inputs(sha_clean, ("domains/research/tests/test_dyn.py",)) != ()
    sha_bad_ws_ref = _commit(
        repo,
        {
            "domains/trading/pyproject.toml": (
                '[project]\nname = "trading-core"\n'
                '[tool.uv.sources]\n"nonexistent-pkg" = { workspace = true }\n'
            ),
        },
        "invalid workspace dep ref",
    )
    assert fast_inputs(sha_bad_ws_ref, ("domains/trading/tests/test_orders.py",)) == ()
    assert fast_inputs(sha_bad_ws_ref, ("domains/research/tests/test_dyn.py",)) == ()
    sha_broken_toml = _commit(repo, {"domains/trading/pyproject.toml": "[project\nbroken"}, "broken toml")
    assert fast_inputs(sha_broken_toml, ("domains/research/tests/test_dyn.py",)) == ()


def test_static_literal_runtime_imports_scoped_cache_dotted_fromlist_and_non_workspace(tmp_path: Path) -> None:
    """Static literal __import__/import_module (incl. dotted fromlist, kwarg source import, non-workspace) stay sound."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    test_path = "domains/research/tests/test_literal.py"
    c1 = _commit(
        repo,
        {
            "tests/unit/helper.py": "VAL = 1\n",
            "domains/research/src/research_pkg/kw_loader.py": (
                "import importlib\n"
                "def load_orders(): return importlib.import_module(name='trading_pkg.orders')\n"
            ),
            test_path: (
                "import importlib\n"
                "h = __import__('hashlib')\n"
                "pkg = __import__('tests', fromlist=['unit.helper'])\n"
                "orders = importlib.import_module('.orders', package='trading_pkg')\n"
                "def test_ok(): assert h and pkg and orders\n"
            ),
        },
        "add static literal runtime imports and dotted fromlist",
    )
    c_exec = _commit(repo, {"domains/execution/src/execution_pkg/router.py": "def max_notional(): return 1\n"}, "edit exec")
    c_fe = _commit(repo, {"apps/web/src/App.tsx": "export const App = () => 99;\n"}, "edit frontend")
    c_helper = _commit(repo, {"tests/unit/helper.py": "VAL = 2\n"}, "edit dotted fromlist helper")
    c_trading = _commit(repo, {"domains/trading/src/trading_pkg/orders.py": "ORDER_LIMIT = 404\n"}, "edit trading")

    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    def fast_for(sha: str, changed: tuple[str, ...] = (test_path,)):
        rs = prov.build_run_spec(spec, aggregate_key="task:lit", commit_sha=sha, changed_files=changed, mode="targeted")
        return next(c for c in rs.commands if c.name == "fast")

    f1 = fast_for(c1)
    assert {"domains/research/src", "domains/trading/src", "tests/unit/helper.py"} <= set(f1.input_paths)
    assert "domains/execution/src" not in f1.input_paths
    h1 = ws.subtree_hash("mono", repo, c1, f1.input_paths)
    assert h1 == ws.subtree_hash("mono", repo, c_exec, fast_for(c_exec).input_paths)
    assert h1 == ws.subtree_hash("mono", repo, c_fe, fast_for(c_fe).input_paths)
    h_helper = ws.subtree_hash("mono", repo, c_helper, fast_for(c_helper).input_paths)
    assert h1 != h_helper
    assert h_helper != ws.subtree_hash("mono", repo, c_trading, fast_for(c_trading).input_paths)

    # Keyword-arg import_module(name='trading_pkg.orders') inside source is caught by grep + AST
    f_src = fast_for(c1, ("domains/research/tests/test_signal.py",))
    assert "domains/trading/src" in f_src.input_paths

    # Non-workspace repository: static import_module('scripts.benchmark') recurses into `scripts` -> `utils`,
    # `src/app/core.py` source scan catches cross-root static & dynamic imports, and governance stays fail-closed.
    nw_repo = tmp_path / "non_ws"
    _init_repo(nw_repo)
    nw1 = _commit(
        nw_repo,
        {
            "pyproject.toml": '[project]\nname = "plain-app"\n',
            "src/app/__init__.py": "",
            "src/app/core.py": "import scripts.benchmark\nBENCH = scripts.benchmark.BENCH\n",
            "src/app/multiline.py": "import os, \\\n    ml_pkg.mod\nML = ml_pkg.mod.V\n",
            "scripts/benchmark.py": "import os, utils.helper\nBENCH = utils.helper.U\n",
            "utils/helper.py": "U = 1\n",
            "ml_pkg/mod.py": "V = 1\n",
            "tests/scripts/__init__.py": "",
            "tests/unit/test_app.py": "from app.core import BENCH\ndef test_a(): assert BENCH == 1\n",
            "tests/governance/test_gov_ext.py": (
                "import importlib\n"
                "def test_g(): importlib.import_module('scripts.benchmark')\n"
            ),
            "tests/governance/test_gov_std.py": "def test_s(): assert __import__('hashlib')\n",
        },
        "seed non-workspace repo",
    )
    nw2 = _commit(nw_repo, {"utils/helper.py": "U = 2\n"}, "edit transitive utils/helper.py")
    nw3 = _commit(nw_repo, {"ml_pkg/mod.py": "V = 2\n"}, "edit backslash-continuation target")
    nw_spec = _make_spec(nw_repo, {"governance_dir": "tests/governance"})

    def nw_cmd(sha: str, changed: tuple[str, ...], lane: str):
        rs = prov.build_run_spec(nw_spec, aggregate_key="task:nw", commit_sha=sha, changed_files=changed, mode="targeted")
        return next(c for c in rs.commands if c.name == lane)

    f_nw1 = nw_cmd(nw1, ("tests/unit/test_app.py",), "fast")
    f_nw2 = nw_cmd(nw2, ("tests/unit/test_app.py",), "fast")
    f_nw3 = nw_cmd(nw3, ("tests/unit/test_app.py",), "fast")
    assert {"scripts", "utils", "ml_pkg"} <= set(f_nw1.input_paths)
    h_nw1 = ws.subtree_hash("nw", nw_repo, nw1, f_nw1.input_paths)
    h_nw2 = ws.subtree_hash("nw", nw_repo, nw2, f_nw2.input_paths)
    assert h_nw1 != h_nw2
    assert h_nw2 != ws.subtree_hash("nw", nw_repo, nw3, f_nw3.input_paths)
    # Governance lane uses collect_test_cache_inputs: non-test static import_module fails closed, stdlib stays cached
    gov_ext_spec = _make_spec(nw_repo, {"governance_dir": "tests/governance", "core_governance_tests": ["tests/governance/test_gov_ext.py"]})
    gov_std_spec = _make_spec(nw_repo, {"governance_dir": "tests/governance", "core_governance_tests": ["tests/governance/test_gov_std.py"]})
    rs_gov_ext = prov.build_run_spec(gov_ext_spec, aggregate_key="task:g1", commit_sha=nw1, changed_files=("src/app/core.py",), mode="targeted")
    rs_gov_std = prov.build_run_spec(gov_std_spec, aggregate_key="task:g2", commit_sha=nw1, changed_files=("src/app/core.py",), mode="targeted")
    assert next(c for c in rs_gov_ext.commands if c.name == "governance").input_paths == ()
    assert next(c for c in rs_gov_std.commands if c.name == "governance").input_paths != ()

    # Non-workspace `src` dynamic import triggers full repo Python fallback (covering extra root package)
    nw_dyn = _commit(
        nw_repo,
        {
            "src/app/core.py": "import importlib\ndef load(n): return importlib.import_module(n)\n",
            "extra_pkg/mod.py": "X = 1\n",
        },
        "add dynamic import in non-workspace src",
    )
    assert "extra_pkg" in nw_cmd(nw_dyn, ("tests/unit/test_app.py",), "fast").input_paths


def test_dynamic_imports_sound_fallback_covers_root_utils_source_kwargs_and_non_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dynamic imports in tests or source widen via full repo Python enumeration while excluding frontend & docs."""
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    test_dyn = "domains/research/tests/test_dynamic.py"
    c1 = _commit(
        repo,
        {
            test_dyn: "import importlib\nmod = importlib.import_module(mod_name)\ndef test_d(): assert mod\n",
            "domains/research/tests/test_plugins_dyn.py": "pytest_plugins = [x for x in ['a']]\ndef test_p(): assert True\n",
            "domains/trading/src/trading_pkg/star_loader.py": "def load(opts): return __import__('pkg', **opts)\n",
            "domains/execution/src/execution_pkg/test_loader.py": "M = __import__('tests', fromlist=['unit.helper'])\n",
            "utils/helper.py": "ROOT_UTIL = 1\n",
            "tests/unit/helper.py": "H = 1\n",
            "tests/unit/research/helper_x.py": "X = 1\n",
            "docs/guide.md": "# Guide v1\n",
        },
        "add dynamic imports, source tests-fromlist import, and root utils/helper.py",
    )
    # Strict collect_test_cache_inputs stays fail-closed (None); opt-in fallback sets has_dynamic_imports=True
    assert collect_test_cache_inputs(repo, c1, [test_dyn], require_complete=True) is None
    analysis = analyze_test_cache_inputs(repo, c1, [test_dyn], require_complete=True, allow_dynamic_fallback=True)
    assert analysis is not None and analysis.has_dynamic_imports is True

    c_fe = _commit(repo, {"apps/web/src/App.tsx": "export const App = () => 42;\n"}, "edit frontend")
    c_docs = _commit(repo, {"docs/guide.md": "# Guide v2\n"}, "edit docs")
    c_utils = _commit(repo, {"utils/helper.py": "ROOT_UTIL = 2\n"}, "edit root utils/helper.py")
    c_helper = _commit(repo, {"tests/unit/helper.py": "H = 2\n"}, "edit test helper")

    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()
    ws = WorkspaceManager(tmp_path / "ws")

    def fast_for(sha: str, changed: tuple[str, ...]):
        rs = prov.build_run_spec(spec, aggregate_key="task:dyn", commit_sha=sha, changed_files=changed, mode="targeted")
        return next(c for c in rs.commands if c.name == "fast")

    # Test dynamic imports, source `__import__('pkg', **opts)`, and source `__import__('tests', fromlist=['unit.helper'])`
    for target in (
        test_dyn,
        "domains/research/tests/test_plugins_dyn.py",
        "domains/trading/tests/test_orders.py",
        "domains/execution/tests/test_router.py",
    ):
        f1 = fast_for(c1, (target,))
        assert {"domains/research/src", "domains/trading/src", "src", "tests", "utils"} <= set(f1.input_paths)
        assert "apps/web" not in f1.input_paths and "docs" not in f1.input_paths
        h1 = ws.subtree_hash("mono", repo, c1, f1.input_paths)
        assert h1 == ws.subtree_hash("mono", repo, c_fe, fast_for(c_fe, (target,)).input_paths)
        assert h1 == ws.subtree_hash("mono", repo, c_docs, fast_for(c_docs, (target,)).input_paths)
        h_utils = ws.subtree_hash("mono", repo, c_utils, fast_for(c_utils, (target,)).input_paths)
        assert h1 != h_utils
        assert h_utils != ws.subtree_hash("mono", repo, c_helper, fast_for(c_helper, (target,)).input_paths)

    # Full-repo `git ls-tree` failure during dynamic fallback MUST fail closed with input_paths == ()
    import dcp.plugins.python_monorepo_cache as cache_mod
    real_run_git_raw = cache_mod._run_git_raw
    monkeypatch.setattr(
        cache_mod,
        "_run_git_raw",
        lambda rp, args, **kw: None if list(args[:4]) == ["ls-tree", "-r", "--name-only", "-z"] else real_run_git_raw(rp, args, **kw),
    )
    assert fast_for(c1, (test_dyn,)).input_paths == ()
    monkeypatch.setattr(cache_mod, "_run_git_raw", real_run_git_raw)

    # Non-workspace repository dynamic fallback also covers root utils/helper.py while excluding docs
    nw_repo = tmp_path / "non_ws_dyn"
    _init_repo(nw_repo)
    nw1 = _commit(
        nw_repo,
        {
            "pyproject.toml": '[project]\nname = "plain-app"\n',
            "src/app/__init__.py": "",
            "utils/helper.py": "U = 1\n",
            "docs/readme.md": "v1\n",
            "tests/unit/test_dyn.py": "import importlib\ndef test_d(): importlib.import_module(name)\n",
        },
        "seed non-workspace dynamic",
    )
    nw_docs = _commit(nw_repo, {"docs/readme.md": "v2\n"}, "edit docs")
    nw_utils = _commit(nw_repo, {"utils/helper.py": "U = 2\n"}, "edit root utils")
    nw_spec = _make_spec(nw_repo)

    def nw_fast(sha: str):
        rs = prov.build_run_spec(
            nw_spec, aggregate_key="task:nwd", commit_sha=sha, changed_files=("tests/unit/test_dyn.py",), mode="targeted",
        )
        return next(c for c in rs.commands if c.name == "fast")

    fnw1 = nw_fast(nw1)
    assert {"src", "tests", "utils"} <= set(fnw1.input_paths) and "docs" not in fnw1.input_paths
    hnw1 = ws.subtree_hash("nwd", nw_repo, nw1, fnw1.input_paths)
    assert hnw1 == ws.subtree_hash("nwd", nw_repo, nw_docs, nw_fast(nw_docs).input_paths)
    assert hnw1 != ws.subtree_hash("nwd", nw_repo, nw_utils, nw_fast(nw_utils).input_paths)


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
    # Skewed 30+6 domains bypass fast-domain-* and balance cleanly into 18+18 via file-level LPT
    for max_shards in (2, 3):
        shards = partition_targeted_fast_tests(
            tests, threshold=20, max_shards=max_shards, layout_members=("domains/orders", "domains/catalog"),
        )
        assert [name for name, _ in shards] == ["fast-shard-1", "fast-shard-2"]
        assert sorted(len(s) for _, s in shards) == [18, 18]
        assert {t for _, s in shards for t in s} == set(tests)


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


def test_partition_fixes_cross_bucket_skew_and_spreads_heavy_files_by_lpt_weight() -> None:
    # 1. Cross-bucket 48+6+6 and 48+12 skew both balance cleanly to [30, 30]
    for skewed in (
        [
            *[f"tests/unit/alpha/test_a_{i:02d}.py" for i in range(48)],
            *[f"tests/unit/beta/test_b_{i:02d}.py" for i in range(6)],
            *[f"tests/unit/gamma/test_g_{i:02d}.py" for i in range(6)],
        ],
        [
            *[f"tests/unit/alpha/test_a_{i:02d}.py" for i in range(48)],
            *[f"tests/unit/beta/test_b_{i:02d}.py" for i in range(12)],
        ],
    ):
        shards = partition_targeted_fast_tests(skewed, threshold=20, max_shards=2, legacy_fast_roots=("tests/unit",))
        assert sorted(len(s) for _, s in shards) == [30, 30]
        assert {t for _, s in shards for t in s} == set(skewed)

    # 2. Multi-bucket [10,9,8], [4], [4], [4] packs into optimal 14 / 13 / 12 via file-level LPT
    asym = [
        "tests/unit/big/test_10.py",
        "tests/unit/big/test_09.py",
        "tests/unit/big/test_08.py",
        "tests/unit/s1/test_4a.py",
        "tests/unit/s2/test_4b.py",
        "tests/unit/s3/test_4c.py",
    ]
    asym_w = {
        "tests/unit/big/test_10.py": 10,
        "tests/unit/big/test_09.py": 9,
        "tests/unit/big/test_08.py": 8,
        "tests/unit/s1/test_4a.py": 4,
        "tests/unit/s2/test_4b.py": 4,
        "tests/unit/s3/test_4c.py": 4,
    }
    shards_asym = partition_targeted_fast_tests(
        asym, threshold=2, max_shards=3, legacy_fast_roots=("tests/unit",), file_weights=asym_w,
    )
    assert sorted(sum(asym_w[p] for p in s) for _, s in shards_asym) == [12, 13, 14]

    # 3. Single directory with 4 giant files (460KB/315KB/203KB/54KB) + 56 small files
    heavy = [
        "tests/unit/core/test_00_giant_a.py",
        "tests/unit/core/test_01_giant_b.py",
        "tests/unit/core/test_02_giant_c.py",
        "tests/unit/core/test_03_large_d.py",
    ]
    small = [f"tests/unit/core/test_small_{i:02d}.py" for i in range(56)]
    weights = {heavy[0]: 460_000, heavy[1]: 315_000, heavy[2]: 203_000, heavy[3]: 54_000, **{p: 5_000 for p in small}}
    shards_w = partition_targeted_fast_tests(
        heavy + small, threshold=20, max_shards=3, legacy_fast_roots=("tests/unit",), file_weights=weights,
    )
    assert len(shards_w) == 3 and {t for _, s in shards_w for t in s} == set(heavy + small)
    assert len({idx for idx, (_, s) in enumerate(shards_w) for g in heavy[:3] if g in s}) == 3
    shard_weights = [sum(weights[p] for p in s) for _, s in shards_w]
    assert max(shard_weights) <= 470_000 and min(shard_weights) >= 410_000
    assert partition_targeted_fast_tests(
        list(reversed(heavy + small)), threshold=20, max_shards=3, legacy_fast_roots=("tests/unit",), file_weights=weights,
    ) == shards_w

    # 4. Skewed domain weights (>2x) skip fast-domain-* and balance via LPT
    dom_tests = [
        *[f"domains/research/tests/test_r_{i:02d}.py" for i in range(6)],
        *[f"domains/trading/tests/test_t_{i:02d}.py" for i in range(6)],
    ]
    dom_w = {"domains/research/tests/test_r_00.py": 200_000, "domains/research/tests/test_r_01.py": 180_000, **{p: 2_000 for p in dom_tests[2:]}}
    dom_shards = partition_targeted_fast_tests(
        dom_tests, threshold=10, max_shards=2, layout_members=("domains/research", "domains/trading"), file_weights=dom_w,
    )
    assert [name for name, _ in dom_shards] == ["fast-shard-1", "fast-shard-2"]
    dom_sw = [sum(dom_w[p] for p in s) for _, s in dom_shards]
    assert max(dom_sw) / min(dom_sw) < 1.2


def test_read_git_blob_sizes_and_build_run_spec_spreads_real_large_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _seed_workspace_repo(repo)
    giants = [
        ("domains/research/tests/test_00_heavy_a.py", 120_000),
        ("domains/research/tests/test_01_heavy_b.py", 95_000),
        ("domains/research/tests/test_02_heavy_c.py", 80_000),
    ]
    files = {
        rel: "from research_pkg.signal import score\n" + ("# " + "x" * 98 + "\n") * (sz // 100) + "def test_ok(): assert score() > 0\n"
        for rel, sz in giants
    }
    small_paths = [f"domains/research/tests/test_small_{i:02d}.py" for i in range(15)]
    for rel in small_paths:
        files[rel] = "from research_pkg.signal import score\ndef test_ok(): assert score() > 0\n"
    sha = _commit(repo, files, "add real large and small tests")

    all_paths = [p for p, _ in giants] + small_paths
    sizes = read_git_blob_sizes(repo, sha, all_paths)
    assert set(sizes) == set(all_paths) and all(sizes[rel] >= sz for rel, sz in giants)
    assert read_git_blob_sizes(tmp_path / "missing", sha, all_paths) == {}
    assert read_git_blob_sizes(repo, "0" * 40, all_paths) == {}

    rs = PythonMonorepoVerifyProvider().build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 6, "max_targeted_fast_shards": 3}),
        aggregate_key="task:weighted",
        commit_sha=sha,
        changed_files=tuple(all_paths),
        mode="targeted",
    )
    shard_cmds = [c for c in rs.commands if c.name.startswith("fast-shard-")]
    assert [c.name for c in shard_cmds] == ["fast-shard-1", "fast-shard-2", "fast-shard-3"]
    assert len({idx for idx, cmd in enumerate(shard_cmds) for g, _ in giants if g in _pytest_targets(cmd.argv)}) == 3

    # Below threshold: read_git_blob_sizes is not called at all
    import dcp.plugins.python_monorepo as pm_mod
    monkeypatch.setattr(pm_mod, "read_git_blob_sizes", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not be called")))
    rs_below = PythonMonorepoVerifyProvider().build_run_spec(
        _make_spec(repo, {"targeted_fast_shard_threshold": 50, "max_targeted_fast_shards": 3}),
        aggregate_key="task:below",
        commit_sha=sha,
        changed_files=tuple(all_paths),
        mode="targeted",
    )
    assert [c.name for c in rs_below.commands] == ["fast"]

