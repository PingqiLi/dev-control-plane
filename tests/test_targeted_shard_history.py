"""Task-local shard affinity never substitutes for lane-cache evidence."""

import json

import pytest

from dcp.core.contracts import StepResult
from dcp.core.db import StateDB
from dcp.core.projects import ProjectRegistry
from dcp.core.test_timings import LaneHint, active_lane_history, record_step_file_timings
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.verification_reuse import previous_targeted_lanes
from dcp.pipeline.verify import VerificationService
from dcp.plugins import default_registry
from dcp.plugins.python_monorepo_sharding import plan_targeted_shards
from test_python_monorepo_cache_and_sharding import _commit, _init_repo, _make_spec


@pytest.mark.parametrize("failed", [False, True])
def test_task_revisions_retain_argv_but_recheck_changed_failed_and_skipped_lanes(tmp_path, monkeypatch, failed):
    repo = tmp_path / "repo"
    _init_repo(repo)
    tests = tuple(f"tests/{kind}/test_{i}.py" for kind in ("unit", "integration") for i in range(8))
    helper = "tests/unit/support.py"
    initial = _commit(repo, {
        **dict.fromkeys(tests, "def test_ok(): pass\n"),
        tests[0]: "from tests.unit.support import VALUE\ndef test_ok(): assert VALUE\n",
        helper: "VALUE = 1\n",
        "packages/lib/src/lib/__init__.py": "",
    }, "selected tests")
    revised = _commit(repo, {"notes": "retry"} if failed else {helper: "VALUE = 2\n"}, "revision")
    config = {
        "targeted_fast_shard_threshold": 4, "targeted_integration_shard_threshold": 4,
        "lane_stages": {"fast-shard-1": 0, "fast-shard-2": 1, "integration": 2},
        "pytest_argv": ["pytest", "-n", "2", "-q"],
    }
    spec = _make_spec(repo, config)
    db = StateDB(tmp_path / "state.db")
    ProjectRegistry(db).register(spec)
    service = VerificationService(db, WorkspaceManager(tmp_path / "ws"))
    plugin = default_registry().get(spec.adapter)
    executed = []
    fail_once = failed

    def run(cmd, **kwargs):
        nonlocal fail_once
        executed.append(cmd.name)
        if fail_once and cmd.name == "fast-shard-2":
            fail_once = False
            return StepResult(cmd.name, cmd.argv, 1, 1.0), 0
        return StepResult(cmd.name, cmd.argv, 0, 1.0), 0

    monkeypatch.setattr(service.local_executor, "_run_one", run)
    args = dict(aggregate_key="task:revision", changed_files=(*tests, helper))
    original = service.build_run_spec(spec, plugin, commit_sha=initial, **args)
    first = service.run_for_project(spec, plugin, commit_sha=initial, **args)
    assert first.status == ("failed" if failed else "passed")
    assert len(first.steps) == (2 if failed else 4)
    assert helper in original.commands[0].input_paths and helper not in original.commands[1].input_paths

    # New estimates would isolate each slow file and remove its xdist options.
    with db.write() as conn:
        record_step_file_timings(conn, spec.project_id, [
            StepResult(family, ("pytest",), 0, 1, test_summary={
                "file_durations": {p: 100 if p.endswith("_0.py") else 1 for p in files},
            }) for family, files in (("fast", tests[:8]), ("integration", tests[8:]))
        ], commit_sha=initial, now=1)
    other = service.build_run_spec(
        spec, plugin, aggregate_key="task:independent", commit_sha=revised, changed_files=(*tests, helper),
    )
    assert other.commands[0].argv == ("pytest", "-q", tests[0])
    assert other.commands[2].argv == ("pytest", "-q", tests[8])
    current = service.build_run_spec(spec, plugin, commit_sha=revised, **args)
    assert current.commands == original.commands
    assert not active_lane_history.get()
    assert not previous_targeted_lanes(db, spec.project_id, "pr:revision")
    assert not previous_targeted_lanes(db, "other", "task:revision")

    executed.clear()
    result = service.execute_spec(spec, current)
    assert result.status == "passed"
    expected = {"fast-shard-2", "integration-shard-1", "integration-shard-2"} if failed else {"fast-shard-1"}
    assert set(executed) == expected
    assert {s.name for s in result.steps if not s.cached} == expected
    assert all(s.reused_from_run_id == first.run_id for s in result.steps if s.cached)

    # Rebuild parameters and environment from the current configuration, even
    # when task history provides an exact match for every test group.
    for update in ({"shared_cache_key": "new-runtime"}, {"pytest_argv": ["pytest", "-x"]}):
        executed.clear()
        candidate = _make_spec(repo, {**config, **update})
        result = service.run_for_project(candidate, plugin, commit_sha=revised, **args)
        assert result.status == "passed" and len(executed) == 4
        assert not any(s.cached for s in result.steps)
    db.close()


def _shards(tests, history, *, layout=(), limit=3, timings=None):
    token = active_lane_history.set(tuple(history))
    try:
        return plan_targeted_shards(
            ["fast"], config={"targeted_fast_shard_threshold": 2, "max_targeted_fast_shards": limit},
            fast_tests=tests, integration_tests=(), layout_members=layout, legacy_fast_roots=(),
            file_timings={"fast": timings or {}}, read_sizes=lambda paths: {},
        ).get("fast", ())
    finally:
        active_lane_history.reset(token)


def test_selection_churn_preserves_complete_successes_and_weights_the_remainder():
    paths = tuple(f"tests/test_{i}.py" for i in range(8))
    first, second, third = ("fast-shard-1", "fast-shard-2", "fast-shard-3")
    history = (
        LaneHint(first, ("pytest", "-q", *paths[:2]), True),
        LaneHint(second, ("pytest", *paths[2:4]), False),
        LaneHint(third, ("pytest", *paths[4:6]), True),
    )
    grown = dict(_shards(paths, history))
    assert grown == {first: paths[:2], second: (*paths[2:4], *paths[6:]), third: paths[4:6]}
    changed = (*paths[:3], paths[4], *paths[6:])
    moved = dict(_shards(changed, history, timings={paths[2]: 100, **dict.fromkeys(changed[3:], 1)}))
    assert moved == {first: paths[:2], second: paths[2:3], third: changed[3:]}
    for selected in (paths, paths[:3], paths[1:6], changed, (*changed, paths[0])):
        for limit in (2, 3):
            groups = _shards(selected, history, limit=limit)
            assert 2 <= len(groups) <= limit and all(group for _, group in groups)
            assert sorted(p for _, group in groups for p in group) == sorted(set(selected))
    assert not _shards(paths, history, limit=1)


def test_domain_names_survive_weight_drift_only_for_current_members():
    layout = ("domains/one", "domains/two")
    tests = tuple(f"{member}/tests/test_{i}.py" for member in layout for i in range(2))
    old = _shards(tests, (), layout=layout)
    assert [name for name, _ in old] == ["fast-domain-one", "fast-domain-two"]
    history = [LaneHint(name, ("pytest", *group), True) for name, group in old]
    heavy = {tests[0]: 100, **dict.fromkeys(tests[1:], 1)}
    assert _shards(tests, history, layout=layout, timings=heavy) == old
    assert _shards(tests, (), layout=layout, timings=heavy) != old
    assert _shards(tests, history, layout=(), timings=heavy) != old


def test_candidate_history_ignores_partial_full_and_synthetic_receipts(tmp_path):
    db = StateDB(tmp_path / "state.db")
    spec = _make_spec(tmp_path)
    ProjectRegistry(db).register(spec)
    with db.write() as conn:
        for i, mode in enumerate(("targeted", "precheck", "targeted_rerun", "full", "targeted")):
            step = StepResult("fast-shard-1", ("pytest", f"test_{i}.py"), 0, 1)
            summary = dict(mode=mode, steps=[step.to_dict()], skipped_lanes=["fast-shard-2"])
            if i == 4:
                summary["integration_tree_sha"] = "a" * 40
            conn.execute(
                "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
                "status, summary_json, evidence_cas_sha256, created_at, updated_at) "
                "VALUES (?, ?, 'task:revision', ?, 'local_sandbox', 'failed', ?, ?, ?, ?)",
                (spec.project_id, f"r-{i}", str(i) * 40, json.dumps(summary), "f" * 64, i, i),
            )
    # The skipped lane's plan was pruned. The executed lane is still a useful hint.
    assert previous_targeted_lanes(db, spec.project_id, "task:revision") == (
        LaneHint("fast-shard-1", ("pytest", "test_0.py"), True),
    )
    db.close()
