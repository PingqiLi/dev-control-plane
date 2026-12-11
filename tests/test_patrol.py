"""Comprehensive unit & integration tests for project-agnostic Flow Patrol engine & API."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import (
    Authenticator,
    ConflictError,
    ProjectSpec,
    StateDB,
    TaskSpec,
    ValidationError,
)
from dcp.core.projects import validate_patrol_config
from dcp.core.schema import canonical_text
from dcp.pipeline.patrol import board_health
from dcp.server import ControlPlaneApp, WorkerPool


def _make_app(
    tmp_path: Path,
    *,
    patrol_cfg: dict[str, Any] | None = None,
    patrol_enabled: bool = True,
    extra_cfg: dict[str, Any] | None = None,
    auth: Authenticator | None = None,
):
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, auth=auth)
    cfg: dict[str, Any] = dict(extra_cfg or {})
    if patrol_enabled:
        cfg["patrol"] = {"enabled": True, **(patrol_cfg or {})}
    elif patrol_cfg is not None:
        cfg["patrol"] = dict(patrol_cfg)
    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )
    app.projects.register(spec)
    return app, spec


def _insert_vrun(
    db: StateDB,
    *,
    project_id: str,
    run_id: str,
    aggregate_key: str,
    commit_sha: str,
    status: str,
    summary: dict[str, Any],
    created_at: float,
    updated_at: float,
) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs("
            "project_id, run_id, aggregate_key, commit_sha, executor, status, summary_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, 'local_sandbox', ?, ?, ?, ?)",
            (project_id, run_id, aggregate_key, commit_sha, status, canonical_text(summary), created_at, updated_at),
        )


def _insert_op(
    db: StateDB,
    *,
    project_id: str,
    operation_id: str,
    aggregate_key: str,
    kind: str,
    payload: dict[str, Any],
    state: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    created_at: float,
    updated_at: float,
) -> None:
    p_inline, p_cas = db.pack_json(payload)
    r_inline, r_cas = (None, None) if result is None else db.pack_json(result)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO operations("
            "project_id, operation_id, aggregate_key, lock_key, kind, payload_inline, payload_cas_sha256, "
            "authority_json, state, version, attempts, result_inline, result_cas_sha256, error, "
            "available_at, created_at, updated_at"
            ") VALUES (?, ?, ?, NULL, ?, ?, ?, '{}', ?, 1, 1, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                operation_id,
                aggregate_key,
                kind,
                p_inline,
                p_cas,
                state,
                r_inline,
                r_cas,
                error,
                created_at,
                created_at,
                updated_at,
            ),
        )


# ---------------------------------------------------------------------------
# 1. Config validation
# ---------------------------------------------------------------------------


def test_task_spec_rev_ack_release_paths_land_fence_and_decision_id(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    t0 = 1_700_000_000.0
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-1", title="Core work", owned_paths=("src/a.py", "src/b.py")),
        now=t0,
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-2", title="Blocked waiter", owned_paths=("src/a.py",)),
        now=t0,
    )
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread="w1", harness="codex", now=t0)
    ct = claimed.claim_token
    assert ct is not None

    # Label-only edit does NOT bump spec_rev
    app.tasks.update_task("demo", "T-1", add_labels=["chore"], now=t0 + 5)
    r_sr0 = app.dispatch("GET", "/v1/projects/demo/tasks/T-1/spec-rev")
    assert r_sr0.status == 200
    assert r_sr0.body["spec_rev"] == 1
    assert r_sr0.body["spec_changed"] is False

    app.tasks.update_task("demo", "T-1", description="Clarified spec", now=t0 + 10)
    # Heartbeat reports the spec revision; context stays strictly read-only (never silently acks!)
    r_hb = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-1/heartbeat",
        raw_body=json.dumps({"claim_token": ct}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_hb.status == 200
    assert r_hb.body["spec_changed"] is True
    assert r_hb.body["spec_rev"] == 2
    assert r_hb.body["acked_spec_rev"] == 1
    assert "patrol_guidance" not in r_hb.body

    r_ctx = app.dispatch("GET", "/v1/projects/demo/tasks/T-1/context")
    assert r_ctx.status == 200
    assert r_ctx.body["context"]["spec_changed"] is True
    assert r_ctx.body["context"]["acked_spec_rev"] == 1

    # Land preflight rejects 409 task_spec_changed until explicitly acked
    r_land_block = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "commit_sha": "a" * 40,
                "task_id": "T-1",
                "claim_token": ct,
            }
        ).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_land_block.status == 409
    assert r_land_block.body["error"] == "task_spec_changed"
    assert r_land_block.body["spec_rev"] == 2

    # Concurrent update moves spec_rev to 3; acking rev 2 MUST fail 409 (never swallows rev 3!)
    app.tasks.update_task("demo", "T-1", description="Updated spec body", reason="clarify", now=t0 + 20)
    r_ack_stale = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-1/ack-spec",
        raw_body=json.dumps({"claim_token": ct, "expected_rev": 2}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_ack_stale.status == 409

    # Explicit release-paths while unacked preserves the unacked rev gap (does NOT auto-ack external changes!)
    r_rel = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-1/release-paths",
        raw_body=json.dumps({"claim_token": ct, "paths": ["src/a.py"], "reason": "done with a.py"}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_rel.status == 200
    assert r_rel.body["released_paths"] == ["src/a.py"]
    assert r_rel.body["task"]["owned_paths"] == ["src/b.py"]
    assert r_rel.body["spec_rev"] == 4
    assert r_rel.body["spec_changed"] is True  # external rev gap preserved!

    # Waiter T-2 can now claim src/a.py immediately!
    t2 = app.tasks.claim_task("demo", "T-2", owner_thread="w2", harness="codex", now=t0 + 25)
    assert t2.state == "claimed"

    # Ack exact rev 4 clears spec_changed and unblocks acquire_delivery_fence
    r_ack_ok = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-1/ack-spec",
        raw_body=json.dumps({"claim_token": ct, "expected_rev": 4}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_ack_ok.status == 200
    assert r_ack_ok.body["spec_changed"] is False
    assert r_ack_ok.body["acked_spec_rev"] == 4

    # Delivery fence blocks spec edits while in-flight
    app.tasks.acquire_delivery_fence(
        "demo", "T-1", claim_token=ct, operation_id="op-fence-1", commit_sha="a" * 40, now=t0 + 30
    )
    with pytest.raises(ConflictError):
        app.tasks.update_task("demo", "T-1", title="Cannot edit during merge", now=t0 + 31)
    assert board_health(app.db, app.projects.get("demo").spec)["enabled"]

    # decision_id CAS protection + block_and_release_lease / keep_current_plan
    esc = app.tasks.escalate_task("demo", "T-2", reason="P4 strategic tradeoff", now=t0 + 40)
    did = esc.context["decision_id"]
    assert did and did.startswith("dec-")
    r_bad_did = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-2/decision",
        raw_body=json.dumps({"action": "block_and_release_lease", "decision_id": "dec-wrong"}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_bad_did.status == 409
    r_blk = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-2/decision",
        raw_body=json.dumps(
            {"action": "block_and_release_lease", "decision_id": did, "custom_note": "先挂起等待主线"}
        ).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_blk.status == 200
    assert r_blk.body["task"]["state"] == "blocked"
    # Second click on stale decision_id rejected 409
    r_dup = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-2/decision",
        raw_body=json.dumps({"action": "keep_current_plan", "decision_id": did}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_dup.status == 409


def test_core69_legacy_claim_spec_rev_holder_bound_ack_and_sync_bump(tmp_path: Path) -> None:
    """Legacy active claims without claim_spec_rev observe spec_changed=True on first bump; --ack-spec-rev requires claim_token; GitHub sync bumps spec_rev."""
    from dcp.core.errors import StaleClaimError
    from dcp.core.tasks.models import build_spec_status

    app, _spec = _make_app(tmp_path)
    t0 = 1_750_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="T-LEG", title="Legacy claim", priority=10, owned_paths=("src/l.py",)), now=t0)
    claimed = app.tasks.claim_task("demo", "T-LEG", owner_thread="w-leg", harness="codex", now=t0 + 1)
    # Simulate a legacy pre-CORE-65 active claim row that lacks `claim_spec_rev` and `spec_rev`
    with app.db.write() as conn:
        ctx = dict(claimed.context)
        ctx.pop("claim_spec_rev", None)
        ctx.pop("spec_rev", None)
        conn.execute(
            "UPDATE tasks SET context_json = ? WHERE project_id = 'demo' AND task_id = 'T-LEG'",
            (json.dumps(ctx),),
        )

    updated, _, _ = app.tasks.update_task("demo", "T-LEG", description="Clarified spec", now=t0 + 2)
    status = build_spec_status(updated.context, state=updated.state)
    assert status["spec_rev"] == 2
    assert status["acked_spec_rev"] == 1
    assert status["spec_changed"] is True

    # Omitting claim_token while passing ack_spec_rev on a claimed task is rejected!
    with pytest.raises(StaleClaimError, match="claim_token is required"):
        app.tasks.acquire_delivery_fence(
            "demo",
            "T-LEG",
            claim_token=None,
            operation_id="op-spoof",
            commit_sha="1" * 40,
            ack_spec_rev=2,
            now=t0 + 3,
        )
    # With matching holder claim_token, ack_spec_rev=2 succeeds!
    fenced = app.tasks.acquire_delivery_fence(
        "demo",
        "T-LEG",
        claim_token=claimed.claim_token,
        operation_id="op-real",
        commit_sha="1" * 40,
        ack_spec_rev=2,
        now=t0 + 4,
    )
    assert fenced.context["claim_spec_rev"] == 2
    app.tasks.release_delivery_fence("demo", "T-LEG", operation_id="op-real", now=t0 + 5)

    # GitHub sync mutating acceptance bumps spec_rev and notifies the active claim!
    app.tasks.upsert_external_task(
        "demo",
        TaskSpec(
            task_id="T-LEG",
            title="Legacy claim",
            priority=10,
            owned_paths=("src/l.py",),
            acceptance=("New synced criterion",),
        ),
        now=t0 + 6,
    )
    after_sync = app.tasks.get("demo", "T-LEG")
    sync_status = build_spec_status(after_sync.context, state=after_sync.state)
    assert sync_status["spec_rev"] == 3
    assert sync_status["acked_spec_rev"] == 2
    assert sync_status["spec_changed"] is True




@pytest.mark.parametrize("key", ["auto_apply", "auto_analyze", "reviewer_profile", "max_actions_per_run", "stall_seconds"])
def test_retired_config_points_to_compound(key):
    with pytest.raises(ValidationError, match=r"\[compound\]"):
        validate_patrol_config({key: True})


def test_path_negotiation_and_expiry_are_live_and_read_only(tmp_path):
    app, spec = _make_app(tmp_path)
    for tid, priority, path in [("holder", 90, "src"), ("urgent", 10, "src/main.py"),
                                ("other", 30, "src/api"), ("low", 100, "src/web"), ("unrelated", 10, "src2")]:
        app.tasks.add_task("demo", TaskSpec(tid, tid, priority=priority, owned_paths=(path,)))
    now = time.time()
    holder = app.tasks.claim_task("demo", "holder", owner_thread="owner", harness="codex", lease_seconds=60, now=now)
    f, = board_health(app.db, spec, now=now)["findings"]
    assert (f["kind"], f["blocker_task_id"], f["owner_thread"]) == ("path_lock_contention", "holder", "owner")
    assert f["affected_task_ids"] == ["other", "urgent"]
    assert "msg send" in f["remediation"]["cli_hint"]
    assert app.tasks.get("demo", "holder") == holder
    assert app.dispatch("POST", "/v1/projects/demo/patrol/run", raw_body=b"{}").status == 200
    assert app.tasks.get("demo", "holder") == holder
    ctx = app.dispatch("GET", "/v1/projects/demo/tasks/holder/context").body["context"]
    assert {"patrol_advisories", "patrol_guidance"}.isdisjoint(ctx)
    assert app.dispatch("POST", "/v1/projects/demo/patrol/report", raw_body=b"{}").status == 404

    expired, = board_health(app.db, spec, now=now + 61)["findings"]
    assert expired["kind"] == "expired_lease"
    endpoint = expired["remediation"]["endpoint"]
    # The earlier scan sees expiry, but a click against a still-live lease cannot release it.
    assert app.dispatch("POST", endpoint, raw_body=b"{}").body == {"released": []}
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=? WHERE task_id='holder'", (now - 1,))
    response = app.dispatch("POST", endpoint, raw_body=b"{}")
    assert [r["task_id"] for r in response.body["released"]] == ["holder"]
    assert board_health(app.db, spec)["findings"] == []
    assert app.dispatch("POST", endpoint, raw_body=b"{}").body["released"] == []


def test_critical_path_diamond_and_dependency_anomalies(tmp_path):
    app, spec = _make_app(tmp_path)
    for tid, deps in [("root", ()), ("left", ("root",)), ("right", ("root",)), ("leaf", ("left", "right")),
                      ("bad", ()), ("cancelled", ()), ("cycle-a", ()), ("cycle-b", ())]:
        app.tasks.add_task("demo", TaskSpec(tid, tid, depends_on=deps))
    app.tasks.block_task("demo", "root", reason="waiting for supplier")
    app.tasks.cancel_task("demo", "cancelled", reason="obsolete")
    with app.db.write() as conn:
        conn.executemany("UPDATE tasks SET depends_on_json=? WHERE task_id=?", [
            ('["absent","cancelled"]', "bad"), ('["cycle-a"]', "cycle-b"), ('["cycle-b"]', "cycle-a")])
    findings = board_health(app.db, spec)["findings"]
    critical, = [f for f in findings if f["kind"] == "critical_path_blocker"]
    assert critical["blocker_task_id"] == "root"
    assert critical["affected_task_ids"] == ["leaf", "left", "right"]
    assert critical["downstream_blocked_count"] == 3
    anomalies = {tuple(f["affected_task_ids"]): f for f in findings if f["kind"] == "dependency_or_uncertain_block"}
    assert "cancelled（已取消）" in anomalies[("bad",)]["summary"]
    assert "absent（缺失）" in anomalies[("bad",)]["summary"]
    assert ("cycle-a", "cycle-b") in anomalies


def test_uncertain_only_when_holding_a_queued_operation(tmp_path):
    app, spec = _make_app(tmp_path)
    for name, state in (("unknown", "uncertain"), ("unused", "uncertain"), ("next", "queued")):
        _insert_op(app.db, project_id="demo", operation_id=name, aggregate_key=name, kind="deliver",
                   payload={}, state=state, created_at=1, updated_at=1)
    with app.db.write() as conn:
        conn.execute("UPDATE operations SET lock_key='branch:main' WHERE operation_id IN ('unknown','next')")
    f, = board_health(app.db, spec)["findings"]
    assert f["kind"] == "dependency_or_uncertain_block"
    assert f["remediation"]["href"].endswith("#operation-unknown")


def test_stale_queue_skips_active_batch_prereview_and_operations(tmp_path):
    app, spec = _make_app(tmp_path, patrol_cfg={"stale_acceptance_seconds": 30})
    for tid in ("stale", "active", "prereview", "review-op", "expired-batch", "fresh"):
        app.tasks.add_task("demo", TaskSpec(tid, tid), now=100)
        app.tasks.mark_awaiting_acceptance("demo", tid, now=195 if tid == "fresh" else 100)
    app.db.kv_cas_put("demo", "acceptance_review", "in_progress", {"active_runs": {
        "r1": {"task_ids": ["active"], "expires_at": 220}, "r2": {"task_ids": ["expired-batch"], "expires_at": 190}}})
    with app.db.write() as conn:
        conn.execute("""INSERT INTO pre_land_records
            (project_id, namespace, key, fingerprint, task_id, status, lease_until, gated,
             visible_review, would_block, created_at, updated_at, version)
            VALUES ('demo','pre_land_review_queue','job','fp','prereview','claimed',220,1,0,0,100,100,1)""")
    _insert_op(app.db, project_id="demo", operation_id="review", aggregate_key="batch", kind="acceptance_review",
               payload={"task_ids": ["review-op"]}, state="running", created_at=100, updated_at=110)
    findings = board_health(app.db, spec, now=200)["findings"]
    assert {f["affected_task_ids"][0] for f in findings} == {"stale", "expired-batch"}
    for f in findings:
        assert f["kind"] == "stale_acceptance_queue"
        assert "review-batch" in f["remediation"]["cli_hint"]


def test_operator_acceptance_request_reaches_next_batch_and_is_consumed_on_claim(tmp_path):
    app, spec = _make_app(tmp_path)
    now = time.time()
    app.tasks.add_task("demo", TaskSpec("a", "a"), now=now - 2000)
    app.tasks.mark_awaiting_acceptance("demo", "a", now=now - 2000)
    finding, = board_health(app.db, spec)["findings"]
    remedy = finding["remediation"]
    assert '触发验收' in app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    url = "/v1/projects/demo/acceptance/"
    trigger = app.dispatch("GET", url + "batch-status").body["trigger"]
    assert trigger["task_ids"] == ["a"] and not trigger["should_trigger"]
    assert app.dispatch("POST", remedy["endpoint"], raw_body=b'{"expected_updated_at":0}').status == 409
    for _ in range(2):
        assert app.dispatch("POST", remedy["endpoint"], raw_body=json.dumps(remedy["payload"]).encode()).status == 200
    assert app.dispatch("GET", url + "batch-status").body["trigger"]["should_trigger"]
    assert app.dispatch("POST", url + "run-state", raw_body=b'{"status":"running","task_ids":["a"]}').status == 200
    assert board_health(app.db, spec)["findings"] == []
    assert app.db.kv_get("demo", "acceptance_review", "requested")[1] == {}
    assert app.dispatch("POST", remedy["endpoint"], raw_body=json.dumps(remedy["payload"]).encode()).status == 409


def test_read_scope_cannot_refresh_or_release_leases(tmp_path):
    auth = Authenticator.from_dict({"principals": [
        {"name": "reader", "token_env": "READ_TOKEN", "projects": ["demo"], "scopes": ["tasks:read"]},
    ]}, environ={"READ_TOKEN": "demo-reader-test-token"})
    app, _ = _make_app(tmp_path, auth=auth)
    headers = {"authorization": "Bearer demo-reader-test-token"}
    assert app.dispatch("GET", "/v1/projects/demo/patrol", headers=headers).status == 200
    for path in ("/v1/projects/demo/patrol/run", "/ui/api/projects/demo/patrol/release-expired",
                 "/ui/api/projects/demo/acceptance/a/request"):
        assert app.dispatch("POST", path, headers=headers, raw_body=b"{}").status == 403


def test_health_schedule_and_debounce_use_project_policy(tmp_path):
    app, spec = _make_app(tmp_path, patrol_cfg={"interval_seconds": 60, "debounce_seconds": 20})
    assert app.schedules.get("demo", "patrol").interval_seconds == 60
    pool = WorkerPool(app)
    assert pool.run_once(worker_id="worker")
    snapshot = app.db.kv_get("demo", "patrol", "health")[1]
    assert snapshot["findings"] == []
    app._record_patrol_event(spec.project_id, reason="task_updated")
    op, = app.ops.list_by_states(project_id="demo", states=("queued",))
    assert op.available_at == snapshot["scanned_at"] + 20


def test_awaiting_with_valid_lease_review_or_explicit_exemption_is_quiet(tmp_path):
    config = {"review": {"pre_land": {"exempt_labels": ["docs"]}}}
    app, spec = _make_app(tmp_path, extra_cfg=config)
    for tid in ("lease", "exempt", "reviewed"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, labels=("docs",) if tid == "exempt" else ()), now=1)
        app.tasks.mark_awaiting_acceptance("demo", tid, now=2, summary={"commit_sha": "a" * 40,
                                        "changed_files": ["readme.md"], "changed_files_complete": True})
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=9000 WHERE task_id='lease'")
    app.tasks.update_task_context("demo", "reviewed", {"last_acceptance_review": {
        "verdict": "pass", "spec_rev": 1, "commit_sha": "a" * 40, "at": 10}}, now=10)
    assert board_health(app.db, spec, now=8500)["findings"] == []
    expired, = board_health(app.db, spec, now=9001)["findings"]
    assert expired["affected_task_ids"] == ["lease"]


def test_expired_reserved_escalation_releases_claim_but_keeps_decision(tmp_path):
    app, spec = _make_app(tmp_path)
    for tid in ("holder", "urgent"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=("src",), priority=10), now=100)
    app.tasks.claim_task("demo", "holder", owner_thread="worker", harness="codex", lease_seconds=60, now=100)
    escalated = app.tasks.escalate_task("demo", "holder", reason="choose scope", preserve_claim=True, now=110)
    live, = board_health(app.db, spec, now=159)["findings"]
    assert live["kind"] == "path_lock_contention"
    expired, = board_health(app.db, spec, now=160)["findings"]
    assert (expired["kind"], expired["blocker_task_id"]) == ("expired_lease", "holder")
    response = app.dispatch("POST", expired["remediation"]["endpoint"], raw_body=b"{}")
    assert response.status == 200
    released, = response.body["released"]
    assert (released["task_id"], released["state"]) == ("holder", "escalated")
    current = app.tasks.get("demo", "holder")
    assert current.context["decision_id"] == escalated.context["decision_id"]
    assert current.context["pre_escalation_snapshot"]["preserve_claim"] is False
    assert current.owner_thread is current.claim_token is None
    assert board_health(app.db, spec)["findings"] == []
    app.tasks.claim_task("demo", "urgent", owner_thread="next", harness="codex")


@pytest.mark.parametrize("holder_state", ["verifying", "fenced"])
def test_unreleasable_expired_holder_still_reports_path_contention(tmp_path, holder_state):
    app, spec = _make_app(tmp_path)
    for tid in ("holder", "urgent"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=("src",), priority=10), now=100)
    app.tasks.claim_task("demo", "holder", owner_thread="worker", harness="codex", lease_seconds=60, now=100)
    if holder_state == "verifying":
        with app.db.write() as conn:
            conn.execute("UPDATE tasks SET state='verifying' WHERE task_id='holder'")
    else:
        app.tasks.update_task_context("demo", "holder", {"delivery_fence": {"operation_id": "op", "expires_at": 200}})
    finding, = board_health(app.db, spec, now=160)["findings"]
    assert (finding["kind"], finding["affected_task_ids"]) == ("path_lock_contention", ["urgent"])
    assert app.tasks.expire_task_leases(project_id="demo", now=160) == []


def test_critical_path_excludes_consolidated_parked_and_future_deferred_roots(tmp_path):
    app, spec = _make_app(tmp_path)
    for root in ("consolidated", "legacy-consolidated", "parked", "deferred"):
        app.tasks.add_task("demo", TaskSpec(root, root), now=100)
        app.tasks.add_task("demo", TaskSpec("next-" + root, "downstream", depends_on=(root,)), now=100)
        app.tasks.block_task("demo", root, reason="consolidated_into:parent" if root == "legacy-consolidated" else "wait",
                             block_kind="parked" if root == "parked" else "external_wait",
                             defer_until=200 if root == "deferred" else None, now=101)
    app.tasks.update_task_context("demo", "consolidated", {"consolidated_into": "parent"}, now=102)
    assert board_health(app.db, spec, now=199)["findings"] == []
    due, = board_health(app.db, spec, now=200)["findings"]
    assert (due["kind"], due["blocker_task_id"]) == ("critical_path_blocker", "deferred")


def test_stale_queue_uses_current_batch_receipt_and_handles_malformed_wait(tmp_path):
    from dcp.core.tasks import acceptance_contract_sha256, review_snapshot_fingerprint

    app, spec = _make_app(tmp_path)
    head = "a" * 40
    goal = {"id": "goal", "review_target_sha256": "target"}
    contract = {"commit_sha": head, "node_ids": ["goal"], "description_cas_sha256": "desc",
                "issue_body_cas_sha256": "issue", "acceptance_sha256": acceptance_contract_sha256(["AC"], ["explore"])}
    fingerprint = review_snapshot_fingerprint(contract)
    for tid in ("recent", "legacy", "fingerprint", "changed-contract", "changed-target", "legacy-goal", "bad-wait"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, acceptance=("AC",), exploratory_acceptance=("explore",)), now=100)
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={} if tid == "recent" else {"commit_sha": head}, now=101)
        review = {"verdict": "pass", "commit_sha": head}
        context = {"recent_commits": [{"commit_sha": head}], "last_acceptance_review": review}
        if tid == "recent":
            review["spec_rev"] = 1
        elif tid in ("fingerprint", "changed-contract", "changed-target", "legacy-goal"):
            context.update(description_cas_sha256="changed" if tid == "changed-contract" else "desc",
                           issue_body_cas_sha256="issue", goal_alignment={"unaccepted_items": [goal]})
            review["node_target_hashes"] = {"goal": "old-target" if tid == "changed-target" else "target"}
            if tid != "legacy-goal":
                review["review_fingerprint"] = fingerprint
            if tid == "fingerprint":
                review.pop("commit_sha")  # The matching fingerprint alone identifies the reviewed contract.
        elif tid == "bad-wait":
            context = {"evidence_wait": "legacy value"}
        app.tasks.update_task_context("demo", tid, context, now=102)
    findings = board_health(app.db, spec, now=5000)["findings"]
    stale = {f["affected_task_ids"][0] for f in findings if f["kind"] == "stale_acceptance_queue"}
    eligible = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body["trigger"]["task_ids"]
    assert stale == set(eligible) == {"changed-contract", "changed-target", "legacy-goal", "bad-wait"}


def test_reviewing_task_ids_filters_invalid_ids_and_non_task_aggregates(tmp_path):
    from dcp.core.acceptance_runs import reviewing_task_ids

    app, _ = _make_app(tmp_path)
    operations = [("batch", {"task_ids": ["batched", None, {}, 123]}, "acceptance_review"),
                  ("task:aggregate", {"task_id": 42}, "acceptance"),
                  ("task:", {"task_id": "single"}, "pre_land_review"),
                  ("schedule:review", {"task_ids": "malformed", "task_id": "  "}, "acceptance")]
    for key, payload, kind in operations:
        _insert_op(app.db, project_id="demo", operation_id=key, aggregate_key=key, kind=kind,
                   payload=payload, state="running", created_at=100, updated_at=100)
    app.db.kv_cas_put("demo", "acceptance_review", "in_progress",
                      {"status": "running", "task_ids": [None, {}, "leased"], "expires_at": 200})
    with app.db.read() as conn:
        assert reviewing_task_ids(app.db, conn, "demo", 150) == {"batched", "aggregate", "single", "leased"}


def test_stale_queue_matches_live_fingerprint_for_consolidated_children(tmp_path):
    from dcp.core.tasks import review_snapshot_fingerprint
    from test_orphaned_gate_guardrails import _inline_catalog

    app, spec = _make_app(tmp_path, extra_cfg={"goal_catalog": {"inline": _inline_catalog("child")}})
    app.tasks.add_task("demo", TaskSpec("parent", "parent"), now=100)
    app.tasks.add_task("demo", TaskSpec("child", "child"), now=100)
    app.tasks.update_task_context("demo", "child", {"consolidated_into": "parent"}, now=101)
    app.tasks.update_task_context("demo", "parent", {"consolidated_children": [{"task_id": "child"}]}, now=101)
    app.tasks.mark_awaiting_acceptance("demo", "parent", summary={"commit_sha": "a" * 40}, now=102)
    live = app._capture_review_snapshots("demo", ["parent"])["parent"]
    assert live["node_ids"] == ["CORE-01"]
    review = {"verdict": "pass", "review_fingerprint": review_snapshot_fingerprint(live),
              "node_target_hashes": live["node_target_hashes"]}
    app.tasks.update_task_context("demo", "parent", {"last_acceptance_review": review}, now=103)
    assert board_health(app.db, spec, now=5000)["findings"] == []
    assert app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body["trigger"]["task_ids"] == []
