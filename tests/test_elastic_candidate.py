"""Exercise real candidate settlement with a local, single-use test broker."""
import json
import socket
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core.contracts import StepResult, VerificationResult
from dcp.pipeline.checkpoint_resume import plan_checkpoint_resume
from dcp.server.services import merge_preview
from dcp.server.services import elastic_candidate as elastic
from test_land_fencing import _git
from test_pre_land_shadow_review import candidate, run, submit


@contextmanager
def offer(monkeypatch, modify, *, multi=False):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket(socket.AF_UNIX) as listener:
        db = SimpleNamespace(path=Path(tmp) / "state.db")
        folder = db.path.parent / "elastic-candidates"
        folder.mkdir(mode=0o700)
        path = folder / ("demo-2.sock" if multi else "demo.sock")
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen()
        listener.settimeout(5)
        endpoints = elastic._endpoints
        assert endpoints(db, "demo") == [path]
        assert endpoints(db, "other") == []
        folder.chmod(0o755)
        assert endpoints(db, "demo") == []
        folder.chmod(0o700)
        path.chmod(0o666)
        assert endpoints(db, "demo") == []
        path.chmod(0o600)
        if multi:
            stale = folder / "demo-1.sock"
            with socket.socket(socket.AF_UNIX) as closed:
                closed.bind(str(stale))
                stale.chmod(0o600)
            assert endpoints(db, "demo") == [stale, path]
        monkeypatch.setattr(elastic, "_endpoints", lambda _, pid: endpoints(db, pid))
        messages = []

        def serve():
            with listener.accept()[0] as peer:
                peer.settimeout(5)
                peer.sendall(b"1")
                request = json.loads(peer.makefile("rb").readline())
                plan = request["plan"]
                messages.append(request)
                result = {k: plan[k] for k in ("commit_sha", "project_id", "aggregate_key", "executor")}
                result.update(status="passed", plan_digest=request["digest"], steps=[
                    StepResult(name=c["name"], argv=tuple(c["argv"]), exit_code=0, duration_seconds=.1).to_dict()
                    for c in plan["commands"]
                ])
                reply = {"nonce": request["nonce"], "result": result}
                if modify(reply) != "disconnect":
                    peer.sendall(b".\n" + json.dumps(reply).encode() + b"\n")

        thread = threading.Thread(target=serve)
        thread.start()
        yield messages
        thread.join(6)
        assert len(messages) == 1
        assert "source_repo_path" not in messages[0]["plan"]
        assert "claim_token" not in str(messages[0])


def prepare(candidate):
    app, spec, bare, _, base, head = candidate
    spec.config["review"]["pre_land"]["mode"] = "off"
    spec.config["verify"].update(executor="docker_host", docker_image="local:v1")
    app.projects.update_config(spec)
    return app, bare, base, head


@pytest.mark.parametrize("fail", [True, False])
def test_external_candidate_uses_real_gate_and_exact_plan(candidate, monkeypatch, fail):
    app, bare, base, head = prepare(candidate)

    def result(frame):
        if fail:
            frame["result"]["status"] = "failed"
            frame["result"]["steps"][0].update(exit_code=1, passed=False)

    monkeypatch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("unexpected local rerun"))
    with offer(monkeypatch, result) as messages:
        op = run(app, submit(app, head, task_id="T"))
    assert op.state == ("failed" if fail else "succeeded"), op.error
    assert (_git(bare, "rev-parse", "main") == base) == fail
    passed = app.verifier.find_passing("demo", commit_sha=head, plan_digest=messages[0]["digest"])
    assert bool(passed) == (not fail)
    assert app.verifier.latest_for_commit("demo", head).status == ("failed" if fail else "passed")


@pytest.mark.parametrize("modify", [
    lambda _: "disconnect",
    lambda r: r.update(nonce="different"),
    lambda r: r["result"].update(commit_sha="b"*40),
    lambda r: r["result"].update(status="withdrawn", plan_digest="c"*64),
    lambda r: r["result"].update(plan_digest="c"*64),
    lambda r: r["result"].update(steps=[]),
    lambda r: r["result"]["steps"][0].update(argv=["other"]),
    lambda r: r["result"]["steps"][0].update(cancelled=True),
    lambda r: r["result"]["steps"][0].update(oom_killed=True),
    lambda r: r["result"]["steps"][0].update(exit_code=1),
])
def test_invalid_or_withdrawn_candidate_falls_back(candidate, monkeypatch, modify):
    app, bare, base, head = prepare(candidate)
    local = []
    def fail_local(*args, **kwargs):
        local.append(kwargs["commit_sha"])
        raise RuntimeError("local test failure")
    monkeypatch.setattr(app.verifier, "run_for_project", fail_local)
    with offer(monkeypatch, modify):
        op = run(app, submit(app, head, task_id="T"))
    assert op.state == "failed" and local == [head]
    assert app.verifier.latest_for_commit("demo", head) is None
    assert _git(bare, "rev-parse", "main") == base


def test_no_offload_for_full_or_cancelled():
    spec = SimpleNamespace(config={"verify": {"executor": "docker_host"}})
    op = SimpleNamespace(payload=dict(mode="full", task_id="T", changed_files_verified=True))
    cancel = threading.Event()
    assert elastic.try_candidate(None, spec, None, op, cancel) is None
    cancel.set()
    op.payload["mode"] = "targeted"
    assert elastic.try_candidate(None, spec, None, op, cancel) is None
    with socket.socketpair()[0] as sock:
        assert elastic._receive(sock, cancel, 5) is None


def test_stale_first_slot_uses_second_broker(candidate, monkeypatch):
    app, _, _, head = prepare(candidate)
    with offer(monkeypatch, lambda _: None, multi=True):
        op = run(app, submit(app, head, task_id="T"))
    assert op.state == "succeeded", op.error


def test_withdrawal_caches_completed_lane_and_resumes_checkpoint(candidate, monkeypatch):
    app, _, base, head = prepare(candidate)
    spec = candidate[1]
    spec.config["verify"]["commands"] = [
        {"name": "lint", "cmd": ["true"], "input_paths": ["first.txt"]},
        {"name": "suite", "cmd": ["pytest", "-q", "tests"], "input_paths": ["last.txt"]},
        {"name": "invalid", "cmd": ["true"], "input_paths": ["first.txt"]},
        {"name": "untracked", "cmd": ["true"]},
    ]
    plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), aggregate_key="task:T", commit_sha=head)
    lint, suite, invalid, _ = plan.commands
    events = '{"event":"test_passed","nodeid":"tests/a.py::test_a"}\n'

    def withdraw(frame):
        report = frame["result"]
        report["steps"][1].update(cancelled=True)
        report["steps"][2].update(passed=False)
        cp = dict(cmd_digest=suite.cmd_digest, events_ndjson=events, collected_count=100,
                  completed_nodeids_count=40, completed_test_files=["tests/a.py"], remaining_test_files=["tests/b.py"])
        report.update(status="withdrawn", resume_checkpoints={
            "suite": cp, "unknown": cp, "lint": cp,
            "invalid": dict(cp, cmd_digest=invalid.cmd_digest, events_ndjson="x" * (512 * 1024 + 1)),
        })

    with offer(monkeypatch, withdraw):
        assert elastic.try_plan(app, spec, plan, threading.Event(), base_sha=base, integration_tree_sha="a"*40) is None
    trees = app.verifier._lane_tree_shas(spec, plan)
    env = {c.name: app.verifier._lane_env_key(spec, plan, c) for c in plan.commands}
    with app.db.read() as conn:
        row, = conn.execute("SELECT * FROM verification_runs")
        summary = json.loads(row["summary_json"])
        assert row["status"] == "failed" and summary["error"] == "interrupted_by_elastic_withdraw"
        assert summary["base_sha"] == base and summary["integration_tree_sha"] == "a"*40
        lane, = conn.execute("SELECT * FROM lane_cache")
        assert (lane["lane_name"], lane["tree_sha"], lane["env_key"], lane["cmd_digest"]) == (
            lint.name, trees["lint"], env["lint"], lint.cmd_digest)
        assert lane["run_id"] == row["run_id"]
        assert list(summary["resume_checkpoints"]) == ["suite"]
        cp = summary["resume_checkpoints"]["suite"]
        assert "events_ndjson" not in cp
        digest = cp["events_cas_sha256"]
        assert app.db.cas.get_bytes(digest) == events.encode()
        assert conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_run' AND owner_id=? AND sha256=?",
                            ("demo:" + row["run_id"], digest)).fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
    resume = plan_checkpoint_resume(app.db, "demo", plan, exclude_run_id="next", tree_shas=trees,
                                    cached_steps={}, allow_reuse=True, mode="targeted", lane_env_keys=env)
    assert resume.from_run_id == row["run_id"]
    assert resume.resumed_lanes["suite"].rewritten_cmd.argv == ("pytest", "-q", "--", "tests/b.py")


@pytest.mark.parametrize("status", ["passed", "failed", "disconnect", "withdrawn"])
def test_integration_tree_offload_and_local_fallback(candidate, monkeypatch, status):
    app, bare, base, head = prepare(candidate)
    spec = candidate[1]
    spec.config["verify"]["commands"] = [{"name": "ok", "cmd": ["pytest"], "input_paths": ["first.txt"]}]
    op = SimpleNamespace(operation_id="op", aggregate_key="task:T", payload={"task_id": "T", "commit_sha": head})
    tree = _git(bare, "rev-parse", head + "^{tree}")
    proof = dict(base_sha=base, commit_sha=head, tree_oid=tree, strategy="squash")
    local = []

    def broker(frame):
        frame["result"]["status"] = status
        if status == "failed":
            frame["result"]["steps"][0].update(exit_code=1, passed=False)
        return status

    def dispatch(spec, run_id, plan, *, cached_steps, **kwargs):
        local.append(list(cached_steps))
        steps = tuple(cached_steps.get(c.name) or StepResult(c.name, c.argv, 0, .1) for c in plan.commands)
        return VerificationResult(run_id, "demo", plan.aggregate_key, plan.commit_sha, plan.executor, "passed", steps, .1)

    monkeypatch.setattr(app.verifier, "_dispatch_executor", dispatch)
    with offer(monkeypatch, broker) as messages:
        failure = merge_preview._run_integration_check(
            app, spec, app.plugins.get(spec.adapter), op, threading.Event(), proof,
        )
    assert proof["verified_commit"] == messages[0]["plan"]["commit_sha"] != head
    assert proof["basis"] == "integration_tree"
    assert local == {"passed": [], "failed": [], "disconnect": [[]], "withdrawn": [["ok"]]}[status]
    with app.db.read() as conn:
        if status == "failed":
            assert failure[1]["error_code"] == "integration_check_failed"
            occurrence, = conn.execute(
                "SELECT task_id, operation_id, base_sha, integration_tree_sha FROM test_failure_occurrences"
            )
            assert tuple(occurrence) == ("T", "op", base, tree)
        else:
            assert failure is None and proof["verification_status"] == "passed"
        rows = conn.execute("SELECT summary_json FROM verification_runs").fetchall()
        assert len(rows) == (2 if status == "withdrawn" else 1)
        for row in rows:
            summary = json.loads(row[0])
            assert summary["base_sha"] == base and summary["integration_tree_sha"] == tree


def test_broker_failure_recovers_verified_siblings_but_not_the_failed_lane(candidate, monkeypatch):
    from dataclasses import replace

    app, _, _, head = prepare(candidate)
    spec, verifier = candidate[1], app.verifier
    spec.config["verify"]["commands"] = [
        {"name": "fast", "cmd": ["true"], "input_paths": ["first.txt"]},
        {"name": "check", "cmd": ["false"], "input_paths": ["last.txt"]},
        {"name": "skipped", "cmd": ["true"], "input_paths": ["last.txt"]},
    ]
    plan = verifier.build_run_spec(spec, app.plugins.get(spec.adapter), aggregate_key="task:T", commit_sha=head)
    cancel = threading.Event()

    def fail(frame):
        report = frame["result"]
        report["status"] = "failed"
        report["steps"][1].update(exit_code=1, passed=False)
        report["steps"].pop()

    with monkeypatch.context() as patch, offer(patch, fail):
        first = elastic.try_plan(app, spec, plan, cancel)
    assert first.status == "failed"
    with app.db.read() as conn:
        assert [r[0] for r in conn.execute("SELECT lane_name FROM lane_cache")] == ["fast"]
    # Different images and changed commands must not use this hit.
    for alt in (replace(plan, docker_image="local:v2"),
                replace(plan, commands=(replace(plan.commands[0], argv=("other",)), *plan.commands[1:]))):
        with monkeypatch.context() as patch, offer(patch, fail):
            assert elastic.try_plan(app, spec, alt, cancel).status == "failed"
    monkeypatch.setattr(elastic, "_endpoints", lambda *args: [object()])
    assert elastic.try_plan(app, spec, plan, cancel) is None

    def dispatch(spec, run_id, plan, *, cached_steps, **kwargs):
        assert list(cached_steps) == ["fast"] and cached_steps["fast"].reused_from_run_id == first.run_id
        steps = (cached_steps["fast"], StepResult("check", ("false",), 1, 0.1))
        return VerificationResult(run_id, "demo", plan.aggregate_key, head, plan.executor, "failed", steps, .1)

    monkeypatch.setattr(verifier, "_dispatch_executor", dispatch)
    assert verifier.execute_spec(spec, plan, mode="targeted").status == "failed"
    assert not verifier.find_passing(spec.project_id, commit_sha=head, plan_digest=plan.plan_digest)


def test_fail_fast_sibling_is_not_a_reason_to_repeat_an_attested_failure(candidate, monkeypatch):
    from dataclasses import replace
    from dcp.core.errors import ValidationError

    app, _, _, head = prepare(candidate)
    spec = candidate[1]
    spec.config["verify"].update(fail_fast=True, commands=[
        {"name": name, "cmd": ["true"], "input_paths": ["first.txt"]}
        for name in ("completed", "broken", "stopped")
    ])
    plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), aggregate_key="task:T", commit_sha=head)
    cancel = threading.Event()
    with pytest.raises(ValidationError, match="project mismatch"):
        elastic.try_plan(app, spec, replace(plan, project_id="other"), cancel)

    def fail(frame):
        report = frame["result"]
        report["status"] = "failed"
        passed, broken, stopped = report["steps"]
        stopped.update(exit_code=137, passed=False, cancelled=True, stop_reason="fail_fast")
        assert elastic._outcome(plan, report) is None
        broken.update(exit_code=1, passed=False)
        assert elastic._outcome(plan, report) == "failed"
        passed.update(passed=False)
        assert elastic._outcome(plan, report) is None
        passed.update(passed=True)

    with offer(monkeypatch, fail):
        result = elastic.try_plan(app, spec, plan, cancel)
    assert result.status == "failed" and result.steps[2].cancelled and not result.steps[1].passed
    with app.db.read() as conn:
        assert [r[0] for r in conn.execute("SELECT lane_name FROM lane_cache")] == ["completed"]
