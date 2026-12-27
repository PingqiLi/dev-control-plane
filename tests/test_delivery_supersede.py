"""Transactional replacement of a task-linked land, including stale worker snapshots."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from dcp.core import ConflictError, StaleClaimError, TaskSpec, continuation_recovery
from dcp.server import WorkerPool
from dcp.server.services.acceptance_service import settle_late_pre_land_reject
from test_batch2_p1_reliability import request
from test_continuation_recovery import UUID_A, _continuation_msgs, _setup_app
from test_path_scope_option_c import _land

A, B, C = (ch * 40 for ch in "abc")


@pytest.fixture
def case(tmp_path):
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Task"))
    task = app.tasks.claim_task("demo", "T", owner_thread=UUID_A, harness="codex")
    try:
        yield app, task
    finally:
        app.db.close()


def submit(app, task, head=A, **kwargs):
    response = _land(app, task, head, **kwargs)
    assert response.status == 202, response.body
    return response.body["operation"]["operation_id"]


def take(app, oid):
    op = app.ops.claim_next(project_id="demo", operation_id=oid, worker_id="worker")
    assert op and op.state == "running"
    return op


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("fields", [{}, {"pr_number": 17}, {"aggregate_key": "other", "owner_target": "x" * 4096}])
def test_conflict_uses_real_payload_and_returns_exact_retry(case, fields, running):
    app, task = case
    oid = submit(app, task, **fields)
    if "owner_target" in fields:
        with app.db.read() as conn:
            assert conn.execute("SELECT payload_cas_sha256 FROM operations").fetchone()[0]
    old = take(app, oid) if running else app.ops.get("demo", oid)
    response = _land(app, task, B, author_model="ignored")
    assert response.status == 409
    assert response.body["detail"] == {
        "error": "active_delivery", "operation_id": oid, "state": old.state, "commit_sha": A,
        "supersedable": True, "next_action": f"Retry with --supersede {oid}",
    }
    assert app.ops.get("demo", oid) == old
    assert app.tasks.get("demo", "T") == task
    replacement = _land(app, task, B, supersede_operation_id=oid)
    assert replacement.status == 202 and replacement.body["created"]
    assert replacement.body["superseded_operation_id"] == oid
    assert replacement.body["operation"]["state"] == "queued"
    new_id = replacement.body["operation"]["operation_id"]
    previous = app.ops.get("demo", oid)
    assert previous.cancel_requested and previous.state == ("cancel_requested" if running else "cancelled")
    assert previous.authority["superseded_by"] == new_id
    assert previous.authority["cancel_source"] == "superseded"
    if not running:
        assert previous.error == "superseded_by_newer_commit"
    replay = _land(app, task, B, supersede_operation_id=oid)
    assert replay.status == 202 and replay.body == {**replacement.body, "created": False}
    assert _land(app, task, B, supersede_operation_id="other").status == 409
    assert app.ops.get("demo", oid) == previous
    assert app.db.kv_get("demo", "continuation_user_stop", "T") is None
    assert not _continuation_msgs(app, "T")


@pytest.mark.parametrize("prior", [None, "maintenance"])
@pytest.mark.parametrize("outcome", ["cancelled", "failed", "uncertain"])
def test_finish_uses_persisted_supersession_and_never_revives(case, prior, outcome):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)
    if prior:
        app.ops.request_cancel("demo", oid, cancel_source=prior)
    submit(app, task, B, supersede_operation_id=oid)
    assert app.ops.requeue_for_maintenance("demo", oid, old.claim_token) is None
    assert app.ops.get("demo", oid).authority["cancel_source"] == (prior or "superseded")
    with pytest.raises(StaleClaimError):
        app.tasks.acquire_delivery_fence("demo", "T", operation_id=oid, commit_sha=A,
                                         claim_token=task.claim_token, operation_claim_token=old.claim_token)
    result = {"error_code": "timeout"}
    error = "shutdown_before_execution"
    assert continuation_recovery.recovery_for_operation(old, outcome, result, error)
    WorkerPool(app)._finish_operation(old, outcome, result, error)
    finished = app.ops.get("demo", oid)
    assert finished.state == outcome
    assert continuation_recovery.recovery_for_operation(finished, outcome, result, error) is None
    assert not _continuation_msgs(app, "T")
    assert app.tasks.get("demo", "T") == task
    if outcome == "uncertain":
        with pytest.raises(ConflictError, match="superseded"):
            app.ops.resolve_uncertain("demo", oid, expected_version=finished.version, outcome="queued", evidence={})
        assert app.ops.get("demo", oid) == finished


def test_only_superseded_candidate_lanes_are_blocked(case):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)
    with app.db.write() as conn:
        conn.executemany(
            "INSERT INTO verification_runs(project_id,run_id,aggregate_key,commit_sha,executor,status,"
            "summary_json,created_at,updated_at) VALUES('demo',?,?,?,'local',?,?,1,1)",
            [
                ("checkpoint", old.aggregate_key, A, "failed", json.dumps({"maintenance_operation_id": oid})),
                ("current", old.aggregate_key, A, "running", "{}"),
                ("other-commit", old.aggregate_key, C, "running", "{}"),
                ("other-aggregate", "different", A, "running", "{}"),
                ("other-attempt", old.aggregate_key, A, "failed", json.dumps({"maintenance_operation_id": "other"})),
            ],
        )
    submit(app, task, B, supersede_operation_id=oid)
    with app.db.read() as conn:
        rows = conn.execute("SELECT run_id,summary_json FROM verification_runs")
        assert {rid for rid, summary in rows if json.loads(summary).get("lane_reuse_blocked")} == {
            "checkpoint", "current",
        }


def test_late_gated_reject_ignored_by_worker_and_remote_settlement(case, monkeypatch):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)
    submit(app, task, B, supersede_operation_id=oid)
    gated = replace(old, payload={**old.payload, "pre_land_gated": True})
    monkeypatch.setattr("dcp.server.worker.settle_unconsumed_pre_land_reject",
                        lambda *_: pytest.fail("superseded operation reached settlement"))
    WorkerPool(app)._finish_operation(gated, "cancelled", {}, "shutdown_before_execution")
    spec = app.projects.get("demo").spec
    with app.db.write() as conn:
        job = {"task_id": "T", "operation_id": oid, "commit_sha": A}
        assert settle_late_pre_land_reject(app, conn, spec, job, {"verdict": "reject"}, time.time()) is None
    assert app.tasks.get("demo", "T") == task


@pytest.mark.parametrize("fields", [{}, {"aggregate_key": "custom", "owner_target": "z" * 4096}])
def test_late_automatic_attempt_does_not_resurrect_superseded_sha(case, fields):
    app, task = case
    old = submit(app, task, **fields)
    new = submit(app, task, B, supersede_operation_id=old)
    app.ops.request_cancel("demo", new)
    response = _land(app, task, A)
    assert response.status == 409 and f"superseded by {new}" in response.body["message"]
    assert len(app.ops.list(project_id="demo")) == 2
    assert submit(app, task, A, operation_id="explicit") == "explicit"


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_terminal_target_preserves_outcome(case, state):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)
    app.ops.finish("demo", oid, old.claim_token, outcome=state, error="original")
    new = submit(app, task, B, supersede_operation_id=oid)
    stored = app.ops.get("demo", oid)
    assert stored.state == state and stored.error == "original" and not stored.cancel_requested
    assert stored.authority["superseded_by"] == new and "cancel_source" not in stored.authority


@pytest.mark.parametrize("boundary", [
    "fence", "other_fence", "pending", "merged", "context", "kv", "cold_result", "uncertain", "succeeded",
])
def test_merge_boundary_blocks_replacement_with_status_action(case, boundary):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)
    if boundary in ("fence", "other_fence"):
        app.tasks.acquire_delivery_fence("demo", "T", operation_id=oid if boundary == "fence" else "other",
                                         claim_token=task.claim_token, commit_sha=A)
    elif boundary in ("pending", "merged"):
        with app.db.write() as conn:
            conn.execute(
                "INSERT INTO merge_intents(project_id,intent_id,aggregate_key,target_branch,expected_base_sha,"
                "source_commit,strategy,state,created_at,updated_at) VALUES('demo',?,?,'main',?,?,'ff',?,1,1)",
                (f"mi:{oid}", old.aggregate_key, C, A, boundary),
            )
    elif boundary == "context":
        app.tasks.update_task_context("demo", "T", {"merged_pending_settlement": {"operation_id": oid}})
    elif boundary == "kv":
        app.db.kv_cas_put("demo", "merged_pending_settlement", f"T:{oid}", {"operation_id": oid})
    elif boundary == "cold_result":
        app.ops.finish("demo", oid, old.claim_token, outcome="failed",
                       result={"settlement_status": "merged_pending_settlement", "log": "x" * 4096})
    else:
        app.ops.finish("demo", oid, old.claim_token, outcome=boundary)
    before = app.ops.get("demo", oid)
    for fields in ([{}] if before.state in ("running", "uncertain") else []) + [{"supersede_operation_id": oid}]:
        response = _land(app, task, B, **fields)
        assert response.status == 409, response.body
        detail = response.body["detail"]
        assert not detail["supersedable"]
        assert detail["next_action"] == f"dcp status --project demo --operation {oid}"
    assert app.ops.get("demo", oid) == before and len(app.ops.list(project_id="demo")) == 1


@pytest.mark.parametrize("bad", ["missing", "wrong_task", "wrong_project", "same_sha", "stale_token",
                                 "old_owner", "multiple", "external", "taskless"])
def test_invalid_target_fails_closed(case, bad):
    app, task = case
    oid = submit(app, task)
    fields = {}
    if bad == "missing":
        oid = "missing"
    elif bad == "wrong_task":
        app.tasks.add_task("demo", TaskSpec("S", "Another task"))
        task = app.tasks.claim_task("demo", "S", owner_thread=UUID_A, harness="codex")
    elif bad == "wrong_project":
        app.projects.register(replace(app.projects.get("demo").spec, project_id="other", repository_id="other"))
        oid = "foreign"
        app.ops.submit(project_id="other", operation_id=oid, aggregate_key="foreign", kind="deliver",
                       payload=app.ops.list(project_id="demo")[0].payload, authority={"mode": "declarative_land"})
    elif bad == "same_sha":
        fields["operation_id"] = "different"
    elif bad == "stale_token":
        fields["claim_token"] = "stale"
    elif bad == "old_owner":
        app.tasks.update_task_context("demo", "T", {"owner_gen": task.context["owner_gen"] + 1})
    elif bad in ("multiple", "external", "taskless"):
        payload = {**app.ops.get("demo", oid).payload, "commit_sha": C}
        if bad == "taskless":
            payload.pop("task_id")
        app.ops.submit(project_id="demo", operation_id="second", aggregate_key="another", kind="deliver",
                       payload=payload, authority={"mode": "external" if bad == "external" else "declarative_land"})
        if bad == "multiple":
            assert not _land(app, task, B).body["detail"]["supersedable"]
        else:
            oid = "second"
    before = app.ops.list(project_id="demo")
    response = _land(app, task, A if bad == "same_sha" else B, supersede_operation_id=oid, **fields)
    assert response.status == 409, response.body
    assert app.ops.list(project_id="demo") == before


def test_request_validation_and_internal_only_cancel(case):
    app, task = case
    oid = submit(app, task)
    for value in (None, 7, "", " "):
        assert _land(app, task, B, supersede_operation_id=value).status == 400
    assert request(app, "POST", "land", {"commit_sha": B, "supersede_operation_id": oid}).status == 409
    assert request(app, "POST", f"operations/{oid}/cancel", {"cancel_source": "superseded"}).status == 400
    op = app.ops.get("demo", oid)
    assert op.state == "queued"
    source_only = replace(op, authority={"cancel_source": "superseded"})
    assert continuation_recovery.recovery_for_operation(source_only, "cancelled", {}, "shutdown_before_execution") is None


@pytest.mark.parametrize("change", ["owner", "lease", "token", "state"])
def test_claim_is_rechecked_after_preflight(case, monkeypatch, change):
    app, task = case
    oid = submit(app, task)
    original = app.ops.submit

    def change_then_submit(**kwargs):
        if change == "owner":
            app.tasks.update_task_context("demo", "T", {"owner_gen": task.context["owner_gen"] + 1})
        else:
            assignment = {"lease": "claim_lease_until=1", "token": "claim_token='changed'",
                          "state": "state='verifying'"}[change]
            with app.db.write() as conn:
                conn.execute(f"UPDATE tasks SET {assignment} WHERE project_id='demo' AND task_id='T'")
        return original(**kwargs)

    monkeypatch.setattr(app.ops, "submit", change_then_submit)
    assert _land(app, task, B, supersede_operation_id=oid).status == 409
    assert app.ops.get("demo", oid).state == "queued"


def test_replacement_rolls_back_if_insertion_fails(case, monkeypatch):
    app, task = case
    oid = submit(app, task)
    old = take(app, oid)

    def fail(conn, pid, payload, ts):
        assert conn.execute("SELECT state FROM operations").fetchone()[0] == "cancel_requested"
        raise ConflictError("insertion failed")

    monkeypatch.setattr(app.ops, "_supersede_path_wait", fail)
    assert _land(app, task, B, supersede_operation_id=oid).status == 409
    assert app.ops.get("demo", oid) == old


@pytest.mark.parametrize("same", [True, False])
def test_racing_replacements_admit_one_operation(case, monkeypatch, same):
    app, task = case
    oid = submit(app, task)
    original = app.ops.submit
    ready = Barrier(2, timeout=10)

    def synchronized(**kwargs):
        ready.wait()
        return original(**kwargs)

    monkeypatch.setattr(app.ops, "submit", synchronized)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda head: _land(app, task, head, supersede_operation_id=oid),
                                  [B, B if same else C]))
    assert sorted(r.status for r in responses) == ([202, 202] if same else [202, 409])
    created, = [r.body["operation"] for r in responses if r.body.get("created")]
    assert app.ops.get("demo", oid).authority["superseded_by"] == created["operation_id"]
    assert len(app.ops.list(project_id="demo")) == 2


def test_queued_path_wait_auto_supersedes_without_explicit_target(tmp_path):
    from test_parallel_land_lifecycle import Delivery

    delivery = Delivery(tmp_path)
    try:
        _, waiter, old = delivery.waiting()
        head = delivery.commit("replacement", {"src/right.py": "right = 2\n"})
        delivery.submit(waiter, head)
        retired = delivery.app.ops.get("demo", old)
        assert retired.state == "cancelled" and retired.error == "path_wait_superseded"
        assert retired.result["path_wait"]["status"] == "superseded"
    finally:
        delivery.app.db.close()
