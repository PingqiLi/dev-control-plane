"""The latest authoritative check owns the verdict. Its waiters own their requests."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import sys

import pytest

from dcp.core import TaskSpec
from dcp.pipeline.verify_dispatch import operation_outcome
from dcp.server import WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app


def _case(tmp_path, *, lanes=True):
    bare, work, base = _init_bare_and_work(tmp_path)
    path = "src/value.py"
    head = _push_branch_commit(work, base, "change", {path: "VALUE = 1\n"}, "candidate")
    marker = tmp_path / "failure"
    program = f"from pathlib import Path; raise SystemExit(int(Path({str(marker)!r}).exists()))"
    cmd = {"name": "check", "cmd": [sys.executable, "-c", program]}
    if lanes:
        cmd["input_paths"] = [path]
    app = _setup_app(tmp_path, bare, extra_cfg={"verify": {
        "executor": "local_sandbox", "repo_path": str(bare), "commands": [cmd],
    }})
    spec = app.projects.get("demo").spec
    plan = app.verifier.build_run_spec(
        spec, app.plugins.get(spec.adapter), aggregate_key="task:A", commit_sha=head, changed_files=(path,),
    )
    return app, spec, plan, marker, bare, base


@pytest.mark.parametrize("lanes", [False, True])
def test_newer_failure_blocks_land_and_recovery_must_really_run(tmp_path, lanes):
    app, spec, plan, marker, bare, base = _case(tmp_path, lanes=lanes)
    svc = app.verifier
    first = svc.execute_spec(spec, plan)
    marker.touch()
    forced = svc.execute_spec(spec, plan, allow_reuse=False)
    assert (first.status, forced.status) == ("passed", "failed")
    assert not svc.find_passing("demo", commit_sha=plan.commit_sha, plan_digest=plan.plan_digest)

    app.tasks.add_task("demo", TaskSpec("T", "Change", owned_paths=("src/value.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    reply = _land(app, claim, plan.commit_sha)
    assert reply.status == 202
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", reply.body["operation"]["operation_id"])
    check = op.result["decision"]["verification"]
    assert op.state == "failed" and check["status"] == "failed"
    assert check["run_id"] not in (first.run_id, forced.run_id)
    assert not check["steps"][0]["cached"]
    assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "T").state != "done"

    marker.unlink()
    recovered = svc.execute_spec(spec, plan)
    assert recovered.status == "passed" and not recovered.steps[0].cached
    reused = svc.execute_spec(spec, replace(plan, aggregate_key="task:other"))
    assert reused.run_id == reused.to_dict()["reused_from_run_id"] == recovered.run_id
    assert reused.reuse_reason == "exact_plan" and reused.aggregate_key == "task:other"
    original = svc.latest_for_commit("demo", plan.commit_sha)
    assert original.aggregate_key == "task:A" and "reuse_reason" not in original.to_dict()


def test_only_latest_authoritative_attempt_can_supply_evidence(tmp_path):
    app, spec, plan, marker, *_ = _case(tmp_path)
    svc = app.verifier
    # Same timestamps exercise the admission-order tie breaker.
    first = svc.execute_spec(spec, plan, now=100)
    marker.touch()
    for mode in ("precheck", "targeted_rerun"):
        partial = svc.execute_spec(spec, replace(plan, reasons=(f"mode:{mode}",)), now=100)
        assert partial.status == "failed"
        assert svc.execute_spec(spec, plan, now=100).run_id == first.run_id

    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id,run_id,commit_sha,aggregate_key,executor,status,"
            "summary_json,created_at,updated_at) SELECT project_id,'pending',commit_sha,aggregate_key,"
            "executor,'running',summary_json,created_at,created_at FROM verification_runs WHERE run_id=?",
            (first.run_id,),
        )
    assert svc.execute_spec(spec, plan, now=100).status == "running"
    with app.db.write() as conn:
        conn.execute("UPDATE verification_runs SET status='uncertain' WHERE run_id='pending'")
        assert conn.execute("SELECT 1 FROM lane_cache").fetchone()  # an older step is still available
    assert not svc.find_passing("demo", commit_sha=plan.commit_sha)
    retried = svc.execute_spec(spec, plan, now=100)
    assert retried.status == "failed" and not retried.steps[0].cached


@pytest.mark.parametrize(("cancel_owner", "cancel_peer"), [
    (True, False), (False, True), (True, True), (False, False),
])
def test_shared_execution_keeps_each_request_and_its_cancellation(tmp_path, monkeypatch, cancel_owner, cancel_peer):
    app, spec, plan, *_ = _case(tmp_path, lanes=False)
    svc = app.verifier
    dispatch = svc._dispatch_executor
    started, waiting, release = Event(), Event(), Event()
    calls = []

    def hold_first(project, run_id, plan, **kwargs):
        calls.append(plan.aggregate_key)
        if len(calls) == 1:
            started.set()
            assert release.wait(10)
        return dispatch(project, run_id, plan, **kwargs)

    class PeerEvent(Event):
        def is_set(self):
            waiting.set()
            return super().is_set()

    monkeypatch.setattr(svc, "_dispatch_executor", hold_first)
    a, b = Event(), PeerEvent()
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(svc.execute_spec, spec, plan, cancel_event=a)
        try:
            assert started.wait(10)
            peer = pool.submit(svc.execute_spec, spec, replace(plan, aggregate_key="task:B"), cancel_event=b)
            assert waiting.wait(10)
            if cancel_peer:
                b.set()
                assert operation_outcome(peer.result(5), b)[0] == "cancelled"
            if cancel_owner:
                a.set()
        finally:
            release.set()
        first, second = owner.result(10), peer.result(10)

    assert first.aggregate_key == "task:A" and second.aggregate_key == "task:B"
    assert operation_outcome(first, a)[0] == ("cancelled" if cancel_owner else "succeeded")
    assert operation_outcome(second, b)[0] == ("cancelled" if cancel_peer else "succeeded")
    assert calls == (["task:A", "task:B"] if cancel_owner and not cancel_peer else ["task:A"])
    if not cancel_owner and not cancel_peer:
        assert second.reuse_reason == "inflight" and second.reused_from_run_id == first.run_id
    else:
        assert second.run_id != first.run_id


def test_late_leader_cannot_publish_over_forced_failure(tmp_path, monkeypatch):
    app, spec, plan, marker, *_ = _case(tmp_path)
    svc = app.verifier
    dispatch = svc._dispatch_executor
    ran, waiting, release = Event(), Event(), Event()

    def pause_after_check(*args, **kwargs):
        result = dispatch(*args, **kwargs)
        if not ran.is_set():
            ran.set()
            assert release.wait(15)
        return result

    class PeerEvent(Event):
        def is_set(self):
            waiting.set()
            return super().is_set()

    monkeypatch.setattr(svc, "_dispatch_executor", pause_after_check)
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(svc.execute_spec, spec, plan)
        try:
            assert ran.wait(10)
            peer = pool.submit(svc.execute_spec, spec, replace(plan, aggregate_key="task:B"), cancel_event=PeerEvent())
            assert waiting.wait(5)
            marker.touch()
            forced = svc.execute_spec(spec, plan, allow_reuse=False)
            assert forced.status == "failed"
        finally:
            release.set()
        assert owner.result(10).status == "passed"
        assert peer.result(10).status == "failed"
    assert svc.find_passing("demo", commit_sha=plan.commit_sha) is None
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM lane_cache").fetchone()
