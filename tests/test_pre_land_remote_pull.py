"""Remote candidate review through the delivery, worker CLI and authenticated API entry points."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import importlib
import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import _dispatch_command, build_parser
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec, ValidationError
from dcp.executors import acceptance_reviewer
from dcp.server import ControlPlaneApp, worker
from dcp.server.routers.acceptance import PRE_LAND_ATTEMPT, PRE_LAND_QUEUE, pre_land_config
from test_land_fencing import _git, _push_branch_commit
from test_pre_land_shadow_review import await_report, candidate, run, submit


API = "/v1/projects/demo/pre-land-reviews"
FP = "a" * 64


@pytest.fixture
def remote(candidate, monkeypatch):
    app, spec, *_ = candidate
    spec.config["review"]["pre_land"].update(executor="remote_pull", remote_poll_interval_seconds=.01)
    app.projects.update_config(spec)
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kw: pytest.fail("Core ran the reviewer"))
    return candidate


def pass_run(profile_id="claude_opus_high", *, task_id="T"):
    profile = acceptance_reviewer.resolve_reviewer_profiles(None)[profile_id]
    return {"ok": True, "profile": profile.to_dict(), "elapsed_s": 1.2, "prompt_sha256": "a" * 16,
            "payload": {"results": [{"task_id": task_id, "verdict": "pass", "summary": "Verified candidate diff",
                                     "findings": [], "questions": [], "locked_finding_statuses": []}],
                        "out_of_scope_proposals": []}}


def pass_review(task_id="T"):
    return {"verdict": "pass", "reviewer_runs": [pass_run(task_id=task_id)]}


def post(app, suffix, body, status=200, headers=None):
    response = app.dispatch("POST", API + suffix, headers=headers, raw_body=json.dumps(body).encode())
    assert response.status == status, response.body
    return response.body


def claim(app, **kwargs):
    return post(app, "/claim", {"worker_id": "remote", **kwargs})


def configure_gate(remote, *, task_id="T", **cfg):
    app, spec, *_ = remote
    spec.config["review"]["pre_land"].update(mode="gated", timeout_seconds=10, **cfg)
    app.projects.update_config(spec)
    app.tasks.claim_task("demo", task_id, owner_thread="author", harness="codex", lease_seconds=600)


def await_claim(app, headers=None):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        result = post(app, "/claim", {"worker_id": "remote"}, headers=headers)
        if result["claimed"]:
            return result["job"]
        time.sleep(.02)
    pytest.fail("delivery did not enqueue the review")


def test_shadow_delivery_and_remote_worker(remote, tmp_path, monkeypatch, capsys):
    app, spec, bare, work, base, head = remote
    # A fresh worker only knows the old target branch. The disposable checkout
    # must fetch the pinned candidate and leave the primary checkout alone.
    clone = tmp_path / "worker"
    subprocess.run(["git", "clone", "--no-local", "--single-branch", str(bare), str(clone)], check=True, capture_output=True)
    sentinel = tmp_path / "external"
    sentinel.write_text("keep")
    (work / "link").symlink_to(sentinel)
    _git(work, "add", "link")
    _git(work, "commit", "-m", "tracked symlink")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "HEAD:refs/heads/candidate")
    spec.config["review"]["pre_land"].update(secret="private")
    spec.config["review"]["post_land"].update(api_key="private", review_scope="all")
    spec.config["goal_catalog"] = {"repo_path": str(bare), "repo_relpath": "goals.json", "inline": {"groups": []}, "token": "private"}
    app.projects.update_config(spec)
    op = run(app, submit(app, head, task_id="T"))
    assert op.state == "succeeded", op.error
    queued = op.result["pre_land_review"]
    fp = queued["fingerprint"]
    assert queued == {"executor": "remote_pull", "mode": "shadow", "verdict": "queued", "queued": True,
                      "findings_count": 0, "cached": False, "would_block": False, "cas_sha256": None, "fingerprint": fp}
    job = app.db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]
    assert _git(bare, "rev-parse", job["git_ref"]) == head
    assert "task_packet" not in job
    packet = app.db.cas.get_json(job["task_packet_cas_sha256"])
    assert packet["description"] == "Candidate contract" and "claim_token" not in packet
    heartbeat = threading.Event()
    checkout = []
    mode = sentinel.stat().st_mode
    client = _LocalAppClient(app)
    request = client.request

    def traced(method, path, payload=None):
        result = request(method, path, payload)
        if path.endswith("/heartbeat"):
            heartbeat.set()
        return result

    def review(workdir, project_config, **kw):
        checkout.append(workdir)
        assert heartbeat.wait(2)
        assert not workdir.stat().st_mode & 0o222 and not (workdir / "last.txt").stat().st_mode & 0o222
        assert (workdir / "link").is_symlink() and sentinel.stat().st_mode == mode
        assert _git(workdir, "rev-parse", "HEAD") == kw["head_sha"] == head
        assert kw["task_packet"] == packet and kw["base_sha"] == base
        assert project_config["goal_catalog"] == {"repo_relpath": "goals.json"}
        assert "private" not in json.dumps(project_config) and "verify" not in project_config
        return {"verdict": "reject", "reviewer_runs": ["e" * 50000], "findings": [{"location": "last.txt"}]}

    monkeypatch.setattr(client, "request", traced)
    monkeypatch.setattr(importlib.import_module("dcp.cli.main"), "run_pre_land_candidate_review", review)
    parser = build_parser()
    args = parser.parse_args(["acceptance", "pre-land-worker", "--project", "demo", "--workdir", str(clone),
                              "--worker-id", "desk", "--drain", "--heartbeat-seconds", "0.01"])
    assert _dispatch_command(args, client) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["processed"] == 1 and summary["worker_id"] == "desk", summary
    report = summary["results"][0]["report"]
    assert report["verdict"] == "reject" and report["would_block"] and report["worker_id"] == "desk"
    assert report["executor"] == "remote_pull" and report["task_id"] == "T" and report["commit_sha"] == head
    assert report["authoritative_base_sha"] == base and report["recorded_at"] > 0 and "reviewer_runs" not in report
    assert app.db.cas.get_json(report["cas_sha256"])["reviewer_runs"] == ["e" * 50000]
    assert not checkout[0].exists() and _git(clone, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(clone, "rev-parse", "HEAD") == base
    assert subprocess.run(["git", "-C", str(bare), "show-ref", "--verify", "--quiet", job["git_ref"]]).returncode == 1
    args = parser.parse_args(["acceptance", "pre-land-status", "--project", "demo", "--limit", "1"])
    assert _dispatch_command(args, client) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["reviews"] == [report] and status["summary"]["would_block_count"] == 1
    assert status["queue_counts"]["completed"] == 1 and "claim_token" not in status["queue"][0]
    assert "review_feedback" not in app.tasks.get("demo", "T").context
    with app.db.read() as conn:
        pins = dict(conn.execute("SELECT owner_type, sha256 FROM cas_pins WHERE owner_id=?", (fp,)))
        assert pins == {"pre_land_review": report["cas_sha256"], PRE_LAND_QUEUE: job["task_packet_cas_sha256"]}


@pytest.mark.parametrize(("review", "state"), [
    (pass_review(), "succeeded"),
    ({"verdict": "reject", "findings": [{"finding_id": "F1", "severity": "major", "detail": "missing case"}]}, "failed"),
    ({"verdict": "uncertain"}, "uncertain"),
    ({"verdict": "needs_human", "infra_retryable": True}, "succeeded"),
])
def test_remote_gate_consumes_worker_report(remote, review, state):
    app, _, bare, _, base, head = remote
    configure_gate(remote, fail_open_on_infra_error=True)
    delivery = submit(app, head, task_id="T")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run, app, delivery)
        job = await_claim(app)
        path = f"/{job['fingerprint']}/report"
        body = {"worker_id": "remote", "claim_token": job["claim_token"], "review": review}
        report = post(app, path, body)["report"]
        assert post(app, path, body) == {"accepted": True, "idempotent": True, "report": report}
        op = future.result(10)
    assert op.state == state, op.error
    assert op.result["pre_land_review"]["verdict"] == review["verdict"]
    if review["verdict"] == "reject":
        assert _git(bare, "rev-parse", "main") == base and op.result["finding_ids"] == ["F1"]
        assert app.tasks.get("demo", "T").context["locked_rework_version"] == 1
        with app.db.read() as conn:
            assert conn.execute("SELECT target FROM wake_outbox WHERE aggregate_key='task:T'").fetchone()[0] == "author"
        again = run(app, submit(app, head, task_id="T"))
        assert again.result["pre_land_review"]["cached"]
        assert app.dispatch("GET", API).body["summary"]["total_reviews"] == 1
    elif review["verdict"] == "needs_human":
        assert op.result["pre_land_degraded_reason"] == "infra_retryable"


@pytest.mark.parametrize("signoff", [False, True])
def test_timeout_uses_local_fail_open_policy(remote, signoff):
    app, spec, bare, _, base, head = remote
    if signoff:
        spec.config.setdefault("review", {})["signoff"] = {"human_signoff_paths": ["first.txt"]}
        app.tasks.update_task("demo", "T", owned_paths=["first.txt", "last.txt"])
    configure_gate(remote, fail_open_on_infra_error=True)
    spec.config["review"]["pre_land"].update(queue_wait_timeout_seconds=.03, remote_poll_interval_seconds=30)
    app.projects.update_config(spec)
    op = run(app, submit(app, head, task_id="T"))
    report = op.result["pre_land_review"]
    assert report["verdict"] == "error" and report["infra_reason"] == "timeout"
    assert report["high_risk"] is signoff and report["elapsed_s"] < 5
    assert app.db.cas.get_json(report["cas_sha256"])["executor"] == "remote_pull"
    if signoff:
        assert op.state == "failed" and _git(bare, "rev-parse", "main") == base
    else:
        assert op.state == "succeeded" and op.result["pre_land_degraded_reason"] == "timeout"


@pytest.fixture
def queue(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = ProjectSpec.from_dict({"id": "demo", "config": {"review": {"pre_land": {"job_ttl_seconds": 30}}}})
    app.projects.register(spec)
    return app


def seed_job(app, fp=FP, *, task_packet=None, **fields):
    packet = app.db.cas.put_json(task_packet or {"task_id": "T"})
    now = time.time()
    job = dict(fingerprint=fp, enqueued_at=now, queue_deadline=now + 1800, mode="shadow", high_risk=False, status="pending", attempts=0,
               created_at=time.time(), updated_at=time.time(), task_id="T", task_packet_cas_sha256=packet.sha256,
               authoritative_base_sha="1"*40, commit_sha="2"*40, candidate_tree_oid="3"*40, target_branch="main")
    job.update(fields)
    with app.db.write() as conn:
        app.db.pin_cas(conn, PRE_LAND_QUEUE, fp, [packet.sha256])
        app.db.kv_cas_put_in_tx(conn, "demo", PRE_LAND_QUEUE, fp, job)
    return job


def test_queue_priority_reclaim_prune_and_fencing(queue):
    app = queue
    first = seed_job(app, created_at=1)
    gated = seed_job(app, "b"*64, mode="gated", created_at=2)
    terminal = seed_job(app, "c"*64, status="failed", completed_at=time.time()-60)
    job = claim(app, lease_seconds=60)["job"]
    assert job["fingerprint"] == gated["fingerprint"] and job["attempts"] == 1
    fp = job["fingerprint"]
    key = ("demo", PRE_LAND_QUEUE, fp)
    app.db.prune_terminal()
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, terminal["fingerprint"]) is None
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_id=?", (terminal["fingerprint"],)).fetchone()
    owner = {"worker_id": "remote", "claim_token": job["claim_token"]}
    for invalid in ({"claim_token": "stale"}, {"worker_id": "other"}):
        post(app, f"/{fp}/heartbeat", {**owner, **invalid}, 409)
        post(app, f"/{fp}/report", {**owner, **invalid, "review": {"verdict": "pass"}}, 409)
    renewed = post(app, f"/{fp}/heartbeat", {**owner, "lease_seconds": 2000})
    assert renewed["lease_until"] > job["lease_until"]
    post(app, f"/{fp}/report", {**owner, "review": {"verdict": "unknown"}}, 400)
    app.db.kv_cas_put(*key, {**job, "lease_until": 0})
    replacement = claim(app)["job"]
    assert replacement["attempts"] == 2 and replacement["claim_token"] != owner["claim_token"]
    post(app, f"/{fp}/report", {**owner, "review": {"verdict": "pass"}}, 409)
    app.db.kv_cas_put(*key, {**replacement, "lease_until": 0})
    assert claim(app, max_attempts=2)["job"]["fingerprint"] == first["fingerprint"]
    assert app.db.kv_get(*key)[1]["error"] == "lease_expired"
    assert claim(app) == {"claimed": False, "job": None}


def test_status_legacy_records_summary_and_project_auth(queue):
    app = queue
    for index, verdict in enumerate(["pass", "reject", "pass"]):
        app.db.kv_cas_put("demo", "pre_land_review", str(index),
                          dict(verdict=verdict, would_block=verdict!="pass", elapsed_s=index,
                               **({"recorded_at": index} if index else {})))
    app.auth = Authenticator.from_dict({"principals": [{"name": "reader", "token_env": "READER",
                                                       "projects": ["demo"], "scopes": ["tasks:read"]}]},
                                       environ={"READER": "r"*20})
    assert app.dispatch("GET", API).status == 401
    headers = {"Authorization": "Bearer " + "r"*20}
    status = app.dispatch("GET", API, headers=headers, query={"limit": "0", "include_queue": "false"})
    assert status.status == 200
    assert status.body["summary"] == {"total_reviews": 3, "verdict_counts": {"pass": 2, "reject": 1},
                                      "would_block_count": 1, "p50_elapsed_s": 1., "p95_elapsed_s": 1.9}
    assert len(status.body["reviews"]) == 1 and status.body["reviews"][0]["recorded_at"] == 2
    assert "queue" not in status.body
    for suffix in ("/claim", f"/{FP}/heartbeat", f"/{FP}/report"):
        assert app.dispatch("POST", API + suffix, headers=headers).status == 403


def test_validates_review_config_and_lease_inputs(queue):
    spec = queue.projects.get("demo").spec
    cfg = spec.config["review"]["pre_land"]
    for key, invalid in (("executor", ["unknown", None]), ("remote_poll_interval_seconds", [0, 31, True, float("nan")]),
                         ("job_ttl_seconds", [float("inf"), -1, "one"])):
        for value in invalid:
            cfg[key] = value
            with pytest.raises(ValidationError):
                pre_land_config(spec)
        del cfg[key]
    cfg["remote_poll_interval_seconds"] = 31
    assert queue.dispatch("PATCH", "/v1/projects/demo", raw_body=json.dumps(spec.to_dict()).encode()).status == 400
    for invalid in ({"worker_id": " "}, {"lease_seconds": 0}, {"lease_seconds": 3601}, {"max_attempts": True},
                    {"max_attempts": 21}):
        post(queue, "/claim", {"worker_id": "desk", **invalid}, 400)
    post(queue, f"/{FP}/heartbeat", {"worker_id": "desk", "claim_token": "missing"}, 404)


@pytest.mark.parametrize("change", ["cancel", "contract", "claim"])
def test_remote_wait_fences_rework_and_merge(remote, change):
    app, _, bare, _, base, head = remote
    configure_gate(remote)
    submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="core")
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker.default_operation_handler, app, op, stop)
        job = await_claim(app)
        if change == "cancel":
            stop.set()
            assert future.result(2)[0] == "cancelled"
        elif change == "contract":
            app.tasks.update_task("demo", "T", description="Updated contract")
        else:
            claim_until = app.tasks.get("demo", "T").claim_lease_until
            app.tasks.expire_task_leases(project_id="demo", now=claim_until + 1)
            app.tasks.claim_task("demo", "T", owner_thread="replacement", harness="codex")
        post(app, f"/{job['fingerprint']}/report", {"worker_id": "remote", "claim_token": job["claim_token"],
                                                  "review": {"verdict": "reject", "findings": []}})
        if change != "cancel":
            outcome, result, error = future.result(2)
            assert outcome == "failed"
            if change == "claim":
                assert result["ownership_lost"]
            else:
                assert "contract changed" in error
    assert _git(bare, "rev-parse", "main") == base and "review_feedback" not in app.tasks.get("demo", "T").context


def test_enqueue_preserves_claim_and_promotes_gated_priority(remote):
    app, _, _, _, _, head = remote
    submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="core")
    queued = worker._pre_land_review(app, op, threading.Event(), "shadow")["pre_land_review"]
    job = claim(app)["job"]
    assert worker._pre_land_review(app, op, threading.Event(), "shadow")["pre_land_review"] == queued
    with app.db.write() as conn:
        updated = worker._enqueue_pre_land_job(app.db, conn, op, job["fingerprint"], "gated", True,
                                               job["task_packet_cas_sha256"], time.time())
        assert updated == {**job, "mode": "gated", "high_risk": True, "updated_at": updated["updated_at"]}
    post(app, f"/{job['fingerprint']}/report", {"worker_id": "remote", "claim_token": job["claim_token"],
                                              "review": pass_review()})
    cached = worker._pre_land_review(app, op, threading.Event(), "shadow")["pre_land_review"]
    assert cached["cached"] and cached["verdict"] == "pass" and not claim(app)["claimed"]


def test_concurrent_claim_and_existing_cache(queue):
    completed = seed_job(queue, "c" * 64, created_at=1)
    queue.db.kv_cas_put("demo", "pre_land_review", completed["fingerprint"], {"verdict": "pass"})
    seed_job(queue)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: claim(queue), range(2)))
    assert sum(r["claimed"] for r in responses) == 1
    assert queue.db.kv_get("demo", PRE_LAND_QUEUE, completed["fingerprint"])[1]["status"] == "completed"


@pytest.mark.parametrize(("flags", "count"), [([], 1), (["--once"], 1), (["--drain", "--max-jobs", "2"], 2)])
def test_worker_bounds_and_reports_setup_failure(queue, tmp_path, flags, count, capsys):
    for prefix in "abc":
        fp = prefix * 64
        seed_job(queue, fp, task_id=prefix, task_packet={"task_id": prefix}, git_ref=f"refs/dcp/pre-land/{fp[:16]}")
    args = build_parser().parse_args(["acceptance", "pre-land-worker", "--project", "demo", "--workdir",
                                      str(tmp_path / "missing"), *flags])
    assert _dispatch_command(args, _LocalAppClient(queue)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["processed"] == count
    for result in output["results"]:
        report = result["report"]
        assert report["verdict"] == "error"
        assert "error" in queue.db.cas.get_json(report["cas_sha256"])


def test_default_local_executor_records_observation_metadata(candidate, monkeypatch):
    app, _, _, _, base, head = candidate
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **kwargs: {"verdict": "pass"})
    delivery = run(app, submit(app, head, task_id="T"))
    report = await_report(app, delivery.result["pre_land_review"])
    status = app.dispatch("GET", API).body
    assert status["executor"] == report["executor"] == "local" and status["reviews"] == [report]
    assert report["task_id"] == "T" and report["authoritative_base_sha"] == base and report["commit_sha"] == head
    assert report["recorded_at"] > 0 and status["queue"] == []


def reviewer_accounts(app):
    scopes = {
        "writer": ["tasks:write"], "submitter": ["tasks:write", "deliver:submit"],
        "author": ["acceptance:review", "deliver:submit"], "reviewer": ["acceptance:review"],
        "other": ["acceptance:review"],
    }
    tokens = {name.upper(): name * 20 for name in scopes}
    app.auth = Authenticator.from_dict({"principals": [
        {"name": name, "scopes": allowed, "projects": ["demo"], "token_env": name.upper()}
        for name, allowed in scopes.items()
    ]}, environ=tokens)
    return {name: {"Authorization": "Bearer " + tokens[name.upper()]} for name in scopes}


def test_remote_reviewer_authority_and_quorum(remote):
    app, spec, bare, _, base, head = remote
    configure_gate(remote)
    spec.config["review"]["post_land"].update(auto_route_by_author=True, min_valid_reviewers=2,
                                           allow_same_family_failover=False)
    app.projects.update_config(spec)
    accounts = reviewer_accounts(app)
    response = app.dispatch("POST", "/v1/projects/demo/land", headers=accounts["submitter"],
                            raw_body=json.dumps({"commit_sha": head, "task_id": "T"}).encode())
    assert response.status == 202, response.body
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run, app, response.body["operation"])
        job = await_claim(app, accounts["reviewer"])
        fp = job["fingerprint"]
        assert set(job["authors"]) == {"author", "submitter"}
        assert job["claimed_principal"] == "reviewer"
        owner = {"worker_id": "remote", "claim_token": job["claim_token"]}
        valid = {"verdict": "pass", "reviewer_runs": [pass_run(), pass_run("gemini_neon_high")]}
        for name in ("writer", "submitter"):
            for suffix in ("/claim", f"/{fp}/heartbeat", f"/{fp}/report"):
                post(app, suffix, {**owner, "review": valid}, 403, accounts[name])
        for suffix in ("heartbeat", "report"):
            post(app, f"/{fp}/{suffix}", {**owner, "review": valid}, 409, accounts["other"])
        post(app, f"/{fp}/heartbeat", owner, headers=accounts["reviewer"])
        invalid = [
            {"verdict": "pass"}, {"verdict": "pass", "reviewer_runs": []},
            {"verdict": "pass", "reviewer_runs": [None]}, pass_review(),
            {"verdict": "pass", "reviewer_runs": [pass_run(), pass_run()]},
            {"verdict": "pass", "reviewer_runs": [pass_run(), pass_run("codex_astra_high")]},
            {**valid, "blocking_finding_ids": ["F1"]},
        ]
        for mutation in ({"task_id": "unrelated"}, {"verdict": "reject"}, {"verdict": "needs_human"},
                         {"findings": "bad"}, {"findings": [{"detail": "incorrect result", "severity": "major",
                           "confidence": .99, "location": "last.txt:1", "scope": "core_ac", "finding_id": "",
                           "regression_cause": "", "evidence_quote": "last hunk"}]}):
            bad = deepcopy(valid)
            bad["reviewer_runs"][0]["payload"]["results"][0].update(mutation)
            invalid.append(bad)
        for review in invalid:
            post(app, f"/{fp}/report", {**owner, "review": review}, 400, accounts["reviewer"])
        assert app.db.kv_get("demo", "pre_land_review", fp) is None
        assert app.db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]["status"] == "claimed"
        assert _git(bare, "rev-parse", "main") == base and not future.done()
        post(app, f"/{fp}/report", {**owner, "review": valid}, headers=accounts["reviewer"])
        op = future.result(10)
    assert op.state == "succeeded", op.error
    assert _git(bare, "rev-parse", "main^{tree}") == job["candidate_tree_oid"]


def test_author_and_legacy_leases(queue):
    accounts = reviewer_accounts(queue)
    seed_job(queue, authors=["author"])
    assert post(queue, "/claim", {"worker_id": "remote"}, headers=accounts["author"])["claimed"] is False
    # Older queued jobs only carry the task's author in the cold task packet.
    seed_job(queue, task_packet={"task_id": "T", "context": {"last_owner_thread": "author"}})
    job = post(queue, "/claim", {"worker_id": "remote"}, headers=accounts["author"])["job"]
    owner = {"worker_id": "remote", "claim_token": job["claim_token"]}
    post(queue, f"/{FP}/report", {**owner, "review": pass_review()}, 403, accounts["author"])
    assert queue.db.kv_get("demo", "pre_land_review", FP) is None
    del job["claimed_principal"]
    queue.db.kv_cas_put("demo", PRE_LAND_QUEUE, FP, job)
    for suffix in ("heartbeat", "report"):
        post(queue, f"/{FP}/{suffix}", {**owner, "review": pass_review()}, 409, accounts["reviewer"])


@pytest.mark.parametrize("verdict", ["error", "needs_human"])
def test_transient_report_can_retry_identical_land(remote, verdict, monkeypatch):
    app, _, bare, work, base, head = remote
    configure_gate(remote, fail_open_on_infra_error=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run, app, submit(app, head, task_id="T"))
        first = await_claim(app)
        fp = first["fingerprint"]
        path = f"/{fp}/report"
        old_body = {"worker_id": "remote", "claim_token": first["claim_token"],
                    "review": {"verdict": verdict, "infra_reason": "timeout"}}
        report = post(app, path, old_body)["report"]
        assert post(app, path, old_body) == {"accepted": True, "idempotent": True, "report": report}
        failed = future.result(5)
        assert failed.state == "failed" and failed.result["pre_land_review"] == report
        assert app.db.kv_get("demo", "pre_land_review", fp) is None
        assert app.dispatch("GET", API).body["summary"]["verdict_counts"] == {verdict: 1}
        assert _git(bare, "rev-parse", "main") == base
        future = pool.submit(run, app, submit(app, head, task_id="T"))
        second = await_claim(app)
        assert second["fingerprint"] == fp and second["attempts"] == first["attempts"] + 1
        assert second["claim_token"] != first["claim_token"] and _git(bare, "rev-parse", second["git_ref"]) == head
        assert post(app, path, old_body)["report"] == report
        post(app, path, {**old_body, "review": pass_review()}, 409)
        # Exercise the production aggregation and on-the-wire format, replacing only the model invocation.
        monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile",
                            lambda profile, **kwargs: pass_run(profile.profile_id))
        packet = app.db.cas.get_json(second["task_packet_cas_sha256"])
        review = acceptance_reviewer.run_pre_land_candidate_review(
            task_packet=packet, base_sha=base, head_sha=head, candidate_tree_oid=second["candidate_tree_oid"],
            workdir=work, project_config=app.projects.get("demo").spec.config,
        )
        assert review["verdict"] == "pass", review
        body = {**old_body, "claim_token": second["claim_token"], "review": review}
        passed = post(app, path, body)["report"]
        assert future.result(10).state == "succeeded"
    assert post(app, path, body) == {"accepted": True, "idempotent": True, "report": passed}
    assert app.db.kv_get("demo", "pre_land_review", fp)[1]["verdict"] == "pass"
    assert subprocess.run(["git", "-C", str(bare), "show-ref", "--quiet", second["git_ref"]]).returncode == 1
    assert app.dispatch("GET", API).body["summary"]["verdict_counts"] == {verdict: 1, "pass": 1}


def test_shadow_retries_transient_and_ignores_legacy_error_cache(remote):
    app, spec, _, _, _, head = remote
    spec.config["verify"]["commands"] = [{"name": "ci", "cmd": ["false"]}]
    app.projects.update_config(spec)
    run(app, submit(app, head, task_id="T"))
    job = claim(app)["job"]
    fp = job["fingerprint"]
    path = f"/{fp}/report"
    body = {"worker_id": "remote", "claim_token": job["claim_token"], "review": {"verdict": "error"}}
    transient = post(app, path, body)["report"]
    # Simulate a persisted completion from before the cache/attempt split.
    app.db.kv_cas_put("demo", "pre_land_review", fp, transient)
    queued = run(app, submit(app, head, task_id="T")).result["pre_land_review"]
    assert queued["queued"] and queued["fingerprint"] == fp
    again = claim(app)["job"]
    assert again["attempts"] == 2 and again["claim_token"] != job["claim_token"]
    post(app, path, {**body, "claim_token": again["claim_token"], "review": pass_review()})
    cached = run(app, submit(app, head, task_id="T")).result["pre_land_review"]
    assert cached["cached"] and cached["verdict"] == "pass" and not claim(app)["claimed"]
    with app.db.write() as conn:
        pin = "SELECT sha256 FROM cas_pins WHERE owner_type=? AND owner_id=?"
        assert conn.execute(pin, (PRE_LAND_ATTEMPT, job["attempt_id"])).fetchone()[0] == transient["cas_sha256"]
        conn.execute("UPDATE pre_land_records SET expires_at=0 WHERE project_id=? AND namespace=? AND key=?",
                     ("demo", PRE_LAND_ATTEMPT, job["attempt_id"]))
    app.db.prune_terminal()
    assert not claim(app)["claimed"]
    with app.db.read() as conn:
        assert conn.execute(pin, (PRE_LAND_ATTEMPT, job["attempt_id"])).fetchone() is None
        assert conn.execute(pin, ("pre_land_review", fp)).fetchone()[0] == cached["cas_sha256"]


def test_locked_checklist_and_strict_partial_pass(queue):
    spec = queue.projects.get("demo").spec
    spec.config.setdefault("review", {})["post_land"] = {"auto_route_by_author": False, "min_valid_reviewers": 1,
                                        "allow_partial_pass": False}
    queue.projects.update_config(spec)
    seed_job(queue, task_packet={"task_id": "T", "context": {
        "locked_rework_findings": [{"finding_id": "F1", "detail": "wrong result"}]}})
    job = claim(queue)["job"]
    body = {"worker_id": "remote", "claim_token": job["claim_token"], "review": pass_review()}
    path = f"/{FP}/report"
    post(queue, path, body, 400)
    body["review"]["reviewer_runs"].append(pass_run("gemini_neon_high"))
    post(queue, path, body, 400)
    for entry in body["review"]["reviewer_runs"]:
        entry["payload"]["results"][0]["locked_finding_statuses"] = [
            {"finding_id": "F1", "status": "closed", "evidence": "Checked candidate hunk"}]
    assert post(queue, path, body)["report"]["verdict"] == "pass"


def test_worker_failover_and_partial_evidence(candidate, monkeypatch):
    app, spec, bare, work, base, head = candidate
    packet = app.tasks.get("demo", "T").to_dict()
    cfg = spec.config["review"]["post_land"]
    cfg.update(auto_route_by_author=True, min_valid_reviewers=2, allow_partial_pass=False,
               enable_failover=True, allow_same_family_failover=True)

    def invoke(profile, **kwargs):
        if profile.profile_id == "claude_opus_high":
            return {**pass_run(profile.profile_id), "ok": False, "payload": None, "error": "timeout"}
        return pass_run(profile.profile_id)

    monkeypatch.setattr(acceptance_reviewer, "run_reviewer_profile", invoke)
    review = acceptance_reviewer.run_pre_land_candidate_review(
        task_packet=packet, base_sha=base, head_sha=head, candidate_tree_oid=_git(bare, "rev-parse", f"{head}^{{tree}}"),
        workdir=work, project_config=spec.config,
    )
    assert review["verdict"] == "pass" and review["degraded_same_family"], review
    assert acceptance_reviewer.validate_candidate_pass(review, packet, spec.config) == review
    for constraint in ({"enable_failover": False}, {"allow_same_family_failover": False}, {"max_failover_attempts": 0}):
        config = {"review": {"post_land": {**cfg, **constraint}}}
        with pytest.raises(ValidationError):
            acceptance_reviewer.validate_candidate_pass(review, packet, config)
    partial = {"verdict": "pass", "reviewer_runs": [r for r in review["reviewer_runs"] if not r.get("failover_for")]}
    cfg.update(allow_partial_pass=True, min_valid_reviewers=1)
    assert acceptance_reviewer.validate_candidate_pass(partial, packet, spec.config)["degraded_pass"]
    cfg["allow_partial_pass"] = False
    with pytest.raises(ValidationError):
        acceptance_reviewer.validate_candidate_pass(partial, packet, spec.config)


def test_old_database_upgrade_indexed_pages_and_claim(queue, monkeypatch):
    db = queue.db
    now = time.time()
    n = 512
    packet = db.cas.put_json({"task_id": "legacy"}).sha256
    sql = ("INSERT INTO kv_state(project_id,namespace,key,version,value_inline,value_cas_sha256,updated_at) "
           "VALUES ('demo',?,?,7,?,?,?)")
    with db.write() as conn:
        conn.execute("DROP TABLE pre_land_records")
        for i in range(n):
            fp = f"{i:064x}"
            job = dict(fingerprint=fp, status="completed", completed_at=now, created_at=i, updated_at=now,
                       task_packet_cas_sha256=packet)
            report = dict(fingerprint=fp, recorded_at=i, verdict="pass", elapsed_s=i, would_block=False)
            if i == n - 1:
                report["expires_at"] = now + 30
            conn.execute(sql, (PRE_LAND_QUEUE, fp, json.dumps(job), None, now))
            conn.execute(sql, ("pre_land_review", fp, json.dumps(report), None, now))
        pending = dict(fingerprint=FP, status="pending", mode="gated", created_at=now, updated_at=now,
                       task_packet_cas_sha256=packet, attempts=0)
        conn.execute(sql, (PRE_LAND_QUEUE, FP, None, db.cas.put_json(pending).sha256, now))

    app = ControlPlaneApp(StateDB(db.path))
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, FP) == (7, pending)
    with app.db.read() as conn:
        assert app.db.reusable_pre_land_report(conn, "demo", fp, now) == report
        assert app.db.reusable_pre_land_report(conn, "demo", fp, now + 31) is None
    # Reopening the upgraded database must preserve the versions.
    app = ControlPlaneApp(StateDB(db.path))
    decoded = []
    unpack = app.db.unpack_json

    def count_decodes(*args):
        value = unpack(*args)
        if isinstance(value, dict) and "fingerprint" in value:
            decoded.append(value["fingerprint"])
        return value

    monkeypatch.setattr(app.db, "unpack_json", count_decodes)
    traced = []
    connect = app.db._connect

    def trace_connect():
        conn = connect()
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(app.db, "_connect", trace_connect)
    page = app.dispatch("GET", API, query={"limit": "2", "offset": "2"}).body
    assert [row["recorded_at"] for row in page["reviews"]] == [n - 3, n - 4]
    assert [row["created_at"] for row in page["queue"]] == [n - 2, n - 3]
    assert page["summary"]["total_reviews"] == page["queue_counts"]["completed"] == n
    assert len(decoded) == 4
    assert claim(app)["job"]["fingerprint"] == FP
    assert decoded[4:] == [FP]
    assert not any(s.startswith("SELECT") and "FROM kv_state" in s and "pre_land_review" in s for s in traced)
    with db.read() as conn:
        for sql in traced:
            if sql.startswith("SELECT") and "FROM pre_land_records" in sql:
                plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
                assert "SEARCH pre_land_records USING" in plan, plan
                assert "TEMP B-TREE" not in plan, plan
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, FP)[0] == 8


def test_pre_land_config_validates_reviewer_timeout_and_report_exposes_questions_count(remote):
    app, spec, _, _, _, head = remote
    spec.config["review"]["pre_land"].update(timeout_seconds=300, reviewer_timeout_seconds=450)
    with pytest.raises(ValidationError, match="reviewer_timeout_seconds"):
        app.projects.update_config(spec)

    spec.config["review"]["pre_land"].update(timeout_seconds=600, reviewer_timeout_seconds=300)
    # Keep the task awaiting acceptance so its shadow review is still eligible.
    spec.config["review"]["post_land"]["review_scope"] = "all"
    app.projects.update_config(spec)
    run(app, submit(app, head, task_id="T"))
    claimed = claim(app)
    assert claimed["project_config"]["review"]["pre_land"]["reviewer_timeout_seconds"] == 300
    assert claimed["project_config"]["review"]["pre_land"]["timeout_seconds"] == 600

    job = claimed["job"]
    report = post(app, f"/{job['fingerprint']}/report", {
        "worker_id": "remote",
        "claim_token": job["claim_token"],
        "review": {
            "verdict": "needs_human",
            "findings": [],
            "questions": [{"id": "q1", "question": "Proceed?", "options": [{"label": "Yes", "detail": "Ok"}]}],
        },
    })["report"]
    assert report["verdict"] == "needs_human"
    assert report["questions_count"] == 1


def test_remote_pull_publishes_fetches_and_cleans_prior_review_ref_for_delta_diff(remote, tmp_path, monkeypatch, capsys):
    """On a rework round, server pins the prior rejected commit ref so remote worker can fetch and compute rereview_delta_diff."""
    app, spec, bare, work, base, head = remote
    clone = tmp_path / "worker"
    subprocess.run(["git", "clone", "--no-local", "--single-branch", str(bare), str(clone)], check=True, capture_output=True)

    # Seed prior rejected commit in bare repo & task review_feedback.
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "round2_fixed"}, "round2 fix")
    app.tasks.update_task_context(
        "demo",
        "T",
        {
            "review_reject_count": 1,
            "review_feedback": {"verdict": "reject", "commit_sha": head, "findings": []},
        },
    )
    op = run(app, submit(app, revised, task_id="T"))
    assert op.state == "succeeded", op.error
    fp = op.result["pre_land_review"]["fingerprint"]
    job = app.db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]
    assert job["prior_review_commit_sha"] == head
    assert job["prior_review_git_ref"] == f"refs/dcp/pre-land/{fp[:16]}-prev"
    assert _git(bare, "rev-parse", job["prior_review_git_ref"]) == head

    captured: list[dict] = []

    def inspect_review(workdir, **kw):
        # Worker must have fetched the prior commit so git cat-file succeeds inside the disposable checkout.
        assert subprocess.run(["git", "-C", str(workdir), "cat-file", "-e", f"{head}^{{commit}}"]).returncode == 0
        captured.append({"workdir": str(workdir), "head": kw["head_sha"]})
        return {"verdict": "reject", "findings": [{"location": "last.txt:1", "detail": "still pending"}]}

    client = _LocalAppClient(app)
    monkeypatch.setattr(importlib.import_module("dcp.cli.main"), "run_pre_land_candidate_review", inspect_review)
    parser = build_parser()
    args = parser.parse_args(["acceptance", "pre-land-worker", "--project", "demo", "--workdir", str(clone),
                              "--worker-id", "desk", "--drain", "--heartbeat-seconds", "0.05"])
    assert _dispatch_command(args, client) == 0
    assert len(captured) == 1 and captured[0]["head"] == revised
    # After report completion, both main and -prev refs are cleaned up from bare repo!
    assert subprocess.run(["git", "-C", str(bare), "show-ref", "--quiet", job["git_ref"]]).returncode == 1
    assert subprocess.run(["git", "-C", str(bare), "show-ref", "--quiet", job["prior_review_git_ref"]]).returncode == 1


def assert_queue_failure(app, fp, reason):
    job = app.db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]
    assert (job["status"], job["error"]) == ("failed", reason)
    assert job["completed_at"] == job["updated_at"] >= job["created_at"]


def pinned_refs(bare, fp):
    ref = f"refs/dcp/pre-land/{fp[:16]}"
    return len(_git(bare, "for-each-ref", "--format=%(refname)", ref, ref + "-prev").splitlines())



def test_enqueue_supersedes_only_pending_jobs_of_same_mode(remote):
    app, _, bare, _, base, head = remote
    claimed = seed_job(app, "b" * 64, commit_sha=head)
    lease = claim(app)["job"]
    old = seed_job(app, commit_sha=head, prior_review_commit_sha=base)
    for suffix, sha in (("", head), ("-prev", base)):
        _git(bare, "update-ref", f"refs/dcp/pre-land/{FP[:16]}{suffix}", sha)
    gated = seed_job(app, "c" * 64, mode="gated")
    submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="core")
    report = worker._pre_land_review(app, op, threading.Event(), "shadow")["pre_land_review"]
    assert report["queued"] and report["fingerprint"] != old["fingerprint"]
    assert_queue_failure(app, FP, "superseded_by_newer_candidate")
    assert not pinned_refs(bare, FP)
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, gated["fingerprint"])[1] == gated
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, claimed["fingerprint"])[1] == lease


@pytest.mark.parametrize("wait_end", ["timeout", "cancel", "replacement"])
def test_gated_wait_cleans_only_its_pending_attempt(remote, monkeypatch, wait_end):
    app, _, bare, _, base, head = remote
    configure_gate(remote, fail_open_on_infra_error=False)
    app.tasks.update_task_context("demo", "T", {"review_feedback": {"verdict": "reject", "commit_sha": base}})
    observed = []

    def end_wait(db, key, attempt_id, cfg, cancel_event):
        fp = key[-1]
        job = db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]
        assert job["attempt_id"] == attempt_id and pinned_refs(bare, fp) == 2
        observed.append(fp)
        if wait_end == "cancel":
            cancel_event.set()
        elif wait_end == "replacement":
            db.kv_cas_put("demo", PRE_LAND_QUEUE, fp, {**job, "attempt_id": "replacement"})

    monkeypatch.setattr(worker, "_wait_remote_review", end_wait)
    op = run(app, submit(app, head, task_id="T"))
    fp, = observed
    if wait_end == "replacement":
        job = app.db.kv_get("demo", PRE_LAND_QUEUE, fp)[1]
        assert (job["status"], job["attempt_id"]) == ("pending", "replacement")
        assert pinned_refs(bare, fp) == 2
    else:
        assert_queue_failure(app, fp, "cancelled" if wait_end == "cancel" else "delivery_timeout")
        assert not pinned_refs(bare, fp)
    assert op.state == ("cancelled" if wait_end == "cancel" else "failed")


def seed_operation(app, oid, state):
    app.ops.submit(project_id="demo", operation_id=oid, aggregate_key=oid, kind="deliver", payload={}, authority={})
    with app.db.write() as conn:
        conn.execute("UPDATE operations SET state=? WHERE project_id='demo' AND operation_id=?", (state, oid))


@pytest.mark.parametrize("purge", [False, True])
def test_claim_and_purge_use_same_staleness_rules(remote, purge):
    app, _, bare, _, base, head = remote
    seed_operation(app, "finished", "succeeded")
    seed_operation(app, "failed", "failed")
    seed_operation(app, "cancelled", "cancelled")
    seed_operation(app, "active", "running")
    app.tasks.cancel_task("demo", "T")
    app.tasks.add_task("demo", TaskSpec("D", "Completed task"))
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET state='done' WHERE project_id='demo' AND task_id='D'")

    def seed(index, tid, **fields):
        fp = f"{index:x}" * 64
        seed_job(app, fp, task_id=tid, created_at=1, commit_sha=head, prior_review_commit_sha=base, **fields)
        for suffix, sha in (("", head), ("-prev", base)):
            _git(bare, "update-ref", f"refs/dcp/pre-land/{fp[:16]}{suffix}", sha)
        return fp

    reasons = {
        seed(1, "same", mode="gated"): "superseded_by_newer_candidate",
        seed(2, "same", mode="gated", operation_id="finished"): "operation_succeeded",
        seed(3, "T"): "task_cancelled",
        seed(4, "D", mode="gated"): "task_done",
        seed(9, "failed-job", mode="gated", operation_id="failed"): "operation_failed",
        seed(10, "cancelled-job", mode="gated", operation_id="cancelled"): "operation_cancelled",
    }
    active = seed(5, "same", mode="gated", operation_id="active", status="claimed", lease_until=time.time()+60)
    shadow = seed(6, "same", operation_id="finished")
    keeps_fifo = seed(7, "different", mode="gated", operation_id=None)
    # A dead newer operation must not supersede the live pending candidate before it.
    reasons[seed(8, "different", mode="gated", operation_id="finished")] = "operation_succeeded"
    if purge:
        response = app.dispatch("POST", API + "/purge-stale")
        assert response.status == 200
        assert response.body["reasons"] == reasons
        assert response.body["purged"] == len(reasons)
        assert set(response.body["purged_fingerprints"]) == reasons.keys()
    assert claim(app)["job"]["fingerprint"] == keeps_fifo
    assert claim(app)["job"]["fingerprint"] == shadow
    assert not claim(app)["claimed"]
    for fp, reason in reasons.items():
        assert_queue_failure(app, fp, reason)
        assert not pinned_refs(bare, fp)
    assert pinned_refs(bare, active) == 2
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, active)[1]["status"] == "claimed"


def test_newer_candidate_with_missing_operation(queue):
    # A dangling delivery ID cannot prove that a replacement for a live gated wait
    # is active. The orphan itself stays claimable until a stale condition is proven.
    seed_operation(queue, "live-wait", "running")
    older = seed_job(queue, mode="gated", created_at=1, operation_id="live-wait")
    newer = seed_job(queue, "b" * 64, mode="gated", created_at=2, operation_id="pruned")
    assert claim(queue)["job"]["fingerprint"] == older["fingerprint"]
    assert claim(queue)["job"]["fingerprint"] == newer["fingerprint"]


def test_purge_stale_base_is_optional_authorized_and_branch_specific(remote):
    app, _, bare, _, base, head = remote
    seed_operation(app, "running", "running")
    seed_operation(app, "queued", "queued")
    seed_job(app, FP, task_id="old", operation_id="queued", commit_sha=head, prior_review_commit_sha=base)
    for suffix, sha in (("", head), ("-prev", base)):
        _git(bare, "update-ref", f"refs/dcp/pre-land/{FP[:16]}{suffix}", sha)
    seed_job(app, "b"*64, task_id="busy", operation_id="running")
    seed_job(app, "c"*64, task_id="current", authoritative_base_sha=head, target_branch="candidate")
    seed_job(app, "d"*64, task_id="unknown", target_branch="missing")
    seed_job(app, "e"*64, task_id="leased", status="claimed", lease_until=time.time()+60)
    auth = reviewer_accounts(app)
    route = "/purge-stale"
    assert app.dispatch("POST", API + route).status == 401
    post(app, route, {"include_stale_base": True}, 403, auth["writer"])
    post(app, route, {"include_stale_base": "true"}, 400, auth["reviewer"])
    empty = {"purged": 0, "purged_fingerprints": [], "reasons": {}}
    assert app.dispatch("POST", API + route, headers=auth["reviewer"]).body == empty
    assert post(app, route, {"include_stale_base": True}, headers=auth["reviewer"]) == {
        "purged": 1, "purged_fingerprints": [FP], "reasons": {FP: "stale_base"}}
    assert not pinned_refs(bare, FP)
    assert post(app, route, {"include_stale_base": True}, headers=auth["reviewer"]) == empty


def test_purge_uses_remote_pr_base_when_mirror_lags(remote, tmp_path, monkeypatch):
    _, spec, bare, work, base, head = remote
    advanced = _push_branch_commit(work, base, "remote-main", {"remote": "advance"}, "remote change")
    app = ControlPlaneApp(StateDB(tmp_path / "pr.sqlite"))
    spec = replace(spec, provider="github")
    spec.config["merge"]["local_only"] = False
    app.projects.register(spec)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *args: SimpleNamespace(
        base_branch="main", base_sha=advanced, head_sha=head))
    op, _ = app.ops.submit(project_id="demo", operation_id="pr-delivery", aggregate_key="pr:1", kind="deliver",
                           payload={"pr_number": 1}, authority={})
    seed_job(app, FP, operation_id=op.operation_id, authoritative_base_sha=advanced, commit_sha=head)
    older = seed_job(app, "b"*64, task_id="other", operation_id=op.operation_id,
                     authoritative_base_sha=base, commit_sha=head)
    assert _git(bare, "rev-parse", "main") == base
    assert post(app, "/purge-stale", {"include_stale_base": True})["reasons"] == {older["fingerprint"]: "stale_base"}
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, FP)[1]["status"] == "pending"


def claimed_job_after_timeout(app, head, monkeypatch, *, task_id="T"):
    claimed = []

    def claim_before_timeout(*args):
        claimed.append(claim(app)["job"])

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_wait_remote_review", claim_before_timeout)
        first = run(app, submit(app, head, task_id=task_id))
    assert first.state == "failed" and first.result["pre_land_review"]["infra_reason"] == "timeout"
    job, = claimed
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, job["fingerprint"])[1] == job
    return job


def report_job(app, job, review):
    return post(app, f"/{job['fingerprint']}/report", {
        "worker_id": "remote", "claim_token": job["claim_token"], "review": review,
    })


def late_pass_after_timeout(app, head, monkeypatch, *, task_id="T"):
    job = claimed_job_after_timeout(app, head, monkeypatch, task_id=task_id)
    return report_job(app, job, pass_review(task_id))["report"]


def reject_review(severity="major"):
    return {"verdict": "reject", "findings": [{
        "finding_id": "F1", "location": "last.txt:1", "detail": "Missing boundary case",
        "severity": severity, "confidence": 0.95,
    }]}


def test_late_reject_freezes_findings_once_and_wakes_owner(remote, monkeypatch):
    app, _, _, _, _, head = remote
    configure_gate(remote)
    job = claimed_job_after_timeout(app, head, monkeypatch)
    review = reject_review()
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET state='verifying' WHERE project_id='demo' AND task_id='T'")
    report = report_job(app, job, review)["report"]
    assert report_job(app, job, review) == {"accepted": True, "idempotent": True, "report": report}
    task = app.tasks.get("demo", "T")
    feedback = task.context["review_feedback"]
    assert task.state == "claimed"
    assert task.context["review_reject_count"] == task.context["locked_rework_version"] == 1
    assert task.context["locked_rework_findings"] == feedback["findings"] == review["findings"]
    assert feedback["open_finding_ids"] == ["F1"]
    assert feedback["review_fingerprint"] == job["fingerprint"] and feedback["commit_sha"] == head
    with app.db.read() as conn:
        wake, = conn.execute("SELECT * FROM wake_outbox WHERE aggregate_key='task:T'").fetchall()
        assert wake["target"] == "author"
        assert app.db.unpack_json(wake["payload_inline"], wake["payload_cas_sha256"])["reason"] == "requeued_for_rework"
    retry = run(app, submit(app, head, task_id="T"))
    assert retry.error == "pre_land_review_rejected" and retry.result["pre_land_review"]["cached"]
    assert app.tasks.get("demo", "T").context["review_feedback"] == feedback
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1


@pytest.mark.parametrize("severity", ["major", "blocker"])
def test_consecutive_late_rejects_settle_at_limit(remote, monkeypatch, severity):
    app, spec, bare, work, base, head = remote
    spec.config["review"]["post_land"].update(
        max_auto_rejects=2, auto_split_on_non_blocking_max_rejects=True, auto_lock_on_first_reject=True,
    )
    configure_gate(remote)
    notifications = []

    def notify(app, pid, task, *, event_kind, now):
        notifications.append((event_kind, app.tasks.get(pid, task.task_id).state))

    monkeypatch.setattr("dcp.server.services.acceptance_service.enqueue_task_operator_notification", notify)

    review = reject_review(severity)
    report_job(app, claimed_job_after_timeout(app, head, monkeypatch), review)
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "revised"}, "revised")
    job = claimed_job_after_timeout(app, revised, monkeypatch)
    report_job(app, job, review)
    task = app.tasks.get("demo", "T")
    assert task.context["review_reject_count"] == 2
    assert _git(bare, "rev-parse", "main") == base and len(app.tasks.list_tasks("demo")) == 1
    if severity == "blocker":
        assert task.state == "escalated" and task.claim_token is None
        assert notifications == [("task_escalated", "escalated")]
        assert task.context["escalation_kind"] == "rework_arbitration"
        assert task.context["rework_arbitration_meta"]["blocker_count"] == 1
        assert task.context["rework_arbitration_meta"]["stage"] == "pre_land"
        assert task.context.get("pre_land_auto_split_ready") is None
        return

    ready = task.context["pre_land_auto_split_ready"]
    assert task.state == "claimed" and not notifications
    assert ready["review_fingerprint"] == job["fingerprint"] and ready["commit_sha"] == revised
    assert ready["split_findings"] == task.context["locked_rework_findings"]
    assert [finding["finding_id"] for finding in ready["split_findings"]] == ["F1"]
    assert ready["reject_count"] == 2 and ready["major_count"] == 1
    assert app.db.kv_get("demo", "pre_land_review", ready["expected_contract_fp"])[1]["fingerprint"] == job["fingerprint"]

    skipped_ci = run(app, submit(app, revised, task_id="T", skip_ci_reason="already checked"))
    assert skipped_ci.error == "pre_land_review_rejected" and "pre_land_split_plan" not in skipped_ci.result
    retry = run(app, submit(app, revised, task_id="T"))
    assert retry.state == "succeeded", retry.error
    assert retry.result["pre_land_review"]["cached"] and retry.result["auto_split_after_ci"]
    assert app.verifier.find_passing("demo", commit_sha=revised) is not None
    assert _git(bare, "rev-parse", "main^{tree}") == job["candidate_tree_oid"]
    done = app.tasks.get("demo", "T")
    assert done.state == "done" and done.context.get("pre_land_auto_split_ready") is None
    followup = app.tasks.get("demo", retry.result["task_completion"]["followup_task_id"])
    assert "priority:P2" in followup.context["labels"]


def test_older_late_reject_preserves_newer_feedback(remote, monkeypatch):
    app, _, _, work, _, head = remote
    configure_gate(remote)
    older = claimed_job_after_timeout(app, head, monkeypatch)
    revised = _push_branch_commit(work, head, "candidate", {"last.txt": "newer review"}, "revised")
    newer = claimed_job_after_timeout(app, revised, monkeypatch)
    report_job(app, newer, reject_review())
    before = app.tasks.get("demo", "T")
    report_job(app, older, reject_review("blocker"))
    assert app.tasks.get("demo", "T") == before
    assert before.context["review_feedback"]["commit_sha"] == revised
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, older["fingerprint"])[1]["status"] == "completed"


@pytest.mark.parametrize("guard", ["new_claim", "new_token", "fence", "override", "cancel_requested"])
def test_late_report_respects_settlement_fences(remote, monkeypatch, guard):
    app, _, _, _, _, head = remote
    configure_gate(remote)
    job = claimed_job_after_timeout(app, head, monkeypatch)
    if guard == "new_claim":
        app.tasks.update_task_context("demo", "T", {"owner_gen": 42})
    elif guard == "new_token":
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET claim_token='replacement' WHERE project_id='demo' AND task_id='T'")
    elif guard == "fence":
        app.tasks.update_task_context("demo", "T", {
            "delivery_fence": {"operation_id": "another-land", "expires_at": time.time() + 600},
        })
    elif guard == "override":
        app.tasks.update_task_context("demo", "T", {
            "pre_land_split_override": {"decision_id": "operator-decision", "expected_commit_sha": head},
        })
    else:
        with app.db.write() as conn:
            conn.execute("UPDATE operations SET state='cancel_requested', lease_until=? WHERE operation_id=?",
                         (time.time() + 600, job["operation_id"]))
    before = app.tasks.get("demo", "T")
    report_job(app, job, reject_review())
    assert app.tasks.get("demo", "T") == before
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, job["fingerprint"])[1]["status"] == "completed"


@pytest.mark.parametrize("operation", ["expired", "missing", "legacy"])
def test_late_reject_after_operation_lease_or_snapshot_loss(remote, monkeypatch, operation):
    app, _, _, _, _, head = remote
    configure_gate(remote)
    job = claimed_job_after_timeout(app, head, monkeypatch)
    op = app.ops.get("demo", job["operation_id"])
    with app.db.write() as conn:
        if operation == "expired":
            conn.execute("UPDATE operations SET state='running', lease_until=0 WHERE operation_id=?", (op.operation_id,))
        elif operation == "missing":
            app.db.kv_cas_put_in_tx(conn, "demo", PRE_LAND_QUEUE, job["fingerprint"], {**job, "operation_id": None})
        else:
            payload = dict(op.payload)
            payload.pop("pre_land_claim_generation")
            payload.pop("candidate_tree_oid")
            payload["claim_token"] = app.tasks.get("demo", "T", conn=conn).claim_token
            conn.execute("UPDATE operations SET payload_inline=?, payload_cas_sha256=NULL WHERE operation_id=?",
                         (json.dumps(payload), op.operation_id))
    report_job(app, job, reject_review())
    task = app.tasks.get("demo", "T")
    assert task.context["review_feedback"]["review_fingerprint"] == job["fingerprint"]
    assert task.context["review_reject_count"] == 1


@pytest.mark.parametrize("handoff", ["finish", "expire"])
def test_reject_reported_between_timeout_and_operation_release(remote, monkeypatch, handoff):
    app, _, _, _, _, head = remote
    configure_gate(remote)
    submit(app, head, task_id="T")
    op = app.ops.claim_next(worker_id="core")
    jobs = []
    monkeypatch.setattr(worker, "_wait_remote_review", lambda *args: jobs.append(claim(app)["job"]))
    outcome, result, err = worker.default_operation_handler(app, op, threading.Event())
    assert result["pre_land_review"]["infra_reason"] == "timeout"
    job, = jobs
    report_job(app, job, reject_review())
    assert app.tasks.get("demo", "T").context.get("review_feedback") is None

    if handoff == "finish":
        worker.WorkerPool(app)._finish_operation(op, outcome, result, err)
    else:
        with app.db.write() as conn:
            conn.execute("UPDATE operations SET lease_until=0 WHERE operation_id=?", (op.operation_id,))
        worker.expire_operation_leases(app)
    task = app.tasks.get("demo", "T")
    assert task.context["review_feedback"]["review_fingerprint"] == job["fingerprint"]
    assert task.context["review_reject_count"] == 1


def test_active_retry_owns_reject_settlement(remote, monkeypatch):
    app, _, _, _, _, head = remote
    configure_gate(remote)
    job = claimed_job_after_timeout(app, head, monkeypatch)

    def report_while_retry_waits(*args):
        report = report_job(app, job, reject_review())["report"]
        assert app.tasks.get("demo", "T").context.get("review_feedback") is None
        return report

    monkeypatch.setattr(worker, "_wait_remote_review", report_while_retry_waits)
    retry = run(app, submit(app, head, task_id="T"))
    assert retry.error == "pre_land_review_rejected"
    assert retry.result["finding_ids"] == ["F1"]
    assert app.tasks.get("demo", "T").context["review_reject_count"] == 1


@pytest.mark.parametrize("fast_forward", [False, True])
@pytest.mark.parametrize("allow_direct_done", [False, True])
def test_disjoint_base_pass_lands(remote, monkeypatch, fast_forward, allow_direct_done):
    app, _, bare, work, base, head = remote
    task_id = "OPS-2"
    app.tasks.add_task("demo", TaskSpec(task_id, "Review candidate changes"))
    configure_gate(remote, task_id=task_id, allow_pre_land_direct_done=allow_direct_done)
    prior = late_pass_after_timeout(app, head, monkeypatch, task_id=task_id)
    if fast_forward:
        new_base = _git(bare, "rev-parse", head + "^")
        _git(bare, "update-ref", "refs/heads/main", new_base, base)
    else:
        new_base = _push_branch_commit(work, base, "main", {"parallel.txt": "unrelated"}, "parallel task")
    monkeypatch.setattr(worker, "_wait_remote_review", lambda *args: pytest.fail("requested another review"))
    landed = run(app, submit(app, head, task_id=task_id))
    assert landed.state == "succeeded", landed.error
    report = landed.result["pre_land_review"]
    fp = report["fingerprint"]
    assert fp != prior["fingerprint"]
    assert report == {**prior, "cached": True, "fingerprint": fp, "authoritative_base_sha": new_base,
                      "reused_from_fingerprint": prior["fingerprint"], "reused_from_base_sha": base}
    assert app.db.kv_get("demo", "pre_land_review", fp)[1] == report
    assert app.db.kv_get("demo", PRE_LAND_QUEUE, fp) is None
    with app.db.read() as conn:
        assert conn.execute("SELECT sha256 FROM cas_pins WHERE owner_type='pre_land_review' AND owner_id=?",
                            (fp,)).fetchone()[0] == prior["cas_sha256"]
    task = app.tasks.get("demo", task_id)
    summary = task.context["completion_summary"]
    assert summary["verification_run_id"]
    if allow_direct_done:
        assert task.state == "done" and summary["accepted_via"] == "pre_land_review"
        assert summary["pre_land_review_fingerprint"] == fp
    else:
        assert task.state == "awaiting_acceptance" and summary["post_land_review_required"]
        assert "accepted_via" not in summary
    if not fast_forward:
        assert _git(bare, "show", "main:parallel.txt") == "unrelated"
    assert landed.result["merge"]["old_base_sha"] == new_base
    assert _git(bare, "show", "main:last.txt") == "last hunk"


@pytest.mark.parametrize("failure", ["overlap", "tree_mismatch"])
def test_reused_pass_rechecked_at_merge(remote, monkeypatch, failure):
    app, _, bare, work, base, head = remote
    if failure == "overlap":
        app.tasks.update_task("demo", "T", owned_paths=["first.txt", "last.txt"])
    configure_gate(remote, allow_pre_land_direct_done=True)
    prior = late_pass_after_timeout(app, head, monkeypatch)
    if failure == "overlap":
        # An earlier proof missed an owned path. The normal candidate tree still matches.
        _git(bare, "update-ref", "refs/heads/main", head + "^", base)
        monkeypatch.setattr(worker, "_disjoint_base_pass", lambda *args: prior)
    else:
        _push_branch_commit(work, base, "main", {"unrelated.txt": "upstream"}, "parallel task")
        # Prepare a merge commit that omits the upstream file from the projected tree.
        candidate_tree = _git(bare, "rev-parse", head + "^{tree}")
        monkeypatch.setattr("dcp.pipeline.merge.merged_tree", lambda *args: candidate_tree)
    monkeypatch.setattr(worker, "_wait_remote_review", lambda *args: pytest.fail("requested another review"))
    landed = run(app, submit(app, head, task_id="T"))
    if failure == "tree_mismatch":
        assert landed.state == "failed" and landed.result["error_code"] == "requires_rebase"
        assert _git(bare, "show", "main:unrelated.txt") == "upstream"
        assert not landed.result["delivered"]
        return
    assert landed.state == "succeeded", landed.error
    assert landed.result["pre_land_review"]["reused_from_fingerprint"] == prior["fingerprint"]
    task = app.tasks.get("demo", "T")
    assert task.state == "awaiting_acceptance" and task.context["completion_summary"]["post_land_review_required"]
    assert "accepted_via" not in task.context["completion_summary"]


@pytest.mark.parametrize("change", ["overlap", "owned_directory", "owned_descendant", "contract", "non_ancestor",
                                    "directory_rename_conflict", "expired", "contract_during_git",
                                    "expired_during_git", "empty_paths"])
def test_disjoint_base_proof_falls_back_to_review(remote, monkeypatch, change):
    app, _, bare, work, base, head = remote
    if change.startswith("owned_"):
        owned = "shared" if change == "owned_directory" else "shared/leaf"
        app.tasks.update_task("demo", "T", owned_paths=["first.txt", "last.txt", owned])
    if change == "empty_paths":
        _git(work, "checkout", "-B", "empty", base)
        _git(work, "commit", "--allow-empty", "-m", "empty candidate")
        _git(work, "push", "origin", "empty")
        head = _git(work, "rev-parse", "HEAD")
    if change == "non_ancestor":
        _push_branch_commit(work, base, "main", {"old-base": "old history"}, "original base")
    if change == "directory_rename_conflict":
        base = _push_branch_commit(work, base, "main", {"dir/tracked": "original"}, "original directory")
        head = _push_branch_commit(work, base, "candidate", {"dir/new": "addition"}, "candidate addition")
    configure_gate(remote)
    if change == "empty_paths":
        empty = run(app, submit(app, head, task_id="T"))
        assert empty.state == "failed" and "no tree changes" in empty.error
        assert "pre_land_review" not in empty.result
        return
    prior = late_pass_after_timeout(app, head, monkeypatch)
    if change == "directory_rename_conflict":
        _git(work, "checkout", "-B", "main", base)
        _git(work, "mv", "dir", "relocated")
        _git(work, "commit", "-m", "rename directory")
        _git(work, "push", "origin", "main")
        assert subprocess.run(["git", "-C", bare, "merge-tree", "--write-tree", "main", head],
                              capture_output=True).returncode == 1
    else:
        moved = {"parallel": "unrelated"}
        if change == "overlap":
            moved = {"last.txt": "last hunk\n"}  # Clean merge, but the changed paths intersect.
        elif change == "owned_directory":
            moved = {"shared/other": "parallel"}
        elif change == "owned_descendant":
            moved = {"shared": "parallel"}
        _push_branch_commit(work, base, "main", moved, "advance target")
    if change == "contract":
        app.tasks.update_task("demo", "T", description="Revised specification")
        task = app.tasks.get("demo", "T")
        app.tasks.ack_task_spec("demo", "T", claim_token=task.claim_token, expected_rev=task.context["spec_rev"])
    if change == "expired":
        with app.db.write() as conn:
            conn.execute("UPDATE pre_land_records SET expires_at=0 WHERE namespace='pre_land_review' AND key=?",
                         (prior["fingerprint"],))
    if change.endswith("_during_git"):
        diff = worker.git_diff_paths

        def mutate_during_proof(repo, diff_range):
            moved = diff(repo, diff_range)
            # This write must be able to finish while Git proof is in progress.
            if change == "contract_during_git":
                app.tasks.update_task("demo", "T", description="Edited during Git proof")
            else:
                with app.db.write() as conn:
                    conn.execute("UPDATE pre_land_records SET expires_at=0 WHERE namespace=? AND key=?",
                                 ("pre_land_review", prior["fingerprint"]))
            return moved

        monkeypatch.setattr(worker, "git_diff_paths", mutate_during_proof)
    # A fresh claim must actually be published. Return a transient verdict to avoid running CI.
    def fresh_review(*args):
        job = claim(app)["job"]
        assert job["fingerprint"] != prior["fingerprint"]
        return post(app, f"/{job['fingerprint']}/report", {
            "worker_id": "remote", "claim_token": job["claim_token"], "review": {"verdict": "error"}})["report"]

    monkeypatch.setattr(worker, "_wait_remote_review", fresh_review)
    second = run(app, submit(app, head, task_id="T"))
    if change == "directory_rename_conflict":
        assert second.state == "failed" and second.result["error_code"] == "merge_conflict"
        assert "pre_land_review" not in second.result
        return
    assert second.result["pre_land_review"]["verdict"] == "error"
    assert not second.result["pre_land_review"]["cached"]
