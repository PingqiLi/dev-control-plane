"""Coverage of timing capture, commit-stable planning and targeted PG shards."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from dcp.core.contracts import StepResult, VerificationResult
from dcp.core.db import StateDB
from dcp.core.errors import ValidationError
from dcp.core.test_events import parse_pytest_events_dir
from dcp.core.test_failures import ingest_verification_result
from dcp.core.test_timings import (
    active_file_timings,
    load_file_timings,
    normalize_lane_family,
    record_step_file_timings,
)
from dcp.core.verify_policy import validate_verify
from dcp.executors.pytest_event_plugin import _EventStreamPlugin
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.verify import VerificationService
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.python_monorepo_sharding import (
    partition_targeted_integration_tests,
    resolve_shard_file_weights,
)
from test_python_monorepo_cache_and_sharding import _commit, _init_repo, _make_spec


def test_file_durations_include_all_phases_and_deduplicate_xdist(tmp_path):
    plugin = _EventStreamPlugin(events_dir=str(tmp_path), worker="gw0", xdist_mode="worker")
    try:
        for phase, duration in (("setup", 1.1), ("call", 2.2), ("teardown", 0.333)):
            plugin.pytest_runtest_logreport(SimpleNamespace(
                nodeid="a.py::test_ok", when=phase, passed=True, duration=duration,
            ))
    finally:
        plugin.close()

    failed = dict(event="test_report", nodeid="a.py::test_err", worker="gw1", attempt=1,
                  phase="call", outcome="failed", duration=3)
    events = [
        dict(failed, source="controller", duration=50, ts=1),
        dict(failed, source="worker", ts=2),
        dict(failed, attempt=2, duration=1),
        dict(failed, attempt=2, source="controller", duration=70, ts=3),
        dict(failed, worker="gw2", duration=2),
        dict(failed, nodeid="b.py::test_skip", phase="setup", outcome="skipped", duration=0.1),
        dict(failed, nodeid="b.py::test_skip", phase="teardown", outcome="passed", duration=0.1),
        dict(failed, nodeid="b.py::test_xfail", outcome="xfail", duration=0.2),
        dict(failed, nodeid="<unknown:fast>"),
        dict(failed, nodeid=""),
        dict(failed, event="collect_error", nodeid="bad.py"),
    ]
    path = tmp_path / "events-other.ndjson"
    path.write_text("\n".join(map(json.dumps, events)))
    summary, payload = parse_pytest_events_dir(tmp_path, step_name="fast", exit_code=1)
    assert summary["file_durations"] == {"a.py": 9.63, "b.py": 0.4}
    assert payload["passed_nodeids"] == ["a.py::test_ok"]


def test_untimed_summary_is_unchanged(tmp_path):
    (tmp_path / "events-main.ndjson").write_text(
        '{"event":"test_report","nodeid":"a.py::test_ok","outcome":"passed"}'
    )
    summary, _ = parse_pytest_events_dir(tmp_path, step_name="fast", exit_code=0)
    assert "file_durations" not in summary


def _step(name, timings, *, cached=False):
    return StepResult(name, ("pytest",), 0, 1.0, cached=cached, test_summary={"file_durations": timings})


def test_ewma_persists_previous_commit_across_shards(tmp_path):
    path = tmp_path / "timings.db"
    conn = sqlite3.connect(path)
    assert load_file_timings(conn, "demo") == {}
    assert normalize_lane_family("integration-nopg") == "integration-nopg"
    record_step_file_timings(conn, "demo", [_step("fast-domain-a", {"t": 10})], commit_sha="A", now=1)
    assert load_file_timings(conn, "demo", exclude_commit_sha="A") == {}
    record_step_file_timings(conn, "demo", [
        _step("fast-shard-1", {"t": 20, "new": 2}),
        _step("fast-shard-2", {"t": 1}),
        _step("fast", {"t": 500}, cached=True),
        _step("integration-shard-1", {"t": 30}),
    ], commit_sha="B", now=2)
    conn.commit()
    conn.close()
    with sqlite3.connect(path) as conn:
        assert load_file_timings(conn, "demo", exclude_commit_sha="B") == {"t": 10}
        assert load_file_timings(conn, "demo", lane_family="fast") == {"t": pytest.approx(9.125), "new": 2}
        assert load_file_timings(conn, "demo", lane_family="integration") == {"t": 30}
        assert load_file_timings(conn, "other") == {}
        assert conn.execute(
            "SELECT max_seconds, sample_count, updated_at FROM test_file_timings "
            "WHERE lane_family = 'fast' AND test_file = 't'"
        ).fetchone() == (20, 3, 2)


def test_shard_weights_and_min_seconds():
    sizes = {"a": 10, "b": 20, "c": 40}
    assert resolve_shard_file_weights("abc", file_timings={}, blob_sizes=sizes) == sizes
    assert resolve_shard_file_weights(
        "abcd", file_timings={"a": 1, "b": 4}, blob_sizes=sizes,
    ) == {"a": 1000, "b": 4000, "c": 6000, "d": 2500}
    assert resolve_shard_file_weights("ab", file_timings={"a": 0}, blob_sizes=None) == {"a": 1, "b": 1}
    partition = partition_targeted_integration_tests
    for threshold, limit in ((0, 2), (2, 1), (5, 2)):
        assert not partition("abcd", threshold=threshold, max_shards=limit)
    assert not partition("a", threshold=1)
    times = dict(a=1, b=2, c=3, d=4)
    assert not partition("abcd", threshold=2, file_timings=times, min_seconds=11)
    assert partition("dcba", threshold=2, file_timings=times, min_seconds=10) == (
        ("integration-shard-1", ("a", "d")), ("integration-shard-2", ("b", "c")),
    )
    assert len(partition("abcde", threshold=2, max_shards=3, file_timings=times, min_seconds=99)) == 3


@pytest.mark.parametrize(("key", "value"), [
    ("targeted_integration_shard_threshold", -1),
    ("targeted_integration_shard_threshold", True),
    ("max_targeted_integration_shards", 0),
    ("max_targeted_integration_shards", 1.5),
    ("targeted_integration_shard_min_seconds", -1),
    ("targeted_integration_shard_min_seconds", float("nan")),
    ("targeted_integration_shard_min_seconds", float("inf")),
])
def test_invalid_shard_policy(key, value):
    with pytest.raises(ValidationError, match=key):
        validate_verify({key: value}, generic=False)


def test_plan_digest_stable_for_same_commit_and_next_commit_uses_timings(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    tests = tuple(f"tests/{kind}/test_{i}.py" for kind in ("unit", "integration") for i in range(4))
    sha = _commit(repo, {p: "def test_ok(): pass\n" for p in tests}, "tests")
    next_sha = _commit(repo, {"notes.txt": "next"}, "next")
    spec = _make_spec(repo, {"targeted_fast_shard_threshold": 2, "targeted_integration_shard_threshold": 2})
    db = StateDB(tmp_path / "state.db")
    service = VerificationService(db, WorkspaceManager(tmp_path / "ws"))
    provider = PythonMonorepoVerifyProvider()

    def wrapped(spec, **kwargs):
        assert "file_timings" not in kwargs
        return provider.build_run_spec(spec, **kwargs)

    def plan(commit):
        return service.build_run_spec(
            spec, SimpleNamespace(verify=SimpleNamespace(build_run_spec=wrapped)),
            aggregate_key="task:timings", commit_sha=commit, changed_files=tests,
        )

    with db.write() as conn:
        record_step_file_timings(conn, spec.project_id, [
            _step("fast", dict.fromkeys(tests[:4], 1)),
            _step("integration", dict.fromkeys(tests[4:], 1)),
        ], commit_sha="prior", now=1)
    before = plan(sha)
    with db.write() as conn:
        steps = tuple(_step(cmd.name, {p: (100 if p.endswith("_0.py") else 1)
                                      for p in tests if p in cmd.argv}) for cmd in before.commands)
        ingest_verification_result(conn, VerificationResult(
            "run", spec.project_id, "task:timings", sha, "local_sandbox", "passed", steps, 1.0,
        ))
    assert plan(sha).plan_digest == before.plan_digest
    after = plan(next_sha)
    assert active_file_timings.get() is None
    for family, heavy in (("fast", tests[0]), ("integration", tests[4])):
        name = f"{family}-shard-1"
        assert len(set(tests).intersection(next(c.argv for c in before.commands if c.name == name))) == 2
        assert set(tests).intersection(next(c.argv for c in after.commands if c.name == name)) == {heavy}


def test_pg_shards_split_after_nopg_and_inherit_policy(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    tests = tuple(f"tests/integration/test_{i}_pg.py" for i in range(4))
    pure = "tests/integration/test_local.py"
    sha = _commit(repo, {
        **{p: "def test_db(): pass\n" for p in tests},
        pure: 'POSTGRES_URL = "unused"\n',
        "tests/integration/conftest.py": "",
        "alembic/env.py": "",
    }, "integration")
    provider = PythonMonorepoVerifyProvider()
    kwargs = dict(aggregate_key="task:pg", commit_sha=sha, changed_files=(*tests, pure))
    config = {"split_non_pg_integration": True}
    assert {c.name for c in provider.build_run_spec(_make_spec(repo, config), **kwargs).commands} == {
        "integration-nopg", "integration",
    }
    spec = _make_spec(repo, {
        **config, "targeted_integration_shard_threshold": 2, "migration_extra_prefixes": ["alembic/"],
        "lane_stages": {"integration": 3}, "lane_resources": {"integration": {"cpus": "4", "pg_memory": "2g"}},
        "lane_timeouts": {"integration": 900}, "lane_images": {"integration": "ci:test"},
        "pg_url_env": "TEST_DSN", "pg_url_scheme": "postgresql+asyncpg",
        "pytest_integration_argv": ["pytest", "-n", "4", "--maxschedchunk=2"],
    })
    plan = provider.build_run_spec(spec, **kwargs, file_timings={"integration": dict(zip(tests, (9, 2, 3, 4)))})
    assert "targeted_integration_sharded:2:4" in plan.reasons
    local, first, second = plan.commands
    assert local.name == "integration-nopg" and not local.needs_postgres and pure in local.argv
    for i, (cmd, expected) in enumerate(((first, tests[:1]), (second, tests[1:])), 1):
        assert cmd.name == f"integration-shard-{i}" and cmd.needs_postgres
        assert (cmd.stage, cmd.cpus, cmd.pg_memory, cmd.timeout_seconds, cmd.docker_image) == (3, "4", "2g", 900, "ci:test")
        assert (cmd.pg_url_env, cmd.pg_url_scheme) == ("TEST_DSN", "postgresql+asyncpg")
        assert cmd.argv == ("pytest", *expected)
        assert {"alembic", "tests/integration/conftest.py"} <= set(cmd.input_paths)
        assert set(cmd.input_paths).intersection((*tests, pure)) == set(expected)


def test_only_literal_unused_url_spans_can_move_to_nopg(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    nopg = [
        'POSTGRES_URL = "unused"',
        'config(postgres_url="Unused-isolated")',
        'cfg = {"POSTGRES_URL": "UNUSED_test"}',
        'os.environ["POSTGRES_URL"] = "unused"',
        'monkeypatch.setenv("POSTGRES_URL", "unused")',
        'label = "é"; config(TEST_DSN="unused")',
        'pg_url_env: str = "unused-local"',
    ]
    pg = [
        'POSTGRES_URL = "postgresql://db"',
        'POSTGRES_URL = var',
        'POSTGRES_URL: "sqlite://local" = var',
        'config(postgres_url=f"unused-{value}")',
        'cfg = {"POSTGRES_URL": value}',
        'monkeypatch.setenv("POSTGRES_URL", value)',
        'POSTGRES_URL = "unused"; os.getenv("POSTGRES_URL")',
        'config(postgres_url="unused", other=pg_engine)',
        'cfg = {"POSTGRES_URL": "unused", "url": "postgresql://db"}',
        'POSTGRES_URL = "unusedish"',
        'def test_db(client): pass',
    ]
    tests = {f"tests/integration/test_case_{i}.py": body + "\n" for i, body in enumerate(nopg + pg)}
    sha = _commit(repo, {
        **tests, "tests/integration/conftest.py": "import pytest\n@pytest.fixture\ndef client(): return pg_engine\n",
    }, "sentinels")
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        _make_spec(repo, {"split_non_pg_integration": True, "pg_url_env": "TEST_DSN"}),
        aggregate_key="task:pg", commit_sha=sha, changed_files=tuple(tests),
    )
    local, database = plan.commands
    assert local.name == "integration-nopg" and database.name == "integration"
    assert set(tests).intersection(local.argv) == set(list(tests)[:len(nopg)])
    assert set(tests).intersection(database.argv) == set(list(tests)[len(nopg):])
