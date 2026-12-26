"""End-to-end isolated verification for typed dependencies, goal orchestration, safe continuation, restarts, and legacy compatibility."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskSpec, continuation_recovery
from dcp.pipeline.patrol import board_health
from dcp.server import ControlPlaneApp
from dcp.server.worker import WorkerPool


UUID_1 = "11111111-1111-1111-1111-111111111111"
UUID_2 = "22222222-2222-2222-2222-222222222222"
UUID_3 = "33333333-3333-3333-3333-333333333333"
SHA_1 = "a" * 40
SHA_2 = "b" * 40


def _make_app(db_path: Path, *, config: dict[str, Any] | None = None, register: bool = True) -> ControlPlaneApp:
    app = ControlPlaneApp(StateDB(db_path))
    if register:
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
    return app


def _dispatch(app: ControlPlaneApp, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query)) if parts.query else {}
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    resp = app.dispatch(method, parts.path, raw_body=raw, query=query)
    return resp.status, resp.body


def _db_fingerprint(db: StateDB) -> dict[str, Any]:
    with db.read() as conn:
        return {
            "projects": [tuple(r) for r in conn.execute("SELECT project_id, state, config_json, updated_at FROM projects ORDER BY project_id")],
            "tasks": [tuple(r) for r in conn.execute("SELECT task_id, state, depends_on_json, context_json, updated_at FROM tasks ORDER BY task_id")],
            "operations": [tuple(r) for r in conn.execute("SELECT operation_id, state, version, updated_at FROM operations ORDER BY operation_id")],
            "leases": [tuple(r) for r in conn.execute("SELECT task_id, path_prefix FROM path_leases ORDER BY task_id, path_prefix")],
            "messages": [tuple(r) for r in conn.execute("SELECT message_id, state, delivery_state FROM task_messages ORDER BY seq")],
            "audit_count": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
        }


def test_e2e_goal_graph_parallel_acceptance_conditional_optional_and_shadow_zero_mutation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "e2e_graph.db"
    app = _make_app(
        db_path,
        config={
            "patrol": {"enabled": True},
            "milestone_views": [
                {"id": "m1", "name": "Release M1", "anchor_tasks": ["GOAL-100"], "default": True}
            ],
            "review": {
                "signoff": {
                    "require_acceptance_labels": ["gate:formal"],
                    "human_signoff_labels": ["gate:formal"],
                }
            },
        },
    )

    # Create full mixed-semantics board:
    # - SUB-10: linked via acceptance on GOAL-100
    # - SUB-11, SUB-12: referenced in GOAL-100 acceptance contract, initially unreachable
    # - NEW-13: newly added open sub-task omitted from anchor closure
    # - SOLO-14: justified standalone utility
    # - OPT-15: optional companion linked from GOAL-100
    # - AFF-16: reverse-affiliated helper pointing to GOAL-100
    # - PREP-17: blind-prep work runnable in parallel with SUB-10 (acceptance dep only)
    # - GATE-19 & RUN-18: run-phase conditional dependency (not start-blocking)
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-10", title="Primary track A", priority=10))
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-11", title="Contract task 11", priority=12))
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-12", title="Contract task 12", priority=14))
    app.tasks.add_task("demo", TaskSpec(task_id="NEW-13", title="Newly added omitted sub-task", priority=16))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="SOLO-14", title="Standalone ops helper", standalone_reason="Independent maintenance script"),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-15", title="Optional telemetry", priority=50))
    app.tasks.add_task("demo", TaskSpec(task_id="GATE-19", title="Scale prerequisite", priority=15))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PREP-17",
            title="Parallel prep gated only at acceptance",
            priority=11,
            dependency_links=({"task_id": "SUB-10", "kind": "acceptance", "reason": "merge outputs at close"},),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="RUN-18",
            title="Scale-conditional run",
            priority=13,
            labels=("scale:full",),
            dependency_links=(
                {
                    "task_id": "GATE-19",
                    "kind": "conditional",
                    "gate_phase": "run",
                    "condition": {"type": "label_present", "label": "scale:full"},
                    "reason": "only gates full-scale run",
                },
            ),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-100",
            title="Milestone Release Anchor",
            priority=5,
            labels=("gate:formal",),
            depends_on=("SUB-10",),
            acceptance=("Must reconcile SUB-10/11/12 before formal signoff.",),
            dependency_links=(
                {"task_id": "PREP-17", "kind": "acceptance"},
                {"task_id": "RUN-18", "kind": "acceptance"},
                {"task_id": "OPT-15", "kind": "optional"},
            ),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="AFF-16",
            title="Affiliated dashboard check",
            priority=45,
            dependency_links=({"task_id": "GOAL-100", "kind": "affiliation"},),
        ),
    )

    # 1. Read-only shadow comparison + patrol verify ZERO DB mutations
    before = _db_fingerprint(app.db)
    st, orch = _dispatch(app, "GET", "/v1/projects/demo/goals/orchestration?milestone=m1&shadow_compare=true")
    assert st == 200 and orch["read_only"] is True
    goal = orch["goals"][0]

    # Parallelizable tasks include PREP-17 and RUN-18 even though SUB-10 and GATE-19 are still open!
    par_ids = {t["task_id"] for t in goal["parallelizable_tasks"]}
    assert {"SUB-10", "PREP-17", "RUN-18", "GATE-19", "OPT-15", "AFF-16"} <= par_ids

    # Diagnostics flag unreachable SUB-11/SUB-12 & omitted NEW-13 while respecting SOLO-14 standalone justification
    diag = goal["diagnostics"]
    assert {m["referenced_task_id"] for m in diag["missing_links"]} == {"SUB-11", "SUB-12"}
    omitted_ids = {item["task_id"] for item in diag["omitted_tasks"]}
    assert "NEW-13" in omitted_ids
    assert "SOLO-14" not in omitted_ids
    assert any(item["task_id"] == "SOLO-14" for item in diag["justified_standalone_tasks"])

    # Shadow comparison highlights the exact gap vs legacy depends_on-only view
    shadow = goal["shadow_comparison"]
    assert set(shadow["legacy_depends_on_task_ids"]) == {"GOAL-100", "SUB-10"}
    assert set(shadow["newly_visible_hard_task_ids"]) == {"PREP-17", "RUN-18", "GATE-19"}
    assert set(shadow["newly_visible_optional_task_ids"]) == {"OPT-15", "AFF-16"}
    assert shadow["missing_contract_task_ids"] == ["SUB-11", "SUB-12"]

    # CLI shadow compare & patrol remain strictly read-only
    rc = cli_main(["--db", str(db_path), "task", "orchestrate", "--project", "demo", "--milestone", "m1", "--shadow-compare"])
    assert rc == 0
    cli_orch = json.loads(capsys.readouterr().out)
    assert cli_orch["goals"][0]["shadow_comparison"] == shadow
    health = board_health(app.db, app.projects.get("demo").spec)
    assert any(f["title"] == "目标合同引用不可达" for f in health["findings"])
    assert _db_fingerprint(app.db) == before

    # 2. Execute PREP-17 in parallel while SUB-10 is open -> enters awaiting_acceptance -> SUB-10 completion wakes PREP-17
    prep_claim = app.tasks.claim_task("demo", "PREP-17", owner_thread=UUID_1, harness="codex")
    st_prep, body_prep = _dispatch(
        app, "POST", "/v1/projects/demo/tasks/PREP-17/complete", {"claim_token": prep_claim.claim_token}
    )
    assert st_prep == 200 and body_prep["task"]["state"] == "awaiting_acceptance"
    assert body_prep["unsatisfied_acceptance_dependencies"][0]["task_id"] == "SUB-10"

    app.tasks.complete_task("demo", "SUB-10")
    acc_wakes = [
        m for m in app.coordination.list_inbox("demo", task_id="PREP-17")
        if m["from_principal"] == continuation_recovery.SENDER
    ]
    assert len(acc_wakes) == 1
    assert json.loads(app.coordination.read_message("demo", acc_wakes[0]["message_id"])["body"])["trigger"] == "acceptance_dependency_unblocked"
    # Now PREP-17 can complete cleanly
    st_prep2, body_prep2 = _dispatch(app, "POST", "/v1/projects/demo/tasks/PREP-17/complete", {})
    assert st_prep2 == 200 and body_prep2["task"]["state"] == "done"

    # 3. Wire SUB-11/12/NEW-13 to anchor, complete all sub-tasks -> formal_acceptance_ready MUST STILL be False!
    app.tasks.update_task(
        "demo",
        "GOAL-100",
        dependency_links=[
            {"task_id": "PREP-17", "kind": "acceptance"},
            {"task_id": "RUN-18", "kind": "acceptance"},
            {"task_id": "SUB-11", "kind": "acceptance"},
            {"task_id": "SUB-12", "kind": "acceptance"},
            {"task_id": "NEW-13", "kind": "acceptance"},
            {"task_id": "OPT-15", "kind": "optional"},
        ],
    )
    for tid in ("GATE-19", "RUN-18", "SUB-11", "SUB-12", "NEW-13"):
        app.tasks.complete_task("demo", tid)

    st_g, body_g = _dispatch(app, "POST", "/v1/projects/demo/tasks/GOAL-100/complete", {})
    assert st_g == 200 and body_g["task"]["state"] == "awaiting_acceptance"

    st_end, orch_end = _dispatch(app, "GET", "/v1/projects/demo/goals/orchestration?milestone=m1")
    assert st_end == 200
    gap = orch_end["goals"][0]["end_state_gap"]
    assert gap["all_subtasks_done"] is True
    assert gap["all_hard_tasks_done"] is False
    assert gap["formal_acceptance_ready"] is False
    assert "pending_human_signoff" in gap["business_go_blocked_reasons"]
    assert gap["unreachable_contract_references"] == []
    # Open optional/affiliated tasks remain visible but strictly non-gating
    assert {o["task_id"] for o in gap["optional_open_tasks"]} == {"OPT-15", "AFF-16"}
    assert all(o["non_gating"] is True for o in gap["optional_open_tasks"])


def test_e2e_restart_durability_pause_resume_cancel_provenance_uncertain_and_retry_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "e2e_restart.db"
    app = _make_app(db_path)
    base_now = time.time()

    app.tasks.add_task("demo", TaskSpec(task_id="PAUSE-1", title="Pause-interrupted task"))
    app.tasks.add_task("demo", TaskSpec(task_id="MAINT-2", title="Maintenance-cancelled task"))
    app.tasks.add_task("demo", TaskSpec(task_id="STOP-3", title="User-stopped task"))
    app.tasks.add_task("demo", TaskSpec(task_id="PARK-4", title="Explicitly parked task"))
    app.tasks.add_task("demo", TaskSpec(task_id="UNC-5", title="Uncertain delivery task"))
    app.tasks.block_task("demo", "PARK-4", reason="waiting external decision", block_kind="parked")

    c1 = app.tasks.claim_task("demo", "PAUSE-1", owner_thread=UUID_1, harness="codex", lease_seconds=86400, now=base_now)
    c2 = app.tasks.claim_task("demo", "MAINT-2", owner_thread=UUID_2, harness="codex", lease_seconds=86400, now=base_now)
    c3 = app.tasks.claim_task("demo", "STOP-3", owner_thread=UUID_3, harness="codex", lease_seconds=86400, now=base_now)
    c5 = app.tasks.claim_task("demo", "UNC-5", owner_thread=UUID_2, harness="codex", lease_seconds=86400, now=base_now)

    # 1. Pause project -> land returns 409 -> restart Core -> resume wakes PAUSE-1 exactly once
    assert _dispatch(app, "POST", "/v1/projects/demo/pause", {})[0] == 200
    st_409, _ = _dispatch(
        app, "POST", "/v1/projects/demo/land",
        {"task_id": "PAUSE-1", "claim_token": c1.claim_token, "commit_sha": SHA_1},
    )
    assert st_409 == 409

    # Restart 1
    app2 = _make_app(db_path, register=False)
    assert _dispatch(app2, "POST", "/v1/projects/demo/resume", {})[0] == 200
    assert _dispatch(app2, "POST", "/v1/projects/demo/resume", {})[0] == 200
    pause_msgs = [m for m in app2.coordination.list_inbox("demo", task_id="PAUSE-1") if m["from_principal"] == continuation_recovery.SENDER]
    assert len(pause_msgs) == 1

    # 2. Maintenance cancel vs user_stop cancel across Core restart
    op_m, _ = app2.ops.submit(
        project_id="demo", operation_id="land:task:MAINT-2:1", aggregate_key="task:MAINT-2", kind="deliver",
        payload={"task_id": "MAINT-2", "claim_token": c2.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    op_s, _ = app2.ops.submit(
        project_id="demo", operation_id="land:task:STOP-3:1", aggregate_key="task:STOP-3", kind="deliver",
        payload={"task_id": "STOP-3", "claim_token": c3.claim_token, "commit_sha": SHA_2, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    assert _dispatch(app2, "POST", f"/v1/projects/demo/operations/{op_m.operation_id}/cancel", {"cancel_source": "maintenance"})[0] == 200
    assert _dispatch(app2, "POST", f"/v1/projects/demo/operations/{op_s.operation_id}/cancel", {"cancel_source": "user_stop"})[0] == 200

    # 3. Uncertain operation -> reconcile_only notice across Core restart
    op_u, _ = app2.ops.submit(
        project_id="demo", operation_id="land:task:UNC-5:1", aggregate_key="task:UNC-5", kind="deliver",
        payload={"task_id": "UNC-5", "claim_token": c5.claim_token, "commit_sha": SHA_1, "expected_owner_gen": 1},
        authority={"principal": "operator", "mode": "declarative_land"},
    )
    claimed_u = app2.ops.claim_next(worker_id="w1", operation_id=op_u.operation_id)
    assert claimed_u is not None
    WorkerPool(app2)._finish_operation(
        claimed_u, "uncertain", {"delivered": False, "task_id": "UNC-5", "commit_sha": SHA_1}, "remote_timeout"
    )

    # Restart 2: verify every persisted state, notice, and negative guard
    app3 = _make_app(db_path, register=False)
    app3.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_3,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=base_now,
    )
    app3.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_2,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=base_now,
    )
    # Worker maintenance sweep must NEVER wake STOP-3 (user_stop), PARK-4 (parked), or UNC-5 (uncertain op)
    WorkerPool(app3).run_once(worker_id="maint-check", run_maintenance=True)

    maint_msgs = [m for m in app3.coordination.list_inbox("demo", task_id="MAINT-2") if m["from_principal"] == continuation_recovery.SENDER]
    assert len(maint_msgs) == 1
    assert app3.coordination.read_message("demo", maint_msgs[0]["message_id"])["metadata"]["status"] == "recheck"

    assert [m for m in app3.coordination.list_inbox("demo", task_id="STOP-3") if m["from_principal"] == continuation_recovery.SENDER] == []
    assert [m for m in app3.coordination.list_inbox("demo", task_id="PARK-4") if m["from_principal"] == continuation_recovery.SENDER] == []

    unc_msgs = [m for m in app3.coordination.list_inbox("demo", task_id="UNC-5") if m["from_principal"] == continuation_recovery.SENDER]
    assert len(unc_msgs) == 1
    unc_detail = app3.coordination.read_message("demo", unc_msgs[0]["message_id"])
    assert unc_detail["metadata"]["status"] == "reconcile_only"
    assert json.loads(unc_detail["body"])["action"] == "reconcile_only"

    # Orchestration view also surfaces reconcile_uncertain_op on UNC-5
    st_o, o_body = _dispatch(app3, "GET", "/v1/projects/demo/goals/orchestration")
    assert st_o == 200
    unc_item = next(t for t in o_body["goals"][0]["tasks"] if t["task_id"] == "UNC-5")
    assert unc_item["next_action"]["action"] == "reconcile_uncertain_op"

    # Resolving the uncertain op via HTTP API automatically retires the reconcile_only notice to stale
    op_u_live = app3.ops.get("demo", op_u.operation_id)
    st_res, _ = _dispatch(
        app3, "POST", f"/v1/projects/demo/operations/{op_u.operation_id}/resolve",
        {"expected_version": op_u_live.version, "outcome": "failed", "evidence": {"verified": "no commit on remote"}},
    )
    assert st_res == 200
    assert [m for m in app3.coordination.list_inbox("demo", task_id="UNC-5") if m["from_principal"] == continuation_recovery.SENDER] == []
    assert app3.coordination.read_message("demo", unc_msgs[0]["message_id"])["metadata"]["status"] == "stale"

    # 4. Retry budget cap persists across restarts and prevents infinite continuation wakes
    app3.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=UUID_1,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=base_now,
    )
    app4 = _make_app(db_path, register=False)
    for step in range(1, 12):
        t_step = base_now + step * 4000.0
        app4.coordination.register_endpoint(
            "demo", host_id="mac-1", harness="codex", session_id=UUID_1,
            capabilities=["wake"], runtime_state="idle", ttl_seconds=86400, now=t_step,
        )
        with app4.db.write() as conn:
            conn.execute("UPDATE tasks SET claim_lease_until=? WHERE project_id='demo' AND task_id='PAUSE-1'", (t_step + 86400,))
        app4.coordination.sweep_idle_owned_tasks(project_id="demo", cooldown_seconds=60, now=t_step)
    with app4.db.read() as conn:
        total_cont = conn.execute(
            "SELECT COUNT(*) FROM task_messages WHERE project_id='demo' AND target_task_id='PAUSE-1' AND from_principal=?",
            (continuation_recovery.SENDER,),
        ).fetchone()[0]
    assert total_cont == continuation_recovery.MAX_CONTINUATION_ATTEMPTS_PER_GEN


def test_e2e_legacy_plain_depends_on_project_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "e2e_legacy.db"
    app = _make_app(db_path, config={"patrol": {"enabled": True}})

    # Plain depends_on tasks only — no milestone_views, no goal_catalog, no typed links
    app.tasks.add_task("demo", TaskSpec(task_id="LEG-1", title="Legacy step 1", priority=10))
    app.tasks.add_task("demo", TaskSpec(task_id="LEG-2", title="Legacy step 2", priority=20, depends_on=("LEG-1",)))

    # 1. `dcp task next`, `dcp task progress`, and `dcp task orchestrate` all work seamlessly
    assert cli_main(["--db", str(db_path), "task", "next", "--project", "demo"]) == 0
    nxt = json.loads(capsys.readouterr().out)
    assert [t["task_id"] for t in nxt["tasks"]] == ["LEG-1"]

    assert cli_main(["--db", str(db_path), "task", "progress", "--project", "demo"]) == 0
    prog = json.loads(capsys.readouterr().out)
    assert prog["dependency_graph"]["depends_on"]["LEG-2"] == ["LEG-1"]
    assert "typed_links" not in prog["dependency_graph"]
    assert "milestone_views" not in prog

    assert cli_main(["--db", str(db_path), "task", "orchestrate", "--project", "demo"]) == 0
    orch = json.loads(capsys.readouterr().out)
    assert orch["goals"][0]["legacy_board_fallback"] is True
    assert [t["task_id"] for t in orch["goals"][0]["parallelizable_tasks"]] == ["LEG-1"]

    # 2. Patrol emits zero spurious typed-dependency findings on clean legacy boards
    health = board_health(app.db, app.projects.get("demo").spec)
    assert health["findings"] == []

    # 3. Standard claim -> complete -> automatic downstream unblock -> complete works identically
    c1 = app.tasks.claim_task("demo", "LEG-1", owner_thread=UUID_1, harness="codex")
    st1, b1 = _dispatch(app, "POST", "/v1/projects/demo/tasks/LEG-1/complete", {"claim_token": c1.claim_token})
    assert st1 == 200 and b1["task"]["state"] == "done"
    assert app.tasks.get("demo", "LEG-2").state == "ready"

    c2 = app.tasks.claim_task("demo", "LEG-2", owner_thread=UUID_1, harness="codex")
    st2, b2 = _dispatch(app, "POST", "/v1/projects/demo/tasks/LEG-2/complete", {"claim_token": c2.claim_token})
    assert st2 == 200 and b2["task"]["state"] == "done"
    WorkerPool(app).run_once(worker_id="legacy-w1", run_maintenance=True)
    assert app.coordination.list_inbox("demo") == []


def test_unavailable_catalog_cannot_report_formal_acceptance_ready(tmp_path: Path) -> None:
    from test_task_track_contract import _inline_catalog

    path = tmp_path / "catalog.json"
    config = {"goal_catalog": {"file_path": str(path), "require_explicit_catalog_accept": True}}
    catalog = _inline_catalog("A-1")
    path.write_text(json.dumps(catalog))
    app = _make_app(tmp_path / "board.db", config=config)
    app.tasks.add_task("demo", TaskSpec("A-1", "Anchor"))
    app.tasks.complete_task("demo", "A-1")

    def gap():
        status, result = _dispatch(app, "GET", "/v1/projects/demo/goals/orchestration?anchor=A-1")
        assert status == 200
        return result["goals"][0]["end_state_gap"]

    assert gap()["business_go_blocked_reasons"] == ["unaccepted_goal_catalog_items"]
    path.unlink()
    for broken in (None, "{"):
        if broken:
            path.write_text(broken)
        view = gap()
        assert view["all_hard_tasks_done"] and not view["formal_acceptance_ready"]
        assert view["business_go_blocked_reasons"] == ["goal_catalog_unavailable"]
    catalog["groups"][0]["nodes"][0]["earned"] = 10
    path.write_text(json.dumps(catalog))
    assert gap()["formal_acceptance_ready"]
