"""Cooperative maintenance shutdown, merge fencing and restart reuse."""
import signal
import sys
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest

from dcp.cli.shutdown_signals import shutdown_signals
from dcp.core import StateDB
from dcp.server import ControlPlaneApp, WorkerPool, worker
from dcp.server.lifecycle import ShutdownController
from dcp.server.services.merge_preview import checked_window
from test_app_decoupling_and_lifecycle import app, submit
from test_checkpoint_resume import _commit, _git, _init_repo, _make_app, _read_run_summary


@pytest.mark.parametrize("name", ["SIGUSR2", "SIGTERM", "SIGINT"])
def test_shutdown_signal_selects_mode_and_restores_handler(name):
    if not hasattr(signal, name):
        pytest.skip(f"{name} unavailable")
    signum = getattr(signal, name)
    previous = signal.getsignal(signum)
    lifecycle = ShutdownController()
    lifecycle.begin = Mock(wraps=lifecycle.begin)
    listener = Mock()
    stopped = threading.Event()
    listener.stop_accepting.side_effect = stopped.set
    with shutdown_signals(lifecycle, server=listener):
        signal.raise_signal(signum)
        assert stopped.wait(2)
    if name == "SIGUSR2":
        lifecycle.begin.assert_called_once_with(timeout=30.0, requeue_pre_merge=True)
    else:
        lifecycle.begin.assert_called_once_with()
    assert lifecycle.requeue_pre_merge.is_set() == (name == "SIGUSR2")
    assert signal.getsignal(signum) is previous


def test_health_advertises_maintenance(app):
    assert app.dispatch("GET", "/health").body["service"]["maintenance_requeue"] is True
    app.service_info = {"version": "test"}
    service = app.dispatch("GET", "/health").body["service"]
    assert service["maintenance_requeue"] is True and service["version"] == "test"


def test_late_delivery_claim_does_not_start(app):
    submit(app, "late", kind="deliver")
    op = app.ops.claim_next(worker_id="worker")
    deadline = app.lifecycle.begin(requeue_pre_merge=True)
    assert app.lifecycle.begin(0) == deadline
    handler = Mock()
    pool = WorkerPool(app, operation_handler=handler)
    assert pool._run_with_heartbeat(op) == ("queued", None, None)
    handler.assert_not_called()
    assert app.ops.get("demo", "late").state == "queued"
    assert not app.lifecycle.is_requeue_signalled(op.claim_token)
    assert not app.lifecycle.enter_commit_phase(op.claim_token)


def test_stale_claim_cannot_requeue_a_new_attempt(app):
    submit(app, "retry")
    first = app.ops.claim_next(worker_id="old")
    assert app.ops.requeue_for_maintenance("demo", "retry", first.claim_token).state == "queued"
    second = app.ops.claim_next(worker_id="new")
    assert app.ops.requeue_for_maintenance("demo", "retry", first.claim_token) is None
    assert app.ops.get("demo", "retry") == second


def test_normal_shutdown_cannot_be_promoted_to_maintenance():
    lifecycle = ShutdownController()
    cancel = threading.Event()
    with lifecycle.track_operation("claim", cancel, kind="deliver"):
        deadline = lifecycle.begin()
        assert lifecycle.begin(requeue_pre_merge=True) == deadline
        assert not cancel.is_set() and not lifecycle.requeue_pre_merge.is_set()
        assert lifecycle.enter_commit_phase("claim")
    assert not lifecycle.in_commit_phase("claim")


def test_checked_window_refuses_merge_even_before_event_is_set(app):
    submit(app, "race", kind="deliver")
    op = app.ops.claim_next(worker_id="worker")
    app.lifecycle.begin(requeue_pre_merge=True)
    with checked_window(app, None, None, op, threading.Event(), {}, lambda *_: nullcontext(),
                        "main", None, "ff-only", None) as stop:
        assert stop == ("cancelled", {"delivered": False}, "requeued_for_maintenance")


@pytest.mark.parametrize("phase", ["before", "commit", "intent"])
def test_deadline_only_requeues_uncommitted_deliveries(app, phase):
    submit(app, "blocked", kind="deliver")
    entered, release = threading.Event(), threading.Event()
    events = []

    def blocked(app, op, cancel):
        if phase == "commit":
            assert app.lifecycle.enter_commit_phase(op.claim_token)
        if phase == "intent":
            with app.db.write() as conn:
                conn.execute(
                    "INSERT INTO merge_intents(project_id, intent_id, aggregate_key, target_branch, "
                    "expected_base_sha, source_commit, strategy, state, created_at, updated_at) "
                    "VALUES ('demo','mi:blocked','blocked','main','a','b','ff-only','pending',1,1)"
                )
        events.append(cancel)
        entered.set()
        release.wait(5)
        return "succeeded", {"late": True}, None

    pool = WorkerPool(app, operation_handler=blocked)
    thread = threading.Thread(target=pool.run_once, kwargs={"run_maintenance": False})
    thread.start()
    try:
        assert entered.wait(2)
        claim = app.ops.get("demo", "blocked").claim_token
        app.lifecycle.begin(timeout=0, requeue_pre_merge=True)
        if phase == "commit":
            assert not events[0].is_set()
        pool.join(0)
        record = app.ops.get("demo", "blocked")
        if phase == "before":
            assert record.state == "queued"
        else:
            assert (record.state, record.error) == ("uncertain", "shutdown_deadline_expired")
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert not app.lifecycle.in_commit_phase(claim)
    assert app.ops.get("demo", "blocked") == record


def _running_candidate(tmp_path, kind, failed_lane):
    repo = tmp_path / "repo"
    _init_repo(repo, {"README": "base"})
    _git(repo, "checkout", "-b", "candidate")
    sha = _commit(repo, {
        "tests/test_a.py": """
from pathlib import Path
import os

def test_completed():
    with Path(os.environ["LOG"]).open("a") as log:
        print("completed", file=log)
""",
        "tests/test_b.py": """
from pathlib import Path
import os
import time

def test_inflight():
    marker = Path(os.environ["MARKER"])
    if not marker.exists():
        marker.touch()
        time.sleep(30)
""",
    }, "candidate")
    log, marker = tmp_path / "log", tmp_path / "marker"
    commands = [
        {"name": "fast", "input_paths": ["tests"], "cmd": ["true"]},
        {"name": "unit", "stage": 1, "input_paths": ["tests"],
         "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
         "env": {"LOG": str(log), "MARKER": str(marker)}},
    ]
    if failed_lane:
        commands.append({"name": "failed", "cmd": ["false"]})
    app, _ = _make_app(tmp_path, repo, commands)
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={
        **spec.config, "merge": {"strategy": "ff-only", "local_only": True},
        "operator_notify": {"enabled": True, "transport": "pull_relay"},
    }))
    op = submit(app, "candidate", kind=kind, sha=sha)
    return app, op, marker, log, repo


@pytest.mark.parametrize(("kind", "blocker"), [
    ("verify", None), ("deliver", None), ("verify", "user"), ("deliver", "late_user"), ("deliver", "failure"),
])
def test_worker_restarts_with_only_clean_evidence(tmp_path, kind, blocker, monkeypatch):
    app, op, marker, log, repo = _running_candidate(tmp_path, kind, blocker == "failure")
    db_path = app.db.path
    user_cancel = blocker in ("user", "late_user")
    if blocker == "late_user":
        requeue = app.ops.requeue_for_maintenance

        def cancel_before_requeue(*args):
            app.ops.request_cancel("demo", op.operation_id)
            return requeue(*args)

        monkeypatch.setattr(app.ops, "requeue_for_maintenance", cancel_before_requeue)
    pool = WorkerPool(app)
    thread = threading.Thread(target=pool.run_once, kwargs={"run_maintenance": False})
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not marker.exists() and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), app.ops.get("demo", op.operation_id)
        if blocker == "user":
            app.ops.request_cancel("demo", op.operation_id)
        app.lifecycle.begin(timeout=30, requeue_pre_merge=True)
        thread.join(10)
        assert not thread.is_alive()
        record = app.ops.get("demo", op.operation_id)
        assert record.created_at == op.created_at
        assert record.state == ("cancelled" if user_cancel else "queued")
        assert record.claim_token is record.worker_id is record.lease_until is None
        with app.db.read() as conn:
            attempt = conn.execute("SELECT * FROM execution_attempts").fetchone()
            assert attempt["state"] == "cancelled" and attempt["ended_at"]
            if not user_cancel:
                assert attempt["error"] == "requeued_for_maintenance" and record.error is None
                assert not conn.execute("SELECT 1 FROM operator_notifications").fetchone()
            rid = conn.execute("SELECT run_id FROM verification_runs WHERE status='failed'").fetchone()[0]
            assert conn.execute("SELECT run_id FROM lane_cache WHERE lane_name='fast'").fetchone()[0] == rid
            assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_attempt'").fetchone()
        summary = _read_run_summary(app, rid)
        assert summary["error"] == "interrupted_by_restart" and summary["reconciled_at"]
        assert not summary.get("cancelled")
        assert summary.get("lane_reuse_blocked", 0) == int(bool(blocker))
        checkpoint = summary["resume_checkpoints"]["unit"]
        assert checkpoint["completed_test_files"] == ["tests/test_a.py"]
        assert not app.workspaces.live_events_run_dir(rid).exists()
        with app.db.read() as conn:
            assert conn.execute(
                "SELECT 1 FROM cas_pins WHERE owner_type='verification_run' AND owner_id=? AND sha256=?",
                (f"demo:{rid}", checkpoint["events_cas_sha256"]),
            ).fetchone()
    finally:
        app.lifecycle.begin()
        thread.join(5)
        app.workspaces.close()
        app.db.close()

    restarted = ControlPlaneApp(StateDB(db_path))
    try:
        if user_cancel:
            op = submit(restarted, "retry", sha=op.payload["commit_sha"])
        if kind == "deliver" and not blocker:
            # A second maintenance request during the actual merge must drain it.
            merge = worker.merge_local_cas

            def during_merge(*args, **kwargs):
                claim = restarted.ops.get("demo", op.operation_id).claim_token
                assert restarted.lifecycle.in_commit_phase(claim)
                restarted.lifecycle.begin(requeue_pre_merge=True)
                assert not restarted.lifecycle.is_requeue_signalled(claim)
                return merge(*args, **kwargs)

            monkeypatch.setattr(worker, "merge_local_cas", during_merge)
        assert WorkerPool(restarted).run_once(run_maintenance=False)
        final = restarted.ops.get("demo", op.operation_id)
        assert final.state == ("failed" if blocker == "failure" else "succeeded"), final.error
        if kind == "deliver" and not blocker:
            assert _git(repo, "rev-parse", "main") == op.payload["commit_sha"]
        latest = restarted.verifier.latest_for_commit("demo", op.payload["commit_sha"])
        assert latest.run_id != rid
        fast = next(step for step in latest.steps if step.name == "fast")
        assert fast.cached == (not blocker)
        resumed = _read_run_summary(restarted, latest.run_id).get("resumed_checkpoints")
        if blocker:
            assert not resumed and log.read_text().splitlines() == ["completed"] * 2
        else:
            assert fast.reused_from_run_id == resumed["unit"]["from_run_id"] == rid
            assert resumed["unit"]["resumed_test_files"] == ["tests/test_b.py"]
            assert log.read_text().splitlines() == ["completed"]
    finally:
        restarted.workspaces.close()
        restarted.db.close()
