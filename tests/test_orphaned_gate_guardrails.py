"""Tests for 3-layer project-agnostic orphaned gate task guardrails (PIPE-133)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


from dcp.cli.main import _build_task_update_payload, build_parser
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.pipeline.patrol import board_health
from dcp.server.app import ControlPlaneApp


def _inline_catalog(*bound_task_ids: str) -> dict[str, Any]:
    return {
        "version": "v1",
        "gate_label": "准入进度",
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "核心门禁",
                "nodes": [
                    {
                        "id": "CORE-01",
                        "code": "CORE-01",
                        "kind": "result",
                        "weight": 10,
                        "earned": 0,
                        "tasks": list(bound_task_ids),
                        "outcome": "核心门禁验收项",
                    }
                ],
            }
        ],
    }


def _make_app(
    tmp_path: Path,
    *,
    bound_tasks: tuple[str, ...] = ("T-ROOT",),
    gate_scope_labels: list[str] | None = None,
    patrol_cfg: dict[str, Any] | None = None,
    with_catalog: bool = True,
) -> ControlPlaneApp:
    db = StateDB(tmp_path / "orphan_gate.sqlite3")
    app = ControlPlaneApp(db)
    cfg: dict[str, Any] = {}
    if with_catalog:
        gc: dict[str, Any] = {"inline": _inline_catalog(*bound_tasks)}
        if gate_scope_labels is not None:
            gc["gate_scope_labels"] = gate_scope_labels
        cfg["goal_catalog"] = gc
    if patrol_cfg is not None:
        cfg["patrol"] = patrol_cfg
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )
    return app


def _post(app: ControlPlaneApp, path: str, body: dict[str, Any]) -> Any:
    return app.dispatch("POST", path, raw_body=json.dumps(body).encode("utf-8"))


def _patch(app: ControlPlaneApp, path: str, body: dict[str, Any]) -> Any:
    return app.dispatch("PATCH", path, raw_body=json.dumps(body).encode("utf-8"))


# ---------------------------------------------------------------------------
# Layer 1: dcp task update --depends-on orphan-gate guard
# ---------------------------------------------------------------------------


def test_depends_on_removal_blocks_orphaning_active_gate_task_and_allows_override_or_retrack(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path, bound_tasks=("T-ROOT",))
    # Topology: T-LEAF (scope:gate) <- T-OLD (scope:gate) <- T-MID <- T-ROOT (bound in catalog)
    app.tasks.add_task("demo", TaskSpec("T-LEAF", "Leaf gate prereq", labels=("scope:gate",)))
    app.tasks.add_task(
        "demo",
        TaskSpec("T-OLD", "Old gate prereq", depends_on=("T-LEAF",), labels=("scope:gate",)),
    )
    app.tasks.add_task("demo", TaskSpec("T-NEW", "Replacement gate prereq", labels=("scope:gate",)))
    app.tasks.add_task("demo", TaskSpec("T-MID", "Middle gate task", depends_on=("T-OLD",), labels=("roadmap",)))
    app.tasks.add_task("demo", TaskSpec("T-ROOT", "Catalog bound root", depends_on=("T-MID",)))

    # Replacing T-OLD with T-NEW on T-MID without re-tracking T-OLD / T-LEAF must fail 409!
    resp = _patch(app, "/v1/projects/demo/tasks/T-MID", {"depends_on": ["T-NEW"], "reason": "swap prereq"})
    assert resp.status == 409, resp.body
    msg = str(resp.body.get("message") or resp.body)
    assert "T-OLD" in msg and "T-LEAF" in msg and "--allow-orphan-gate" in msg

    # Explicit escape hatch allow_orphan_gate=True succeeds when intentionally detaching mid-migration.
    override = _patch(
        app,
        "/v1/projects/demo/tasks/T-MID",
        {"depends_on": ["T-NEW"], "allow_orphan_gate": True, "reason": "explicit detach"},
    )
    assert override.status == 200, override.body
    assert app.tasks.get("demo", "T-MID").depends_on == ("T-NEW",)

    # Re-attach T-OLD, then re-track T-OLD & T-LEAF to post-gate first -> detaching succeeds without override!
    assert _patch(app, "/v1/projects/demo/tasks/T-MID", {"depends_on": ["T-OLD", "T-NEW"]}).status == 200
    assert _patch(app, "/v1/projects/demo/tasks/T-OLD", {"track": "post-gate"}).status == 200
    assert _patch(app, "/v1/projects/demo/tasks/T-LEAF", {"track": "roadmap"}).status == 200
    clean = _patch(app, "/v1/projects/demo/tasks/T-MID", {"depends_on": ["T-NEW"]})
    assert clean.status == 200, clean.body


def test_depends_on_removal_allows_non_gate_task_and_cli_allow_orphan_gate_flag(tmp_path: Path) -> None:
    app = _make_app(tmp_path, bound_tasks=("T-ROOT",))
    app.tasks.add_task("demo", TaskSpec("T-BUG", "Normal bug prereq", labels=("bug",)))
    app.tasks.add_task("demo", TaskSpec("T-ROOT", "Catalog bound root", depends_on=("T-BUG",)))

    resp = _patch(app, "/v1/projects/demo/tasks/T-ROOT", {"depends_on": []})
    assert resp.status == 200, resp.body

    parser = build_parser()
    args = parser.parse_args(
        ["task", "update", "--project", "demo", "--id", "T-ROOT", "--clear-depends-on", "--allow-orphan-gate"]
    )
    payload = _build_task_update_payload(args)
    assert payload["depends_on"] == []
    assert payload["allow_orphan_gate"] is True


# ---------------------------------------------------------------------------
# Layer 2: dcp task claim orphan-gate guard (zero add->bind->claim deadlock)
# ---------------------------------------------------------------------------


def test_claim_blocks_orphaned_gate_task_until_bound_or_retracked(tmp_path: Path) -> None:
    app = _make_app(tmp_path, bound_tasks=("T-ROOT",), gate_scope_labels=["scope:custom-gate"])
    app.tasks.add_task("demo", TaskSpec("T-ROOT", "Bound root"))

    # 1. Creating a gate task before binding MUST still succeed (no chicken-and-egg deadlock).
    added = _post(
        app,
        "/v1/projects/demo/tasks",
        {"task_id": "T-GATE", "title": "New gate blocker", "track": "gate"},
    )
    assert added.status == 201, added.body
    assert added.body["warnings"]

    # 2. Claiming while still unbound MUST fail 409!
    blocked = _post(
        app,
        "/v1/projects/demo/tasks/T-GATE/claim",
        {"owner_thread": "agent-1", "harness": "codex"},
    )
    assert blocked.status == 409, blocked.body
    assert "orphaned gate task" in str(blocked.body.get("message") or blocked.body)

    # 3. Binding T-GATE into T-ROOT.depends_on immediately unblocks claim (live graph check).
    assert _patch(app, "/v1/projects/demo/tasks/T-ROOT", {"depends_on": ["T-GATE"]}).status == 200
    claimed = _post(
        app,
        "/v1/projects/demo/tasks/T-GATE/claim",
        {"owner_thread": "agent-1", "harness": "codex"},
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["task"]["state"] == "claimed"

    # 4. If detached with allow_orphan_gate=True while claimed:
    #    same owner can still heartbeat, while a different owner trying to claim/takeover is rejected 409.
    assert (
        _patch(app, "/v1/projects/demo/tasks/T-ROOT", {"depends_on": [], "allow_orphan_gate": True}).status
        == 200
    )
    claim_token = claimed.body["task"]["claim_token"]
    hb = _post(app, "/v1/projects/demo/tasks/T-GATE/heartbeat", {"claim_token": claim_token})
    assert hb.status == 200, hb.body
    takeover = _post(
        app,
        "/v1/projects/demo/tasks/T-GATE/claim",
        {"owner_thread": "agent-2", "harness": "codex"},
    )
    assert takeover.status == 409, takeover.body
    assert "orphaned gate task" in str(takeover.body.get("message") or takeover.body)

    # 5. Re-tracking an unbound gate task to roadmap allows fresh claim immediately.
    app.tasks.add_task("demo", TaskSpec("T-GATE-2", "Unbound gate 2", labels=("scope:custom-gate",)))
    assert _post(app, "/v1/projects/demo/tasks/T-GATE-2/claim", {"owner_thread": "agent-2", "harness": "codex"}).status == 409
    assert _patch(app, "/v1/projects/demo/tasks/T-GATE-2", {"track": "roadmap"}).status == 200
    assert _post(app, "/v1/projects/demo/tasks/T-GATE-2/claim", {"owner_thread": "agent-2", "harness": "codex"}).status == 200


# ---------------------------------------------------------------------------
# Layer 3: Flow Patrol orphaned_gate_task detector
# ---------------------------------------------------------------------------


def test_patrol_detects_orphaned_gate_and_clears_on_resolution(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        bound_tasks=("T-ROOT",),
        patrol_cfg={"enabled": True},
    )
    app.tasks.add_task("demo", TaskSpec("T-ROOT", "Bound root", depends_on=("T-ORPH",)))
    app.tasks.add_task("demo", TaskSpec("T-ORPH", "Claimed gate task", labels=("scope:gate",)))
    app.tasks.claim_task("demo", "T-ORPH", owner_thread="agent-1", harness="codex")
    # Detach via explicit override so T-ORPH becomes an active claimed orphaned gate task.
    assert (
        _patch(app, "/v1/projects/demo/tasks/T-ROOT", {"depends_on": [], "allow_orphan_gate": True}).status
        == 200
    )

    spec = app.projects.get("demo").spec
    orphan, = board_health(app.db, spec)["findings"]
    assert orphan["kind"] == "dependency_or_uncertain_block"
    assert orphan["affected_task_ids"] == ["T-ORPH"]
    assert _patch(app, "/v1/projects/demo/tasks/T-ORPH", {"track": "post-gate"}).status == 200
    assert board_health(app.db, spec)["findings"] == []


def test_skips_orphaned_gate_without_catalog(tmp_path):
    app = _make_app(tmp_path, with_catalog=False, patrol_cfg={"enabled": True})
    app.tasks.add_task("demo", TaskSpec("T-1", "Task", labels=("scope:gate",)))
    assert board_health(app.db, app.projects.get("demo").spec)["findings"] == []


def test_critical_path_counts_unique_affected_catalog_goals(tmp_path):
    app = _make_app(tmp_path, bound_tasks=("left", "right"), patrol_cfg={"enabled": True})
    for tid, deps in [("root", ()), ("mid", ("root",)), ("left", ("mid",)), ("right", ("mid",))]:
        app.tasks.add_task("demo", TaskSpec(tid, tid, depends_on=deps))
    app.tasks.block_task("demo", "root", reason="external")
    critical, = board_health(app.db, app.projects.get("demo").spec)["findings"]
    assert critical["downstream_blocked_count"] == 3
    assert critical["affected_goal_count"] == 1
