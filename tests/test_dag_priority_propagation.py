"""Tests for transitive DAG priority propagation and parallel frontier ordering."""

from __future__ import annotations

from pathlib import Path

from dcp.core.db import StateDB
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.core.tasks.dag_priority import propagate_dag_priorities
from dcp.pipeline.goal_orchestration import compute_goal_orchestration


def _setup_board(tmp_path: Path, *, config: dict | None = None):
    db = StateDB(tmp_path / "state.db")
    registry = ProjectRegistry(db)
    spec = ProjectSpec(
        project_id="demo",
        provider="github",
        host="github.com",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config=config or {},
    )
    reg = registry.register(spec)
    board = TaskBoard(db)
    return db, reg, board


def test_propagate_dag_priorities_multihop_typed_links_and_cycles():
    tasks = [
        {"task_id": "LEAF-1", "state": "ready", "priority": 60, "depends_on": (), "context": {}},
        {"task_id": "MID-1", "state": "pending", "priority": 40, "depends_on": ("LEAF-1",), "context": {}},
        {"task_id": "GATE-1", "state": "pending", "priority": 10, "depends_on": ("MID-1",), "context": {"labels": ["scope:gate"]}},
        {"task_id": "OPT-LEAF", "state": "ready", "priority": 55, "depends_on": (), "context": {}},
        {
            "task_id": "GATE-OPT",
            "state": "pending",
            "priority": 5,
            "depends_on": (),
            "context": {
                "labels": ["scope:gate"],
                "dependency_links": [
                    {"task_id": "OPT-LEAF", "kind": "optional", "gate_phase": "none"},
                    {"task_id": "ACC-LEAF", "kind": "acceptance", "gate_phase": "acceptance"},
                    {
                        "task_id": "COND-ACTIVE",
                        "kind": "conditional",
                        "gate_phase": "acceptance",
                        "condition": {"type": "label_present", "label": "scope:gate"},
                    },
                    {
                        "task_id": "COND-INACTIVE",
                        "kind": "conditional",
                        "gate_phase": "acceptance",
                        "condition": {"type": "label_present", "label": "missing:label"},
                    },
                ],
            },
        },
        {"task_id": "ACC-LEAF", "state": "ready", "priority": 50, "depends_on": (), "context": {}},
        {"task_id": "COND-ACTIVE", "state": "ready", "priority": 50, "depends_on": (), "context": {}},
        {"task_id": "COND-INACTIVE", "state": "ready", "priority": 50, "depends_on": (), "context": {}},
        {"task_id": "BLOCKED-GATE", "state": "blocked", "priority": 1, "depends_on": ("BLK-UP",), "context": {"labels": ["scope:gate"]}},
        {"task_id": "BLK-UP", "state": "ready", "priority": 70, "depends_on": (), "context": {}},
        {"task_id": "CYC-A", "state": "pending", "priority": 30, "depends_on": ("CYC-B",), "context": {}},
        {"task_id": "CYC-B", "state": "pending", "priority": 12, "depends_on": ("CYC-A",), "context": {}},
    ]

    out = propagate_dag_priorities(tasks, gate_task_ids=("GATE-1",), gate_labels=("scope:gate",))

    assert out["LEAF-1"]["effective_priority"] == 10
    assert out["LEAF-1"]["priority_inherited_from"] == "GATE-1"
    assert out["LEAF-1"]["blocks_gate"] is True
    assert out["MID-1"]["effective_priority"] == 10
    assert out["MID-1"]["priority_inherited_from"] == "GATE-1"

    # Optional edge does not inherit priority or gate urgency.
    assert out["OPT-LEAF"]["effective_priority"] == 55
    assert out["OPT-LEAF"]["priority_inherited_from"] is None
    assert out["OPT-LEAF"]["blocks_gate"] is False

    # Acceptance and active conditional links propagate upstream; inactive conditional does not.
    assert out["ACC-LEAF"]["effective_priority"] == 5
    assert out["ACC-LEAF"]["priority_inherited_from"] == "GATE-OPT"
    assert out["ACC-LEAF"]["blocks_gate"] is True
    assert out["COND-ACTIVE"]["effective_priority"] == 5
    assert out["COND-ACTIVE"]["blocks_gate"] is True
    assert out["COND-INACTIVE"]["effective_priority"] == 50
    assert out["COND-INACTIVE"]["blocks_gate"] is False

    # Blocked downstream gate does not propagate urgency upstream.
    assert out["BLK-UP"]["effective_priority"] == 70
    assert out["BLK-UP"]["blocks_gate"] is False

    # Cycle terminates cleanly and propagates lowest priority across peers.
    assert out["CYC-A"]["effective_priority"] == 12
    assert out["CYC-A"]["priority_inherited_from"] == "CYC-B"
    assert out["CYC-B"]["effective_priority"] == 12
    assert out["CYC-B"]["priority_inherited_from"] is None


def test_next_ready_and_orchestrate_prioritize_gate_upstream_frontier(tmp_path: Path, monkeypatch):
    from dcp.core.tasks import leases

    now = 20000.0
    monkeypatch.setattr(leases.time, "time", lambda: now)
    for impact_enabled in (False, True):
        sub = tmp_path / f"impact-{impact_enabled}"
        sub.mkdir()
        cfg = {
            "tasks": {"parallel_paths": True, "path_mode": "adaptive", "impact_scheduling": impact_enabled},
            "milestone_views": [
                {"id": "release", "name": "Release", "anchor_tasks": ["GATE-ANCHOR"], "default": True}
            ],
        }
        db, reg, board = _setup_board(sub, config=cfg)

        # Two parallel independent top-level tasks feeding the high-priority gate anchor.
        board.add_task("demo", TaskSpec("UP-A", "Upstream A", priority=50, owned_paths=("src/a.py",)), now=now - 10)
        board.add_task("demo", TaskSpec("UP-B", "Upstream B", priority=45, owned_paths=("src/b.py",)), now=now - 9)
        board.add_task("demo", TaskSpec("MID-A", "Middle A", priority=35, depends_on=("UP-A",)), now=now - 8)
        board.add_task("demo", TaskSpec("GATE-ANCHOR", "Gate Anchor", priority=10, depends_on=("MID-A", "UP-B")), now=now - 7)

        # Standalone / optional tasks with higher raw priority than UP-A/UP-B.
        board.add_task("demo", TaskSpec("SIDE-HIGH", "Side task", priority=15, owned_paths=("src/side.py",)), now=now - 11)
        board.add_task(
            "demo",
            TaskSpec(
                "OPT-TASK",
                "Optional linked task",
                priority=12,
                owned_paths=("src/opt.py",),
                context={"dependency_links": [{"task_id": "GATE-ANCHOR", "kind": "optional", "gate_phase": "none"}]},
            ),
            now=now - 12,
        )

        ranked = board.next_ready_tasks("demo", limit=5)
        ids = [t.task_id for t in ranked]
        # Both gate-upstream frontier tasks must beat standalone/optional tasks despite higher raw numbers.
        assert set(ids[:2]) == {"UP-A", "UP-B"}, ids
        if impact_enabled:
            # UP-A directly unblocks MID-A (direct_unlocks=1) while UP-B shares GATE-ANCHOR with MID-A.
            assert ids[:2] == ["UP-A", "UP-B"], ids
            sched_a = ranked[0].context["scheduling"]
            assert sched_a["effective_priority"] == 10
            assert sched_a["priority_inherited_from"] == "GATE-ANCHOR"
            assert sched_a["blocks_gate"] is True
            assert sched_a["reason"] == "gate_upstream"
        else:
            assert ids[:2] == ["UP-B", "UP-A"], ids  # same effective_priority=10 -> tie-break by own priority 45 < 50

        orch = compute_goal_orchestration(db, reg, board.list_tasks("demo"), now=now)
        goal = orch["goals"][0]
        par = goal["parallelizable_tasks"]
        assert [p["task_id"] for p in par[:2]] == ["UP-B", "UP-A"]
        assert par[0]["effective_priority"] == 10
        assert par[0]["priority_inherited_from"] == "GATE-ANCHOR"
        assert par[0]["blocks_gate"] is True
