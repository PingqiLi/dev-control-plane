"""Exercise declaration-based PostgreSQL routing against the candidate Git tree."""

import ast

import pytest

from dcp.core.errors import ValidationError
from dcp.core.verify_policy import validate_verify
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.python_monorepo_pg_tokens import declares_no_pg
from test_python_monorepo_cache_and_sharding import _commit, _init_repo, _make_spec


@pytest.mark.parametrize("value", [True, 1, [], "not valid", "", "class", "needs.db"])
def test_invalid_flag_rejected_at_registration(value):
    with pytest.raises(ValidationError, match="pg_requirement_flag"):
        validate_verify({"strategy": "python_monorepo", "pg_requirement_flag": value}, generic=True)


@pytest.mark.parametrize("source", [
    "", "# NEEDS_DB = False", "'NEEDS_DB = False'", "NEEDS_DB = 0", "NEEDS_DB = None",
    "NEEDS_DB = bool()", "NEEDS_DB = other = False", "if env: NEEDS_DB = False",
    "def configure(): NEEDS_DB = False", "NEEDS_DB = False\nNEEDS_DB = True",
    "NEEDS_DB = False\nif enabled: NEEDS_DB = True", "NEEDS_DB = False\ndel NEEDS_DB",
    "NEEDS_DB = False\nfrom defaults import NEEDS_DB", "NEEDS_DB = False\nfrom defaults import *",
    "NEEDS_DB = False\nglobals()['NEEDS_DB'] = True", "NEEDS_DB = False\nclass NEEDS_DB: pass",
    "NEEDS_DB = False\nfor NEEDS_DB in values: pass",
])
def test_ambiguous_opt_out_keeps_pg(source):
    assert not declares_no_pg(ast.parse(source), "NEEDS_DB")


def test_provider_checks_committed_flag_before_pg_sharding(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    local, typed, absent, dynamic, requires, driver, fixture = (
        f"tests/integration/test_{name}.py"
        for name in ("local", "typed", "absent", "dynamic", "requires", "driver", "fixture")
    )
    flag = "NEEDS_DB = False\n"
    tests = {
        local: flag, typed: "NEEDS_DB: bool = False\n", absent: "",
        dynamic: "NEEDS_DB = configured()\n", requires: "NEEDS_DB = True\n",
        driver: flag + "import psycopg\n", fixture: flag + "def test_db(database): pass\n",
    }
    sha = _commit(repo, {
        "tests/integration/conftest.py": (
            "import pytest\n@pytest.fixture\ndef database():\n    import psycopg\n    return psycopg\n"
        ),
        **{path: body + "def test_ok(): pass\n" for path, body in tests.items()},
    }, "candidate")
    (repo / absent).write_text(flag)
    (repo / local).write_text("NEEDS_DB = True\n")
    provider = PythonMonorepoVerifyProvider()

    def plan(paths, **extra):
        spec = _make_spec(repo, {
            "split_non_pg_integration": True, "targeted_integration_shard_threshold": 2,
            "max_targeted_integration_shards": 2, **extra,
        })
        return provider.build_run_spec(
            spec, aggregate_key="task:module", commit_sha=sha, changed_files=tuple(paths),
        )

    legacy = plan(tests)
    assert absent in next(c.argv for c in legacy.commands if c.name == "integration-nopg")
    selected = plan(tests, pg_requirement_flag="NEEDS_DB")
    lanes = [c for c in selected.commands if c.name.startswith("integration")]
    assert len(lanes) == 3
    assert sorted(p for c in lanes for p in c.argv if p in tests) == sorted(tests)
    assert set(next(c.argv for c in lanes if not c.needs_postgres)).intersection(tests) == {local, typed}
    assert all(c.needs_postgres for c in lanes if c.name.startswith("integration-shard-"))
    assert {r for r in selected.reasons if r.startswith("integration_pg_required:")} == {
        f"integration_pg_required:NEEDS_DB:{path}" for path in (absent, dynamic, requires)
    }
    only_pg = plan([absent], pg_requirement_flag="NEEDS_DB")
    assert f"integration_pg_required:NEEDS_DB:{absent}" in only_pg.reasons
    assert not any(c.name == "integration-nopg" for c in only_pg.commands)
    assert any(c.needs_postgres and absent in c.argv for c in only_pg.commands)
