"""Tests for declarative milestone_views engine, review.signoff, router integration & CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskRecord, TaskSpec, ValidationError
from dcp.core.review_policy import validate_signoff
from dcp.pipeline.milestone_views import (
    build_dependency_graph,
    compute_milestone_views,
    evaluate_task_acceptance_rule,
    parse_acceptance_rules,
    parse_milestone_views,
    validate_milestone_views_config,
)
from dcp.server import ControlPlaneApp


def _make_task_record(
    task_id: str,
    *,
    state: str = "ready",
    priority: int = 50,
    depends_on: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    project_id: str = "demo",
) -> TaskRecord:
    return TaskRecord(
        project_id=project_id,
        task_id=task_id,
        title=f"Task {task_id}",
        priority=priority,
        state=state,
        depends_on=depends_on,
        owned_paths=(),
        acceptance=(),
        context={"labels": list(labels)} if labels else {},
        owner_thread=None,
        pr_aggregate=None,
        failure_count=0,
        max_auto_retries=3,
        escalation_reason=None,
        created_at=1000.0,
        updated_at=1000.0,
    )


def _make_project_spec(
    project_id: str = "demo",
    *,
    config: dict[str, Any] | None = None,
) -> ProjectSpec:
    return ProjectSpec(
        project_id=project_id,
        provider="local",
        host="localhost",
        repository_id=f"local/{project_id}",
        repository_slug=f"local/{project_id}",
        default_branch="main",
        adapter="generic.v1",
        config=dict(config or {}),
    )


def test_parse_milestone_views_defaults_slugs_and_dedup() -> None:
    views = parse_milestone_views(
        {
            "milestone_views": [
                {
                    "name": "Release Readiness",
                    "anchor_tasks": ["REL-1", "REL-1"],
                    "include_labels": ["milestone:v1", "MILESTONE:V1"],
                },
                {
                    "id": "ops-launch",
                    "name": "Ops Launch",
                    "anchor_tasks": ["OPS-1"],
                    "default": True,
                    "description": "Operations launch checklist",
                },
                {
                    "name": "上线闭环",
                    "anchor_tasks": ["GO-1"],
                },
            ]
        }
    )
    assert len(views) == 3
    assert views[0].id == "release-readiness"
    assert views[0].anchor_tasks == ("REL-1",)
    assert views[0].include_labels == ("milestone:v1",)
    assert views[0].default is False

    assert views[1].id == "ops-launch"
    assert views[1].default is True
    assert views[1].description == "Operations launch checklist"

    assert views[2].id == "view-3"
    assert views[2].name == "上线闭环"
    assert views[2].default is False

    # When none marked default, first view becomes default
    views_auto_default = parse_milestone_views(
        {
            "milestone_views": [
                {"id": "v1", "name": "V1", "anchor_tasks": ["A"]},
                {"id": "v2", "name": "V2", "anchor_tasks": ["B"]},
            ]
        }
    )
    assert views_auto_default[0].default is True
    assert views_auto_default[1].default is False


def test_dag_upstream_closure_diamond_and_shortest_depth() -> None:
    """Diamond DAG computes upstream closure and shortest BFS distance from anchor."""
    tasks = [
        _make_task_record("REL-1", state="pending", priority=10, depends_on=("CORE-1", "CORE-2", "EXT-MISSING")),
        _make_task_record("CORE-1", state="ready", priority=20, depends_on=("BASE-1",)),
        _make_task_record("CORE-2", state="pending", priority=25, depends_on=("MID-1",)),
        _make_task_record("MID-1", state="ready", priority=30, depends_on=("BASE-1",)),
        _make_task_record("BASE-1", state="done", priority=10),
        _make_task_record("OTHER-1", state="ready", priority=40),
    ]
    spec = _make_project_spec(
        config={
            "milestone_views": [
                {
                    "id": "v1-release",
                    "name": "v1 Release",
                    "anchor_tasks": ["REL-1", "GHOST-99"],
                    "default": True,
                }
            ]
        }
    )

    rep_rec = compute_milestone_views(spec, tasks)
    rep_dict = compute_milestone_views(spec, [t.to_dict() for t in tasks])
    assert rep_rec == rep_dict

    assert rep_rec["default_view_id"] == "v1-release"
    view = rep_rec["default_view"]
    assert view is not None
    assert view["missing_anchor_ids"] == ["GHOST-99"]
    assert view["depth_by_task_id"] == {
        "REL-1": 0,
        "CORE-1": 1,
        "CORE-2": 1,
        "BASE-1": 2,
        "MID-1": 2,
    }
    assert set(view["dag_task_ids"]) == {"REL-1", "CORE-1", "CORE-2", "MID-1", "BASE-1"}
    assert view["label_only_task_ids"] == []
    assert view["outside"] == {
        "total": 1,
        "done": 0,
        "active": 1,
        "task_ids": ["OTHER-1"],
    }
    # Dependency graph ignores missing external IDs
    assert rep_rec["dependency_graph"]["depends_on"]["REL-1"] == ["CORE-1", "CORE-2"]
    assert rep_rec["dependency_graph"]["blocks"]["BASE-1"] == ["CORE-1", "MID-1"]


def test_dag_closure_is_cycle_safe() -> None:
    """Cyclic depends_on edges and self-loops terminate cleanly without infinite recursion."""
    tasks = [
        {"task_id": "A", "state": "pending", "priority": 10, "depends_on": ["B"]},
        {"task_id": "B", "state": "claimed", "priority": 20, "depends_on": ["C", "B"]},
        {"task_id": "C", "state": "ready", "priority": 30, "depends_on": ["A"]},
    ]
    spec = _make_project_spec(
        config={
            "milestone_views": [
                {"id": "cyc", "name": "Cycle Test", "anchor_tasks": ["A"]},
            ]
        }
    )
    rep = compute_milestone_views(spec, tasks)
    view = rep["default_view"]
    assert view is not None
    assert view["total"] == 3
    assert view["depth_by_task_id"] == {"A": 0, "B": 1, "C": 2}
    assert view["ready_frontier_ids"] == ["B", "C"]
    # Self-loop removed from dependency_graph
    assert rep["dependency_graph"]["depends_on"]["B"] == ["C"]


def test_label_union_and_exclude_labels_never_drop_dag_ancestors() -> None:
    """exclude_labels filters label-matched tasks ONLY and MUST NEVER drop strict DAG ancestors."""
    tasks = [
        _make_task_record("REL-1", state="pending", priority=10, depends_on=("CORE-1",)),
        # Strict DAG ancestor carrying an excluded label -> MUST STAY IN SCOPE!
        _make_task_record("CORE-1", state="ready", priority=20, labels=("Exclude-Me",)),
        # Label-matched task -> included in label_only_task_ids
        _make_task_record("EXTRA-1", state="done", priority=30, labels=("Milestone:V1",)),
        # Label-matched task also carrying exclude_labels -> excluded from view
        _make_task_record("EXTRA-2", state="ready", priority=40, labels=("milestone:v1", "exclude-me")),
        # Unrelated task -> outside
        _make_task_record("EVO-1", state="done", priority=50, labels=("evolution",)),
    ]
    spec = _make_project_spec(
        config={
            "milestone_views": [
                {
                    "id": "launch",
                    "name": "Launch",
                    "anchor_tasks": ["REL-1"],
                    "include_labels": ["milestone:v1"],
                    "exclude_labels": ["exclude-me"],
                }
            ]
        }
    )
    rep = compute_milestone_views(spec, tasks)
    view = rep["default_view"]
    assert view is not None
    assert set(view["dag_task_ids"]) == {"REL-1", "CORE-1"}
    assert view["label_only_task_ids"] == ["EXTRA-1"]
    assert set(view["task_ids"]) == {"REL-1", "CORE-1", "EXTRA-1"}
    assert "CORE-1" in view["depth_by_task_id"]
    assert "EXTRA-1" not in view["depth_by_task_id"]
    assert view["outside"] == {
        "total": 2,
        "done": 1,
        "active": 1,
        "task_ids": ["EXTRA-2", "EVO-1"],
    }


def test_counts_frontier_blockers_cancelled_and_outside() -> None:
    tasks = [
        _make_task_record("T-ANCHOR", state="pending", priority=10, depends_on=("T-DONE", "T-AWAIT", "T-CLAIM", "T-READY", "T-BLOCK", "T-ESC", "T-CANC")),
        _make_task_record("T-DONE", state="done", priority=20),
        _make_task_record("T-AWAIT", state="awaiting_acceptance", priority=25),
        _make_task_record("T-CLAIM", state="claimed", priority=15),
        _make_task_record("T-READY", state="ready", priority=30),
        _make_task_record("T-BLOCK", state="blocked", priority=35),
        _make_task_record("T-ESC", state="escalated", priority=12),
        _make_task_record("T-CANC", state="cancelled", priority=50),
        _make_task_record("OUT-DONE", state="done", priority=60),
        _make_task_record("OUT-READY", state="ready", priority=70),
        _make_task_record("OUT-CANC", state="cancelled", priority=80),
    ]
    spec = _make_project_spec(
        config={
            "milestone_views": [
                {"id": "excl-canc", "name": "Default View", "anchor_tasks": ["T-ANCHOR"], "default": True},
                {"id": "incl-canc", "name": "With Cancelled", "anchor_tasks": ["T-ANCHOR"], "include_cancelled": True},
            ]
        }
    )
    rep = compute_milestone_views(spec, tasks)
    v0 = rep["views"][0]
    assert v0["total"] == 7  # excludes T-CANC
    assert v0["done"] == 1
    assert v0["awaiting_acceptance"] == 1
    assert v0["in_progress"] == 1
    assert v0["ready"] == 1
    assert v0["pending"] == 1
    assert v0["blocked"] == 1
    assert v0["escalated"] == 1
    assert v0["completion_pct"] == round((1 / 7) * 100.0, 1)
    assert v0["landed_pct"] == round((2 / 7) * 100.0, 1)
    assert v0["ready_frontier_ids"] == ["T-CLAIM", "T-READY"]  # sorted by priority asc
    assert v0["blocked_ids"] == ["T-ESC", "T-BLOCK"]  # sorted by priority asc
    assert v0["awaiting_ids"] == ["T-AWAIT"]
    # outside excludes OUT-CANC and T-CANC (cancelled)
    assert v0["outside"] == {
        "total": 2,
        "done": 1,
        "active": 1,
        "task_ids": ["OUT-DONE", "OUT-READY"],
    }

    v1 = rep["views"][1]
    assert v1["total"] == 8  # includes T-CANC
    assert "T-CANC" in v1["task_ids"]


def test_build_dependency_graph_without_milestone_views() -> None:
    tasks = [
        _make_task_record("T-1", priority=10),
        _make_task_record("T-2", priority=20, depends_on=("T-1", "NO-SUCH-TASK")),
        _make_task_record("T-3", priority=5, depends_on=("T-1", "T-2", "T-3")),
    ]
    graph = build_dependency_graph(tasks)
    assert graph["depends_on"] == {
        "T-1": [],
        "T-2": ["T-1"],
        "T-3": ["T-1", "T-2"],
    }
    assert graph["blocks"] == {
        "T-1": ["T-3", "T-2"],  # sorted by priority asc
        "T-2": ["T-3"],
        "T-3": [],
    }


def test_evaluate_task_acceptance_rule_matrix() -> None:
    # 1. Empty / unconfigured
    spec_empty = _make_project_spec()
    res_empty = evaluate_task_acceptance_rule(spec_empty, _make_task_record("T-1", priority=10))
    assert res_empty == {"requires_acceptance": False, "requires_human_signoff": False, "reasons": []}

    # 2. Full rules matrix
    spec = _make_project_spec(
        config={
            "milestone_views": [
                {"id": "rel", "name": "Release", "anchor_tasks": ["REL-1"]},
            ],
            "review": {"signoff": {
                "default_requires_acceptance": False,
                "require_acceptance_max_priority": 30,
                "require_acceptance_labels": ["risk:high"],
                "exempt_labels": ["docs-only"],
                "human_signoff_labels": ["signoff:human"],
                "human_signoff_anchors": True,
            }},
        }
    )

    # Priority <= 30 triggers acceptance
    r_prio = evaluate_task_acceptance_rule(spec, _make_task_record("T-P", priority=20, labels=("domain:core",)))
    assert r_prio["requires_acceptance"] is True
    assert r_prio["requires_human_signoff"] is False
    assert "priority<=30" in r_prio["reasons"]

    # Priority > 30 with no matching label does NOT require acceptance
    r_low = evaluate_task_acceptance_rule(spec, _make_task_record("T-L", priority=60, labels=("domain:core",)))
    assert r_low["requires_acceptance"] is False
    assert r_low["requires_human_signoff"] is False
    assert r_low["reasons"] == []

    # Label match triggers acceptance even with low priority (case-insensitive)
    r_lbl = evaluate_task_acceptance_rule(spec, _make_task_record("T-R", priority=80, labels=("Risk:High",)))
    assert r_lbl["requires_acceptance"] is True
    assert r_lbl["requires_human_signoff"] is False
    assert "label:risk:high" in r_lbl["reasons"]

    # Exempt label overrides priority threshold & require_acceptance_labels
    r_ex = evaluate_task_acceptance_rule(
        spec, _make_task_record("T-D", priority=10, labels=("docs-only", "risk:high"))
    )
    assert r_ex["requires_acceptance"] is False
    assert r_ex["requires_human_signoff"] is False
    assert r_ex["reasons"] == ["exempt_label:docs-only"]

    # Human signoff label triggers both acceptance and human signoff
    r_hs = evaluate_task_acceptance_rule(spec, _make_task_record("T-H", priority=90, labels=("Signoff:Human",)))
    assert r_hs["requires_acceptance"] is True
    assert r_hs["requires_human_signoff"] is True
    assert "human_signoff_label:signoff:human" in r_hs["reasons"]

    # Milestone anchor with human_signoff_anchors=True triggers human signoff
    r_anc = evaluate_task_acceptance_rule(spec, _make_task_record("REL-1", priority=90))
    assert r_anc["requires_acceptance"] is True
    assert r_anc["requires_human_signoff"] is True
    assert "milestone_anchor" in r_anc["reasons"]

    # default_requires_acceptance=True with exempt_labels
    spec_def = _make_project_spec(
        config={
            "review": {"signoff": {
                "default_requires_acceptance": True,
                "exempt_labels": ["chore:docs"],
            }}
        }
    )
    assert evaluate_task_acceptance_rule(spec_def, _make_task_record("T-X", priority=90))["requires_acceptance"] is True
    assert (
        evaluate_task_acceptance_rule(spec_def, _make_task_record("T-Y", priority=90, labels=("chore:docs",)))[
            "requires_acceptance"
        ]
        is False
    )
    assert parse_acceptance_rules(spec_def.config).default_requires_acceptance is True


def test_server_progress_guide_context_and_complete_integration(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(
        _make_project_spec(
            "demo",
            config={
                "milestone_views": [
                    {
                        "id": "launch-v1",
                        "name": "Launch v1",
                        "description": "Core launch readiness closure",
                        "default": True,
                        "anchor_tasks": ["REL-2"],
                        "include_labels": ["milestone:v1"],
                        "exclude_labels": ["skip-label"],
                    }
                ],
                "review": {"signoff": {
                    "default_requires_acceptance": False,
                    "require_acceptance_max_priority": 30,
                    "exempt_labels": ["docs-only"],
                    "human_signoff_anchors": True,
                }},
            },
        )
    )

    # Create DAG tasks + docs task + outside task
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Core foundation", priority=20, labels=("domain:core",)))
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="REL-2", title="Release anchor", priority=10, depends_on=("CORE-1",)),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="DOC-3", title="Docs update", priority=15, labels=("docs-only", "milestone:v1")),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="EVO-4", title="Future evolution", priority=80),
    )

    # 1. /progress returns milestone_views and dependency_graph
    prog_resp = app.dispatch("GET", "/v1/projects/demo/progress")
    assert prog_resp.status == 200
    prog = prog_resp.body
    assert "milestone_views" in prog
    assert "dependency_graph" in prog
    mv = prog["milestone_views"]
    assert mv["default_view_id"] == "launch-v1"
    dv = mv["default_view"]
    assert dv["total"] == 3  # REL-2, CORE-1, DOC-3
    assert dv["depth_by_task_id"] == {"REL-2": 0, "CORE-1": 1}
    assert dv["label_only_task_ids"] == ["DOC-3"]
    assert dv["outside"]["task_ids"] == ["EVO-4"]
    assert prog["dependency_graph"]["depends_on"]["REL-2"] == ["CORE-1"]
    assert prog["dependency_graph"]["blocks"]["CORE-1"] == ["REL-2"]

    # 2. /guide includes milestone_views & review.signoff in JSON and Markdown
    guide_resp = app.dispatch("GET", "/v1/projects/demo/guide")
    assert guide_resp.status == 200
    guide = guide_resp.body
    assert len(guide["milestone_views"]) == 1
    assert guide["milestone_views"][0]["id"] == "launch-v1"
    assert guide["review"]["signoff"]["require_acceptance_max_priority"] == 30
    assert guide["review"]["signoff"]["human_signoff_anchors"] is True
    md = guide["markdown"]
    assert "## Milestone Views" in md
    assert "Launch v1" in md
    assert "`REL-2`" in md
    assert "depends_on" in md
    assert "## Acceptance Rules" in md
    assert "human_signoff_anchors" in md

    # 3. /context surfaces acceptance_rule
    ctx_resp = app.dispatch("GET", "/v1/projects/demo/tasks/CORE-1/context")
    assert ctx_resp.status == 200
    assert ctx_resp.body["context"]["acceptance_rule"]["requires_acceptance"] is True

    # 4. /complete routes priority<=30 task to awaiting_acceptance, then second complete finishes it
    claim = app.tasks.claim_task("demo", "CORE-1", owner_thread="w1", harness="antigravity")
    comp1 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/CORE-1/complete",
        raw_body=json.dumps({"claim_token": claim.claim_token}).encode("utf-8"),
    )
    assert comp1.status == 200
    assert comp1.body["task"]["state"] == "awaiting_acceptance"
    assert comp1.body["acceptance_rule"]["requires_acceptance"] is True
    # Progress reflects awaiting_acceptance
    prog2 = app.dispatch("GET", "/v1/projects/demo/progress").body
    assert prog2["milestone_views"]["default_view"]["awaiting_acceptance"] == 1
    assert prog2["milestone_views"]["default_view"]["awaiting_ids"] == ["CORE-1"]

    # Operator completes awaiting_acceptance task -> done & unblocks REL-2
    comp2 = app.dispatch("POST", "/v1/projects/demo/tasks/CORE-1/complete", raw_body=b"{}")
    assert comp2.status == 200
    assert comp2.body["task"]["state"] == "done"
    assert "REL-2" in comp2.body["unblocked"]

    # 5. Exempt task (docs-only) completes directly to done even with priority 15
    claim_doc = app.tasks.claim_task("demo", "DOC-3", owner_thread="w2", harness="antigravity")
    comp_doc = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/DOC-3/complete",
        raw_body=json.dumps({"claim_token": claim_doc.claim_token}).encode("utf-8"),
    )
    assert comp_doc.status == 200
    assert comp_doc.body["task"]["state"] == "done"


def test_legacy_goal_catalog_project_100_percent_unaffected(tmp_path: Path) -> None:
    """Projects using legacy goal_catalog continue working identically without milestone_views."""
    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(
        json.dumps(
            {
                "version": 1,
                "goal_name": "Legacy Goal",
                "groups": [
                    {
                        "id": "G1",
                        "code": "G1",
                        "name": "Group 1",
                        "nodes": [
                            {
                                "id": "N1",
                                "code": "N1",
                                "title": "Legacy Item",
                                "weight": 10,
                                "earned": 0,
                                "tasks": ["T-1"],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    app = ControlPlaneApp(StateDB(tmp_path / "legacy.sqlite3"))
    app.projects.register(
        _make_project_spec(
            "legacy",
            config={
                "goal_catalog": {"file_path": str(cat_path)},
            },
        )
    )
    app.tasks.add_task("legacy", TaskSpec(task_id="T-1", title="Legacy goal task", priority=10))
    app.tasks.add_task("legacy", TaskSpec(task_id="T-2", title="Downstream task", priority=20, depends_on=("T-1",)))

    prog = app.dispatch("GET", "/v1/projects/legacy/progress").body
    assert "goal_catalog" in prog
    assert prog["goal_catalog"]["total_weight"] == 10
    assert "tracks" in prog
    assert "milestone_views" not in prog
    assert prog["dependency_graph"]["depends_on"]["T-2"] == ["T-1"]

    guide = app.dispatch("GET", "/v1/projects/legacy/guide").body
    assert guide["milestone_views"] == []
    assert guide["review"]["signoff"] == {}
    assert "## Milestone Views" not in guide["markdown"]
    assert "## Acceptance Rules" not in guide["markdown"]

    # Completing task directly still marks done when review.signoff is not configured
    claim = app.tasks.claim_task("legacy", "T-1", owner_thread="w1", harness="antigravity")
    comp = app.dispatch(
        "POST",
        "/v1/projects/legacy/tasks/T-1/complete",
        raw_body=json.dumps({"claim_token": claim.claim_token}).encode("utf-8"),
    )
    assert comp.status == 200
    assert comp.body["task"]["state"] == "done"


def test_cli_project_update_milestone_views_and_acceptance_rules(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cli.sqlite3"
    manifest_path = tmp_path / "demo.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "demo",
                "provider": "local",
                "host": "localhost",
                "repository_id": "local/demo",
                "repository_slug": "local/demo",
                "default_branch": "main",
                "adapter": "generic.v1",
                "config": {"verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}},
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["--db", str(db_path), "project", "register", str(manifest_path)]) == 0
    capsys.readouterr()

    # 1. In-place CLI update with inline JSON
    mv_json = json.dumps(
        [
            {
                "id": "v1-ship",
                "name": "v1 Ship",
                "anchor_tasks": ["REL-1"],
                "include_labels": ["milestone:v1"],
                "default": True,
            }
        ]
    )
    ar_json = json.dumps(
        {
            "require_acceptance_max_priority": 25,
            "exempt_labels": ["docs-only"],
            "human_signoff_anchors": True,
        }
    )
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "project",
            "update",
            "--project",
            "demo",
            "--milestone-views-json",
            mv_json,
            "--review-signoff-json",
            ar_json,
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["config"]["milestone_views"][0]["id"] == "v1-ship"
    assert out["config"]["milestone_views"][0]["anchor_tasks"] == ["REL-1"]
    assert out["config"]["review"]["signoff"]["require_acceptance_max_priority"] == 25
    assert out["config"]["review"]["signoff"]["human_signoff_anchors"] is True
    # Preserves existing config fields
    assert out["config"]["verify"]["repo_path"] == str(tmp_path)

    # 2. Update from @file.json
    mv_file = tmp_path / "views.json"
    mv_file.write_text(
        json.dumps([{"id": "v2-ship", "name": "v2 Ship", "anchor_tasks": ["REL-2"]}]),
        encoding="utf-8",
    )
    rc_file = cli_main(
        [
            "--db",
            str(db_path),
            "project",
            "update",
            "--project",
            "demo",
            "--milestone-views-json",
            f"@{mv_file}",
        ]
    )
    assert rc_file == 0
    out_file = json.loads(capsys.readouterr().out)
    assert out_file["config"]["milestone_views"][0]["id"] == "v2-ship"
    # Previous review.signoff preserved
    assert out_file["config"]["review"]["signoff"]["require_acceptance_max_priority"] == 25

    # 3. Validation failures reject bad JSON / schema cleanly before updating
    for bad_args in (
        ["--project", "demo", "--milestone-views-json", "{not-json"],
        ["--project", "demo", "--milestone-views-json", '{"not": "a list"}'],
        ["--project", "demo", "--milestone-views-json", '[{"id": "a", "bogus": 1}]'],
        ["--project", "demo", "--milestone-views-json", '[{"id": "dup", "name": "A"}, {"id": "dup", "name": "B"}]'],
        ["--project", "demo", "--milestone-views-json", f"@{tmp_path / 'missing.json'}"],
        ["--project", "demo", "--review-signoff-json", '["not-an-object"]'],
        ["--project", "demo", "--review-signoff-json", '{"require_acceptance_max_priority": true}'],
        ["--project", "demo", "--review-signoff-json", '{"unknown_key": 1}'],
        ["--project", "demo"],  # neither manifest nor flags
    ):
        rc_bad = cli_main(["--db", str(db_path), "project", "update", *bad_args])
        assert rc_bad == 1
        err_body = json.loads(capsys.readouterr().err)
        assert err_body["code"] == "validation_error"

    # 4. Clearing with [] and {}
    rc_clear = cli_main(
        [
            "--db",
            str(db_path),
            "project",
            "update",
            "--project",
            "demo",
            "--milestone-views-json",
            "[]",
            "--review-signoff-json",
            "{}",
        ]
    )
    assert rc_clear == 0
    out_clear = json.loads(capsys.readouterr().out)
    assert "milestone_views" not in out_clear["config"]
    assert "signoff" not in out_clear["config"].get("review", {})


def test_validators_direct_edge_cases() -> None:
    with pytest.raises(ValidationError):
        validate_milestone_views_config([{"anchor_tasks": ["A"]}])  # missing id/name
    with pytest.raises(ValidationError):
        validate_milestone_views_config([{"id": "v1", "anchor_tasks": [123]}])
    with pytest.raises(ValidationError):
        validate_milestone_views_config([{"id": "v1", "default": "yes"}])
    with pytest.raises(ValidationError):
        validate_signoff({"require_acceptance_max_priority": -1})
    with pytest.raises(ValidationError):
        validate_signoff({"exempt_labels": "docs-only"})
