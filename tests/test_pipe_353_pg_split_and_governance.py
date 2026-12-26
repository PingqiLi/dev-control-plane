"""Tests for PIPE-353: precise PG integration splitting (markers/comments/conftest hooks)
and targeted governance test selection + `core_governance_input_paths` split.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, ValidationError
from dcp.plugins import PythonMonorepoPreset, PythonMonorepoVerifyProvider
from dcp.plugins.python_monorepo import classify_monorepo_changes
from dcp.plugins.python_monorepo_lanes import (
    DEFAULT_PG_INTEGRATION_MARKERS,
    _analyze_conftest,
    partition_integration_tests_for_pg,
)
from test_land_fencing import _git


def _seed_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path, str]:
    bare = tmp_path / "mono.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "DCP Test")
    for rel, content in files.items():
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "seed")
    _git(work, "push", "origin", "main")
    return bare, work, _git(work, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# AC 1: Markers without generic SQLAlchemy false positives + comment/docstring stripping
# ---------------------------------------------------------------------------


def test_default_pg_markers_exclude_generic_sqlalchemy_terms() -> None:
    lowered = {m.casefold() for m in DEFAULT_PG_INTEGRATION_MARKERS}
    for generic_term in ("create_async_engine", "async_session", "db_session", "db_engine"):
        assert generic_term not in lowered
    for pg_term in ("psycopg", "asyncpg", "postgresql", "postgres", "database_url", "pg_url", "alembic", "initdb"):
        assert pg_term in lowered


def test_pg_split_ignores_comments_docstrings_and_sqlite_configs_while_catching_real_pg(
    tmp_path: Path,
) -> None:
    bare, _, sha = _seed_repo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
            "tests/__init__.py": "",
            "tests/conftest.py": (
                "import pytest\n"
                "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine\n\n"
                "@pytest.fixture\n"
                "def sqlite_session_factory():\n"
                "    engine = create_async_engine('sqlite+aiosqlite:///:memory:')\n"
                "    return async_sessionmaker(engine, expire_on_commit=False)\n\n"
                "@pytest.fixture\n"
                "def in_memory_engine_factory():\n"
                "    return lambda url: create_async_engine('sqlite+aiosqlite:///:memory:')\n"
            ),
            "tests/integration/__init__.py": "",
            "tests/integration/test_sqlite_only.py": (
                '"""Pure SQLite integration test — no postgres or postgresql needed."""\n'
                "from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine\n\n"
                "# Unlike PostgreSQL / psycopg / asyncpg, this runs entirely in-memory.\n"
                "YAML_CFG = '''\n"
                "storage:\n"
                '  postgres_url: "sqlite+aiosqlite:///:memory:"\n'
                "'''\n\n"
                "def test_in_memory(sqlite_session_factory, in_memory_engine_factory):\n"
                '    """Docstring mentioning DATABASE_URL and alembic must not trigger PG."""\n'
                "    cfg = dict(postgres_url=None)\n"
                "    assert sqlite_session_factory and in_memory_engine_factory and cfg['postgres_url'] is None\n"
            ),
            "tests/integration/test_mixed_pg.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def account_sqlite():\n"
                "    return 'sqlite+aiosqlite:///:memory:'\n\n"
                "def make_real_pg():\n"
                "    return 'postgresql+asyncpg://localhost/test'\n\n"
                "def test_pg_case():\n"
                "    assert make_real_pg().startswith('postgresql')\n"
            ),
            "tests/integration/test_imports_only_sqlite_fixture.py": (
                "from tests.integration.test_mixed_pg import account_sqlite\n\n"
                "def test_uses_sqlite(account_sqlite):\n"
                "    assert 'sqlite' in account_sqlite\n"
            ),
            "tests/integration/test_imports_pg_helper_from_pkg.py": (
                "from tests.integration.test_mixed_pg import make_real_pg\n\n"
                "def test_uses_pg_helper():\n"
                "    assert make_real_pg()\n"
            ),
            "tests/integration/test_reads_postgres_url_env.py": (
                "import os\n\n"
                "def test_env_read():\n"
                "    assert os.environ.get('POSTGRES_URL') or True\n"
            ),
            "tests/integration/test_named_pg15.py": (
                "def test_by_suffix():\n"
                "    assert True\n"
            ),
            "tests/integration/test_syntax_err.py": (
                "def test_broken(:\n"
            ),
        },
    )

    candidates = (
        "tests/integration/test_sqlite_only.py",
        "tests/integration/test_mixed_pg.py",
        "tests/integration/test_imports_only_sqlite_fixture.py",
        "tests/integration/test_imports_pg_helper_from_pkg.py",
        "tests/integration/test_reads_postgres_url_env.py",
        "tests/integration/test_named_pg15.py",
        "tests/integration/test_syntax_err.py",
    )
    pg, nopg = partition_integration_tests_for_pg(
        bare,
        sha,
        candidates,
        test_roots=("tests", "tests/integration"),
        migration_prefixes=("migrations/", "db/schema/"),
    )
    assert set(nopg) == {
        "tests/integration/test_sqlite_only.py",
        "tests/integration/test_imports_only_sqlite_fixture.py",
    }
    assert set(pg) == {
        "tests/integration/test_mixed_pg.py",
        "tests/integration/test_imports_pg_helper_from_pkg.py",
        "tests/integration/test_reads_postgres_url_env.py",
        "tests/integration/test_named_pg15.py",
        "tests/integration/test_syntax_err.py",
    }


# ---------------------------------------------------------------------------
# AC 2: _analyze_conftest env-gated hooks, constants/dataclasses & fail-closed guards
# ---------------------------------------------------------------------------


def test_analyze_conftest_env_gated_hooks_and_constants_vs_fail_closed(tmp_path: Path) -> None:
    lowered = tuple(m.casefold() for m in (*DEFAULT_PG_INTEGRATION_MARKERS, "CUSTOM_TEST_PG_URL"))

    # 1. Env-gated pytest_configure/pytest_sessionfinish + module constants/dataclass + non-autouse PG fixtures
    safe_conftest = (
        '"""Integration fixtures requiring Postgres only when explicitly requested."""\n'
        "from dataclasses import dataclass\n"
        "import os\n"
        "import pytest\n\n"
        "_DEFAULT_PG_URL = 'postgresql+asyncpg://user:pass@127.0.0.1:5432/app'\n"
        "_HEAVY_PATTERNS: tuple[str, ...] = ('test_heavy_pg.py',)\n\n"
        "@dataclass(frozen=True)\n"
        "class PgBundle:\n"
        "    base_url: str\n\n"
        "def _ensure_pg_db(url: str) -> None:\n"
        "    assert url.startswith('postgresql')\n\n"
        "def pytest_configure(config) -> None:\n"
        "    worker = os.environ.get('PYTEST_XDIST_WORKER')\n"
        "    if not worker:\n"
        "        return\n"
        "    _ensure_pg_db(_DEFAULT_PG_URL)\n\n"
        "def pytest_sessionfinish(session, exitstatus) -> None:\n"
        "    if not os.environ.get('CUSTOM_TEST_PG_URL'):\n"
        "        return\n"
        "    _ensure_pg_db(os.environ['CUSTOM_TEST_PG_URL'])\n\n"
        "def pytest_collection_modifyitems(config, items) -> None:\n"
        "    if not getattr(config, 'workerinput', None):\n"
        "        return\n"
        "    items[:] = [i for i in items if i.name not in _HEAVY_PATTERNS] + [i for i in items if i.name in _HEAVY_PATTERNS]\n\n"
        "@pytest.fixture(scope='session')\n"
        "def _pg_worker_template():\n"
        "    return _DEFAULT_PG_URL\n\n"
        "@pytest.fixture\n"
        "def app_pg_bundle(_pg_worker_template):\n"
        "    return PgBundle(base_url=_pg_worker_template)\n\n"
        "@pytest.fixture\n"
        "def pure_clock():\n"
        "    return 42\n"
    ).encode("utf-8")
    forces, pg_fixtures = _analyze_conftest(safe_conftest, lowered)
    assert forces is False
    assert {"_pg_worker_template", "app_pg_bundle"} <= pg_fixtures
    assert "pure_clock" not in pg_fixtures

    # 2. Child conftest inherits parent PG fixture transitively
    child_conftest = (
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def derived_case(app_pg_bundle):\n"
        "    return app_pg_bundle\n\n"
        "@pytest.fixture\n"
        "def mem_helper():\n"
        "    return 'ok'\n"
    ).encode("utf-8")
    child_forces, child_fixtures = _analyze_conftest(
        child_conftest, lowered, inherited_pg_fixtures=pg_fixtures,
    )
    assert child_forces is False
    assert "derived_case" in child_fixtures
    assert "mem_helper" not in child_fixtures

    # 3. Fail-closed: unguarded pytest_configure directly calling PG helper forces all PG
    unguarded_hook = (
        "import pytest\n\n"
        "def _init_pg():\n"
        "    return 'postgresql://localhost/test'\n\n"
        "def pytest_configure(config):\n"
        "    _init_pg()\n"
    ).encode("utf-8")
    assert _analyze_conftest(unguarded_hook, lowered)[0] is True

    # 4. Fail-closed: autouse=True fixture depending on inherited PG fixture forces all PG
    autouse_child = (
        "import pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def reset_state(app_pg_bundle):\n"
        "    return app_pg_bundle\n"
    ).encode("utf-8")
    assert _analyze_conftest(autouse_child, lowered, inherited_pg_fixtures=pg_fixtures)[0] is True

    # 5. Fail-closed: unprotected top-level executable PG call forces all PG
    top_level_call = (
        "import psycopg\n"
        "CONN = psycopg.connect('postgresql://localhost/test')\n"
    ).encode("utf-8")
    assert _analyze_conftest(top_level_call, lowered)[0] is True

    # 6. End-to-end partition with conftest importing PG helper module does NOT poison pure test
    safe_lines = safe_conftest.decode("utf-8").splitlines(keepends=True)
    conftest_with_helper_import = (
        safe_lines[0]
        + "from tests.helpers.pg_target import resolve_pg\n"
        + "".join(safe_lines[1:])
    )
    bare, _, sha = _seed_repo(
        tmp_path,
        {
            "tests/helpers/pg_target.py": "import psycopg\ndef resolve_pg(): return 'postgresql://localhost/db'\n",
            "tests/integration/conftest.py": conftest_with_helper_import,
            "tests/integration/sub/conftest.py": child_conftest.decode("utf-8"),
            "tests/integration/sub/test_pure_sub.py": "def test_ok(mem_helper, pure_clock):\n    assert mem_helper and pure_clock\n",
            "tests/integration/sub/test_uses_derived.py": "def test_pg(derived_case):\n    assert derived_case\n",
        },
    )
    pg, nopg = partition_integration_tests_for_pg(
        bare,
        sha,
        (
            "tests/integration/sub/test_pure_sub.py",
            "tests/integration/sub/test_uses_derived.py",
        ),
        test_roots=("tests", "tests/integration"),
        pg_url_env="CUSTOM_TEST_PG_URL",
    )
    assert nopg == ("tests/integration/sub/test_pure_sub.py",)
    assert pg == ("tests/integration/sub/test_uses_derived.py",)


# ---------------------------------------------------------------------------
# AC 3: Targeted single governance test selection + core_governance_input_paths
# ---------------------------------------------------------------------------


def test_single_governance_test_selection_and_core_governance_input_paths(tmp_path: Path) -> None:
    bare, _, sha = _seed_repo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
            ".agents/policy.md": "rules\n",
            "src/demo/__init__.py": "",
            "src/demo/calc.py": "def add(a, b): return a + b\n",
            "tests/unit/test_calc.py": "from demo.calc import add\ndef test_add(): assert add(1, 2) == 3\n",
            "tests/governance_ci/conftest.py": "# shared gov fixtures\n",
            "tests/governance_ci/test_core_a.py": "def test_a(): assert True\n",
            "tests/governance_ci/test_core_b.py": "def test_b(): assert True\n",
            "tests/governance_ci/automation/test_local_ci.py": "def test_local_ci(): assert True\n",
            "tests/governance_ci/automation/test_other_guard.py": "def test_other(): assert True\n",
        },
    )

    # 1. Direct classify_monorepo_changes (no repo index): editing single gov test merges with core
    preset = PythonMonorepoPreset(
        governance_dir="tests/governance_ci",
        full_governance_prefixes=("tests/governance_ci/conftest.py",),
        core_governance_tests=(
            "tests/governance_ci/test_core_a.py",
            "tests/governance_ci/test_core_b.py",
        ),
        governance_input_paths=(".",),
        core_governance_input_paths=(
            ".agents",
            "pyproject.toml",
            "tests/governance_ci/test_core_a.py",
            "tests/governance_ci/test_core_b.py",
        ),
    )
    plan_single = classify_monorepo_changes(
        ("tests/governance_ci/automation/test_local_ci.py",),
        preset=preset,
    )
    assert "governance" in plan_single.lanes
    assert plan_single.targeted_governance_tests == (
        "tests/governance_ci/test_core_a.py",
        "tests/governance_ci/test_core_b.py",
        "tests/governance_ci/automation/test_local_ci.py",
    )

    # Editing unit test + single gov test must NOT skip governance due to tests_only!
    plan_mixed = classify_monorepo_changes(
        ("tests/unit/test_calc.py", "tests/governance_ci/automation/test_local_ci.py"),
        preset=preset,
    )
    assert "fast" in plan_mixed.lanes
    assert "governance" in plan_mixed.lanes
    assert "tests/governance_ci/automation/test_local_ci.py" in plan_mixed.targeted_governance_tests

    # Pure unit test edit still skips governance as before
    plan_unit_only = classify_monorepo_changes(("tests/unit/test_calc.py",), preset=preset)
    assert plan_unit_only.lanes == ("fast",)

    # 2. Full provider build_run_spec with `core_governance_input_paths` vs `governance_input_paths`
    spec = ProjectSpec(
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
                "repo_path": str(bare),
                "pytest_argv": ["pytest", "-q"],
                "governance_dir": "tests/governance_ci",
                "full_governance_prefixes": ["tests/governance_ci/conftest.py"],
                "core_governance_tests": [
                    "tests/governance_ci/test_core_a.py",
                    "tests/governance_ci/test_core_b.py",
                ],
                "governance_input_paths": ["."],
                "core_governance_input_paths": [
                    ".agents",
                    "pyproject.toml",
                    "tests/governance_ci/test_core_a.py",
                    "tests/governance_ci/test_core_b.py",
                ],
            }
        },
    )
    provider = PythonMonorepoVerifyProvider()

    # 2a. Normal source change -> Core governance uses `core_governance_input_paths` (NO "."!)
    rs_src = provider.build_run_spec(
        spec,
        aggregate_key="task:src",
        commit_sha=sha,
        changed_files=("src/demo/calc.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    gov_src = {c.name: c for c in rs_src.commands}["governance"]
    assert "tests/governance_ci/test_core_a.py" in gov_src.argv
    assert "tests/governance_ci/test_core_b.py" in gov_src.argv
    assert "tests/governance_ci" not in gov_src.argv
    assert "." not in gov_src.input_paths
    assert set(gov_src.input_paths) == {
        ".agents",
        "pyproject.toml",
        "tests/governance_ci/test_core_a.py",
        "tests/governance_ci/test_core_b.py",
    }

    # 2b. Single governance test edit -> runs core + edited gov test, NOT full directory,
    # and adds the edited gov test into `input_paths` without pulling in "."!
    rs_gov_one = provider.build_run_spec(
        spec,
        aggregate_key="task:gov-one",
        commit_sha=sha,
        changed_files=("tests/governance_ci/automation/test_local_ci.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    gov_one = {c.name: c for c in rs_gov_one.commands}["governance"]
    assert "tests/governance_ci/automation/test_local_ci.py" in gov_one.argv
    assert "tests/governance_ci/test_core_a.py" in gov_one.argv
    assert "tests/governance_ci/automation/test_other_guard.py" not in gov_one.argv
    assert "tests/governance_ci" not in gov_one.argv
    assert "." not in gov_one.input_paths
    assert "tests/governance_ci/automation/test_local_ci.py" in gov_one.input_paths
    assert ".agents" in gov_one.input_paths

    # 2c. Full governance trigger (conftest.py) -> runs full directory AND uses `governance_input_paths` (".")
    rs_gov_full = provider.build_run_spec(
        spec,
        aggregate_key="task:gov-full",
        commit_sha=sha,
        changed_files=("tests/governance_ci/conftest.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    gov_full = {c.name: c for c in rs_gov_full.commands}["governance"]
    assert "tests/governance_ci" in gov_full.argv
    assert "." in gov_full.input_paths

    # 2d. Explicit full mode -> runs full directory AND uses `governance_input_paths` (".")
    rs_mode_full = provider.build_run_spec(
        spec,
        aggregate_key="task:mode-full",
        commit_sha=sha,
        changed_files=("src/demo/calc.py",),
        source_repo_path=str(bare),
        mode="full",
    )
    gov_mode_full = {c.name: c for c in rs_mode_full.commands}["governance"]
    assert "tests/governance_ci" in gov_mode_full.argv
    assert "." in gov_mode_full.input_paths

    # 2e. Validation rejects malformed `core_governance_input_paths`
    bad_spec = ProjectSpec(
        project_id="bad",
        provider="local",
        host="localhost",
        repository_id="bad",
        repository_slug="org/bad",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"strategy": "python_monorepo", "core_governance_input_paths": ["../escape"]}},
    )
    with pytest.raises(ValidationError):
        provider.build_run_spec(bad_spec, aggregate_key="t", commit_sha=sha, changed_files=("src/demo/calc.py",))
