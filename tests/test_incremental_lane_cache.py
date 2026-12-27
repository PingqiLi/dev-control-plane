"""Lane checkpoints survive a restart without overriding authoritative failures."""
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from dcp.core import OperationEngine, ProjectSpec, StateDB
from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.pipeline.verify_dispatch import dispatch_run_spec
from dcp.server import ControlPlaneApp
from test_verify_cache_and_runner import _git, _init_repo


class Interrupted(BaseException):
    """Leave the running row and attempt pins behind like a process exit."""


@pytest.fixture
def case(tmp_path):
    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    spec = ProjectSpec.from_dict({"id": "lanes"})
    app.projects.register(spec)
    plan = RunSpec(spec.project_id, "task:T", head, "local_sandbox", (
        CheckCommand("fast", ("true",), input_paths=("backend",)),
        CheckCommand("integration", ("true",), input_paths=("frontend",), stage=1),
    ), source_repo_path=str(repo))
    yield app.verifier, spec, plan
    db.close()


def _lanes(db):
    with db.read() as conn:
        return {row["lane_name"]: row for row in conn.execute("SELECT * FROM lane_cache")}


def _restart(service):
    report = service.reconcile_running_runs(current_boot_epoch="new-boot")
    run_id, = report["interrupted_run_ids"]
    return run_id


def test_checkpoint_survives_reconciliation_and_gc(case, monkeypatch):
    service, spec, plan = case
    db = service.db
    repo = Path(plan.source_repo_path)
    (repo / "backend/test_fast.py").write_text(
        "import sys\ndef test_ok():\n    print('out')\n    print('err', file=sys.stderr)\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add fast test")
    fast, integration = plan.commands
    fast = replace(fast, argv=(sys.executable, "-m", "pytest", "-qs", "backend"))
    plan = replace(plan, commands=(fast, integration), commit_sha=_git(repo, "rev-parse", "HEAD"))
    execute = service.local_executor._run_one
    calls = []

    def interrupt_second_stage(cmd, **kwargs):
        calls.append(cmd.name)
        if cmd.name == "integration" and calls.count(cmd.name) == 1:
            assert service.latest_for_commit(spec.project_id, plan.commit_sha).status == "running"
            assert set(_lanes(db)) == {"fast"}
            raise Interrupted
        return execute(cmd, **kwargs)

    monkeypatch.setattr(service.local_executor, "_run_one", interrupt_second_stage)
    with pytest.raises(Interrupted):
        service.execute_spec(spec, plan)
    row = _lanes(db)["fast"]
    step = StepResult.from_dict(json.loads(row["result_json"]))
    digests = {step.stdout_cas_sha256, step.stderr_cas_sha256, step.test_events_cas_sha256}
    assert None not in digests and len(digests) == 3
    logs = {sha: db.cas.get_bytes(sha) for sha in digests}
    assert _restart(service) == row["run_id"]
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_attempt'").fetchone()
    assert digests <= db.active_cas_digests()
    garbage = db.cas.put_text("unreferenced").sha256
    db.prune_terminal(now=time.time() + 60, min_grace_seconds=0, cas_max_bytes=0)
    assert not db.cas.exists(garbage)
    assert _lanes(db)["fast"] == row
    assert {sha: db.cas.get_bytes(sha) for sha in digests} == logs

    result = service.execute_spec(spec, plan)
    assert result.status == "passed" and result.run_id != row["run_id"]
    fast, integration = result.steps
    assert fast.cached and fast.reused_from_run_id == row["run_id"] and not integration.cached
    assert {fast.stdout_cas_sha256, fast.stderr_cas_sha256, fast.test_events_cas_sha256} == digests
    assert calls == ["fast", "integration", "integration"]


@pytest.mark.parametrize("timeout", [False, True])
def test_genuine_failure_invalidates_pass_and_blocks_retry(case, tmp_path, timeout):
    service, spec, plan = case
    fast, integration = plan.commands
    marker = tmp_path / "fail"
    script = 'if test -f "$1"; then ' + ("exec sleep 30" if timeout else "exit 1") + "; fi"
    integration = replace(integration, argv=("sh", "-c", script, "check", str(marker)), timeout_seconds=1)
    plan = replace(plan, commands=(fast, integration))
    initial = service.execute_spec(spec, plan)
    assert initial.status == "passed"
    marker.touch()
    failed = service.execute_spec(spec, plan, allow_reuse=False)
    assert failed.status == "failed" and set(_lanes(service.db)) == {"fast"}
    assert failed.steps[1].timed_out if timeout else failed.steps[1].exit_code == 1
    marker.unlink()
    retry = service.execute_spec(spec, plan)
    assert retry.status == "passed" and retry.run_id != initial.run_id
    assert not any(step.cached for step in retry.steps)


@pytest.mark.parametrize("prior_failure", [True, False])
def test_consecutive_restarts_respect_last_verdict(case, monkeypatch, prior_failure):
    service, spec, plan = case
    execute = service.local_executor._run_one
    attempts = []

    def run(cmd, **kwargs):
        if cmd.name == "integration":
            attempts.append(cmd.name)
            if prior_failure and len(attempts) == 1:
                return StepResult(cmd.name, cmd.argv, 1, 0), 0
            raise Interrupted
        return execute(cmd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service.local_executor, "_run_one", run)
        if prior_failure:
            assert service.execute_spec(spec, plan, now=100).status == "failed"
        for _ in range(2):
            with pytest.raises(Interrupted):
                service.execute_spec(spec, plan, now=100)
            _restart(service)
            assert set(_lanes(service.db)) == {"fast"}
    result = service.execute_spec(spec, plan, now=100)
    assert result.status == "passed"
    assert result.steps[0].cached == (not prior_failure)
    assert not result.steps[1].cached


@pytest.mark.parametrize("failure", ["timed_out", "oom_killed", "cancelled"])
def test_restart_after_failed_step_is_not_clean(case, monkeypatch, failure):
    service, spec, plan = case
    plan = replace(plan, commands=(*plan.commands, CheckCommand("last", ("true",), stage=2)))
    execute = service.local_executor._run_one

    def fail_then_interrupt(cmd, **kwargs):
        if cmd.name == "integration":
            return StepResult(cmd.name, cmd.argv, 0, 0, **{failure: True}), 0
        if cmd.name == "last":
            raise Interrupted
        return execute(cmd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service.local_executor, "_run_one", fail_then_interrupt)
        with pytest.raises(Interrupted):
            service.execute_spec(spec, plan)
    _restart(service)
    assert set(_lanes(service.db)) == {"fast"}
    result = service.execute_spec(spec, plan)
    assert result.status == "passed" and not any(step.cached for step in result.steps)


def test_docker_reports_parallel_completions_without_waiting_for_slow_lane(case, monkeypatch):
    service, _, plan = case
    fast, slow = plan.commands
    cached = CheckCommand("cached", ("true",))
    plan = replace(plan, executor="docker_host", commands=(replace(slow, stage=0), fast, cached))
    reported = []
    ready = Event()

    def run(run_id, idx, cmd, **kwargs):
        if cmd.name == slow.name:
            assert ready.wait(5)
        return StepResult(cmd.name, cmd.argv, 0, 0), 0

    def report(step):
        reported.append(step.name)
        if step.name == fast.name:
            ready.set()
            raise RuntimeError("transient callback error")

    monkeypatch.setattr(service.docker_executor, "_run_one", run)
    result = dispatch_run_spec(
        "test", plan, executors={"docker_host": service.docker_executor}, on_step_complete=report,
        cached_steps={cached.name: StepResult(cached.name, cached.argv, 0, 0, cached=True)},
    )
    assert result.status == "passed", result.error
    assert reported == [fast.name, slow.name]
    assert [s.name for s in result.steps] == [slow.name, fast.name, cached.name]


@pytest.mark.parametrize("blocker", ["cancel_requested", "failed_step", "uncertain", None])
def test_stale_reconciliation_requires_clean_history(case, monkeypatch, blocker):
    service, spec, plan = case
    db = service.db
    if blocker == "cancel_requested":
        operations = OperationEngine(db)
        operations.submit(project_id=spec.project_id, operation_id="op", aggregate_key=plan.aggregate_key,
                          kind="verify", payload={}, authority={}, now=1)
        operations.claim_next(worker_id="worker", now=1)
        operations.request_cancel(spec.project_id, "op", now=2)
    if blocker == "uncertain":
        def unavailable(*args, **kwargs):
            raise RuntimeError("executor unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(service.local_executor, "_run_one", unavailable)
            assert service.execute_spec(spec, plan, now=10).status == "uncertain"

    def crash(spec, rid, plan, *, on_step_complete, **kwargs):
        on_step_complete(StepResult("fast", ("true",), 0, 0))
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(service, "_dispatch_executor", crash)
        with pytest.raises(Interrupted):
            service.execute_spec(spec, plan, now=20)
    if blocker == "failed_step":
        with db.write() as conn:
            failed = StepResult("integration", ("true",), 0, 0, oom_killed=True)
            conn.execute("UPDATE verification_runs SET summary_json=json_set(summary_json,'$.steps',json(?)) "
                         "WHERE status='running'", (json.dumps([failed.to_dict()]),))
    service.reconcile_running_runs(owner_id="other-owner", now=5000)
    assert service.latest_for_commit(spec.project_id, plan.commit_sha).error == "interrupted_stale_run"
    assert set(_lanes(db)) == {"fast"}
    result = service.execute_spec(spec, plan, now=5001)
    assert result.status == "passed" and result.steps[0].cached == (blocker is None)


@pytest.mark.parametrize("superseded", [False, True])
def test_late_callback_cannot_publish_after_reconciliation_or_supersession(case, monkeypatch, superseded):
    service, spec, plan = case
    callbacks = []

    def crash(*args, on_step_complete, **kwargs):
        callbacks.append(on_step_complete)
        raise Interrupted

    monkeypatch.setattr(service, "_dispatch_executor", crash)
    with pytest.raises(Interrupted):
        service.execute_spec(spec, plan, now=100)
    if superseded:
        with pytest.raises(Interrupted):
            service.execute_spec(spec, plan, allow_reuse=False, now=100)
    else:
        _restart(service)
    callbacks[0](StepResult("fast", ("true",), 0, 0))
    assert not _lanes(service.db)


def test_resumed_lane_callback_persists_canonical_argv_and_respects_ev_ok(case):
    from dcp.pipeline.checkpoint_resume import CheckpointResumePlan, ResumedLanePlan

    service, spec, plan = case
    fast, _ = plan.commands
    rewritten = replace(fast, argv=("pytest", "tests/test_remaining.py"))
    resume_plan = CheckpointResumePlan(
        from_run_id="vr-prev",
        execution_spec=replace(plan, commands=(rewritten, plan.commands[1])),
        resumed_lanes={
            fast.name: ResumedLanePlan(
                lane=fast.name,
                from_run_id="vr-prev",
                prior_events_cas_sha256="a" * 64,
                completed_test_files=("tests/test_done.py",),
                remaining_test_files=("tests/test_remaining.py",),
                original_cmd=fast,
                rewritten_cmd=rewritten,
                collected_count=2,
                completed_nodeids_count=1,
            )
        },
    )
    tree_shas = service._lane_tree_shas(spec, plan)
    summary = {
        "run_id": "vr-cur",
        "project_id": spec.project_id,
        "aggregate_key": plan.aggregate_key,
        "commit_sha": plan.commit_sha,
        "executor": plan.executor,
        "status": "running",
        "steps": [],
        "plan_digest": plan.plan_digest,
        "mode": "targeted",
    }
    with service.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs("
            "project_id, run_id, aggregate_key, commit_sha, executor, status, "
            "summary_json, evidence_cas_sha256, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?)",
            (spec.project_id, "vr-cur", plan.aggregate_key, plan.commit_sha, plan.executor,
             "running", json.dumps(summary), None, 100.0, 100.0),
        )

    cb = service._lane_callback(spec, plan, plan.plan_digest, "vr-cur", tree_shas, 100.0, resume_plan=resume_plan)
    cb(StepResult(fast.name, rewritten.argv, 0, 1.0, test_summary={"capture_status": "complete", "failed": 0}))
    cached = json.loads(_lanes(service.db)[fast.name]["result_json"])
    assert cached["argv"] == list(fast.argv)

    # Unknown capture status on a resumed step fails closed: removes lane_cache and blocks reuse.
    cb(StepResult(fast.name, rewritten.argv, 0, 1.0, test_summary={"capture_status": "unknown", "failed": 0}))
    assert fast.name not in _lanes(service.db)
    with service.db.read() as conn:
        row = conn.execute("SELECT summary_json FROM verification_runs WHERE run_id='vr-cur'").fetchone()
    assert json.loads(row["summary_json"]).get("lane_reuse_blocked") == 1


def test_lane_reuse_blocked_also_blocks_file_checkpoint_resume(case):
    from dcp.pipeline.checkpoint_resume import plan_checkpoint_resume

    service, spec, plan = case
    pytest_cmd = CheckCommand("fast", ("pytest", "tests"), input_paths=("src",))
    plan = replace(plan, commands=(pytest_cmd,))
    tree_shas = service._lane_tree_shas(spec, plan)
    ev_ref = service.db.cas.put_bytes(b"{}\n")
    summary = {
        "run_id": "vr-prev",
        "project_id": spec.project_id,
        "aggregate_key": plan.aggregate_key,
        "commit_sha": plan.commit_sha,
        "executor": plan.executor,
        "status": "failed",
        "error": "interrupted_by_restart",
        "reconciled_at": 101.0,
        "steps": [],
        "plan_digest": plan.plan_digest,
        "mode": "targeted",
        "lane_reuse_blocked": 1,
        "resume_checkpoints": {
            "fast": {
                "lane": "fast",
                "cmd_digest": pytest_cmd.cmd_digest,
                "tree_sha": tree_shas["fast"],
                "events_cas_sha256": ev_ref.sha256,
                "completed_test_files": ["tests/test_a.py"],
                "remaining_test_files": ["tests/test_b.py"],
                "collected_count": 2,
                "completed_nodeids_count": 1,
            }
        },
    }
    with service.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs("
            "project_id, run_id, aggregate_key, commit_sha, executor, status, "
            "summary_json, evidence_cas_sha256, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?)",
            (spec.project_id, "vr-prev", plan.aggregate_key, plan.commit_sha, plan.executor,
             "failed", json.dumps(summary), None, 100.0, 101.0),
        )
    assert plan_checkpoint_resume(
        service.db, spec.project_id, plan, exclude_run_id="vr-next",
        tree_shas=tree_shas, cached_steps={}, allow_reuse=True, mode="targeted",
    ) is None


def test_retry_reuses_only_proven_siblings_not_failure_or_unexecuted_stage(case, tmp_path):
    service, spec, plan = case
    marker = tmp_path / "broken"
    marker.touch()
    fast, check = plan.commands
    check = replace(check, argv=("test", "!", "-f", str(marker)))
    last = replace(fast, name="last", stage=2)
    plan = replace(plan, commands=(fast, check, last), fail_fast=True)

    def run(**options):
        return service.execute_spec(spec, plan, mode="targeted", **options)

    first = run()
    assert first.status == "failed" and [s.name for s in first.steps] == ["fast", "integration"]
    for _ in range(2):
        failed = run()
        assert failed.status == "failed"
        assert failed.steps[0].cached and failed.steps[0].reused_from_run_id == first.run_id
        assert not failed.steps[1].cached and not failed.steps[1].passed
        assert not service.find_passing(spec.project_id, commit_sha=plan.commit_sha)
    marker.unlink()
    retry = run()
    assert retry.status == "passed"
    assert [(s.name, s.cached) for s in retry.steps] == [("fast", True), ("integration", False), ("last", False)]
    marker.touch()
    assert run(allow_reuse=False).status == "failed"
    assert not any(s.cached for s in run().steps)


def test_retry_rejects_changed_source_even_when_a_lane_key_matches(case):
    service, spec, plan = case
    fast, check = plan.commands
    plan = replace(plan, commands=(fast, replace(check, argv=("false",))))
    assert service.execute_spec(spec, plan, mode="targeted").status == "failed"
    with service.db.write() as conn:
        conn.execute("UPDATE lane_cache SET run_id='older-pass'")
    result = service.execute_spec(spec, plan, mode="targeted")
    assert result.status == "failed" and not any(s.cached for s in result.steps)


def test_cold_retry_summary_obeys_hot_block_and_oversize_cache_misses(case):
    from dcp.pipeline.verification_reuse import retry_sources, record_lane

    service, spec, plan = case
    ok = StepResult("fast", ("true",), 0, 1)
    bad = replace(ok, name="integration", exit_code=1)
    cold = {"steps": [s.to_dict() for s in (ok, bad)], "retry_passed_lanes": True}
    part = service.db.cas.put_json(cold).sha256
    hot = {"summary_parts": [{"cas_sha256": part}], "lane_reuse_blocked": 1}
    assert not retry_sources(dict(run_id="old", status="failed", summary_json=json.dumps(hot)), service.db.cas)

    result = service.execute_spec(spec, plan, mode="targeted")
    row = _lanes(service.db)["fast"]
    key = tuple(row[field] for field in ("project_id", "lane_name", "tree_sha", "env_key", "cmd_digest"))
    with service.db.write() as conn:
        record_lane(conn, key, result.run_id, plan.commit_sha, replace(ok, test_summary={"x": "x"*300000}), 1)
    assert "fast" not in _lanes(service.db)
