"""Tests for goal-driven live orchestration view, formal acceptance separation, shadow comparison, and patrol diagnostics."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.pipeline.patrol import board_health
from dcp.server import ControlPlaneApp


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


def _get(app: ControlPlaneApp, path: str) -> tuple[int, dict[str, Any]]:
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query)) if parts.query else {}
    resp = app.dispatch("GET", parts.path, query=query)
    return resp.status, resp.body


def _snapshot_db_counts(db: StateDB) -> dict[str, Any]:
    with db.read() as conn:
        return {
            "tasks": conn.execute("SELECT task_id, state, updated_at, context_json FROM tasks ORDER BY task_id").fetchall(),
            "audit": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
            "ops": conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0],
            "leases": conn.execute("SELECT COUNT(*) FROM path_leases").fetchone()[0],
        }


def test_live_orchestration_parallelizable_blockers_owners_and_shadow_compare(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app, db_path = _setup_app(
        tmp_path,
        config={
            "milestone_views": [
                {
                    "id": "m-launch",
                    "name": "Launch Milestone",
                    "anchor_tasks": ["GOAL-10"],
                    "default": True,
                }
            ]
        },
    )
    now = time.time()
    app.tasks.add_task("demo", TaskSpec(task_id="UP-1", title="Core upstream", priority=10, owned_paths=("src/core.py",)))
    app.tasks.add_task("demo", TaskSpec(task_id="START-2", title="Start blocked", priority=20, depends_on=("UP-1",)))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PREP-3",
            title="Parallel prep gated only at acceptance",
            priority=15,
            owned_paths=("src/prep.py",),
            dependency_links=({"task_id": "UP-1", "kind": "acceptance"},),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="RUN-4",
            title="Run-phase conditionally gated task",
            priority=18,
            labels=("scale:full",),
            dependency_links=(
                {
                    "task_id": "UP-1",
                    "kind": "conditional",
                    "gate_phase": "run",
                    "condition": {"type": "label_present", "label": "scale:full"},
                },
            ),
        ),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-5", title="Optional companion", priority=40))
    app.tasks.add_task("demo", TaskSpec(task_id="MISS-6", title="Contract-referenced but unlinked", priority=25))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="CONT-7",
            title="Path contended ready task",
            priority=22,
            owned_paths=("src/core.py",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-10",
            title="Launch Goal Anchor",
            priority=10,
            depends_on=("START-2",),
            acceptance=("Must verify PREP-3, RUN-4, CONT-7 and MISS-6 before release.",),
            dependency_links=(
                {"task_id": "PREP-3", "kind": "acceptance"},
                {"task_id": "RUN-4", "kind": "acceptance"},
                {"task_id": "CONT-7", "kind": "acceptance"},
                {"task_id": "OPT-5", "kind": "optional"},
            ),
        ),
    )

    # Claim UP-1 with an idle registered endpoint (so orchestration flags resume_idle_owner + path contention on CONT-7)
    idle_sid = "11111111-1111-1111-1111-111111111111"
    app.tasks.claim_task("demo", "UP-1", owner_thread=idle_sid, harness="codex", now=now)
    app.coordination.register_endpoint(
        "demo", host_id="mac-1", harness="codex", session_id=idle_sid,
        capabilities=["wake"], runtime_state="idle", ttl_seconds=600, now=now,
    )

    before = _snapshot_db_counts(app.db)
    status, body = _get(app, "/v1/projects/demo/goals/orchestration?milestone=m-launch&shadow_compare=true")
    assert status == 200
    assert body["read_only"] is True
    assert body["shadow_compare"] is True
    assert len(body["goals"]) == 1
    goal = body["goals"][0]

    # Parallelizable tasks include PREP-3 (acceptance dep), RUN-4 (run-phase conditional), OPT-5 (optional);
    # exclude START-2 (pending), UP-1 (claimed), CONT-7 (path lease contention on src/core.py)
    par_ids = [item["task_id"] for item in goal["parallelizable_tasks"]]
    assert par_ids == ["PREP-3", "RUN-4", "OPT-5"]

    by_id = {t["task_id"]: t for t in goal["tasks"]}
    # UP-1 shows live owner & idle session state -> advisory resume_idle_owner
    assert by_id["UP-1"]["owner"]["owner_thread"] == idle_sid
    assert by_id["UP-1"]["owner"]["session_runtime_state"] == "idle"
    assert by_id["UP-1"]["next_action"]["action"] == "resume_idle_owner"

    # PREP-3 is parallelizable while explicitly noting completion-scoped acceptance dependency
    assert by_id["PREP-3"]["parallelizable"] is True
    assert any(
        b["code"] == "acceptance_dependency_unsatisfied" and b["scope"] == "completion"
        for b in by_id["PREP-3"]["blocking_reasons"]
    )
    # RUN-4 is parallelizable while surfacing run-scoped conditional gate
    assert by_id["RUN-4"]["parallelizable"] is True
    assert any(
        b["code"] == "conditional_run_unsatisfied" and b["scope"] == "run"
        for b in by_id["RUN-4"]["blocking_reasons"]
    )
    # CONT-7 is blocked on path_lease_contention by UP-1
    assert by_id["CONT-7"]["parallelizable"] is False
    assert any(
        b["code"] == "path_lease_contention" and b["blocker_task_id"] == "UP-1"
        for b in by_id["CONT-7"]["blocking_reasons"]
    )
    # Shadow comparison shows exact delta between legacy depends_on-only vs typed closure + missing contract ref
    shadow = goal["shadow_comparison"]
    assert shadow["read_only"] is True
    assert set(shadow["legacy_depends_on_task_ids"]) == {"GOAL-10", "START-2", "UP-1"}
    assert set(shadow["newly_visible_hard_task_ids"]) == {"PREP-3", "RUN-4", "CONT-7"}
    assert shadow["newly_visible_optional_task_ids"] == ["OPT-5"]
    assert shadow["missing_contract_task_ids"] == ["MISS-6"]
    assert shadow["legacy_in_flight_count"] == 1  # UP-1 (START-2 and GOAL-10 are pending)
    assert shadow["typed_hard_in_flight_count"] == 4  # UP-1, PREP-3, RUN-4, CONT-7
    assert shadow["with_missing_refs_in_flight_count"] == 6  # + OPT-5, MISS-6

    # CLI `dcp task orchestrate --shadow-compare` matches HTTP API cleanly
    rc = cli_main([
        "--db", str(db_path),
        "task", "orchestrate", "--project", "demo", "--milestone", "m-launch", "--shadow-compare",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["goals"][0]["shadow_comparison"] == shadow

    # Strictly zero writes / zero mutations!
    after = _snapshot_db_counts(app.db)
    assert after == before


def test_formal_acceptance_strictly_separated_from_subtask_done_and_optional_non_gating(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path,
        config={
            "milestone_views": [
                {"id": "release", "name": "Release", "anchor_tasks": ["GOAL-2"], "default": True}
            ],
            "review": {
                "signoff": {
                    "require_acceptance_labels": ["gate:formal"],
                    "human_signoff_labels": ["gate:formal"],
                }
            },
        },
    )
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-1", title="Sub-task"))
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-3", title="Optional telemetry"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-2",
            title="Release Gate Anchor",
            labels=("gate:formal",),
            depends_on=("SUB-1",),
            dependency_links=({"task_id": "OPT-3", "kind": "optional"},),
        ),
    )

    # Complete sub-task and submit anchor -> anchor enters awaiting_acceptance (requires formal signoff)
    app.tasks.complete_task("demo", "SUB-1")
    resp = app.dispatch("POST", "/v1/projects/demo/tasks/GOAL-2/complete", raw_body=b"{}")
    assert resp.status == 200 and resp.body["task"]["state"] == "awaiting_acceptance"

    st, body = _get(app, "/v1/projects/demo/goals/orchestration?milestone=release")
    assert st == 200
    gap = body["goals"][0]["end_state_gap"]
    # Sub-task is done, but formal_acceptance_ready MUST remain False!
    assert gap["all_subtasks_done"] is True
    assert gap["all_hard_tasks_done"] is False
    assert gap["formal_acceptance_ready"] is False
    assert "awaiting_formal_acceptance" in gap["business_go_blocked_reasons"]
    assert "pending_human_signoff" in gap["business_go_blocked_reasons"]
    assert gap["pending_human_signoffs"] == ["GOAL-2"]
    assert gap["optional_open_tasks"] == [{"task_id": "OPT-3", "state": "ready", "non_gating": True}]

    # Even after explicit operator approval completes GOAL-2, open optional task OPT-3 does NOT block formal_acceptance_ready!
    app.tasks.complete_task("demo", "GOAL-2")
    st2, body2 = _get(app, "/v1/projects/demo/goals/orchestration?milestone=release")
    assert st2 == 200
    gap2 = body2["goals"][0]["end_state_gap"]
    assert gap2["all_hard_tasks_done"] is True
    assert gap2["formal_acceptance_ready"] is True
    assert gap2["business_go_blocked_reasons"] == []
    assert gap2["optional_open_tasks"] == [{"task_id": "OPT-3", "state": "ready", "non_gating": True}]


def test_uncertain_operation_and_paused_project_and_adhoc_anchor_and_legacy_fallback(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="L-1", title="Root task"))
    app.tasks.add_task("demo", TaskSpec(task_id="L-2", title="Child task", depends_on=("L-1",)))

    # 1. Legacy plain depends_on project (no milestone_views, no typed links) works with board fallback
    st, legacy = _get(app, "/v1/projects/demo/goals/orchestration")
    assert st == 200
    assert legacy["goals"][0]["id"] == "board"
    assert legacy["goals"][0]["legacy_board_fallback"] is True
    assert [t["task_id"] for t in legacy["goals"][0]["parallelizable_tasks"]] == ["L-1"]

    # 2. Ad-hoc --anchor query
    st_ad, adhoc = _get(app, "/v1/projects/demo/goals/orchestration?anchor=L-2")
    assert st_ad == 200
    assert adhoc["goals"][0]["id"] == "adhoc"
    assert {t["task_id"] for t in adhoc["goals"][0]["tasks"]} == {"L-1", "L-2"}

    # 3. Uncertain operation surfaces reconcile_uncertain_op and blocks parallelizability + formal readiness
    app.ops.submit(
        project_id="demo",
        operation_id="land:task:L-1:abc123",
        aggregate_key="task:L-1",
        kind="deliver",
        payload={"task_id": "L-1", "commit_sha": "a" * 40},
        authority={"principal": "operator"},
    )
    with app.db.write() as conn:
        conn.execute("UPDATE operations SET state='uncertain' WHERE operation_id='land:task:L-1:abc123'")
    st_u, unc = _get(app, "/v1/projects/demo/goals/orchestration?anchor=L-2")
    assert st_u == 200
    by_id = {t["task_id"]: t for t in unc["goals"][0]["tasks"]}
    assert by_id["L-1"]["parallelizable"] is False
    assert by_id["L-1"]["next_action"]["action"] == "reconcile_uncertain_op"
    assert "uncertain_operations" in unc["goals"][0]["end_state_gap"]["business_go_blocked_reasons"]

    # 4. Project paused marks tasks blocked by project_paused
    app.projects.set_state("demo", "paused")
    st_p, paused = _get(app, "/v1/projects/demo/goals/orchestration?anchor=L-2")
    assert st_p == 200
    assert paused["project_state"] == "paused"
    assert "project_paused" in paused["goals"][0]["end_state_gap"]["business_go_blocked_reasons"]

    # 5. Validation errors on bad query params
    assert _get(app, "/v1/projects/demo/goals/orchestration?milestone=nonexistent")[0] == 400
    assert _get(app, "/v1/projects/demo/goals/orchestration?milestone=m1&anchor=L-1")[0] == 400
    assert _get(app, "/v1/projects/demo/goals/orchestration?shadow_compare=maybe")[0] == 400


def test_patrol_additive_findings_for_missing_contract_links_and_broken_typed_deps(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path,
        config={
            "patrol": {"enabled": True},
            "milestone_views": [
                {"id": "m1", "name": "M1", "anchor_tasks": ["GOAL-10"], "default": True}
            ],
        },
    )
    app.tasks.add_task("demo", TaskSpec(task_id="CANC-1", title="Cancelled dep"))
    app.tasks.cancel_task("demo", "CANC-1", reason="dropped")
    app.tasks.add_task("demo", TaskSpec(task_id="UNLINKED-2", title="Referenced but unlinked"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-10",
            title="Anchor",
            acceptance=("Must verify UNLINKED-2 before release.",),
            dependency_links=(
                {"task_id": "CANC-1", "kind": "acceptance"},
                {"task_id": "CANC-1", "kind": "optional"},
            ),
        ),
    )

    before = _snapshot_db_counts(app.db)
    health = board_health(app.db, app.projects.get("demo").spec)
    after = _snapshot_db_counts(app.db)
    assert after == before  # Patrol scan never mutates DB!

    titles = [f["title"] for f in health["findings"]]
    assert "目标合同引用不可达" in titles
    assert "类型化依赖异常" in titles
    # Optional cancelled link must NOT emit a high-severity broken dependency finding
    typed_findings = [f for f in health["findings"] if f["title"] == "类型化依赖异常"]
    assert len(typed_findings) == 1
    assert "acceptance" in typed_findings[0]["summary"]
