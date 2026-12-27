"""Per-command merge proofs and lightweight recheck admission."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from dcp.core.contracts import CheckCommand, StepResult
from dcp.server.services import merge_preview
from test_parallel_merge_preview import _run_summary, execute
from test_pipe_352_optimizations import _disjoint_app


@pytest.mark.parametrize("global_trigger", [False, True])
def test_integration_executes_only_unproven_lanes(tmp_path, monkeypatch, global_trigger):
    changes = {"docs/readme.md": "updated\n"}
    if global_trigger:
        changes["tests/conftest.py"] = "# updated\n"
    lanes = {"governance": "docs", "fast": "src/a", "integration": "src/b"}
    app, _, _, claim, head, _ = _disjoint_app(
        tmp_path, main_change=changes,
        commands=[
            {"name": name, "cmd": [sys.executable, "-c", f"print('{name}')"], "input_paths": [path]}
            for name, path in lanes.items()
        ],
    )
    calls = []
    run_one = app.verifier.local_executor._run_one

    def record(cmd, **kwargs):
        calls.append((kwargs["run_id"], cmd.name))
        return run_one(cmd, **kwargs)

    monkeypatch.setattr(app.verifier.local_executor, "_run_one", record)
    try:
        op = execute(app, claim, head)
        assert op.state == "succeeded", op.error
        proof = op.result["merge_preview"]
        assert proof["basis"] == "integration_tree"
        run_id = proof["run_id"]
        steps = {s["name"]: s for s in _run_summary(app, run_id)["steps"]}
        assert steps.keys() == lanes.keys()
        executed = sorted(name for rid, name in calls if rid == run_id)
        if global_trigger:
            assert proof["disjoint_reason"] == "global_trigger:tests/conftest.py"
            assert executed == sorted(lanes)
            assert not any(s["cached"] for s in steps.values())
            return

        source = op.result["decision"]["verification"]["run_id"]
        assert proof["disjoint_reason"] == "partial_disjoint:overlap=governance"
        assert proof["disjoint_reused_lanes"] == ["fast", "integration"]
        assert proof["disjoint_overlap_lanes"] == ["governance"]
        assert proof["disjoint_base_files_count"] == 1
        assert proof["reused_from_run_id"] == source
        assert executed == ["governance"]
        assert not steps["governance"]["cached"]
        with app.db.read() as conn:
            assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_attempt'").fetchone()
            for name in ("fast", "integration"):
                step = steps[name]
                assert step["cached"] and step["duration_seconds"] == 0
                assert step["reuse_reason"] == "disjoint_merge"
                assert step["reused_from_run_id"] == source
                assert conn.execute("SELECT run_id FROM lane_cache WHERE lane_name=?", (name,)).fetchone()[0] == source
                assert conn.execute(
                    "SELECT 1 FROM cas_pins WHERE owner_type='verification_run' AND owner_id=? AND sha256=?",
                    (f"demo:{run_id}", step["stdout_cas_sha256"]),
                ).fetchone()
    finally:
        app.workspaces.close()
        app.db.close()


@pytest.mark.parametrize("invalid", [
    "cmd_digest", "stdout_cas_sha256", "stderr_cas_sha256", "test_events_cas_sha256", "failed",
])
def test_invalid_preverified_lane_runs_again(tmp_path, invalid):
    app, _, _, _, head, _ = _disjoint_app(
        tmp_path, main_change={"docs/readme.md": "new\n"},
        commands=[{"name": name, "cmd": [sys.executable, "-c", "print('ok')"]} for name in ("fast", "integration")],
    )
    try:
        spec = app.projects.get("demo").spec
        plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), aggregate_key="task:T", commit_sha=head)
        fast, integration = plan.commands
        step = StepResult(fast.name, fast.argv, 0, 1.0)
        digest = fast.cmd_digest
        if invalid == "cmd_digest":
            digest = "0" * 64
        elif invalid == "failed":
            step = replace(step, exit_code=1)
        else:
            step = replace(step, **{invalid: "0" * 64})
        valid = StepResult(integration.name, integration.argv, 0, 2.0, test_summary={"passed": 1})
        result = app.verifier.execute_spec(spec, plan, preverified_steps={
            fast.name: (step, digest, "candidate"),
            integration.name: (valid, integration.cmd_digest, "candidate"),
        })
        assert result.status == "passed", result.error
        rerun, reused = result.steps
        assert not rerun.cached and rerun.stdout_cas_sha256
        assert reused.cached and reused.reuse_reason == "disjoint_merge"
        assert reused.test_summary == valid.test_summary
    finally:
        app.workspaces.close()
        app.db.close()


@pytest.mark.parametrize("heavy", [{"needs_postgres": True}, {"timeout_seconds": 301}])
def test_only_light_partial_recheck_bypasses_busy_queue(monkeypatch, heavy):
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    ci = SimpleNamespace(github_pr=False, use_skip_ci=False)
    queued = Event()
    calls = []
    base = "old"
    key = ("p", "main")
    turn = merge_preview._recheck_turn

    def track_turn(key, cancel):
        queued.set()
        return turn(key, cancel)

    def preview(app, spec, op, pr, observations, **kwargs):
        observations["merge_preview"] = dict(base_sha=base, tree_oid=base, candidate_tree_oid="head")

    def evaluate(app, spec, plugin, op, proof, candidate, previous):
        options = heavy if op.payload["task_id"] == "heavy" else {"timeout_seconds": 300}
        cmd = CheckCommand("governance", ("true",), **options)
        return merge_preview._Checks(
            steps={"fast": (StepResult("fast", ("true",), 0, 1), "digest", base)}, overlap=(cmd,),
        )

    def recheck(app, spec, plugin, op, cancel, proof, *, preverified_steps):
        nonlocal base
        assert key not in merge_preview._finalizers
        calls.append((op.payload["task_id"], preverified_steps["fast"][2]))
        if base == "old":
            base = "moved"  # The light worker must re-evaluate before committing.

    def run(task_id):
        op = SimpleNamespace(project_id="p", payload={"task_id": task_id})
        with merge_preview.checked_window(
            app, spec, None, op, Event(), {}, lambda *args: nullcontext(), "main", None, "squash", ci,
        ) as stop:
            assert stop is None

    monkeypatch.setattr(merge_preview, "_recheck_turn", track_turn)
    monkeypatch.setattr(merge_preview, "preview", preview)
    monkeypatch.setattr(merge_preview, "_evaluate_disjoint_merge", evaluate)
    monkeypatch.setattr(merge_preview, "_run_integration_check", recheck)
    monkeypatch.setattr(merge_preview, "_base", lambda *args: base)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with turn(key, Event()):
            waiting = pool.submit(run, "heavy")
            assert queued.wait(3)
            pool.submit(run, "light").result(timeout=3)
            assert not waiting.done()
            assert calls == [("light", "old"), ("light", "moved")]
            base = "new"
        waiting.result(timeout=3)
    assert calls == [("light", "old"), ("light", "moved"), ("heavy", "new")]
    assert key not in merge_preview._rechecks
