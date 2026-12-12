"""Real delivery, isolated checks and fake reviewers. No external reviewer calls."""
import threading
from dataclasses import replace

import pytest

from dcp.core import ValidationError
from dcp.server import worker
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_gated_review import candidate, gated, land
from test_pre_land_shadow_review import submit, run


def configure(gated, code, *, enabled=True):
    app, spec, *_ = gated
    verify = spec.config["verify"]
    verify["commands"] = [
        {"name": "smoke", "cmd": ["python3", "-c", code]},
        {"name": "rest", "stage": 1, "cmd": ["python3", "-c", "print('rest')"]},
    ]
    if enabled:
        verify["before_review"] = ["smoke"]
    app.projects.update_config(spec)


@pytest.mark.parametrize("cause", ["other environment missing", "interface version drift", "rollback leaked"])
@pytest.mark.parametrize("executor", ["local", "remote_pull"])
def test_no_review_on_broken_candidate(gated, monkeypatch, cause, executor):
    app, spec, bare, _, base, head = gated
    spec.config["review"]["pre_land"].update(executor=executor, queue_wait_timeout_seconds=1)
    work = gated[3]
    fixture, assertion = {
        "other environment missing": ("targets = {'prod': 'enabled'}", "'stage' in targets"),
        "interface version drift": ("version = 'v2'", "version == 'v1'"),
        "rollback leaked": ("def rollback(pending): return pending", "not rollback(['item'])"),
    }[cause]
    head = _push_branch_commit(work, head, "broken", {"entry.py": fixture}, cause)
    configure(gated, f"from entry import *; assert {assertion}, {cause!r}")
    monkeypatch.setattr(worker, "_pre_land_review", lambda *a: pytest.fail("review started"))
    pending = submit(app, head, task_id="T")
    assert submit(app, head, task_id="T")["operation_id"] == pending["operation_id"]
    op = run(app, pending)
    assert op.state == "failed" and op.error == "verification_failed:smoke"
    report = op.result["candidate_precheck"]
    assert cause in report["failed"][0]["tail_excerpt"]
    assert report["base"] == base and report["head"] == head and report["run_id"]
    assert head in report["verify_command"] and report["classification"] == "check_failed"
    assert _git(bare, "rev-parse", "main") == base
    assert not app.tasks.get("demo", "T").context.get("review_reject_count")


def test_one_delivery_no_double_run_and_no_uncovered_pass(gated, monkeypatch):
    app, spec, bare, _, _, head = gated
    configure(gated, "print('ok')")
    events = []
    original = app.verifier._dispatch_executor

    def capture(project, run_id, plan, **kwargs):
        events.extend(c.name for c in plan.commands if c.name not in kwargs["cached_steps"])
        return original(project, run_id, plan, **kwargs)

    monkeypatch.setattr(app.verifier, "_dispatch_executor", capture)
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: events.append("review") or {"verdict": "pass"})
    op = land(app, head)
    assert op.state == "succeeded", op.error
    assert events == ["smoke", "review", "rest"]
    assert op.result["task_completion"]["state"] == "done"
    full = app.verifier.find_passing("demo", commit_sha=head)
    assert [s.name for s in full.steps] == ["smoke", "rest"]
    assert full.run_id != op.result["candidate_precheck"]["run_id"]


def test_later_failure_still_blocks(gated):
    app, spec, bare, _, base, head = gated
    configure(gated, "print('ok')")
    spec.config["verify"]["commands"][1]["cmd"] = ["false"]
    app.projects.update_config(spec)
    op = land(app, head)
    assert op.state == "failed" and "rest" in op.error
    assert op.result["candidate_precheck"]["classification"] == "passed"
    assert _git(bare, "rev-parse", "main") == base
    assert not app.verifier.find_passing("demo", commit_sha=head)


@pytest.mark.parametrize("mode", ["disabled", "unmatched", "authorized_skip"])
def test_compatible_paths(gated, mode):
    app, spec, _, _, _, head = gated
    configure(gated, "raise AssertionError()", enabled=mode != "disabled")
    if mode == "unmatched":
        spec.config["verify"]["commands"][0]["paths"] = ["unrelated/"]
        app.projects.update_config(spec)
    op = land(app, head, **({"skip_ci_reason": "verified separately"} if mode == "authorized_skip" else {}))
    assert "candidate_precheck" not in op.result
    assert op.result["pre_land_review"]["verdict"] == "pass"
    assert op.state == ("failed" if mode == "disabled" else "succeeded")


def test_undeclared_names_and_duplicate_checks_rejected(gated):
    app, spec, *_ = gated
    for invalid in (["fake"], ["ok", "ok"], "ok"):
        spec.config["verify"]["before_review"] = invalid
        with pytest.raises(ValidationError, match="before_review"):
            app.projects.update_config(spec)


def test_prefix_does_not_cross_plan_environment_or_base(gated):
    app, spec, _, _, base, head = gated
    configure(gated, "print('ok')")
    selection = dict(aggregate_key="task:T", commit_sha=head, changed_files=("last.txt",), mode="targeted")
    plugin = app.plugins.get(spec.adapter)
    prefix = app.verifier.start_review_checks(spec, plugin, **selection, names=["smoke"], base=base,
                                              allow_reuse=True, cancel_event=threading.Event())
    plan = app.verifier.build_run_spec(spec, plugin, **selection)
    assert prefix.completed(plan, base).keys() == {"smoke"}
    assert not prefix.completed(plan, "f" * 40)
    for variant in (replace(plan, commit_sha=base), replace(plan, shared_cache_key="changed"),
                    replace(plan, commands=plan.commands[:1]), replace(plan, executor="docker_host")):
        assert not prefix.completed(variant, base)
    assert not replace(prefix, result=replace(prefix.result, steps=())).completed(plan, base)
    assert not app.verifier.find_passing("demo", commit_sha=head)


def test_timeout_is_not_a_code_finding(gated, monkeypatch):
    app, spec, _, _, _, head = gated
    from dcp.core.contracts import StepResult, VerificationResult
    configure(gated, "print('ok')")

    def time_out(project, run_id, plan, **kwargs):
        step = StepResult("smoke", plan.commands[0].argv, -9, 0.1, timed_out=True, stop_reason="timeout")
        return VerificationResult(run_id, "demo", plan.aggregate_key, head, plan.executor,
                                  "failed", (step,), 0.1, error="timeout:smoke")

    monkeypatch.setattr(app.verifier, "_dispatch_executor", time_out)
    monkeypatch.setattr(worker, "_pre_land_review", lambda *a: pytest.fail("review started"))
    op = land(app, head)
    assert op.state == "failed", (op.error, op.result)
    assert op.result["candidate_precheck"]["classification"] == "infrastructure"
    assert not app.tasks.get("demo", "T").context.get("review_reject_count")


def test_cancellation_before_prefix_no_external_effects(gated):
    app, spec, bare, _, base, head = gated
    configure(gated, "print('ok')")
    operation = app.ops.get("demo", submit(app, head, task_id="T")["operation_id"])
    cancel = threading.Event()
    cancel.set()
    assert worker.default_operation_handler(app, operation, cancel)[0] == "cancelled"
    assert _git(bare, "rev-parse", "main") == base


def test_local_contract_warning_only_for_bound_claim(monkeypatch, capsys):
    from dcp.cli import local_delivery
    binding = dict(project_id="demo", task_id="T", claim_token="private", claimed_at=1,
                   interface_snapshot={"fingerprint": "original"})
    monkeypatch.setattr(local_delivery, "read_local_claim_state", lambda: binding)
    def passive_read(*args, full=False):
        assert full  # A preflight interface check must not register an author presentation.
        return {**binding, "interface_contracts": {"fingerprint": "revised", "status": "observed",
                                                  "declarations": [], "peers": []}}
    monkeypatch.setattr(local_delivery, "read_author_packet", passive_read)
    from types import SimpleNamespace
    client = SimpleNamespace(request=None)
    assert local_delivery.contract_advisory(client, "demo", "other") is None
    assert capsys.readouterr().err == ""
    warning = local_delivery.contract_advisory(client, "demo", "T")
    assert warning["drift"]["status"] == "changed" and binding["claim_token"] not in str(warning)
    assert capsys.readouterr().err == ""


def test_new_claim_can_still_have_a_version_conflict():
    from dcp.cli.candidate_checks import summarize_candidate
    from dcp.cli.contract_snapshot import snapshot

    packet = {"project_id": "demo", "task_id": "T", "spec_rev": 2, "claim_token": "secret", "claimed_at": 42,
              "land_checklist": {}, "candidate_checklist": {}, "interface_contracts": {
                  "status": "observed", "declarations": ["consumes:report@v1"], "fingerprint": "same",
                  "peers": [{"task_id": "P", "interface": "report", "version": "v2", "risk": "version_mismatch"}]}}
    binding = {**packet, "interface_snapshot": snapshot(packet["interface_contracts"])}
    view = summarize_candidate(packet, ["consumer.py"], "a" * 40, "b" * 40, binding)
    assert view["interface_drift"]["status"] == "unchanged"
    assert view["interface_warnings"][0]["risk"] == "version_mismatch"
    assert "secret" not in str(view)
