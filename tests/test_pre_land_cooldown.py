"""Reviewer quota observations are shared by both pre-land executors and acceptance."""

import json

import pytest

from dcp.core.schema import sha256_json
from dcp.executors import acceptance_reviewer
from dcp.server.routers.acceptance import active_reviewer_cooldowns, record_reviewer_cooldowns_from_runs
from test_land_fencing import _git
from test_pre_land_remote_pull import API, claim, pass_run, post, queue, seed_job
from test_pre_land_shadow_review import await_report, candidate, run, submit
from test_server_cli_consolidation_and_review import cli


PRIMARY = "claude_opus_high"
STANDBY = "gemini_neon_high"
QUOTA = "quota exhausted. Resets in 2h30m"
KEY = ("demo", "reviewer_cooldowns", "profiles")
ACCEPTANCE = "/v1/projects/demo/acceptance"


def report(app, claimed, review, status=200):
    job = claimed["job"]
    return post(app, f"/{job['fingerprint']}/report", {
        "worker_id": "remote", "claim_token": job["claim_token"], "review": review,
    }, status=status)


def apply_runs(app, runs):
    response = app.dispatch("POST", ACCEPTANCE + "/apply-verdicts",
                            raw_body=json.dumps({"reviewer_runs": runs}).encode())
    assert response.status == 200, response.body


@pytest.mark.parametrize("auto_route", [True, False])
def test_remote_quota_claim_and_pinned_pass(candidate, monkeypatch, auto_route):
    app, spec, bare, work, base, head = candidate
    policy = spec.config["review"]["post_land"]
    policy.update(quota_cooldown_max_sec=7200, auto_route_by_author=auto_route, fallback_reviewers=[STANDBY])
    app.projects.update_config(spec)
    seed_job(app)
    first = claim(app)
    review = {"verdict": "error", "reviewer_runs": [
        {"profile_id": PRIMARY, "ok": False, "error_category": "quota_exhausted", "stderr": "Resets in 2h30m"},
    ]}
    report(app, first, review)
    version, stored = app.db.kv_get(*KEY)
    entry = stored[PRIMARY]
    assert entry == {"until": entry["recorded_at"] + 7200, "recorded_at": entry["recorded_at"],
                     "reason": "Resets in 2h30m", "source": "pre_land"}
    assert report(app, first, review)["idempotent"] and app.db.kv_get(*KEY)[0] == version
    assert app.dispatch("GET", API).body["active_cooldowns"] == stored
    assert app.dispatch("GET", ACCEPTANCE + "/batch-status").body["active_cooldowns"] == stored

    tree = _git(bare, "rev-parse", f"{head}^{{tree}}")
    seed_job(app, "b" * 64, task_packet=app.tasks.get("demo", "T").to_dict(),
             review_policy_sha256=sha256_json(policy), authoritative_base_sha=base, commit_sha=head,
             candidate_tree_oid=tree)
    second = claim(app)
    assert second["project_config"]["review"]["post_land"]["cooldown_profiles"] == [PRIMARY]
    calls = []

    def invoke(profile, **kwargs):
        calls.append(profile.profile_id)
        return pass_run(profile.profile_id)

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", invoke)
    review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=second["task_packet"], base_sha=base, head_sha=head, candidate_tree_oid=tree,
        workdir=work, project_config=second["project_config"],
    )
    assert calls == [STANDBY] and review["verdict"] == "pass"
    # A concurrent success clears the cooldown before the remote worker submits its evidence.
    apply_runs(app, [pass_run(PRIMARY)])
    assert app.dispatch("GET", API).body["active_cooldowns"] == {}
    report(app, second, {"verdict": "pass", "reviewer_runs": [pass_run(PRIMARY)]}, status=400)
    assert report(app, second, review)["report"]["verdict"] == "pass"
    assert app.projects.get("demo").spec.config["review"]["post_land"] == policy


def test_expiry_extension_and_noop_writes(queue):
    db = queue.db
    failure = {"profile": {"id": PRIMARY}, "ok": False, "reason": QUOTA + "x" * 180}

    def record(runs, now, **policy):
        with db.write() as conn:
            return record_reviewer_cooldowns_from_runs(db, conn, "demo", runs, policy, source="acceptance", now=now)

    assert record([failure], 100, quota_cooldown_sec=0) == {} and db.kv_get(*KEY) is None
    entry = record([failure], 100)[PRIMARY]
    assert entry == {"until": 9100, "recorded_at": 100, "reason": failure["reason"][:160], "source": "acceptance"}
    assert record([{**failure, "reason": "quota exhausted"}], 200)[PRIMARY]["until"] == 9100
    version = db.kv_get(*KEY)[0]
    record([{**failure, "reason": "timeout"}], 300)
    assert db.kv_get(*KEY)[0] == version
    assert PRIMARY in active_reviewer_cooldowns(db, "demo", now=9099)
    assert active_reviewer_cooldowns(db, "demo", now=9100) == {}
    assert record([], 9100) == {} and db.kv_get(*KEY) == (version + 1, {})
    seed_job(queue)
    assert PRIMARY not in claim(queue)["project_config"]["review"]["post_land"].get("cooldown_profiles", [])


def test_local_quota_and_standby_across_reviews(candidate, monkeypatch):
    app, spec, _, _, _, head = candidate
    spec.config["review"]["post_land"]["fallback_reviewers"] = [STANDBY]
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    calls = []

    def invoke(profile, **kwargs):
        calls.append(profile.profile_id)
        if calls == [PRIMARY]:
            return {"ok": False, "error": QUOTA}
        return pass_run(profile.profile_id)

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", invoke)
    first = await_report(app, run(app, submit(app, head, task_id="T")).result["pre_land_review"])
    assert first["verdict"] == "pass" and calls == [PRIMARY, STANDBY]
    version, stored = app.db.kv_get(*KEY)
    assert stored[PRIMARY]["source"] == "pre_land"
    assert stored[PRIMARY]["until"] - stored[PRIMARY]["recorded_at"] == 9000
    assert run(app, submit(app, head, task_id="T")).result["pre_land_review"]["cached"]
    assert app.db.kv_get(*KEY)[0] == version
    app.tasks.update_task("demo", "T", acceptance=["Verify the revised candidate"])
    second = await_report(app, run(app, submit(app, head, task_id="T")).result["pre_land_review"])
    assert second["verdict"] == "pass" and not second["cached"]
    assert calls == [PRIMARY, STANDBY, STANDBY]
    stored[PRIMARY]["until"] = 0
    app.db.kv_cas_put(*KEY, stored)
    app.tasks.update_task("demo", "T", acceptance=["Verify after quota resets"])
    third = await_report(app, run(app, submit(app, head, task_id="T")).result["pre_land_review"])
    assert third["verdict"] == "pass" and calls == [PRIMARY, STANDBY, STANDBY, PRIMARY]
    assert app.db.kv_get(*KEY)[1] == {}


def test_acceptance_worker_consumes_and_reports_core_cooldowns(candidate, monkeypatch, capsys, tmp_path):
    app, spec, _, work, _, _ = candidate
    spec.config["review"]["post_land"].update(auto_route_by_author=True, enable_failover=False)
    app.projects.update_config(spec)
    seed_job(app)
    report(app, claim(app), {"verdict": "error", "reviewer_runs": [{"ok": False, "profile_id": PRIMARY, "error": QUOTA}]})
    app.tasks.mark_awaiting_acceptance("demo", "T")
    calls = []

    def invoke(profile, **kwargs):
        calls.append(profile.profile_id)
        return {"ok": False, "error": QUOTA}

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", invoke)
    cli(app, capsys, "acceptance", "review-batch", "--tasks", "T", "--no-resume",
        "--checkpoint-dir", str(tmp_path / "fresh"), "--workdir", str(work))
    assert calls == [STANDBY]
    stored = app.dispatch("GET", API).body["active_cooldowns"]
    assert stored[STANDBY]["source"] == "acceptance"
    assert stored[STANDBY]["until"] - stored[STANDBY]["recorded_at"] == 9000
    seed_job(app, "b" * 64)
    assert claim(app)["project_config"]["review"]["post_land"]["cooldown_profiles"] == sorted([PRIMARY, STANDBY])


@pytest.mark.parametrize("auto_route", [True, False])
def test_cooldown_cannot_lower_strict_quorum(candidate, monkeypatch, auto_route):
    app, spec, bare, work, base, head = candidate
    profiles = acceptance_reviewer.resolve_reviewer_profiles(spec.config)
    spec.config["review"]["post_land"].update(
        auto_route_by_author=auto_route, default_reviewers=[PRIMARY, STANDBY], allow_partial_pass=False,
        disabled_reviewers=sorted(profiles.keys() - {PRIMARY, STANDBY}),
    )
    app.projects.update_config(spec)
    apply_runs(app, [{"profile": {"id": PRIMARY}, "ok": False, "error": QUOTA}])
    seed_job(app, task_packet=app.tasks.get("demo", "T").to_dict())
    claimed = claim(app)
    def unexpected_call(*args, **kwargs):
        pytest.fail("reviewer invoked without an available quorum")

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", unexpected_call)
    review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=claimed["task_packet"], base_sha=base, head_sha=head,
        candidate_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
        workdir=work, project_config=claimed["project_config"],
    )
    assert review["verdict"] == "needs_human"
    report(app, claimed, {"verdict": "pass", "reviewer_runs": [pass_run(STANDBY)]}, status=400)
    if not auto_route:
        policy = app.dispatch("GET", ACCEPTANCE + "/batch-status").body["review"]["post_land"]
        assert set(policy["profiles"]) <= set(policy["disabled_reviewers"])
