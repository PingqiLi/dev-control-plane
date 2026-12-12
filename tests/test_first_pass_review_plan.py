"""Exercise first-round roles through real Git candidates and the existing scheduler."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import threading
import time

import pytest

from dcp.core.errors import ValidationError
from dcp.core.review_policy import resolve_pre_land
from dcp.executors import acceptance_reviewer as reviewer
from test_land_fencing import _git
from test_pre_land_remote_pull import claim, pass_run, post
from test_pre_land_shadow_review import candidate, run, submit


PROFILES = ["claude_opus_high", "gemini_neon_high"]


def configure(candidate, *, executor="local", enabled=True, **options):
    app, spec, *_ = candidate
    spec.config["review"]["pre_land"].update(
        executor=executor, mode="gated", parallel_first_pass=enabled, production_input_globs=["first.txt"],
        remote_poll_interval_seconds=.01, timeout_seconds=10,
    )
    spec.config["review"]["post_land"].update(
        default_reviewers=PROFILES, execution_mode="escalating", enable_failover=False,
    )
    spec.config["review"]["post_land"].update(options)
    app.projects.update_config(spec)
    return spec.config


def result(profile, prompt, issue=None, severity="major"):
    item = pass_run(profile.profile_id)
    item["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    if issue:
        item["payload"]["results"][0].update(verdict="reject", findings=[{
            "scope": "core_ac", "severity": severity, "location": "last.txt:1", "confidence": .95,
            "detail": issue, "evidence_quote": "last hunk", "regression_cause": "", "finding_id": "",
        }])
    return item


def execute(candidate, config, packet=None, **kw):
    app, _, _, work, base, head = candidate
    return reviewer.run_pre_land_candidate_review(
        task_packet=packet or {**app.tasks.get("demo", "T").to_dict(), "review_profile": "code_strict", "high_risk": True},
        project_config=config, base_sha=base, head_sha=head, candidate_tree_oid=_git(work, "rev-parse", "HEAD^{tree}"),
        workdir=work, **kw,
    )


@pytest.mark.parametrize("executor", ["local", "remote_pull"])
def test_two_views_one_settlement_and_replay(candidate, monkeypatch, executor):
    app, _, _, _, _, head = candidate
    configure(candidate, executor=executor)
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    prompts = {}
    ready = threading.Barrier(2, timeout=3)

    def invoke(profile, *, prompt, **kw):
        prompts[profile.profile_id] = prompt
        ready.wait()
        if profile.profile_id == PROFILES[1]:
            time.sleep(.02)
            return result(profile, prompt, "rollback residue")
        return result(profile, prompt, "missing wiring")

    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    delivery = submit(app, head, task_id="T")
    if executor == "local":
        op = run(app, delivery)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run, app, delivery)
            for _ in range(120):
                slot = claim(app)
                if slot["claimed"]:
                    break
                time.sleep(.025)
            assert slot["claimed"]
            job = slot["job"]
            report = execute(candidate, slot["project_config"], slot["task_packet"])
            url = f"/{job['fingerprint']}/report"
            body = {"worker_id": "remote", "claim_token": job["claim_token"], "review": report}
            post(app, url, {**body, "claim_token": "stale"}, status=409)
            post(app, url, body)
            assert post(app, url, body)["idempotent"]
            op = future.result(timeout=8)
    assert op.error == "pre_land_review_rejected"
    assert "entrypoint_contract" in prompts[PROFILES[0]]
    assert "failure_recovery" in prompts[PROFILES[1]]
    report = app.db.cas.get_json(op.result["pre_land_review"]["cas_sha256"])
    assert report["first_pass"]["calls"] == 2
    assert {f["detail"] for f in report["findings"]} == {"missing wiring", "rollback residue"}
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1
    replay = run(app, submit(app, head, task_id="T"))
    assert replay.result["pre_land_review"]["cached"]
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1


@pytest.mark.parametrize("enabled,risk,profile,reject_count", [
    (False, True, "code_strict", 0), (True, False, "code_strict", 0),
    (True, True, "artifact_integrity", 0), (True, True, "code_strict", 1),
])
def test_existing_routing(candidate, monkeypatch, enabled, risk, profile, reject_count):
    config = configure(candidate, enabled=enabled)
    packet = {**candidate[0].tasks.get("demo", "T").to_dict(), "review_profile": profile,
              "high_risk": risk, "review_reject_count": reject_count}
    calls = []

    def invoke(profile, *, prompt, **kw):
        calls.append(prompt)
        return result(profile, prompt, "missing wiring")

    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    review = execute(candidate, config, packet)
    assert "first_pass" not in review
    assert len(calls) == 1 and "entrypoint_contract" not in calls[0]


def test_duplicate_does_not_hide_conflicting_evidence(candidate, monkeypatch):
    config = configure(candidate)
    def invoke(profile, *, prompt, **kw):
        return result(profile, prompt, "shared defect", "blocker" if profile.profile_id == PROFILES[1] else "major")
    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    review = execute(candidate, config)
    assert review["blocker_count"] == 1 and review["major_count"] == 0
    assert len(review["findings"]) == 1 and len(review["findings"][0]["sources"]) == 2
    assert len(review["reviewer_runs"]) == 2


@pytest.mark.parametrize("partial,issue,want", [(False, None, "needs_human"), (True, None, "pass"), (False, "defect", "reject")])
def test_failed_slot_does_not_change_quorum(candidate, monkeypatch, partial, issue, want):
    config = configure(candidate, allow_partial_pass=partial)
    def invoke(profile, *, prompt, **kw):
        if profile.profile_id == PROFILES[0]:
            return result(profile, prompt, issue)
        return {"profile": profile.to_dict(), "ok": False, "error": "timed out", "elapsed_s": 1.1}
    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    review = execute(candidate, config)
    assert review["verdict"] == want
    assert "incomplete_roles" in review["first_pass"]["degraded_reasons"]
    if want == "pass":
        packet = {**candidate[0].tasks.get("demo", "T").to_dict(), "high_risk": True, "review_profile": "code_strict"}
        assert reviewer.validate_candidate_pass(review, packet, config) == review


def test_single_slot_retries_and_observations(candidate, monkeypatch):
    config = configure(candidate, default_reviewers=PROFILES[:1], max_transient_retries=1, transient_retry_delay_sec=0)
    prompts = []
    def invoke(profile, *, prompt, **kw):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {"profile": profile.to_dict(), "ok": False, "error": "invalid JSON", "elapsed_s": 1.1}
        return result(profile, prompt)
    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    review = execute(candidate, config)
    assert review["verdict"] == "pass"
    assert review["first_pass"]["calls"] == len(prompts) == 2
    assert "single_reviewer" in review["first_pass"]["degraded_reasons"]
    assert prompts[0] == prompts[1]
    assert "failure_recovery" in prompts[0] and "entrypoint_contract" in prompts[0]


def test_policy_fingerprint_and_type(candidate):
    from dcp.server.services.acceptance_service import _pre_land_fingerprint
    app, spec, _, _, _, head = candidate
    configure(candidate, enabled=False)
    with pytest.raises(ValidationError):
        resolve_pre_land({"review": {"pre_land": {"parallel_first_pass": "false"}}})
    task = app.tasks.get("demo", "T")
    op = app.ops.get("demo", submit(app, head, task_id="T")["operation_id"])
    fp = _pre_land_fingerprint(spec, task, op)
    spec.config["review"]["pre_land"]["parallel_first_pass"] = True
    assert fp != _pre_land_fingerprint(spec, task, op)


@pytest.mark.parametrize("parallel", [False, True])
def test_first_round_capture_cost(candidate, monkeypatch, parallel):
    config = configure(candidate, enabled=parallel)
    calls = []
    def invoke(profile, *, prompt, **kw):
        calls.append(profile.profile_id)
        time.sleep(.025)
        return result(profile, prompt, "missing wiring" if profile.profile_id == PROFILES[0] else "rollback residue")
    monkeypatch.setattr(reviewer, "run_reviewer_profile", invoke)
    started = time.monotonic()
    review = execute(candidate, config)
    elapsed = time.monotonic() - started
    print(f"parallel={parallel} captures={len(review['findings'])} calls={len(calls)} wall_s={elapsed:.3f}")
    assert review["verdict"] == "reject"
    assert len(review["findings"]) == len(calls) == (2 if parallel else 1)
