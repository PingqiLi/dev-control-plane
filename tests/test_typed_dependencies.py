"""Tests for typed goal-linked dependency semantics, completion gating, and read-only graph diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from urllib.parse import parse_qsl, urlsplit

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
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query)) if parts.query else None
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    resp = app.dispatch(method, parts.path, raw_body=raw, query=query)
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


def _legacy_unclassified_baseline(tasks: list[Any], views: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Reproduce the pre-CORE-325 behavior on the exact same snapshot for before/after comparison."""
    from dcp.core.tasks.typed_dependencies import (
        _NON_GOAL_TRACK_LABELS,
        _TERMINAL_STATES,
        _task_context,
        _task_field,
        _task_labels_cf,
        extract_task_references,
        get_standalone_reason,
    )

    by_id = {str(_task_field(t, "task_id")): t for t in tasks}
    known = set(by_id)
    out: dict[str, dict[str, Any]] = {}
    for v in views:
        anchors = v.get("anchor_tasks") or ()
        closure = compute_typed_closure(by_id, anchors)
        tracked = set(closure["all_tracked_ids"])
        high_refs = 0
        seen: set[tuple[str, str]] = set()
        for sid in closure["all_tracked_ids"]:
            for ref in extract_task_references(by_id[sid], known):
                rid = ref["referenced_task_id"]
                if rid not in tracked and (sid, rid) not in seen:
                    seen.add((sid, rid))
                    high_refs += 1
        omitted = []
        for tid in sorted(known):
            if tid in tracked:
                continue
            t = by_id[tid]
            if str(_task_field(t, "state")) in _TERMINAL_STATES:
                continue
            if get_standalone_reason(_task_context(t)):
                continue
            if _task_labels_cf(t) & _NON_GOAL_TRACK_LABELS:
                continue
            omitted.append(tid)
        out[v["id"]] = {
            "high_missing_link_count": high_refs,
            "omitted_ids": omitted,
            "healthy": (not closure["missing_anchor_ids"] and high_refs == 0),
        }
    return out


def test_chained_three_milestones_scope_classification_and_before_after_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcp.core.tasks import graph_diagnostics
    from dcp.pipeline.patrol import board_health

    mv_cfg = [
        {"id": "m1", "name": "Milestone 1", "anchor_tasks": ["M1-ANCHOR"], "default": True},
        {"id": "m2", "name": "Milestone 2", "anchor_tasks": ["M2-ANCHOR"]},
        {"id": "m3", "name": "Milestone 3", "anchor_tasks": ["M3-ANCHOR"]},
    ]
    app, _ = _setup_app(tmp_path, config={"patrol": {"enabled": True}, "milestone_views": mv_cfg})

    # Shared completed foundation + historical terminal tasks
    app.tasks.add_task("demo", TaskSpec(task_id="BASE-1", title="Shared foundation"))
    app.tasks.complete_task("demo", "BASE-1")
    app.tasks.add_task("demo", TaskSpec(task_id="HIST-DONE-1", title="Historical done task 1"))
    app.tasks.complete_task("demo", "HIST-DONE-1")
    app.tasks.add_task("demo", TaskSpec(task_id="HIST-DONE-2", title="Historical done task 2"))
    app.tasks.complete_task("demo", "HIST-DONE-2")
    app.tasks.add_task("demo", TaskSpec(task_id="HIST-CANC-1", title="Historical cancelled task"))
    app.tasks.cancel_task("demo", "HIST-CANC-1", reason="superseded")

    # Explicitly optional / non-gating companion tasks
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-EXT", title="Exploratory optional check"))
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-TAG", title="Optional tagged work", labels=("optional",)))
    app.tasks.add_task("demo", TaskSpec(task_id="OPT-SUB", title="Referenced by optional task"))

    # Milestone 1 (references history, optional exploratory item, and downstream M2 items)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M1-WORK",
            title="M1 core work",
            depends_on=("BASE-1",),
            description="Builds on HIST-DONE-1, replaces HIST-CANC-1; follow-up in M2-WORK and M2-ANCHOR.",
            exploratory_acceptance=("Optional benchmark check with OPT-EXT.",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M1-ANCHOR",
            title="M1 release anchor",
            depends_on=("M1-WORK",),
            description="Downstream milestone M2-ANCHOR depends on this release.",
        ),
    )

    # Milestone 2 (chained downstream of M1)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M2-WORK",
            title="M2 core work",
            depends_on=("M1-ANCHOR",),
            description="Extends M1-WORK and follows up on M3-WORK later.",
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M2-OPT",
            title="M2 optional telemetry",
            description="May look at OPT-SUB.",
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M2-ANCHOR",
            title="M2 release anchor",
            depends_on=("M1-ANCHOR", "M2-WORK"),
            dependency_links=({"task_id": "M2-OPT", "kind": "optional"},),
        ),
    )

    # Milestone 3 (chained downstream of M2; heavy terminal background prose refs + optional refs)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M3-DONE-STEP",
            title="Already completed M3 prep",
            depends_on=("BASE-1",),
            description="Migrated from HIST-DONE-1 and HIST-CANC-1; noted OPT-SUB.",
        ),
    )
    app.tasks.complete_task("demo", "M3-DONE-STEP")
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M3-WORK",
            title="M3 core work",
            depends_on=("M2-ANCHOR",),
            description="Background: HIST-DONE-1, HIST-DONE-2, HIST-CANC-1, optional OPT-TAG.",
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M3-ANCHOR",
            title="M3 final anchor",
            depends_on=("M2-ANCHOR", "M3-WORK", "M3-DONE-STEP"),
            exploratory_acceptance=("Optional extra check OPT-EXT.",),
        ),
    )

    # Truly unbound in-flight goal task (not in any milestone closure, no standalone_reason)
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="UNBOUND-GOAL", title="Forgotten in-flight goal task", labels=("gate",)),
    )

    tasks = app.tasks.list_tasks("demo")
    before_db = [(t.task_id, t.state, t.depends_on, t.context) for t in tasks]

    # Same-snapshot before/after comparison
    before_snap = _legacy_unclassified_baseline(tasks, mv_cfg)
    assert before_snap["m1"]["healthy"] is False
    assert before_snap["m3"]["healthy"] is False
    assert {"M2-WORK", "M2-ANCHOR", "M3-WORK", "M3-ANCHOR"} <= set(before_snap["m1"]["omitted_ids"])
    assert before_snap["m3"]["high_missing_link_count"] >= 5

    # Verify shared index & closure reuse: each task scanned at most once across all 3 views
    scan_counts: dict[str, int] = {}
    real_extract = graph_diagnostics._extract_refs_with_regex

    def _counting_extract(task_or_dict, known_task_ids, exact_re, *, full_text_by_task=None):
        tid = str(getattr(task_or_dict, "task_id", None) or task_or_dict.get("task_id"))
        scan_counts[tid] = scan_counts.get(tid, 0) + 1
        return real_extract(task_or_dict, known_task_ids, exact_re, full_text_by_task=full_text_by_task)

    monkeypatch.setattr(graph_diagnostics, "_extract_refs_with_regex", _counting_extract)

    st_prog, prog = _req(app, "GET", "/v1/projects/demo/progress")
    assert st_prog == 200
    assert scan_counts and max(scan_counts.values()) == 1, f"expected single scan per task, got {scan_counts}"

    prog_views = {v["id"]: v for v in prog["milestone_views"]["views"]}

    # AC1: Progress denominators stay exact; downstream-assigned items are NOT high omitted in m1/m2
    assert set(prog_views["m1"]["task_ids"]) == {"BASE-1", "M1-WORK", "M1-ANCHOR"}
    assert set(prog_views["m2"]["task_ids"]) == {"BASE-1", "M1-WORK", "M1-ANCHOR", "M2-WORK", "M2-ANCHOR"}
    assert set(prog_views["m3"]["task_ids"]) == {
        "BASE-1", "M1-WORK", "M1-ANCHOR", "M2-WORK", "M2-ANCHOR", "M3-DONE-STEP", "M3-WORK", "M3-ANCHOR"
    }

    m1_diag = prog_views["m1"]["diagnostics"]
    m1_omitted_ids = {item["task_id"] for item in m1_diag["omitted_tasks"]}
    assert "UNBOUND-GOAL" in m1_omitted_ids
    assert not ({"M2-WORK", "M2-ANCHOR", "M2-OPT", "M3-WORK", "M3-ANCHOR"} & m1_omitted_ids)
    m1_other = {item["task_id"]: item for item in m1_diag["assigned_other_milestone_tasks"]}
    assert {"M2-WORK", "M2-ANCHOR", "M3-WORK", "M3-ANCHOR"} <= set(m1_other)
    assert m1_other["M2-WORK"]["direction"] == "downstream"
    assert "m2" in m1_other["M2-WORK"]["downstream_milestones"]
    assert "m3" in m1_other["M3-WORK"]["downstream_milestones"]

    # AC2: Preserves source, direction, state; background/optional/downstream references do not break healthy
    for vid in ("m1", "m2", "m3"):
        s = prog_views[vid]["diagnostics"]["summary"]
        assert s["healthy"] is True
        assert s["high_missing_link_count"] == 0
        assert s["health_status"] == "attention"  # due to truly unbound open tasks
        assert s["missing_link_count"] > 0

    m1_refs = {(r["source_task_id"], r["referenced_task_id"]): r for r in m1_diag["missing_links"]}
    assert m1_refs[("M1-WORK", "HIST-DONE-1")]["classification"] == "terminal_background_reference"
    assert m1_refs[("M1-WORK", "HIST-DONE-1")]["severity"] == "info"
    assert m1_refs[("M1-WORK", "HIST-DONE-1")]["referenced_state"] == "done"
    assert m1_refs[("M1-WORK", "HIST-CANC-1")]["classification"] == "terminal_background_reference"
    assert m1_refs[("M1-WORK", "HIST-CANC-1")]["referenced_state"] == "cancelled"
    assert m1_refs[("M1-WORK", "M2-WORK")]["direction"] == "downstream"
    assert m1_refs[("M1-WORK", "M2-WORK")]["classification"] == "downstream_reference"
    assert m1_refs[("M1-ANCHOR", "M2-ANCHOR")]["direction"] == "downstream"
    assert m1_refs[("M1-ANCHOR", "M2-ANCHOR")]["graph_relation"] == "downstream_of_source"
    assert m1_refs[("M1-WORK", "OPT-EXT")]["source_kind"] == "exploratory_acceptance"
    assert m1_refs[("M1-WORK", "OPT-EXT")]["classification"] == "optional_reference"

    m3_refs = {(r["source_task_id"], r["referenced_task_id"]): r for r in prog_views["m3"]["diagnostics"]["missing_links"]}
    assert m3_refs[("M3-WORK", "OPT-TAG")]["classification"] == "optional_reference"
    assert m3_refs[("M2-OPT", "OPT-SUB")]["source_role"] == "optional"
    assert m3_refs[("M2-OPT", "OPT-SUB")]["classification"] == "optional_reference"
    assert m3_refs[("M3-DONE-STEP", "OPT-SUB")]["source_state"] == "done"
    assert m3_refs[("M3-DONE-STEP", "OPT-SUB")]["classification"] == "terminal_background_reference"

    # AC3: progress, orchestrate --shadow-compare (all & single milestone), and board/patrol agree 100%
    st_orch, orch_all = _req(app, "GET", "/v1/projects/demo/goals/orchestration?shadow_compare=true")
    assert st_orch == 200
    orch_by_id = {g["id"]: g for g in orch_all["goals"]}
    for vid in ("m1", "m2", "m3"):
        assert orch_by_id[vid]["diagnostics"] == prog_views[vid]["diagnostics"]
        assert orch_by_id[vid]["shadow_comparison"]["missing_contract_task_ids"] == []
        assert orch_by_id[vid]["shadow_comparison"]["diagnostics_summary"] == prog_views[vid]["diagnostics"]["summary"]
        assert "unreachable_contract_references" not in orch_by_id[vid]["end_state_gap"]["business_go_blocked_reasons"]

    # Single-milestone orchestrate query still sees peer/downstream milestones!
    st_m1, orch_m1 = _req(app, "GET", "/v1/projects/demo/goals/orchestration?milestone=m1&shadow_compare=true")
    assert st_m1 == 200
    assert orch_m1["goals"][0]["diagnostics"] == prog_views["m1"]["diagnostics"]

    # Patrol produces zero false high/medium findings for background/downstream/optional refs
    health = board_health(app.db, app.projects.get("demo").spec)
    assert health["findings"] == []

    # Board UI renders aligned milestone health summary
    ui_resp = app.dispatch("GET", "/ui/projects/demo", query={"milestone": "m1"})
    assert ui_resp.status == 200
    assert 'data-health-status="attention"' in ui_resp.raw_bytes.decode("utf-8")

    # Read-only guarantee: zero task mutations
    after_db = [(t.task_id, t.state, t.depends_on, t.context) for t in app.tasks.list_tasks("demo")]
    assert after_db == before_db


def test_diagnostics_counterexamples_prevent_silent_suppression(tmp_path: Path) -> None:
    from dcp.pipeline.patrol import board_health

    # 1. Hard acceptance citing cancelled task MUST alert (cannot silence solely due to terminal state)
    # 2. Hard acceptance citing open task sharing BASE-1 MUST NOT be misclassified as downstream
    # 3. Active description citing unbound open task surfaces medium ambiguous prose review alert
    # 4. Same target cited in both acceptance and description keeps acceptance precedence
    app, _ = _setup_app(
        tmp_path,
        config={
            "patrol": {"enabled": True},
            "milestone_views": [
                {"id": "m1", "name": "M1", "anchor_tasks": ["M1-A"], "default": True},
                {"id": "m2", "name": "M2", "anchor_tasks": ["M2-A"]},
            ],
        },
    )
    app.tasks.add_task("demo", TaskSpec(task_id="BASE-1", title="Base"))
    app.tasks.complete_task("demo", "BASE-1")
    app.tasks.add_task("demo", TaskSpec(task_id="CANC-REQ", title="Cancelled required contract item"))
    app.tasks.cancel_task("demo", "CANC-REQ", reason="dropped")
    app.tasks.add_task("demo", TaskSpec(task_id="SUB-MISS", title="Sibling branch sharing BASE-1", depends_on=("BASE-1",)))
    app.tasks.add_task("demo", TaskSpec(task_id="AMBIG-OPEN", title="Open task mentioned only in prose"))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="M1-A",
            title="M1 Anchor",
            depends_on=("BASE-1",),
            acceptance=(
                "Must validate CANC-REQ integration.",
                "Must verify SUB-MISS before shipping.",
            ),
            description="Also mentions SUB-MISS and AMBIG-OPEN in prose.",
        ),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="M2-A", title="M2 Anchor", depends_on=("M1-A",)))

    st_p, prog = _req(app, "GET", "/v1/projects/demo/progress")
    assert st_p == 200
    m1 = prog["milestone_views"]["views"][0]
    refs = {(r["source_task_id"], r["referenced_task_id"]): r for r in m1["diagnostics"]["missing_links"]}

    assert refs[("M1-A", "CANC-REQ")]["severity"] == "high"
    assert refs[("M1-A", "CANC-REQ")]["classification"] == "cancelled_contract_reference"
    assert refs[("M1-A", "CANC-REQ")]["affects_health"] is True
    assert refs[("M1-A", "CANC-REQ")]["referenced_state"] == "cancelled"

    assert refs[("M1-A", "SUB-MISS")]["severity"] == "high"
    assert refs[("M1-A", "SUB-MISS")]["classification"] == "missing_prerequisite"
    assert refs[("M1-A", "SUB-MISS")]["direction"] == "unlinked"
    assert refs[("M1-A", "SUB-MISS")]["source_kind"] == "acceptance"
    assert set(refs[("M1-A", "SUB-MISS")]["source_fields"]) == {"acceptance[1]", "description_excerpt"}

    assert refs[("M1-A", "AMBIG-OPEN")]["severity"] == "medium"
    assert refs[("M1-A", "AMBIG-OPEN")]["classification"] == "ambiguous_prose_reference"
    assert refs[("M1-A", "AMBIG-OPEN")]["affects_health"] is False

    summary = m1["diagnostics"]["summary"]
    assert summary["healthy"] is False
    assert summary["health_status"] == "unhealthy"
    assert summary["high_missing_link_count"] == 2
    assert summary["review_missing_link_count"] == 1

    st_o, orch = _req(app, "GET", "/v1/projects/demo/goals/orchestration?milestone=m1&shadow_compare=true")
    assert st_o == 200
    goal = orch["goals"][0]
    assert goal["diagnostics"]["summary"] == summary
    assert goal["shadow_comparison"]["missing_contract_task_ids"] == ["CANC-REQ", "SUB-MISS"]
    assert goal["shadow_comparison"]["review_reference_task_ids"] == ["AMBIG-OPEN"]
    assert "unreachable_contract_references" in goal["end_state_gap"]["business_go_blocked_reasons"]

    health = board_health(app.db, app.projects.get("demo").spec)
    by_title_sev = [(f["title"], f["severity"]) for f in health["findings"]]
    assert ("目标合同引用不可达", "high") in by_title_sev
    assert ("正文引用待复查", "medium") in by_title_sev
    assert any("已取消" in f["summary"] and "CANC-REQ" in f["summary"] for f in health["findings"])

    ui_resp = app.dispatch("GET", "/ui/projects/demo", query={"milestone": "m1"})
    assert ui_resp.status == 200
    assert 'data-health-status="unhealthy"' in ui_resp.raw_bytes.decode("utf-8")

    # 5. Missing anchor, broken hard dep, cancelled hard prereq, and typed hard cycle all mark unhealthy
    broken_fixture = [
        {"task_id": "A", "state": "ready", "depends_on": ["MISSING-1"], "context": {}},
        {
            "task_id": "B",
            "state": "ready",
            "depends_on": [],
            "context": {"dependency_links": [{"task_id": "CANC-1", "kind": "acceptance", "gate_phase": "acceptance"}]},
        },
        {"task_id": "CANC-1", "state": "cancelled", "depends_on": [], "context": {}},
        {"task_id": "CYC-1", "state": "pending", "depends_on": ["CYC-2"], "context": {}},
        {
            "task_id": "CYC-2",
            "state": "ready",
            "depends_on": [],
            "context": {"dependency_links": [{"task_id": "CYC-1", "kind": "acceptance", "gate_phase": "acceptance"}]},
        },
    ]
    diag_bad = diagnose_goal_graph(broken_fixture, anchor_ids=["GHOST-ANCHOR"])
    assert diag_bad["summary"]["healthy"] is False
    assert diag_bad["summary"]["missing_anchor_count"] == 1
    assert diag_bad["summary"]["broken_hard_count"] == 2
    assert diag_bad["summary"]["hard_cycle_count"] == 1
    assert set(diag_bad["summary"]["health_blockers"]) == {
        "missing_anchor_tasks",
        "broken_hard_dependencies",
        "hard_dependency_cycles",
    }


def test_single_goal_shared_prereq_and_unconfigured_modes_preserved(tmp_path: Path) -> None:
    # 1. Single-goal mode: unlinked downstream task without another configured milestone stays in omitted_tasks
    app_single, _ = _setup_app(
        tmp_path / "single",
        config={"milestone_views": [{"id": "solo", "name": "Solo", "anchor_tasks": ["A-1"], "default": True}]},
    )
    app_single.tasks.add_task("demo", TaskSpec(task_id="BASE-1", title="Base"))
    app_single.tasks.add_task("demo", TaskSpec(task_id="A-1", title="Anchor", depends_on=("BASE-1",)))
    app_single.tasks.add_task("demo", TaskSpec(task_id="UNBOUND-DOWN", title="Unassigned child", depends_on=("A-1",)))
    st_s, prog_s = _req(app_single, "GET", "/v1/projects/demo/progress")
    assert st_s == 200
    solo_diag = prog_s["milestone_views"]["default_view"]["diagnostics"]
    assert {item["task_id"] for item in solo_diag["omitted_tasks"]} == {"UNBOUND-DOWN"}
    assert solo_diag["assigned_other_milestone_tasks"] == []

    # 2. Parallel milestones with shared prerequisite preserve shared prereq and separate peer scopes
    app_par, _ = _setup_app(
        tmp_path / "parallel",
        config={
            "milestone_views": [
                {"id": "p1", "name": "Track 1", "anchor_tasks": ["P1-A"], "default": True},
                {"id": "p2", "name": "Track 2", "anchor_tasks": ["P2-A"]},
            ]
        },
    )
    app_par.tasks.add_task("demo", TaskSpec(task_id="SHARED-1", title="Shared prereq"))
    app_par.tasks.add_task("demo", TaskSpec(task_id="P1-A", title="P1 Anchor", depends_on=("SHARED-1",)))
    app_par.tasks.add_task("demo", TaskSpec(task_id="P2-A", title="P2 Anchor", depends_on=("SHARED-1",)))
    app_par.tasks.add_task("demo", TaskSpec(task_id="ORPHAN-P", title="Unbound in-flight"))
    st_p, prog_p = _req(app_par, "GET", "/v1/projects/demo/progress")
    assert st_p == 200
    views_p = {v["id"]: v for v in prog_p["milestone_views"]["views"]}
    assert set(views_p["p1"]["task_ids"]) == {"SHARED-1", "P1-A"}
    assert set(views_p["p2"]["task_ids"]) == {"SHARED-1", "P2-A"}
    assert {item["task_id"] for item in views_p["p1"]["diagnostics"]["omitted_tasks"]} == {"ORPHAN-P"}
    assert {item["task_id"] for item in views_p["p2"]["diagnostics"]["omitted_tasks"]} == {"ORPHAN-P"}
    assert views_p["p1"]["diagnostics"]["assigned_other_milestone_tasks"][0]["task_id"] == "P2-A"
    assert views_p["p1"]["diagnostics"]["assigned_other_milestone_tasks"][0]["direction"] == "other_milestone"

    # 3. Unconfigured mode (no milestone_views): board fallback preserved with classified references
    app_none, _ = _setup_app(tmp_path / "none")
    app_none.tasks.add_task("demo", TaskSpec(task_id="DONE-1", title="Done history"))
    app_none.tasks.complete_task("demo", "DONE-1")
    app_none.tasks.add_task(
        "demo",
        TaskSpec(task_id="N-1", title="Root", description="Replaces DONE-1; downstream is N-2."),
    )
    app_none.tasks.add_task("demo", TaskSpec(task_id="N-2", title="Child", depends_on=("N-1",)))
    st_n_prog, prog_n = _req(app_none, "GET", "/v1/projects/demo/progress")
    assert st_n_prog == 200 and "milestone_views" not in prog_n
    st_n_orch, orch_n = _req(app_none, "GET", "/v1/projects/demo/goals/orchestration?shadow_compare=true")
    assert st_n_orch == 200
    board_goal = orch_n["goals"][0]
    assert board_goal["legacy_board_fallback"] is True
    assert board_goal["diagnostics"]["omitted_tasks"] == []
    assert board_goal["diagnostics"]["summary"]["healthy"] is True
    assert board_goal["diagnostics"]["summary"]["high_missing_link_count"] == 0
    refs_n = {(r["source_task_id"], r["referenced_task_id"]): r for r in board_goal["diagnostics"]["missing_links"]}
    assert refs_n[("N-1", "DONE-1")]["classification"] == "terminal_background_reference"
    assert refs_n[("N-1", "N-2")]["classification"] == "downstream_reference"


@pytest.mark.parametrize("resume", ["manual", "due", "expired", "sync"])
def test_conditional_start_stays_pending_on_resume(tmp_path: Path, resume: str) -> None:
    app, _ = _setup_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("A-1", "Prerequisite"))
    gate = {"task_id": "A-1", "kind": "conditional", "gate_phase": "start",
            "condition": {"type": "label_present", "label": "heavy"}}
    child = board.add_task("demo", TaskSpec("C-2", "Dependent", dependency_links=(gate,),
                                           labels=() if resume == "expired" else ("heavy",)))
    if resume == "expired":
        board.claim_task("demo", child.task_id, owner_thread="owner", harness="codex", now=100, lease_seconds=10)
        board.update_task("demo", child.task_id, labels=["heavy"])
        assert board.expire_task_leases(now=120)[0]["state"] == "pending"
    elif resume == "sync":
        board.upsert_external_task("demo", TaskSpec(child.task_id, child.title, context={"labels": ["heavy"]}))
    else:
        assert child.state == "pending"
        board.block_task("demo", child.task_id, reason="pause", defer_until=110, now=100)
        if resume == "manual":
            board.unblock_task("demo", child.task_id)
        else:
            assert board.unblock_due_tasks(now=120)[0]["state"] == "pending"
    assert board.get("demo", child.task_id).state == "pending"
    assert [t.task_id for t in board.next_ready_tasks("demo")] == ["A-1"]
    board.complete_task("demo", "A-1")
    assert board.get("demo", child.task_id).state == "ready"


def test_next_and_claim_recheck_live_conditional_states(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("A-1", "Prerequisite"))
    gate = {"task_id": "A-1", "kind": "conditional", "gate_phase": "start",
            "condition": {"type": "task_state_in", "states": ["ready", "done"]}}
    board.add_task("demo", TaskSpec("C-2", "Dependent", dependency_links=(gate,)))
    assert {t.task_id for t in board.next_ready_tasks("demo")} == {"A-1", "C-2"}
    board.claim_task("demo", "A-1", owner_thread="one", harness="codex")
    assert not board.next_ready_tasks("demo")
    status, _ = _req(app, "POST", "/v1/projects/demo/tasks/C-2/claim", {"owner_thread": "two", "harness": "codex"})
    assert status == 409
    board.complete_task("demo", "A-1")
    assert board.claim_task("demo", "C-2", owner_thread="two", harness="codex").state == "claimed"


@pytest.mark.parametrize("update", [False, True])
def test_alias_and_canonical_id_keep_each_link_on_its_own_target(tmp_path: Path, update: bool) -> None:
    app, _ = _setup_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("A-1", "Prerequisite"))
    board.update_task_context("demo", "A-1", {"legacy_task_ids": ["T-99"]})
    board.add_task("demo", TaskSpec("B-2", "Optional"))
    links = ({"task_id": "A-1", "kind": "optional"}, {"task_id": "T-99", "kind": "acceptance"},
             {"task_id": "B-2", "kind": "optional"}, {"task_id": "T-99", "kind": "optional"})
    board.add_task("demo", TaskSpec("C-3", "Dependent", dependency_links=() if update else links))
    if update:
        board.update_task("demo", "C-3", dependency_links=links)
    saved = board.get("demo", "C-3").dependency_links
    assert [(link["task_id"], link["kind"]) for link in saved] == [
        ("A-1", "optional"), ("A-1", "acceptance"), ("B-2", "optional"),
    ]
    board.complete_task("demo", "B-2")
    status, body = _req(app, "POST", "/v1/projects/demo/tasks/C-3/complete", {})
    assert status == 200 and body["task"]["state"] == "awaiting_acceptance"
    assert body["unsatisfied_acceptance_dependencies"][0]["task_id"] == "A-1"


@pytest.mark.parametrize("before,after,expected", [("full", "smoke", "ready"), ("smoke", "full", "pending")])
def test_decision_uses_final_context_for_start_gate(tmp_path: Path, before: str, after: str, expected: str) -> None:
    app, _ = _setup_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("A-1", "Prerequisite"))
    gate = {"task_id": "A-1", "kind": "conditional", "gate_phase": "start",
            "condition": {"type": "context_equals", "key": "profile", "value": "full"}}
    board.add_task("demo", TaskSpec("C-2", "Dependent", dependency_links=(gate,), context={"profile": before}))
    board.escalate_task("demo", "C-2", reason="Select profile")
    updated = board.submit_decision("demo", "C-2", action="approve_and_unblock", extra_context_updates={"profile": after})
    assert updated.state == expected
