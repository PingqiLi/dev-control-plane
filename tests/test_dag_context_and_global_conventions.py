"""Tests for DAG upstream/downstream contracts, global conventions, and refreshed DCP guidance copy."""

from __future__ import annotations

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB, TaskSpec, ValidationError
from dcp.core.tasks.author_packet import read_author_packet
from dcp.server import ControlPlaneApp
from dcp.server.ui.prompt_templates import build_goal_prompt, build_worker_prompt


def _make_app(tmp_path, config=None):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=config or {},
        )
    )
    return app


def test_task_context_exposes_dag_upstream_downstream_contracts_and_global_conventions(tmp_path):
    cfg = {
        "tasks": {
            "path_mode": "adaptive",
            "parallel_paths": True,
            "global_conventions": [
                "All runtime changes must preserve fail-closed behavior when optional config env vars are absent.",
                "Producer and consumer contract changes must be verified end-to-end against real entrypoints.",
            ],
        }
    }
    app = _make_app(tmp_path, config=cfg)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "UP-1",
            "Define schema v2",
            priority=20,
            acceptance=("Export SchemaV2 with strict required fields",),
        ),
    )
    app.tasks.complete_task("demo", "UP-1", summary={"commit_sha": "a" * 40})
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "MID-2",
            "Implement runtime producer",
            priority=30,
            depends_on=("UP-1",),
            owned_paths=("src/producer.py",),
            acceptance=("Emit SchemaV2 payloads from runtime entrypoint",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "DOWN-3",
            "End-to-end delivery gate",
            priority=10,
            depends_on=("MID-2",),
            acceptance=("Verify real consumer ingests SchemaV2 end-to-end",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "DOWN-4",
            "Parallel consumer acceptance",
            priority=25,
            context={"dependency_links": [{"task_id": "MID-2", "kind": "acceptance", "gate_phase": "acceptance"}]},
            acceptance=("Reconcile consumer output with MID-2 payload",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "DOWN-5",
            "Optional follow-up",
            priority=5,
            context={"dependency_links": [{"task_id": "MID-2", "kind": "optional", "gate_phase": "none"}]},
            acceptance=("Should not appear in hard downstream dependents",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "DOWN-6",
            "Already finished dependent",
            priority=5,
            depends_on=("MID-2",),
            acceptance=("Already done",),
        ),
    )
    app.tasks.complete_task("demo", "DOWN-6", summary={"commit_sha": "b" * 40})

    client = _LocalAppClient(app)
    packet = read_author_packet(client.request, "demo", "MID-2")

    # Upstream includes acceptance_criteria alongside summary.
    assert "UP-1" in packet["upstream_dependencies"]
    assert packet["upstream_dependencies"]["UP-1"]["acceptance_criteria"] == [
        "Export SchemaV2 with strict required fields"
    ]
    assert packet["upstream_dependencies"]["UP-1"]["summary"]["commit_sha"] == "a" * 40

    # Downstream includes only open hard dependents (start + acceptance), ordered by priority.
    downs = packet["downstream_dependents"]
    assert [d["task_id"] for d in downs] == ["DOWN-3", "DOWN-4"]
    assert downs[0].get("link_kind", "start") == "start"
    assert downs[0]["acceptance_criteria"] == ["Verify real consumer ingests SchemaV2 end-to-end"]
    assert downs[1]["link_kind"] == "acceptance"

    # Global conventions appear in both task context and live guide.
    assert len(packet["global_conventions"]) == 2
    assert "fail-closed" in packet["global_conventions"][0]

    guide = client.request("GET", "/v1/projects/demo/guide")
    assert guide["global_conventions"] == packet["global_conventions"]
    assert "## Global Conventions" in guide["markdown"]
    assert "conflict_context" in guide["markdown"]
    assert "dcp task orchestrate" in guide["markdown"]

    # Refreshed guidance breaks the file-fence mindset without losing parallel invariants.
    assert "免声明" in packet["path_guidance"]
    assert "对端任务契约" in packet["path_guidance"]
    assert "普通文件可并行修改" in packet["path_guidance"]
    assert packet["paths"] == []
    assert "按任务声明范围预估" not in " ".join(packet["land_checklist"]["summary"])


def test_global_conventions_policy_validation(tmp_path):
    with pytest.raises(ValidationError, match="global_conventions"):
        _make_app(tmp_path, config={"tasks": {"global_conventions": ["ok", "   "]}})
    with pytest.raises(ValidationError, match="global_conventions"):
        _make_app(tmp_path, config={"tasks": {"global_conventions": [f"rule-{i}" for i in range(17)]}})
    with pytest.raises(ValidationError, match="global_conventions"):
        _make_app(tmp_path, config={"tasks": {"global_conventions": ["x" * 321]}})


def test_refreshed_prompts_and_ui_remove_stale_path_lock_wording(tmp_path):
    app = _make_app(tmp_path, config={"tasks": {"path_mode": "adaptive", "parallel_paths": True}})
    app.tasks.add_task("demo", TaskSpec("T-1", "Task 1", owned_paths=("src/a.py",)))

    caps = {"mode": "adaptive", "automatic_delivery": True, "parallel_paths": True}
    worker_p = build_worker_prompt("demo", path_capabilities=caps)
    goal_p = build_goal_prompt("demo", anchor_task_ids=("T-1",), path_capabilities=caps)
    for text in (worker_p, goal_p):
        assert "conflict_context" in text and "delivery_conflict" in text
        assert "Gate 上游" in text
        assert "等锁或等待超时" not in text
    assert "挂起并释放已持有的租约" not in worker_p
    assert "global_conventions" in worker_p and "downstream_dependents" in worker_p

    board_html = app.dispatch("GET", "/ui/projects/demo", query={"view": "infra"}).raw_bytes.decode()
    assert "挂起并释放路径锁" not in board_html
    assert "参考入口路径（可选" in board_html


def test_adaptive_parallel_guide_omits_paths_placeholder_and_ui_splits_authorized_vs_legacy_paths(tmp_path):
    cfg = {
        "tasks": {
            "path_mode": "adaptive",
            "parallel_paths": True,
            "adaptive_paths": ["src", "tests"],
        },
        "protected_paths": ["alembic/versions"],
        "review": {
            "pre_land": {
                "mode": "shadow",
                "exempt_labels": ["review:exempt"],
            }
        },
    }
    app = _make_app(tmp_path, config=cfg)
    guide = app.dispatch("GET", "/v1/projects/demo/guide").body
    assert "--paths" not in guide["commands"]["add"]
    assert "--paths" not in guide["commands"]["update"]
    assert '--paths "<path>"' not in guide["markdown"]

    # Non-parallel project retains explicit --paths placeholder in standard commands.
    strict_app = _make_app(tmp_path / "strict", config={"tasks": {"path_mode": "strict"}})
    strict_guide = strict_app.dispatch("GET", "/v1/projects/demo/guide").body
    assert "--paths <path>" in strict_guide["commands"]["add"]
    assert "--paths <path>" in strict_guide["commands"]["update"]

    # Detail view separates authorized paths from folded legacy/ordinary paths.
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "T-MIX",
            "Mixed paths",
            owned_paths=("src/ordinary.py", "tests/unit/test_a.py", "scripts/deploy.py", "tests/conftest.py"),
        ),
    )
    app.tasks.add_task("demo", TaskSpec("T-EMPTY", "No paths"))

    mix = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-MIX/detail").body
    assert "预计修改" not in mix["html"]
    assert "授权路径" in mix["html"]
    assert "scripts/deploy.py" in mix["html"] and "tests/conftest.py" in mix["html"]
    assert "detail-path-legacy" in mix["html"] and "历史参考 2 条" in mix["html"]
    assert mix["task"]["owned_paths"] == [
        "src/ordinary.py", "tests/unit/test_a.py", "scripts/deploy.py", "tests/conftest.py"
    ]

    empty = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-EMPTY/detail").body
    assert "预计修改" not in empty["html"]
    assert "授权路径" in empty["html"] and "普通代码免声明" in empty["html"]
    assert "detail-path-legacy" not in empty["html"]
