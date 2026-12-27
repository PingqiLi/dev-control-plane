"""A delivery uses the candidate it actually verified and selects coverage on the merge tree."""
from contextlib import nullcontext
from dataclasses import replace
import sys

import pytest

from dcp.core.contracts import CheckCommand, StepResult
from dcp.core.test_failures import active_failure_boost
from dcp.core.test_timings import active_file_timings, record_step_file_timings
from dcp.server.services import merge_preview
from test_elastic_candidate import offer
from test_land_fencing import _git, _push_branch_commit
from test_parallel_merge_preview import _all_runs, _monorepo_fixture, _run_summary, execute
from test_pipe_352_optimizations import _disjoint_app


@pytest.fixture
def delivery(tmp_path):
    case = _disjoint_app(
        tmp_path, main_change={"docs/readme.md": "updated\n"},
        commands=[
            {"name": "stable", "cmd": [sys.executable, "-c", "print('stable')"], "input_paths": ["src/a"]},
            {"name": "fast", "cmd": [sys.executable, "-c", "print('fast')"], "input_paths": ["src/b"]},
        ],
    )
    app, bare, _, claim, head, live = case
    spec = app.projects.get("demo").spec
    try:
        yield app, bare, claim, head, live, spec, app.plugins.get(spec.adapter).verify
    finally:
        app.workspaces.close()
        app.db.close()


def _open_failure(conn, path):
    conn.execute(
        """INSERT INTO test_failure_cases (
            case_id, project_id, nodeid, status, last_seen_at, error_fingerprint, phase,
            exc_type, message, traceback_excerpt, first_seen_at, first_run_id, first_commit_sha,
            last_run_id, last_commit_sha
        ) VALUES ('case', 'demo', ?, 'open', 1, 'err', 'call', '', '', '', 1, 'r', 's', 'r', 's')""",
        (path + "::test",),
    )


@pytest.mark.parametrize("executor", ["local_sandbox", "docker_host"])
def test_candidate_and_projection_share_only_scheduling_hints(delivery, monkeypatch, executor):
    app, _, claim, head, live, spec, provider = delivery
    build = provider.build_run_spec
    plans = []

    def ranked(*args, **kwargs):
        assert ("demo", "main") not in merge_preview._finalizers
        plan = build(*args, **kwargs)
        stable, fast = plan.commands
        # Model shards and failure-first order changing after unrelated CI finishes.
        files = ("a", "b", "c") if active_file_timings.get()["fast"] else ("a", "b")
        commands = (stable, replace(fast, argv=(*fast.argv, *files)))
        plan = replace(plan, commands=commands[::-1] if active_failure_boost.get() else commands)
        plans.append(plan)
        return plan

    def advance_history(_):
        step = StepResult("fast", ("pytest",), 0, .1, test_summary={"file_durations": {"c": 30}})
        with app.db.write() as conn:
            record_step_file_timings(conn, "demo", (step,), commit_sha=live, now=1)
            _open_failure(conn, "b")

    if executor == "docker_host":
        spec.config["verify"].update(executor=executor, docker_image="local:v1")
        app.projects.update_config(spec)
        broker = offer(monkeypatch, advance_history)
    else:
        run = app.verifier.run_for_project

        def verify(*args, **kwargs):
            result = run(*args, **kwargs)
            advance_history(None)
            return result

        monkeypatch.setattr(app.verifier, "run_for_project", verify)
        broker = nullcontext()
    monkeypatch.setattr(provider, "build_run_spec", ranked)
    with broker:
        op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "disjoint_merge" and proof["disjoint_reason"] == "disjoint_ok"
    assert proof["reused_from_run_id"] == op.result["decision"]["verification"]["run_id"]
    only_run, = _all_runs(app)
    assert only_run[3]["base_sha"] == op.payload["authoritative_base_sha"]
    assert len(plans) == 2 and plans[0].commit_sha == head != plans[1].commit_sha
    assert plans[0].commands == plans[1].commands[::-1]
    # A fresh request sees the newer ranking. The snapshot never escaped this delivery.
    app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), commit_sha=head, aggregate_key="task:T")
    assert plans[-1].commands[0].argv[-3:] == ("a", "b", "c")
    assert active_file_timings.get() is None and active_failure_boost.get() is None


@pytest.mark.parametrize("change", [
    "new_lane", "argv", "env", "input_paths", "docker_image", "shared_cache_key", "repository_identity", "fail_fast",
])
def test_projection_checks_new_coverage_and_execution_semantics(delivery, monkeypatch, change):
    app, bare, claim, head, live, _, provider = delivery
    build = provider.build_run_spec
    plans = []
    global_changes = {"docker_image": "local:v2", "shared_cache_key": "other",
                      "repository_identity": "other", "fail_fast": True}

    def select(*args, **kwargs):
        plan = build(*args, **kwargs)
        stable, fast = plan.commands
        plans.append(plan.commit_sha)
        if change in global_changes or change == "input_paths":
            # On main the command depends on a file outside its old input contract.
            code = "from pathlib import Path; assert Path('docs/readme.md').read_text().strip() == 'hello'"
            fast = replace(fast, argv=(sys.executable, "-c", code))
        elif change == "env":
            fast = replace(fast, argv=(sys.executable, "-c", "import os; assert os.getenv('CHECK_FAIL') is None"))
        if plan.commit_sha == head:
            return replace(plan, commands=(stable, fast))
        if change == "new_lane":
            new = CheckCommand("extra", (sys.executable, "-c", "raise SystemExit(1)"), input_paths=("src/a",))
            return replace(plan, commands=(stable, fast, new))
        if change in global_changes:
            return replace(plan, commands=(stable, fast), **{change: global_changes[change]})
        mutation = {"argv": (sys.executable, "-c", "raise SystemExit(1)"), "env": {"CHECK_FAIL": "1"},
                    "input_paths": ("src/b", "docs")}
        return replace(plan, commands=(stable, replace(fast, **{change: mutation[change]})))

    monkeypatch.setattr(provider, "build_run_spec", select)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "integration_check_failed", op.error
    assert _git(bare, "rev-parse", "main") == live
    proof = op.result["merge_preview"]
    assert plans == [head, proof["verified_commit"]]
    steps = _run_summary(app, proof["run_id"])["steps"]
    assert [s["name"] for s in steps if not s["passed"]] == (["extra"] if change == "new_lane" else ["fast"])
    cached = {s["name"] for s in steps if s["cached"]}
    if change in global_changes:
        assert not cached and proof["disjoint_reason"] == "environment_changed"
    else:
        assert cached == ({"stable", "fast"} if change == "new_lane" else {"stable"})
        assert cached == set(proof["disjoint_reused_lanes"])


@pytest.mark.parametrize("missing", ["step", "log", "run_id", "evidence"])
def test_only_matching_live_evidence_can_supply_a_lane(delivery, monkeypatch, missing):
    app, _, claim, head, _, _, _ = delivery
    find = app.verifier.latest_for_commit

    def lookup(*args, **kwargs):
        result = find(*args, **kwargs)
        if result and result.commit_sha == head:
            stable, fast = result.steps
            if missing == "run_id":
                return replace(result, run_id="different-run")
            if missing == "evidence":
                return replace(result, evidence_cas_sha256="0" * 64)
            if missing == "log":
                return replace(result, steps=(stable, replace(fast, stdout_cas_sha256="0" * 64)))
            return replace(result, steps=(stable,))
        return result

    monkeypatch.setattr(app.verifier, "latest_for_commit", lookup)
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    steps = _run_summary(app, proof["run_id"])["steps"]
    assert {s["name"] for s in steps if s["cached"]} == (set() if missing in ("run_id", "evidence") else {"stable"})
    assert not next(s for s in steps if s["name"] == "fast")["cached"]


@pytest.mark.parametrize("change_environment", [False, True])
def test_delivery_reentering_ci_uses_only_the_current_plan(delivery, tmp_path, change_environment):
    app, bare, claim, head, live, spec, _ = delivery
    marker = tmp_path / "fail"
    spec.config["verify"]["commands"][1]["cmd"] = [
        sys.executable, "-c", f"from pathlib import Path; assert not Path({str(marker)!r}).exists()",
    ]
    app.projects.update_config(spec)
    prior = app.verifier.run_for_project(
        spec, app.plugins.get(spec.adapter), aggregate_key="task:prior", commit_sha=head,
        changed_files=("src/a/mod.py",),
    )
    assert prior.status == "passed"
    marker.touch()
    if change_environment:
        spec.config["verify"]["shared_cache_key"] = "other"
        app.projects.update_config(spec)
    op = execute(app, claim, head)
    result = op.result["decision"]["verification"]
    if change_environment:
        assert op.state == "failed" and result["status"] == "failed"
        assert result["run_id"] != prior.run_id and _git(bare, "rev-parse", "main") == live
    else:
        assert op.state == "succeeded" and result["reuse_reason"] == "exact_plan"
        assert op.result["merge_preview"]["reused_from_run_id"] == prior.run_id
        assert len(_all_runs(app)) == 1


def test_newer_exact_failure_cannot_be_replaced_by_a_green_merge(delivery, tmp_path, monkeypatch):
    app, bare, claim, head, live, spec, _ = delivery
    marker = tmp_path / "fail"
    spec.config["verify"]["commands"][1]["cmd"] = [
        sys.executable, "-c", f"from pathlib import Path; assert not Path({str(marker)!r}).exists()",
    ]
    app.projects.update_config(spec)
    run = app.verifier.run_for_project

    def race(*args, **kwargs):
        passed = run(*args, **kwargs)
        marker.touch()
        newer = app.verifier.execute_spec(spec, kwargs["planning"].plan, allow_reuse=False)
        marker.unlink()
        assert passed.status == "passed" and newer.status == "failed"
        return passed

    monkeypatch.setattr(app.verifier, "run_for_project", race)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "ci_unsatisfied"
    assert op.result["verification"]["status"] == "failed"
    assert _git(bare, "rev-parse", "main") == live
    assert [r[1] for r in _all_runs(app)] == [head, head]


def test_new_consumer_on_main_is_checked_even_outside_candidate_inputs(tmp_path):
    app, bare, work, claim, head, live = _monorepo_fixture(tmp_path, beta_limit_on_main=10)
    path = "tests/unit/test_alpha_consumer.py"
    live = _push_branch_commit(work, live, "main", {
        path: "from pkg import alpha\ndef test_limit(): assert alpha.VALUE < 5\n",
    }, "consumer introduced on main")
    try:
        op = execute(app, claim, head)
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed", op.error
        candidate, integration = _all_runs(app)
        assert candidate[1:3] == (head, "passed")
        assert all(path not in step["argv"] for step in candidate[3]["steps"])
        evidence = app.verifier.latest_for_commit("demo", head).evidence_cas_sha256
        commands = app.db.cas.get_json(evidence)["plan"]["commands"]
        assert not any(merge_preview._path_overlaps_input(path, root) for c in commands for root in c["input_paths"])
        steps = {s["name"]: s for s in integration[3]["steps"]}
        assert path in steps["fast"]["argv"] and not steps["fast"]["passed"]
        assert steps["governance"]["cached"]
        assert _git(bare, "rev-parse", "main") == live
    finally:
        app.workspaces.close()
        app.db.close()


def test_added_consumer_preserves_other_verified_shards_on_first_delivery(tmp_path):
    app, bare, work, claim, head, _ = _monorepo_fixture(tmp_path)
    root = _git(bare, "rev-parse", f"{head}^")
    seed = _push_branch_commit(work, root, "seed", {
        f"tests/unit/test_alpha_{i}.py": "from pkg import alpha\ndef test_old(): assert alpha.VALUE > 0\n"
        for i in range(5)
    }, "existing consumers")
    head = _push_branch_commit(work, seed, "topic", {"src/pkg/alpha.py": "VALUE = 5\n"}, "update alpha")
    new = "tests/unit/test_alpha_extra.py"
    _push_branch_commit(work, seed, "main", {
        new: "from pkg import alpha\ndef test_new(): assert alpha.VALUE == 5\n" + "# " + "x" * 1000,
    }, "new consumer")
    spec = app.projects.get("demo").spec
    spec.config["verify"].update(targeted_fast_shard_threshold=2, max_targeted_fast_shards=3)
    app.projects.update_config(spec)
    try:
        op = execute(app, claim, head)
        assert op.state == "succeeded", op.error
        candidate, integration = _all_runs(app)
        original = {s["name"]: s["argv"] for s in candidate[3]["steps"]}
        shards = [s for s in integration[3]["steps"] if s["name"].startswith("fast-shard-")]
        assert len(shards) == 3
        assert sum(s["cached"] for s in shards) == 2
        assert all(s["argv"] == original[s["name"]] if s["cached"] else new in s["argv"] for s in shards)
    finally:
        app.workspaces.close()
        app.db.close()


def test_new_open_failure_changes_capped_selection_on_unrelated_base_advance(tmp_path, monkeypatch):
    app, bare, work, claim, head, _ = _monorepo_fixture(tmp_path)
    promoted = "tests/unit/test_alpha_later.py"
    seed = _push_branch_commit(work, _git(bare, "rev-parse", f"{head}^"), "seed", {
        promoted: "from pkg import alpha, beta\ndef test_limit(): assert alpha.VALUE < 5\n",
    }, "second consumer")
    head = _push_branch_commit(work, seed, "topic", {"src/pkg/alpha.py": "VALUE = 5\n"}, "update alpha")
    live = _push_branch_commit(work, seed, "main", {"docs/note.md": "unrelated"}, "advance main")
    spec = app.projects.get("demo").spec
    spec.config["verify"]["max_targeted_unit_tests"] = 1
    app.projects.update_config(spec)
    run = app.verifier.run_for_project

    def verify(*args, **kwargs):
        result = run(*args, **kwargs)
        with app.db.write() as conn:
            _open_failure(conn, promoted)
        return result

    monkeypatch.setattr(app.verifier, "run_for_project", verify)
    try:
        op = execute(app, claim, head)
        candidate, integration = _all_runs(app)
        original = next(s for s in candidate[3]["steps"] if s["name"] == "fast")
        assert candidate[2] == "passed" and promoted not in original["argv"]
        assert "tests/unit/test_alpha.py" in original["argv"]
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed"
        projected = {s["name"]: s for s in integration[3]["steps"]}
        assert projected["governance"]["cached"]
        fast = projected["fast"]
        assert not fast["passed"] and not fast["cached"] and promoted in fast["argv"]
        assert "tests/unit/test_alpha.py" not in fast["argv"] and _git(bare, "rev-parse", "main") == live
    finally:
        app.workspaces.close()
        app.db.close()
