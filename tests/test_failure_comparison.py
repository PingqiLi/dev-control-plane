"""Exercise the public failure-history path with central, frozen run evidence."""
import json

import pytest

from dcp.cli.output_views import format_operation_receipt
from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.pipeline.targeted_rerun import apply_targeted_nodeids_to_run_spec
from dcp.server import ControlPlaneApp

NODE = "tests/test_parser.py::test_utf8"
HEAD, BASE = "a" * 40, "b" * 40


@pytest.fixture
def app(tmp_path):
    db = StateDB(tmp_path / "test.db")
    app = ControlPlaneApp(db)
    app.projects.register(ProjectSpec.from_dict({"id": "demo", "verify": {
        "commands": [{"name": "fast", "cmd": ["pytest", "tests"]}],
    }}))
    yield app
    db.close()


def _record(app, commit, *, failed=True, memory="6g", base=None, mode="targeted", error="same"):
    spec = app.projects.get("demo").spec
    name = "fast-shard-1" if mode == "targeted" else "fast"
    cmd = CheckCommand(name, ("pytest", "-q", NODE), memory=memory)
    plan = RunSpec("demo", "task:T", commit, "docker_host", (cmd,), docker_image="tests:v1")
    summary = {"capture_status": "complete", "passed_nodeids": [] if failed else [NODE],
               "failures": [{"nodeid": NODE, "phase": "call", "error_fingerprint": error}] if failed else []}
    step = StepResult(cmd.name, cmd.argv, int(failed), .1, test_summary=summary)
    report = dict(commit_sha=commit, plan_digest=plan.plan_digest, status="failed" if failed else "passed",
                  steps=[step.to_dict()])
    return app.verifier.record_external_result(spec, plan, outcome="failed" if failed else "succeeded",
                                               reported_result=report, mode=mode, base_sha=base)


def _show(app):
    case = app.test_failures.list_cases("demo", commit_sha=HEAD)[0]
    r = app.dispatch("GET", "/v1/projects/demo/test-failures/" + case["case_id"])
    assert r.status == 200
    return r.body["case"]["comparison"]


@pytest.mark.parametrize(("failed", "budget", "expected"), (
    (False, "6g", "new_regression"), (True, "6g", "preexisting_failure"), (True, "12g", "unknown"),
))
def test_only_matching_node_and_environment_explain_a_failure(app, failed, budget, expected):
    original = _record(app, HEAD, base=BASE)
    assert _show(app)["classification"] == "unknown"
    control = _record(app, BASE, mode="targeted_rerun", memory=budget, failed=failed)
    rerun = _record(app, HEAD, mode="targeted_rerun", failed=False, memory="12g")
    result = _show(app)
    assert result["classification"] == expected
    assert result["baseline_run_id"] == control.run_id and result["run_id"] == original.run_id
    assert result["targeted_rerun"]["candidate_comparison"] == "different_environment"
    assert result["targeted_rerun"]["run_id"] == rerun.run_id
    assert result["targeted_rerun"]["is_authoritative_ci"] is False
    assert app.verifier.latest_for_commit("demo", HEAD).status == "failed"
    with app.db.write() as conn:
        conn.execute("UPDATE verification_runs SET evidence_cas_sha256=NULL WHERE run_id=?", (control.run_id,))
    assert _show(app)["classification"] == "unknown"


def test_rerun_stays_bound_to_original_commit_after_followup_on_base(app):
    source = _record(app, HEAD, base=BASE)
    _record(app, BASE, mode="targeted_rerun")
    reply = app.dispatch("POST", "/v1/projects/demo/test-failures/rerun",
                         raw_body=json.dumps({"run_id": source.run_id}).encode())
    assert reply.status == 202, reply.body
    assert reply.body["commit_sha"] == HEAD and reply.body["is_authoritative_ci"] is False
    assert reply.body["selected_lanes"] == ["fast"]
    assert reply.body["targeted_nodeids"] == [NODE]
    assert reply.body["operation"]["payload"]["allow_reuse"] is False


def test_exact_lane_name_has_precedence_over_generated_family():
    commands = tuple(CheckCommand(name, ("pytest", "tests")) for name in ("fast", "fast-shard-1"))
    plan = RunSpec("demo", "task:T", HEAD, "local_sandbox", commands)
    updated = apply_targeted_nodeids_to_run_spec(plan, (NODE,), targeted_lane="fast-shard-1")
    assert [(c.name, c.argv) for c in updated.commands] == [("fast-shard-1", ("pytest", "--", NODE))]


def test_compact_receipt_distinguishes_aborted_resources_and_missing_work():
    result = {"status": "failed", "steps": [
        {"name": "fail", "passed": False, "test_summary": {"failed": 2}},
        {"name": "peer", "cancelled": True, "exit_code": 137, "test_summary": {"interrupted": 1, "not_run": 4}},
        {"name": "oom", "oom_killed": True, "exit_code": 137},
        {"name": "unknown", "passed": False},
    ], "skipped_lanes": ["later"]}
    receipt = {"operation": {"result": result}}
    scope = format_operation_receipt(None, "demo", receipt)["operation"]["result"]["failure_scope"]
    assert scope["peer"] == {"kind": "interrupted", "interrupted": 1, "not_run": 4}
    assert scope["fail"]["kind"] == "test_failure" and scope["oom"]["kind"] == "resource_exhausted"
    assert scope["unknown"]["kind"] == "unknown" and scope["later"]["kind"] == "not_run"
    assert "failure_scope" not in format_operation_receipt(None, "demo", receipt, raw=True)["operation"]["result"]
    result.update(steps=[], skipped_lanes=[], error="interrupted_by_restart")
    scope = format_operation_receipt(None, "demo", receipt)["operation"]["result"]["failure_scope"]
    assert scope["run"]["kind"] == "infrastructure_interruption"


def test_matching_rerun_controls_do_not_explain_a_different_formal_failure(app):
    source = _record(app, HEAD, base=BASE, error="admission")
    _record(app, HEAD, mode="targeted_rerun", memory="12g", error="timeout")
    _record(app, BASE, mode="targeted_rerun", memory="12g", error="timeout")
    case = app.test_failures.list_cases("demo", run_id=source.run_id)[0]
    result = app.dispatch("GET", "/v1/projects/demo/test-failures/" + case["case_id"]).body["case"]["comparison"]
    assert result["classification"] == "unknown"
    assert result["targeted_rerun"]["candidate_comparison"] == "different_environment"
    assert result["targeted_rerun"]["same_failure_on_base"] is True
    _record(app, BASE, mode="targeted_rerun", memory="6g", error="different")
    result = app.dispatch("GET", "/v1/projects/demo/test-failures/" + case["case_id"]).body["case"]["comparison"]
    assert result["classification"] == "unknown"
    assert result["targeted_rerun"]["same_failure_on_base"] is False
