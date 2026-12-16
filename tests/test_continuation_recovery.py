"""Tests for safe automatic continuation and recovery wakes across lifecycle, resume, delivery, and idle events."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec, ValidationError, continuation_recovery
from dcp.server import ControlPlaneApp
from dcp.server.worker import WorkerPool


UUID_A = "11111111-1111-1111-1111-111111111111"
UUID_B = "22222222-2222-2222-2222-222222222222"
SHA_1 = "a" * 40
SHA_2 = "b" * 40


def _setup_app(tmp_path: Path, *, config: dict[str, Any] | None = None) -> tuple[ControlPlaneApp, Path]:
    db_path = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local/demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config=dict(config or {}),
        )
    )
    return app, db_path


def _post(app: ControlPlaneApp, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    resp = app.dispatch("POST", path, raw_body=raw)
    return resp.status, resp.body


def _continuation_msgs(app: ControlPlaneApp, tid: str | None = None) -> list[dict[str, Any]]:
    return [
        m for m in app.coordination.list_inbox("demo", task_id=tid, limit=50)
        if m["from_principal"] == continuation_recovery.SENDER
    ]


def test_acceptance_dependency_unblock_emits_fenced_wake_without_bypassing_formal_signoff(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path,
        config={"review": {"signoff": {"require_acceptance_labels": ["gate:formal"], "human_signoff_labels": ["gate:formal"]}}},
    )
    app.tasks.add_task("demo", TaskSpec(task_id="UP-1", title="Upstream"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PREP-2",
            title="Parallel prep with acceptance dep and formal signoff",
            labels=("gate:formal",),
            dependency_links=({"task_id": "UP-1", "kind": "acceptance"},),
        ),
    )
    claimed = app.tasks.claim_task("demo", "PREP-2", owner_thread=UUID_A, harness="codex")
    st, comp = _post(app, "/v1/projects/demo/tasks/PREP-2/complete", {"claim_token": claimed.claim_token})
    assert st == 200 and comp["task"]["state"] == "awaiting_acceptance"
    assert _continuation_msgs(app, "PREP-2") == []

    # Completing UP-1 wakes PREP-2's owner once, without auto-marking PREP-2 done or bypassing human signoff!
    app.tasks.complete_task("demo", "UP-1")
    assert app.tasks.get("demo", "PREP-2").state == "awaiting_acceptance"

    msgs = _continuation_msgs(app, "PREP-2")
    assert len(msgs) == 1
    msg = app.coordination.read_message("demo", msgs[0]["message_id"])
    body = json.loads(msg["body"])
    assert body["trigger"] == "acceptance_dependency_unblocked"
    assert body["satisfied_dependencies"] == ["UP-1"]
    assert msg["target_owner_thread"] == UUID_A
    assert msg["metadata"]["status"] == "recheck"

    # Re-running sync does not duplicate wakes
    app.tasks.sync_dependency_states("demo")
    assert len(_continuation_msgs(app, "PREP-2")) == 1

    # Once PREP-2 actually completes, the old wake becomes stale at read time
    app.tasks.complete_task("demo", "PREP-2")
    assert _continuation_msgs(app, "PREP-2") == []
    after_read = app.coordination.read_message("demo", msgs[0]["message_id"])
    assert after_read["metadata"]["status"] == "stale"


def test_pause_409_persists_across_core_restart_and_wakes_once_on_resume(tmp_path: Path) -> None:
    app, db_path = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Land interrupted by pause"))
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread=UUID_A, harness="codex")

    # Pause project and attempt land -> 409 project paused, secret-free marker persisted
    st_p, _ = _post(app, "/v1/projects/demo/pause", {})
    assert st_p == 200
    st_l, err_l = _post(
        app,
        "/v1/projects/demo/land",
        {"task_id": "T-1", "claim_token": claimed.claim_token, "commit_sha": SHA_1},
    )
    assert st_l == 409
    assert "paused" in err_l["message"]

    marker = continuation_recovery.get_pause_interruption(app.db, "demo", "T-1")
    assert isinstance(marker, dict)
    assert marker["op_kind"] == "land"
    assert marker["commit_sha"] == SHA_1
    assert claimed.claim_token not in json.dumps(marker)

    # Simulate Core restart: open fresh ControlPlaneApp against same SQLite DB
    restarted = ControlPlaneApp(StateDB(db_path))
    st_r, _ = _post(restarted, "/v1/projects/demo/resume", {})
    assert st_r == 200

    msgs = _continuation_msgs(restarted, "T-1")
    assert len(msgs) == 1
    detail = restarted.coordination.read_message("demo", msgs[0]["message_id"])
    payload = json.loads(detail["body"])
    assert payload["trigger"] == "project_resumed"
    assert payload["action"] == "reverify_and_continue"
    assert payload["commit_sha"] == SHA_1
    assert detail["metadata"]["status"] == "recheck"

    # Repeated resume or pause+resume without new interruption emits ZERO duplicate wakes
    _post(restarted, "/v1/projects/demo/resume", {})
    _post(restarted, "/v1/projects/demo/pause", {})
    _post(restarted, "/v1/projects/demo/resume", {})
    assert len(_continuation_msgs(restarted, "T-1")) == 1

    # Retiring on new submission suppresses the pending continuation notice
    with restarted.db.write() as conn:
        continuation_recovery.retire_older_in_tx(conn, "demo", restarted.tasks.get("demo", "T-1"))
    assert _continuation_msgs(restarted, "T-1") == []
    assert restarted.coordination.read_message("demo", msgs[0]["message_id"])["metadata"]["status"] == "stale"


def test_cancel_provenance_maintenance_wakes_while_user_stop_suppresses(tmp_path: Path) -> None:
    app, db_path = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="MAINT-1", title="Cancelled for maintenance"))
    app.tasks.add_task("demo", TaskSpec(task_id="STOP-2", title="Explicitly stopped by user"))
    c1 = app.tasks.claim_task("demo", "MAINT-1", owner_thread=UUID_A, harness="codex")
    c2 = app.tasks.claim_task("demo", "STOP-2", owner_thread=UUID_B, harness="codex")

    op1, _ = app.ops.submit(
        project_id="demo", operation_id="land:task:MAINT-1:1", aggregate_key="task:MAINT-1", kind="deliver",
        payload={"task_id": "MAINT-1", "claim_token": c1.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    op2, _ = app.ops.submit(
        project_id="demo", operation_id="land:task:STOP-2:1", aggregate_key="task:STOP-2", kind="deliver",
        payload={"task_id": "STOP-2", "claim_token": c2.claim_token, "commit_sha": SHA_2, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )

    # Maintenance cancel on queued op -> emits continuation wake & persists provenance across restart
    st1, body1 = _post(
        app,
        f"/v1/projects/demo/operations/{op1.operation_id}/cancel",
        {"cancel_source": "maintenance", "cancel_reason": "core restart window"},
    )
    assert st1 == 200
    assert body1["operation"]["authority"]["cancel_source"] == "maintenance"

    # Explicit user_stop cancel -> ZERO continuation wake & marks user_stopped_delivery
    st2, body2 = _post(
        app,
        f"/v1/projects/demo/operations/{op2.operation_id}/cancel",
        {"cancel_source": "user_stop", "cancel_reason": "author paused work"},
    )
    assert st2 == 200
    assert body2["operation"]["authority"]["cancel_source"] == "user_stop"

    # Verify across fresh Core restart
    restarted = ControlPlaneApp(StateDB(db_path))
    assert restarted.ops.get("demo", op1.operation_id).authority["cancel_source"] == "maintenance"
    m1 = _continuation_msgs(restarted, "MAINT-1")
    assert len(m1) == 1
    p1 = json.loads(restarted.coordination.read_message("demo", m1[0]["message_id"])["body"])
    assert p1["trigger"] == "delivery_cancelled_recoverable"
    assert p1["cancel_source"] == "maintenance"

    assert _continuation_msgs(restarted, "STOP-2") == []

    # Even if STOP-2's session registers as idle, idle sweep MUST NOT auto-wake a user-stopped task!
    now = time.time()
    restarted.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_B,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=600, now=now,
    )
    assert restarted.coordination.sweep_idle_owned_tasks(project_id="demo", now=now) == []
    assert _continuation_msgs(restarted, "STOP-2") == []

    # Invalid cancel_source rejected cleanly
    with pytest.raises(ValidationError, match="cancel_source"):
        continuation_recovery.normalize_cancel_provenance("bogus_source")


def test_recoverable_failure_vs_policy_rejection_and_uncertain_reconcile_only(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="REC-1", title="Recoverable base move"))
    app.tasks.add_task("demo", TaskSpec(task_id="POL-2", title="Policy rejected"))
    app.tasks.add_task("demo", TaskSpec(task_id="UNC-3", title="Uncertain outcome"))
    c1 = app.tasks.claim_task("demo", "REC-1", owner_thread=UUID_A, harness="codex")
    c2 = app.tasks.claim_task("demo", "POL-2", owner_thread=UUID_A, harness="codex")
    c3 = app.tasks.claim_task("demo", "UNC-3", owner_thread=UUID_A, harness="codex")

    worker = WorkerPool(app)

    # 1. Recoverable failure (`base_branch_moved`) -> emits continuation wake
    app.ops.submit(
        project_id="demo", operation_id="land:task:REC-1:1", aggregate_key="task:REC-1", kind="deliver",
        payload={"task_id": "REC-1", "claim_token": c1.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    claimed_op1 = app.ops.claim_next(worker_id="w1", operation_id="land:task:REC-1:1")
    assert claimed_op1 is not None
    worker._finish_operation(
        claimed_op1, "failed",
        {"delivered": False, "error_code": "base_branch_moved", "task_id": "REC-1", "commit_sha": SHA_1},
        "base branch moved",
    )
    m1 = _continuation_msgs(app, "REC-1")
    assert len(m1) == 1
    assert json.loads(app.coordination.read_message("demo", m1[0]["message_id"])["body"])["trigger"] == "delivery_recoverable_failure"

    # 2. Non-recoverable policy/signoff rejection -> ZERO wake
    app.ops.submit(
        project_id="demo", operation_id="land:task:POL-2:1", aggregate_key="task:POL-2", kind="deliver",
        payload={"task_id": "POL-2", "claim_token": c2.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    claimed_op2 = app.ops.claim_next(worker_id="w1", operation_id="land:task:POL-2:1")
    assert claimed_op2 is not None
    worker._finish_operation(
        claimed_op2, "failed",
        {"delivered": False, "error_code": "requires_human_signoff", "retryable": True, "task_id": "POL-2"},
        "requires signoff",
    )
    assert _continuation_msgs(app, "POL-2") == []

    # 3. Uncertain outcome -> strictly reconcile_only notice (NEVER blind retry), suppressed once resolved
    app.ops.submit(
        project_id="demo", operation_id="land:task:UNC-3:1", aggregate_key="task:UNC-3", kind="deliver",
        payload={"task_id": "UNC-3", "claim_token": c3.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    claimed_op3 = app.ops.claim_next(worker_id="w1", operation_id="land:task:UNC-3:1")
    assert claimed_op3 is not None
    worker._finish_operation(
        claimed_op3, "uncertain",
        {"delivered": False, "task_id": "UNC-3", "commit_sha": SHA_1},
        "git_push_timeout",
    )
    m3 = _continuation_msgs(app, "UNC-3")
    assert len(m3) == 1
    unc_read = app.coordination.read_message("demo", m3[0]["message_id"])
    unc_body = json.loads(unc_read["body"])
    assert unc_body["trigger"] == "operation_uncertain"
    assert unc_body["action"] == "reconcile_only"
    assert "dcp recover resolve" in unc_body["next_action"]
    assert unc_read["metadata"]["status"] == "reconcile_only"

    # Idle sweep MUST NOT emit a retry wake while uncertain operation exists
    now = time.time()
    app.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_A,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=600, now=now,
    )
    woken = app.coordination.sweep_idle_owned_tasks(project_id="demo", now=now)
    assert "demo/UNC-3" not in woken

    # Once resolved via OperationEngine.resolve_uncertain, the reconcile_only notice flips to stale
    op3_cur = app.ops.get("demo", "land:task:UNC-3:1")
    app.ops.resolve_uncertain("demo", op3_cur.operation_id, expected_version=op3_cur.version, outcome="failed", evidence={"verified": "not merged"})
    assert _continuation_msgs(app, "UNC-3") == []
    assert app.coordination.read_message("demo", m3[0]["message_id"])["metadata"]["status"] == "stale"


def test_idle_owner_sweep_rate_limit_active_op_suppression_and_retry_budget(tmp_path: Path) -> None:
    app, db_path = _setup_app(tmp_path)
    base_now = time.time()
    app.tasks.add_task("demo", TaskSpec(task_id="IDLE-1", title="Idle owned task"))
    app.tasks.add_task("demo", TaskSpec(task_id="PARK-2", title="Parked task"))
    app.tasks.block_task("demo", "PARK-2", reason="deferred", block_kind="parked")
    app.tasks.claim_task("demo", "IDLE-1", owner_thread=UUID_A, harness="codex", lease_seconds=86400, now=base_now)
    app.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_A,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=base_now,
    )

    # First sweep emits 1 wake; immediate repeat within cooldown emits 0
    assert app.coordination.sweep_idle_owned_tasks(project_id="demo", cooldown_seconds=60, now=base_now) == ["demo/IDLE-1"]
    assert app.coordination.sweep_idle_owned_tasks(project_id="demo", cooldown_seconds=60, now=base_now + 10) == []

    # Active operation suppresses pending idle wake in live inbox & relay claim
    app.ops.submit(
        project_id="demo", operation_id="land:task:IDLE-1:live", aggregate_key="task:IDLE-1", kind="deliver",
        payload={"task_id": "IDLE-1", "commit_sha": SHA_1},
        authority={"principal": "operator"},
    )
    assert _continuation_msgs(app, "IDLE-1") == []
    # Cancel that op with maintenance? No, mark it failed (non-recoverable) so we can test lifetime retry budget!
    live_op = app.ops.claim_next(worker_id="w1", operation_id="land:task:IDLE-1:live")
    assert live_op is not None
    app.ops.finish("demo", live_op.operation_id, live_op.claim_token or "", outcome="failed", result={}, error="done")

    # Enforce hard per-generation attempt cap (`MAX_CONTINUATION_ATTEMPTS_PER_GEN`) even across Core restarts & window rollovers!
    emitted_total = 1  # Already emitted 1 above
    restarted = ControlPlaneApp(StateDB(db_path))
    for step in range(1, 15):
        t_step = base_now + step * 4000.0  # Exceeds both cooldown and 3600s sliding window
        # Re-register endpoint & renew lease so only the hard per-gen budget can stop it
        restarted.coordination.register_endpoint(
            "demo", host_id="mac-1", harness="codex", session_id=UUID_A,
            capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=t_step,
        )
        with restarted.db.write() as conn:
            conn.execute("UPDATE tasks SET claim_lease_until=? WHERE project_id='demo' AND task_id='IDLE-1'", (t_step + 86400,))
        res = restarted.coordination.sweep_idle_owned_tasks(project_id="demo", cooldown_seconds=60, now=t_step)
        emitted_total += len(res)
    assert emitted_total == continuation_recovery.MAX_CONTINUATION_ATTEMPTS_PER_GEN
