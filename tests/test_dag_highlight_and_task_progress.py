"""Tests for goal_catalog task-ratio progress display and DAG key-node highlighting."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_CSS, UI_JS, render_board_page, render_task_details_html


def _seed_project(
    tmp_path: Path,
    *,
    progress_mode: str | None = None,
) -> tuple[Path, ControlPlaneApp]:
    db_path = tmp_path / "state.sqlite3"
    db = StateDB(db_path)
    app = ControlPlaneApp(db)
    gc_cfg: dict[str, object] = {
        "inline": {"groups": []},
    }
    if progress_mode is not None:
        gc_cfg["progress_mode"] = progress_mode
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"goal_catalog": gc_cfg},
        )
    )
    return db_path, app


def _sample_goal_catalog() -> dict[str, object]:
    return {
        "version": "v1",
        "gate_label": "准入进度",
        "total_weight": 100,
        "earned_weight": 90,
        "remaining_weight": 10,
        "completion_pct": 90.0,
        "groups": [
            {
                "id": "g1",
                "code": "CORE",
                "name": "核心能力",
                "weight": 100,
                "earned": 90,
                "remaining_weight": 10,
                "completion_pct": 90.0,
                "nodes": [
                    {
                        "id": "n1",
                        "code": "CORE-01",
                        "outcome": "核心闭环",
                        "weight": 90,
                        "earned": 90,
                        "remaining_weight": 0,
                        "accepted": True,
                        "tasks": ["T-1"],
                    },
                    {
                        "id": "n2",
                        "code": "CORE-02",
                        "outcome": "终局验收",
                        "weight": 10,
                        "earned": 0,
                        "remaining_weight": 10,
                        "accepted": False,
                        "tasks": ["T-4"],
                    },
                ],
            }
        ],
        "hard_gates": {
            "all_passed": False,
            "items": [
                {"id": "n2", "code": "CORE-02", "kind": "node", "passed": False, "earned": 0, "weight": 10}
            ],
        },
    }


def _sample_tasks() -> list[dict[str, object]]:
    return [
        {"task_id": "T-1", "title": "已完成基础任务", "state": "done", "priority": 10, "depends_on": [], "context": {"labels": []}},
        {"task_id": "T-2", "title": "正在执行任务", "state": "claimed", "priority": 20, "depends_on": ["T-1"], "owner_thread": "worker-a", "context": {"labels": []}},
        {"task_id": "T-3", "title": "待开发任务", "state": "ready", "priority": 30, "depends_on": ["T-1"], "context": {"labels": ["dag:highlight"]}},
        {"task_id": "T-4", "title": "终局里程碑验收", "state": "pending", "priority": 40, "depends_on": ["T-2", "T-3"], "context": {"labels": ["dag:highlight:Release"]}},
        {"task_id": "T-5", "title": "已取消任务", "state": "cancelled", "priority": 90, "depends_on": [], "context": {"labels": []}},
    ]


def test_goal_catalog_progress_mode_tasks_renders_task_item_ratio() -> None:
    tasks = _sample_tasks()
    project_dict = {
        "project_id": "demo",
        "provider": "local",
        "repository_slug": "org/demo",
        "config": {"goal_catalog": {"progress_mode": "tasks"}},
    }
    progress = {
        "total": 4,
        "done": 1,
        "completion_pct": 25.0,
        "counts": {"done": 1, "claimed": 1, "ready": 1, "pending": 1},
        "goal_catalog": _sample_goal_catalog(),
    }

    html_tasks_mode = render_board_page(
        projects=[project_dict],
        active_project=project_dict,
        tasks=tasks,
        progress=progress,
        ready_next_ids={"T-3"},
        operations=[],
        health={"status": "ok"},
    )
    assert "25.0%" in html_tasks_mode
    assert '<span class="pct-frac">已完成 1 / 4 项</span>' in html_tasks_mode
    assert "已完成 1/4 项" in html_tasks_mode
    assert '<span class="pct-frac">已验收 90 / 100 分</span>' not in html_tasks_mode
    # Hard gate & scorecard remain intact
    assert "未达生产准入门槛" in html_tasks_mode
    assert "能力分组" in html_tasks_mode

    # Default weight mode preserves legacy score display
    project_weight = {
        "project_id": "demo",
        "provider": "local",
        "repository_slug": "org/demo",
        "config": {"goal_catalog": {}},
    }
    html_weight_mode = render_board_page(
        projects=[project_weight],
        active_project=project_weight,
        tasks=tasks,
        progress=progress,
        ready_next_ids={"T-3"},
        operations=[],
        health={"status": "ok"},
    )
    assert "90.0%" in html_weight_mode
    assert "已验收 90 / 100 分" in html_weight_mode


def test_dag_highlight_data_attrs_and_assets() -> None:
    tasks = _sample_tasks()
    project_dict = {
        "project_id": "demo",
        "provider": "local",
        "repository_slug": "org/demo",
        "config": {},
    }
    html = render_board_page(
        projects=[project_dict],
        active_project=project_dict,
        tasks=tasks,
        progress={"total": 4, "done": 1, "completion_pct": 25.0, "counts": {"done": 1, "claimed": 1, "ready": 1, "pending": 1}},
        ready_next_ids={"T-3"},
        operations=[],
        health={"status": "ok"},
    )
    assert 'data-task-id="T-3"' in html
    assert 'data-dag-highlight="1" data-dag-highlight-label=""' in html
    assert 'data-dag-highlight="1" data-dag-highlight-label="Release"' in html
    assert 'chip-highlight' in html
    assert "★ 关键节点" in html
    assert "★ Release" in html

    # Static assets contain highlight rendering hooks and pass Node syntax check
    assert "dag-node-hl-halo" in UI_JS
    assert "dag-hl-ribbon-bg" in UI_JS
    assert "dag-btn-next-highlight" in UI_JS
    assert "dag-mm-hl-ring" in UI_JS
    assert ".dag-node-hl-halo" in UI_CSS
    assert ".dag-hl-ribbon-bg" in UI_CSS

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run([node_bin, "--check"], input=UI_JS, text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr


def test_cli_task_highlight_and_project_goal_progress_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path, _ = _seed_project(tmp_path)

    # 1. project update --goal-progress-mode tasks
    rc = cli_main(["--db", str(db_path), "project", "update", "--project", "demo", "--goal-progress-mode", "tasks"])
    assert rc == 0
    proj_out = json.loads(capsys.readouterr().out)
    assert proj_out["config"]["goal_catalog"]["progress_mode"] == "tasks"

    # 2. task add --highlight (bare)
    rc = cli_main([
        "--db", str(db_path),
        "task", "add",
        "--project", "demo",
        "--title", "Bare Highlight Task",
        "--label", "domain:core",
        "--highlight",
    ])
    assert rc == 0
    t1 = json.loads(capsys.readouterr().out)["task"]
    assert "dag:highlight" in t1["context"]["labels"]
    assert "domain:core" in t1["context"]["labels"]

    # 3. task add --highlight <label>
    rc = cli_main([
        "--db", str(db_path),
        "task", "add",
        "--project", "demo",
        "--title", "Labeled Highlight Task",
        "--label", "domain:core",
        "--highlight", "Milestone-A",
    ])
    assert rc == 0
    t2 = json.loads(capsys.readouterr().out)["task"]
    assert "dag:highlight:Milestone-A" in t2["context"]["labels"]
    assert "domain:core" in t2["context"]["labels"]

    # 4. task update --highlight replaces prior dag:highlight* incrementally without wiping other labels
    rc = cli_main([
        "--db", str(db_path),
        "task", "update",
        "--project", "demo",
        "--id", t2["task_id"],
        "--highlight", "Final-Gate",
        "--reason", "rename highlight badge",
    ])
    assert rc == 0
    upd = json.loads(capsys.readouterr().out)["task"]
    assert "dag:highlight:Final-Gate" in upd["context"]["labels"]
    assert "dag:highlight:Milestone-A" not in upd["context"]["labels"]
    assert "domain:core" in upd["context"]["labels"]

    # 5. task update --unhighlight removes highlight while keeping other labels
    rc = cli_main([
        "--db", str(db_path),
        "task", "update",
        "--project", "demo",
        "--id", t2["task_id"],
        "--unhighlight",
        "--reason", "clear highlight",
    ])
    assert rc == 0
    upd2 = json.loads(capsys.readouterr().out)["task"]
    assert not any(lbl.startswith("dag:highlight") for lbl in upd2["context"]["labels"])
    assert "domain:core" in upd2["context"]["labels"]

    # 6. mutually exclusive flags rejected
    rc_bad = cli_main([
        "--db", str(db_path),
        "task", "update",
        "--project", "demo",
        "--id", t2["task_id"],
        "--highlight",
        "--unhighlight",
    ])
    assert rc_bad != 0


def test_task_detail_description_renders_safe_markdown_with_copy_button() -> None:
    md_src = (
        "## 目标\n"
        "作为 `OPS-108` 的直接上游依赖，确保 **零漂移** 与 [规范](https://example.com/spec)。\n\n"
        "## 硬纪律\n"
        "- 全程严禁触碰 `Final` 窗\n"
        "- [x] 已完成基线检查\n"
        "- <script>alert(1)</script> 和 [bad](javascript:alert(1))\n\n"
        "```python\n"
        "print('ok')\n"
        "```\n"
    )
    html = render_task_details_html(
        {
            "task_id": "T-1",
            "title": "Demo Task",
            "state": "pending",
            "priority": 20,
            "depends_on": [],
            "context": {"labels": []},
        },
        active_pid="demo",
        task_state_map={"T-1": "pending"},
        description_info={"status": "ok", "text": md_src, "cas_sha256": "abc"},
    )
    # Heading, inline code, bold, safe link, list, checklist, and code block are rendered as HTML
    assert '<div class="detail-block-head"><h4>需求说明</h4>' in html
    assert "js-copy-markdown" in html
    assert '<div class="detail-markdown md-body">' in html
    assert '<div class="md-h md-h2"' in html
    assert "<code>OPS-108</code>" in html
    assert "<strong>零漂移</strong>" in html
    assert 'href="https://example.com/spec"' in html
    assert '<ul class="md-list md-checklist">' in html
    assert '<pre class="md-code-block"><code class="lang-python">' in html
    # XSS payloads are strictly escaped
    assert "<script>" not in html
    assert "javascript:alert" not in html or 'href="javascript:' not in html
    # Raw Markdown preserved in hidden textarea for copy button
    assert '<textarea class="detail-md-source hidden"' in html
    assert "## 目标" in html
    assert "js-copy-markdown" in UI_JS
    assert ".detail-markdown" in UI_CSS

