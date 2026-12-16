"""Tests for typed goal-linked dependency semantics, completion gating, and read-only graph diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ConflictError, ProjectSpec, StateDB, TaskBoard, TaskSpec, ValidationError
from dcp.core.tasks import (
    compute_typed_closure,
    diagnose_goal_graph,
    evaluate_conditional_link,
    evaluate_task_completion,
    normalize_dependency_links,
    normalize_standalone_reason,
)
from dcp.pipeline.milestone_views import build_dependency_graph, compute_milestone_views, selection_scope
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


def _req(app: ControlPlaneApp, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    resp = app.dispatch(method, path, raw_body=raw)
    return resp.status, resp.body


def test_typed_link_validation_and_negative_cases() -> None:
    # Start prerequisites must stay in depends_on
    with pytest.raises(ValidationError, match="depends_on"):
        normalize_dependency_links([{"task_id": "T-1", "kind": "start"}])

    # Unknown kind, bad gate_phase, missing condition, unexpected condition, self-link
    with pytest.raises(ValidationError, match="invalid dependency_links"):
        normalize_dependency_links([{"task_id": "T-1", "kind": "soft"}])
    with pytest.raises(ValidationError, match="condition is required"):
        normalize_dependency_links([{"task_id": "T-1", "kind": "conditional", "gate_phase": "run"}])
    with pytest.raises(ValidationError, match="only allowed for kind='conditional'"):
        normalize_dependency_links([
            {"task_id": "T-1", "kind": "acceptance", "condition": {"type": "task_state_in", "states": ["done"]}}
        ])
    with pytest.raises(ValidationError, match="cannot link to itself"):
        normalize_dependency_links([{"task_id": "T-1", "kind": "acceptance"}], self_task_id="T-1")
    with pytest.raises(ValidationError, match="invalid gate_phase"):
        normalize_dependency_links([
            {"task_id": "T-1", "kind": "conditional", "gate_phase": "deploy", "condition": {"type": "task_state_in", "states": ["done"]}}
        ])
    with pytest.raises(ValidationError, match="nesting depth"):
        normalize_dependency_links([
            {
                "task_id": "T-1",
                "kind": "conditional",
                "gate_phase": "acceptance",
                "condition": {
                    "type": "all",
                    "clauses": [{
                        "type": "any",
                        "clauses": [{
                            "type": "all",
                            "clauses": [{"type": "label_present", "label": "x"}],
                        }],
                    }],
                },
            }
        ])
    with pytest.raises(ValidationError, match="standalone_reason"):
        normalize_standalone_reason(123)  # type: ignore[arg-type]

    # Normalization, deduplication, and #N -> gh-N conversion
    norm = normalize_dependency_links([
        {"task_id": "#42", "kind": "acceptance", "reason": "needs issue 42"},
        {"task_id": "gh-42", "kind": "acceptance"},
        {
            "task_id": "T-5",
            "kind": "conditional",
            "gate_phase": "run",
            "condition": {"type": "label_present", "label": "scale:large"},
        },
    ])
    assert len(norm) == 2
    assert norm[0] == {"task_id": "gh-42", "kind": "acceptance", "gate_phase": "acceptance", "reason": "needs issue 42"}
    assert norm[1]["task_id"] == "T-5"
    assert norm[1]["gate_phase"] == "run"


def test_acceptance_dependency_allows_parallel_start_and_gates_completion(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    up = app.tasks.add_task("demo", TaskSpec(task_id="UP-1", title="Upstream work"))
    start_child = app.tasks.add_task("demo", TaskSpec(task_id="START-2", title="Start blocked", depends_on=("UP-1",)))
    acc_child = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PREP-3",
            title="Parallel prep gated only on acceptance",
            dependency_links=({"task_id": "UP-1", "kind": "acceptance", "reason": "needs UP-1 output before close"},),
        ),
    )

    assert up.state == "ready"
    assert start_child.state == "pending"
    assert acc_child.state == "ready"  # Parallel execution is allowed while UP-1 is open!

    # Claim PREP-3 and attempt completion while UP-1 is still open
    claimed = app.tasks.claim_task("demo", "PREP-3", owner_thread="sess-1", harness="codex")
    st, body = _req(app, "POST", "/v1/projects/demo/tasks/PREP-3/complete", {"claim_token": claimed.claim_token})
    assert st == 200
    assert body["awaiting_acceptance"] is True
    assert body["task"]["state"] == "awaiting_acceptance"
    assert body["unsatisfied_acceptance_dependencies"] == [
        {"task_id": "UP-1", "state": "ready", "reason": "needs UP-1 output before close"}
    ]

    # Attempting to complete again while UP-1 is still open fails with 409 Conflict
    st2, err2 = _req(app, "POST", "/v1/projects/demo/tasks/PREP-3/complete", {})
    assert st2 == 409
    assert "acceptance_dependencies" in err2["message"]

    # Complete UP-1 -> START-2 unblocks to ready, and PREP-3 can now settle to done
    app.tasks.complete_task("demo", "UP-1")
    assert app.tasks.get("demo", "START-2").state == "ready"

    st3, body3 = _req(app, "POST", "/v1/projects/demo/tasks/PREP-3/complete", {})
    assert st3 == 200
    assert body3["task"]["state"] == "done"


def test_formal_acceptance_and_human_signoff_never_bypassed_after_acceptance_dep_clears(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path,
        config={
            "review": {
                "signoff": {
                    "require_acceptance_labels": ["gate:formal"],
                    "human_signoff_labels": ["gate:formal"],
                }
            }
        },
    )
    app.tasks.add_task("demo", TaskSpec(task_id="UP-1", title="Upstream"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-2",
            title="Formal gate task",
            labels=("gate:formal",),
            dependency_links=({"task_id": "UP-1", "kind": "acceptance"},),
        ),
    )
    # Complete upstream first so acceptance dependency is satisfied
    app.tasks.complete_task("demo", "UP-1")

    # Even with UP-1 done, GOAL-2 MUST still block on formal acceptance + human signoff
    from dcp.pipeline.goal_catalog import CatalogSnapshot

    snap = CatalogSnapshot.load(app.projects.get("demo"))
    with app.db.read() as conn:
        decision = evaluate_task_completion(conn, app.tasks, "demo", "GOAL-2", resolve=snap.resolver(app.plugins))
    assert "acceptance_dependencies" not in decision.blockers
    assert "requires_human_signoff" in decision.blockers
    assert "acceptance_rule" in decision.blockers

    st, body = _req(app, "POST", "/v1/projects/demo/tasks/GOAL-2/complete", {})
    assert st == 200
    assert body["task"]["state"] == "awaiting_acceptance"
    assert body["awaiting_acceptance"] is True
    # Attempting to complete again while signoff is pending is rejected with 409
    st2, err2 = _req(app, "POST", "/v1/projects/demo/tasks/GOAL-2/complete", {})
    assert st2 == 409
    assert "requires_human_signoff" in err2["message"]


def test_conditional_dependencies_across_start_acceptance_and_run_phases(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="GATE-1", title="Scale prerequisite"))

    # 1. Run-phase conditional: does NOT block start or completion, evaluates accurately for phase="run"
    run_task = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="RUN-2",
            title="Scale-sensitive run",
            labels=("scale:full",),
            dependency_links=(
                {
                    "task_id": "GATE-1",
                    "kind": "conditional",
                    "gate_phase": "run",
                    "condition": {"type": "label_present", "label": "scale:full"},
                    "reason": "applies only to full-scale runs",
                },
            ),
        ),
    )
    assert run_task.state == "ready"
    ev_start = evaluate_conditional_link(run_task.dependency_links[0], run_task, "ready", phase="start")
    ev_run = evaluate_conditional_link(run_task.dependency_links[0], run_task, "ready", phase="run")
    ev_run_done = evaluate_conditional_link(run_task.dependency_links[0], run_task, "done", phase="run")
    assert ev_start["blocking"] is False and ev_start["status"] == "other_phase"
    assert ev_run["active"] is True and ev_run["blocking"] is True
    assert ev_run_done["active"] is True and ev_run_done["satisfied"] is True and ev_run_done["blocking"] is False

    # 2. Acceptance-phase conditional based on context_equals
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="ACC-3",
            title="Inactive conditional acceptance",
            context={"run_profile": "smoke"},
            dependency_links=(
                {
                    "task_id": "GATE-1",
                    "kind": "conditional",
                    "gate_phase": "acceptance",
                    "condition": {"type": "context_equals", "key": "run_profile", "value": "full"},
                },
            ),
        ),
    )
    st, body = _req(app, "POST", "/v1/projects/demo/tasks/ACC-3/complete", {})
    assert st == 200 and body["task"]["state"] == "done"

    acc_cond_active = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="ACC-4",
            title="Active conditional acceptance",
            context={"run_profile": "full"},
            dependency_links=(
                {
                    "task_id": "GATE-1",
                    "kind": "conditional",
                    "gate_phase": "acceptance",
                    "condition": {
                        "type": "all",
                        "clauses": [
                            {"type": "context_equals", "key": "run_profile", "value": "full"},
                            {"type": "label_absent", "label": "skip:scale"},
                        ],
                    },
                },
            ),
        ),
    )
    assert acc_cond_active.state == "ready"
    st2, body2 = _req(app, "POST", "/v1/projects/demo/tasks/ACC-4/complete", {})
    assert st2 == 200 and body2["task"]["state"] == "awaiting_acceptance"
    assert body2["unsatisfied_conditional_dependencies"][0]["task_id"] == "GATE-1"

    # 3. Start-phase conditional reconciles pending <-> ready dynamically with label edits and upstream completion
    start_cond = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="COND-5",
            title="Conditionally start-gated",
            labels=("mode:heavy",),
            dependency_links=(
                {
                    "task_id": "GATE-1",
                    "kind": "conditional",
                    "gate_phase": "start",
                    "condition": {"type": "label_present", "label": "mode:heavy"},
                },
            ),
        ),
    )
    assert start_cond.state == "pending"
    # Removing label makes condition inactive -> promotes to ready immediately
    upd, _, _ = app.tasks.update_task("demo", "COND-5", remove_labels=["mode:heavy"])
    assert upd.state == "ready"
    # Re-adding label demotes back to pending
    upd2, _, _ = app.tasks.update_task("demo", "COND-5", add_labels=["mode:heavy"])
    assert upd2.state == "pending"
    # Completing GATE-1 unblocks COND-5 to ready
    app.tasks.complete_task("demo", "GATE-1")
    assert app.tasks.get("demo", "COND-5").state == "ready"


def test_hard_cycle_rejection_vs_non_gating_affiliation_and_alias_resolution(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="A-1", title="Anchor"))
    app.tasks.add_task("demo", TaskSpec(task_id="B-2", title="Downstream", depends_on=("A-1",)))

    # Cross-type hard cycle (A-1 acceptance -> B-2 start -> A-1) MUST be rejected
    with pytest.raises(ValidationError, match="cycle"):
        app.tasks.update_task("demo", "A-1", dependency_links=[{"task_id": "B-2", "kind": "acceptance"}])

    # Non-gating affiliation link does NOT create a hard cycle and is allowed
    aff = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="AFF-3",
            title="Affiliated helper",
            dependency_links=({"task_id": "A-1", "kind": "affiliation"},),
        ),
    )
    assert aff.state == "ready"
    assert aff.dependency_links[0]["kind"] == "affiliation"

    # Legacy alias resolution inside dependency_links
    app.tasks.update_task_context("demo", "A-1", {"legacy_task_ids": ["T-99"]})
    aliased = app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="C-4",
            title="Uses legacy alias",
            dependency_links=({"task_id": "T-99", "kind": "acceptance"},),
        ),
    )
    assert aliased.dependency_links[0]["task_id"] == "A-1"


def test_goal_graph_diagnostics_missing_links_optional_non_gating_and_standalone(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path,
        config={
            "milestone_views": [
                {
                    "id": "m1",
                    "name": "Milestone 1",
                    "anchor_tasks": ["GOAL-20"],
                    "default": True,
                }
            ]
        },
    )
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Core prereq"))
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-10", title="Linked acceptance sub-task"))
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-11", title="Unreachable contract task 11"))
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-12", title="Unreachable contract task 12"))
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-13", title="Optional telemetry task"))
    app.tasks.add_task("demo", TaskSpec(task_id="CANC-14", title="Cancelled optional item"))
    app.tasks.cancel_task("demo", "CANC-14", reason="not needed")
    app.tasks.add_task("demo", TaskSpec(task_id="CANC-15", title="Cancelled hard dep"))
    app.tasks.cancel_task("demo", "CANC-15", reason="abandoned")
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="GOAL-20",
            title="Main Goal Anchor",
            depends_on=("CORE-1",),
            acceptance=(
                "All sub-tasks SUB-10/11/12 must be verified before release.",
                "Non-existent ID GHOST-999 should be ignored.",
            ),
            dependency_links=(
                {"task_id": "SUB-10", "kind": "acceptance"},
                {"task_id": "OPT-13", "kind": "optional", "reason": "nice-to-have"},
                {"task_id": "CANC-14", "kind": "optional"},
            ),
        ),
    )
    # Reverse affiliation: AFF-21 affiliates itself to GOAL-20 without editing GOAL-20
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="AFF-21",
            title="Affiliated tracker task",
            dependency_links=({"task_id": "GOAL-20", "kind": "affiliation"},),
        ),
    )
    # Justified standalone task & non-goal bug task vs unlinked omitted task
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="SOLO-22",
            title="Independent tooling script",
            standalone_reason="Standalone helper outside release milestones",
        ),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="BUG-23", title="Independent bug fix", labels=("bug",)))
    app.tasks.add_task("demo", TaskSpec(task_id="OMIT-24", title="Newly added task forgotten from anchor"))
    # Broken dependency task (missing + cancelled hard dep)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="BRK-25",
            title="Has broken deps",
            depends_on=("MISSING-99", "CANC-15"),
            standalone_reason="Diagnostic fixture",
        ),
    )

    tasks = app.tasks.list_tasks("demo")
    proj = app.projects.get("demo")
    mv_rec = compute_milestone_views(proj.spec, tasks)
    mv_dict = compute_milestone_views(proj.spec, [t.to_dict() for t in tasks])
    assert mv_rec == mv_dict

    view = mv_rec["default_view"]
    assert view is not None
    # Hard scope includes start + acceptance deps, NOT optional/affiliated items
    assert set(view["hard_task_ids"]) == {"GOAL-20", "CORE-1", "SUB-10"}
    assert set(view["task_ids"]) == {"GOAL-20", "CORE-1", "SUB-10"}
    assert set(view["optional_task_ids"]) == {"OPT-13", "AFF-21"}
    assert set(view["tracked_task_ids"]) == {"GOAL-20", "CORE-1", "SUB-10", "OPT-13", "AFF-21"}
    assert set(view["legacy_depends_on_task_ids"]) == {"GOAL-20", "CORE-1"}
    assert "OPT-13" not in view["outside"]["task_ids"]
    assert "AFF-21" not in view["outside"]["task_ids"]

    # Diagnostics catch unreachable SUB-11 and SUB-12 (not SUB-10)
    diag = view["diagnostics"]
    missing_refs = {(m["source_task_id"], m["referenced_task_id"]) for m in diag["missing_links"]}
    assert missing_refs == {("GOAL-20", "SUB-11"), ("GOAL-20", "SUB-12")}

    # Omitted tasks include OMIT-24, SUB-11, SUB-12; exclude SOLO-22, BUG-23, BRK-25 (standalone_reason)
    omitted_ids = {item["task_id"] for item in diag["omitted_tasks"]}
    assert "OMIT-24" in omitted_ids
    assert "SOLO-22" not in omitted_ids
    assert "BUG-23" not in omitted_ids
    assert any(item["task_id"] == "SOLO-22" for item in diag["justified_standalone_tasks"])

    # Broken dependencies distinguish severity: high for hard missing/cancelled, low for cancelled optional
    broken_by_key = {(b["task_id"], b["target_task_id"], b["issue"]): b["severity"] for b in diag["broken_dependencies"]}
    assert broken_by_key[("BRK-25", "MISSING-99", "missing_target")] == "high"
    assert broken_by_key[("BRK-25", "CANC-15", "cancelled_target")] == "high"
    assert broken_by_key[("GOAL-20", "CANC-14", "cancelled_target")] == "low"
    assert diag["summary"]["healthy"] is False

    # Completing hard tasks makes milestone completion_pct == 100.0 even while OPT-13 & AFF-21 stay open!
    app.tasks.complete_task("demo", "CORE-1")
    app.tasks.complete_task("demo", "SUB-10")
    app.tasks.complete_task("demo", "GOAL-20")
    mv_after = compute_milestone_views(proj.spec, app.tasks.list_tasks("demo"))["default_view"]
    assert mv_after["total"] == 3
    assert mv_after["done"] == 3
    assert mv_after["completion_pct"] == 100.0

    # selection_scope exposes acceptance deps for `task next --milestone` without making optional items hard gates
    scope = selection_scope(proj.spec, app.tasks.list_tasks("demo"), milestone="m1")
    assert scope == frozenset({"GOAL-20", "CORE-1", "SUB-10"})


def test_diagnostics_detects_preexisting_cycles_in_dict_fixtures() -> None:
    fixture = [
        {"task_id": "A", "state": "pending", "depends_on": ["B"], "context": {}},
        {
            "task_id": "B",
            "state": "ready",
            "depends_on": [],
            "context": {"dependency_links": [{"task_id": "A", "kind": "acceptance", "gate_phase": "acceptance"}]},
        },
        {
            "task_id": "C",
            "state": "ready",
            "depends_on": [],
            "context": {"dependency_links": [{"task_id": "A", "kind": "optional", "gate_phase": "none"}]},
        },
    ]
    diag = diagnose_goal_graph(fixture, anchor_ids=["A"])
    assert diag["cycles"]["hard_cycles"] == [["A", "B"]]
    assert diag["summary"]["hard_cycle_count"] == 1
    assert diag["summary"]["healthy"] is False


def test_cli_api_spec_rev_fence_and_restart_persistence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    app, db_path = _setup_app(tmp_path)

    # Reject reserved context spoofing via API
    st, err = _req(
        app,
        "POST",
        "/v1/projects/demo/tasks",
        {"title": "Spoof", "context": {"dependency_links": [{"task_id": "X", "kind": "acceptance"}]}},
    )
    assert st == 400
    assert "reserved" in err["message"]

    # CLI task add with typed link flags + standalone reason
    rc = cli_main([
        "--db", str(db_path),
        "task", "add", "--project", "demo", "--id", "BASE-1", "--title", "Base task",
    ])
    assert rc == 0
    capsys.readouterr()

    cond_json = json.dumps([
        {
            "task_id": "BASE-1",
            "kind": "conditional",
            "gate_phase": "run",
            "condition": {"type": "label_present", "label": "scale:large"},
            "reason": "run-only gate",
        }
    ])
    rc2 = cli_main([
        "--db", str(db_path),
        "task", "add", "--project", "demo", "--id", "CHILD-2", "--title", "Child with typed links",
        "--acceptance-dep", "BASE-1",
        "--dependency-links-json", cond_json,
        "--standalone-reason", "Tracked independently for verification",
    ])
    assert rc2 == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["task"]["dependency_links"]) == 2
    assert out["task"]["standalone_reason"] == "Tracked independently for verification"

    # Reopen fresh StateDB + TaskBoard (simulating service restart) -> persisted cleanly
    reopened = TaskBoard(StateDB(db_path))
    rec = reopened.get("demo", "CHILD-2")
    assert len(rec.dependency_links) == 2
    assert rec.standalone_reason == "Tracked independently for verification"
    assert rec.context.get("spec_rev", 1) == 1

    # Updating dependency_links bumps spec_rev and respects active delivery_fence
    updated, diff, _ = reopened.update_task("demo", "CHILD-2", dependency_links=[], standalone_reason=None)
    assert "dependency_links" in diff and "standalone_reason" in diff
    assert updated.dependency_links == ()
    assert updated.standalone_reason is None
    assert updated.context["spec_rev"] == 2

    reopened.update_task_context("demo", "CHILD-2", {"delivery_fence": {"operation_id": "op-1", "delivery_attempt": True}})
    with pytest.raises(ConflictError, match="delivery_fence"):
        reopened.update_task("demo", "CHILD-2", dependency_links=[{"task_id": "BASE-1", "kind": "acceptance"}])


def test_legacy_plain_depends_on_project_compatibility(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="L-1", title="Legacy root"))
    app.tasks.add_task("demo", TaskSpec(task_id="L-2", title="Legacy child", depends_on=("L-1",)))

    # Progress and dependency graph remain clean and backward-compatible
    st, prog = _req(app, "GET", "/v1/projects/demo/progress")
    assert st == 200
    assert prog["dependency_graph"]["depends_on"]["L-2"] == ["L-1"]
    assert "typed_links" not in prog["dependency_graph"]
    assert prog["counts"]["ready"] == 1
    assert prog["counts"]["pending"] == 1

    app.tasks.complete_task("demo", "L-1")
    assert app.tasks.get("demo", "L-2").state == "ready"
    st2, done = _req(app, "POST", "/v1/projects/demo/tasks/L-2/complete", {})
    assert st2 == 200 and done["task"]["state"] == "done"

    # Pure closure helper works on minimal legacy dicts without context/dependency_links
    closure = compute_typed_closure(
        {"L-1": {"task_id": "L-1", "depends_on": []}, "L-2": {"task_id": "L-2", "depends_on": ["L-1"]}},
        ["L-2"],
    )
    assert closure["hard_task_ids"] == ["L-1", "L-2"]
    assert closure["legacy_depends_on_ids"] == ["L-1", "L-2"]
    assert closure["optional_task_ids"] == []
    assert build_dependency_graph([
        {"task_id": "L-1", "depends_on": []},
        {"task_id": "L-2", "depends_on": ["L-1"]},
    ]) == {"depends_on": {"L-1": [], "L-2": ["L-1"]}, "blocks": {"L-1": ["L-2"], "L-2": []}}
