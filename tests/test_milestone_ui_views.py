"""Tests for UI-22: Declarative Milestone Progress Panel & 3-way Board Grouping Views
(`按状态` / `按依赖 / 里程碑` / `按领域`), dependency chips, legacy `goal_catalog` compatibility,
strict CSP compliance, and `node --check` validation.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.pipeline.milestone_views import compute_milestone_views
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_CSS, UI_JS, render_board_page


def _html(resp: Any) -> str:
    assert resp.status == 200
    assert resp.raw_bytes is not None
    return resp.raw_bytes.decode("utf-8")


def _assert_strict_csp(html_doc: str) -> None:
    assert 'style="' not in html_doc
    assert "onclick=" not in html_doc
    scripts = re.findall(r"<script\b[^>]*>", html_doc, re.IGNORECASE)
    assert len(scripts) == 2
    assert re.fullmatch(r'<script src="/ui/assets/theme\.js\?v=[0-9a-f]{16}">', scripts[0])
    assert re.fullmatch(r'<script src="/ui/assets/app\.js\?v=[0-9a-f]{16}" defer>', scripts[1])


def _make_app(tmp_path: Path, spec: ProjectSpec) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    app.projects.register(spec)
    return app


def _make_spec(
    pid: str = "demo",
    *,
    milestone_views: list[dict[str, Any]] | None = None,
    prefix_rules: list[dict[str, str]] | None = None,
) -> ProjectSpec:
    cfg: dict[str, Any] = {
        "delivery_mode": "local_main",
        "github_sync": {"enabled": False, "auto_close_on_complete": False},
    }
    if milestone_views is not None:
        cfg["milestone_views"] = milestone_views
    if prefix_rules is not None:
        cfg["task_display_prefixes"] = prefix_rules
    return ProjectSpec(
        project_id=pid,
        provider="local",
        host="local",
        repository_id=f"local:{pid}",
        repository_slug=f"local/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def _seed_milestone_dag(app: ControlPlaneApp, pid: str = "demo") -> None:
    """Seed a rich DAG covering done, awaiting_acceptance, claimed, ready, pending (depth 1 & 2),
    blocked, escalated, anchor, and outside tasks across multiple domains."""
    # Done root task (depth 3 from anchor)
    app.tasks.add_task(pid, TaskSpec(task_id="CORE-1", title="Schema foundation", priority=10))
    app.tasks.complete_task(pid, "CORE-1")

    # Ready frontier task (depends on done CORE-1 -> ready)
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="CORE-2", title="DAG projection engine", priority=20, depends_on=("CORE-1",)),
    )

    # Claimed frontier task
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="UI-3", title="Milestone progress bar", priority=25, depends_on=("CORE-1",)),
    )
    app.tasks.claim_task(pid, "UI-3", owner_thread="worker-1", harness="codex")

    # Awaiting acceptance task
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="PIPE-4", title="Artifact collector", priority=30, depends_on=("CORE-1",)),
    )
    app.tasks.mark_awaiting_acceptance(pid, "PIPE-4")

    # Blocked task in closure
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="OPS-5", title="Provision staging runner", priority=35, depends_on=("CORE-1",)),
    )
    app.tasks.block_task(pid, "OPS-5", reason="Waiting for runner credentials")

    # Escalated task in closure
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="CORE-6", title="Approve retry policy", priority=15, depends_on=("CORE-1",)),
    )
    app.tasks.escalate_task(pid, "CORE-6", reason="Need operator decision on retry budget")

    # Pending task at depth 2 (upstream of CORE-8, depends on CORE-2)
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="CORE-7", title="Mid-tier aggregator", priority=15, depends_on=("CORE-2",)),
    )

    # Pending task at depth 1 (direct upstream of anchor REL-9, depends on CORE-7 & UI-3 & PIPE-4 & OPS-5 & CORE-6)
    app.tasks.add_task(
        pid,
        TaskSpec(
            task_id="CORE-8",
            title="Release candidate wiring",
            priority=40,
            depends_on=("CORE-7", "UI-3", "PIPE-4", "OPS-5", "CORE-6"),
        ),
    )

    # Anchor task (depth 0)
    app.tasks.add_task(
        pid,
        TaskSpec(task_id="REL-9", title="Go-Live Release Signoff", priority=10, depends_on=("CORE-8",)),
    )

    # Outside tasks (not reachable from REL-9)
    app.tasks.add_task(
        pid,
        TaskSpec(
            task_id="OPS-10",
            title="Post-launch telemetry dashboard",
            priority=70,
            labels=("phase:v2",),
        ),
    )
    app.tasks.add_task(
        pid,
        TaskSpec(
            task_id="T-11",
            title="Misc cleanup task without domain prefix",
            priority=80,
            labels=("phase:v2",),
        ),
    )
    app.tasks.complete_task(pid, "T-11")


def test_milestone_progress_panel_rendering_and_view_switcher_http(tmp_path: Path) -> None:
    spec = _make_spec(
        "demo",
        milestone_views=[
            {
                "id": "go-live",
                "name": "Go-Live 闭环",
                "description": "主干上线闭环 <script>alert(1)</script>",
                "anchor_tasks": ["REL-9"],
                "default": True,
            },
            {
                "id": "v2-evolution",
                "name": "V2 演进",
                "include_labels": ["phase:v2"],
            },
        ],
    )
    app = _make_app(tmp_path, spec)
    _seed_milestone_dag(app, "demo")

    # Default view (Go-Live 闭环)
    html = _html(app.dispatch("GET", "/ui/projects/demo"))
    _assert_strict_csp(html)

    # Panel title, XSS-escaped description, metric, and 5-segment progress bar
    assert "progress-panel-milestone" in html
    assert 'data-has-milestone-panel="1"' in html
    assert 'data-group-by="status"' in html
    assert "Go-Live 闭环" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)</script>" not in html
    # Closure has 9 tasks: CORE-1 (done), CORE-2 (ready), UI-3 (claimed), PIPE-4 (awaiting),
    # OPS-5 (blocked), CORE-6 (escalated), CORE-7 (pending), CORE-8 (pending), REL-9 (pending).
    assert "11.1%" in html
    assert "已完成 1 / 9 项" in html
    for seg_cls in ("seg-done", "seg-awaiting", "seg-active", "seg-ready", "seg-escalated"):
        assert f'class="seg {seg_cls}" data-pct="' in html

    # Anchor chip (clickable .js-jump-task) + concise Chinese status line + direct link
    assert "锚点:" in html
    assert 'class="milestone-anchor-chip js-jump-task" data-jump-task-id="REL-9"' in html
    assert "当前可推进 2 项" in html
    assert "待验收 1 项" in html
    assert "阻塞/决策 2 项" in html
    assert "闭环外演进 1 项" in html
    assert "按依赖视角查看「Go-Live 闭环」 ›" in html
    assert 'class="btn btn-ghost btn-xs js-open-milestone-modal" data-project="demo" data-milestone-id="go-live"' in html
    assert "group_by=milestone" in html

    # View switcher pills present because len(views) == 2
    assert 'class="milestone-view-tabs"' in html
    assert 'data-milestone-id="go-live"' in html
    assert 'data-milestone-id="v2-evolution"' in html

    # Sidebar progress synced to active milestone view
    assert "已完成 1/9 项" in html

    # Switch to second milestone view via ?milestone=v2-evolution
    html_v2 = _html(app.dispatch("GET", "/ui/projects/demo", query={"milestone": "v2-evolution"}))
    _assert_strict_csp(html_v2)
    assert "50.0%" in html_v2
    assert "已完成 1 / 2 项" in html_v2
    assert 'data-milestone-id="v2-evolution" aria-current="true"' in html_v2
    assert 'data-project="demo" data-milestone-id="v2-evolution"' in html_v2
    assert "按依赖视角查看「V2 演进」 ›" in html_v2

    # Category progress cards & board links clarify full-project scope and preserve ?milestone=v2-evolution
    assert "全项目按类别分布" in html_v2
    assert 'href="/ui/projects/demo?view=scorecard&amp;category=CORE&amp;milestone=v2-evolution#category-progress"' in html_v2
    assert 'href="/ui/projects/demo?view=tasks&amp;group_by=domain&amp;milestone=v2-evolution"' in html_v2

    # Category detail drill-down preserves ?milestone=v2-evolution on back link and board link
    html_cat = _html(
        app.dispatch("GET", "/ui/projects/demo", query={"view": "scorecard", "category": "CORE", "milestone": "v2-evolution"})
    )
    _assert_strict_csp(html_cat)
    assert 'data-milestone-id="v2-evolution" aria-current="true"' in html_cat
    assert 'href="/ui/projects/demo?view=scorecard&amp;milestone=v2-evolution#category-progress"' in html_cat
    assert 'href="/ui/projects/demo?view=tasks&amp;group_by=domain&amp;milestone=v2-evolution#domain-group-CORE"' in html_cat
    assert 'href="/ui/projects/demo?view=tasks&amp;task=CORE-1&amp;milestone=v2-evolution"' in html_cat

    # Unknown ?milestone= falls back cleanly to default view
    html_bad = _html(app.dispatch("GET", "/ui/projects/demo", query={"milestone": "does-not-exist"}))
    assert "已完成 1 / 9 项" in html_bad


def test_group_by_milestone_with_views_layers_sorting_and_dep_chips(tmp_path: Path) -> None:
    spec = _make_spec(
        "demo",
        milestone_views=[
            {
                "id": "go-live",
                "name": "Go-Live 闭环",
                "anchor_tasks": ["REL-9"],
                "default": True,
            }
        ],
    )
    app = _make_app(tmp_path, spec)
    _seed_milestone_dag(app, "demo")

    html = _html(app.dispatch("GET", "/ui/projects/demo", query={"group_by": "milestone"}))
    _assert_strict_csp(html)

    assert 'data-group-by="milestone"' in html
    assert 'data-group-by-option="milestone" aria-current="page"' in html

    # Verify all 6 section titles appear in exact order
    expected_sections = [
        'data-group="milestone_anchors"',
        'data-group="milestone_frontier"',
        'data-group="milestone_attention"',
        'data-group="milestone_waiting"',
        'data-group="milestone_outside"',
        'data-group="milestone_done"',
    ]
    positions = [html.index(tok) for tok in expected_sections]
    assert positions == sorted(positions)

    for label in (
        "里程碑锚点（终局任务）",
        "当前可立即推进（前沿）",
        "待验收 / 需关注",
        "等待前置依赖",
        "闭环外 / 后续演进",
        "已完成",
    ):
        assert label in html

    # Outside & done groups are collapsed by default so the screen stays focused
    assert 'data-group="milestone_outside" data-default-open="0">' in html
    assert 'data-group="milestone_done" data-default-open="0">' in html
    assert 'data-group="milestone_anchors" data-default-open="1" open>' in html
    assert 'data-group="milestone_frontier" data-default-open="1" open>' in html

    # Every non-cancelled task appears in EXACTLY ONE task-card (zero duplication, zero omission)
    card_ids = re.findall(r'<article class="task-card"[^>]*data-task-id="([^"]+)"', html)
    assert len(card_ids) == 11
    assert len(set(card_ids)) == 11

    # Waiting section sorts by topological depth asc (CORE-8 depth=1 BEFORE CORE-7 depth=2 even though CORE-7 has higher priority!)
    waiting_sec = html.split('data-group="milestone_waiting"', 1)[1].split('data-group="milestone_outside"', 1)[0]
    assert waiting_sec.index('data-task-id="CORE-8"') < waiting_sec.index('data-task-id="CORE-7"')

    # Dependency chips on cards:
    # - CORE-7 has unmet upstream CORE-2 (`依赖: CORE-2`) and blocks unfinished CORE-8 (`阻塞下游: CORE-8`)
    # - CORE-2 has NO unmet upstream (CORE-1 is done!) and blocks CORE-7 (`阻塞下游: CORE-7`)
    # - CORE-1 is done, so it does NOT show `阻塞下游:` chips!
    def _card_block(tid: str) -> str:
        marker = f'data-task-id="{tid}"'
        return html.split(marker, 1)[1].split("</article>", 1)[0]

    core7_card = _card_block("CORE-7")
    assert 'class="dep-chip dep-chip-up js-jump-task" data-jump-task-id="CORE-2"' in core7_card
    assert ">依赖: CORE-2</button>" in core7_card
    assert 'class="dep-chip dep-chip-down js-jump-task" data-jump-task-id="CORE-8"' in core7_card
    assert ">阻塞下游: CORE-8</button>" in core7_card

    core2_card = _card_block("CORE-2")
    assert "依赖: CORE-1" not in core2_card  # CORE-1 is already done
    assert ">阻塞下游: CORE-7</button>" in core2_card

    core1_card = _card_block("CORE-1")
    assert "阻塞下游:" not in core1_card  # Done task no longer blocks downstream


def test_group_by_milestone_pure_dependency_graph_without_milestone_views(tmp_path: Path) -> None:
    # No milestone_views configured — only depends_on edges among tasks
    spec = _make_spec("dep-only", milestone_views=None)
    app = _make_app(tmp_path, spec)

    app.tasks.add_task("dep-only", TaskSpec(task_id="CORE-1", title="Base done", priority=10))
    app.tasks.complete_task("dep-only", "CORE-1")
    app.tasks.add_task("dep-only", TaskSpec(task_id="CORE-2", title="Frontier work", priority=20, depends_on=("CORE-1",)))
    app.tasks.add_task("dep-only", TaskSpec(task_id="UI-3", title="Blocked review", priority=25, depends_on=("CORE-1",)))
    app.tasks.mark_awaiting_acceptance("dep-only", "UI-3")
    app.tasks.add_task("dep-only", TaskSpec(task_id="PIPE-4", title="Mid waiting", priority=30, depends_on=("CORE-2",)))
    app.tasks.add_task("dep-only", TaskSpec(task_id="REL-5", title="Final sink", priority=10, depends_on=("PIPE-4", "UI-3")))

    # Default status view STILL shows the `按依赖 / 里程碑` toggle because depends_on edges exist!
    html_status = _html(app.dispatch("GET", "/ui/projects/dep-only"))
    assert "按依赖 / 里程碑" in html_status
    assert "progress-panel-milestone" not in html_status

    # Pure dependency_graph milestone view
    html = _html(app.dispatch("GET", "/ui/projects/dep-only", query={"group_by": "milestone"}))
    _assert_strict_csp(html)

    for label in (
        "下游汇合点 / 终局任务",
        "当前可立即推进（无阻塞前沿）",
        "待验收 / 阻塞 / 决策",
        "等待前置依赖",
        "已完成",
    ):
        assert label in html

    # REL-5 is the sink; CORE-2 is frontier; UI-3 is attention; PIPE-4 is waiting; CORE-1 is done (collapsed)
    sinks_sec = html.split('data-group="milestone_sinks"', 1)[1].split("</details>", 1)[0]
    assert 'data-task-id="REL-5"' in sinks_sec
    assert ">依赖: PIPE-4</button>" in sinks_sec
    assert ">依赖: UI-3</button>" in sinks_sec
    assert 'data-group="milestone_done" data-default-open="0">' in html


def test_group_by_domain_grouping_sorting_counts_and_done_fold(tmp_path: Path) -> None:
    spec = _make_spec(
        "dom-proj",
        prefix_rules=[{"label": "area:infra", "prefix": "INFRA"}],
    )
    app = _make_app(tmp_path, spec)

    # CORE: 2 open, 1 done (total 3)
    app.tasks.add_task("dom-proj", TaskSpec(task_id="CORE-1", title="Core done", priority=10))
    app.tasks.complete_task("dom-proj", "CORE-1")
    app.tasks.add_task("dom-proj", TaskSpec(task_id="CORE-2", title="Core open 1", priority=20))
    app.tasks.add_task("dom-proj", TaskSpec(task_id="CORE-3", title="Core open 2", priority=30))

    # INFRA via label rule on generic local task: 1 open, 0 done
    app.tasks.add_task("dom-proj", TaskSpec(task_id="T-4", title="Infra setup", priority=25, labels=("area:infra",)))

    # UI: 0 open, 1 done (total 1 -> collapsed by default!)
    app.tasks.add_task("dom-proj", TaskSpec(task_id="UI-5", title="UI done", priority=20))
    app.tasks.complete_task("dom-proj", "UI-5")

    # Fallback "其他": 1 open, 0 done
    app.tasks.add_task("dom-proj", TaskSpec(task_id="T-6", title="Generic uncategorized", priority=50))

    # No deps & no milestone_views -> `按依赖 / 里程碑` tab hidden in status/domain bar
    html = _html(app.dispatch("GET", "/ui/projects/dom-proj", query={"group_by": "domain"}))
    _assert_strict_csp(html)

    assert 'data-group-by="domain"' in html
    assert "按依赖 / 里程碑" not in html
    assert "按状态" in html
    assert "按领域" in html

    # Sorting: unfinished desc -> CORE (2), then INFRA (1) before 其他 (1), then UI (0)
    idx_core = html.index('data-group="domain:CORE"')
    idx_infra = html.index('data-group="domain:INFRA"')
    idx_other = html.index('data-group="domain:其他"')
    idx_ui = html.index('data-group="domain:UI"')
    assert idx_core < idx_infra < idx_other < idx_ui

    # Per-domain header counts & collapsible done fold
    assert "已完成 1 / 3 · 未完成 2" in html
    assert "已完成 0 / 1 · 未完成 1" in html
    assert "已完成 1 / 1 · 未完成 0" in html
    assert '<details class="domain-done-fold"><summary class="domain-done-summary">已完成（1）</summary>' in html
    # All-done domain (UI) is collapsed by default
    assert 'data-group="domain:UI" data-default-open="0">' in html


def test_legacy_goal_catalog_untouched_and_supports_group_by_views() -> None:
    proj: dict[str, Any] = {
        "project_id": "legacy",
        "state": "active",
        "spec": {
            "repository_slug": "org/legacy",
            "adapter": "generic.v1",
            "config": {
                "milestone_views": [
                    {"id": "rel", "name": "Release Closure", "anchor_tasks": ["UI-2"], "default": True}
                ]
            },
        },
    }
    tasks: list[dict[str, Any]] = [
        {
            "task_id": "CORE-1",
            "title": "Core foundation",
            "state": "ready",
            "priority": 10,
            "depends_on": [],
            "owned_paths": [],
            "acceptance": [],
            "context": {},
            "created_at": 1000.0,
            "updated_at": 1500.0,
        },
        {
            "task_id": "UI-2",
            "title": "UI release",
            "state": "pending",
            "priority": 20,
            "depends_on": ["CORE-1"],
            "owned_paths": [],
            "acceptance": [],
            "context": {},
            "created_at": 1000.0,
            "updated_at": 1500.0,
        },
    ]
    goal_cat: dict[str, Any] = {
        "version": "v1",
        "gate_label": "准入进度",
        "earned_weight": 40,
        "total_weight": 100,
        "remaining_weight": 60,
        "completion_pct": 40.0,
        "hard_gates": {"all_passed": True, "items": [], "blocking": []},
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "核心能力",
                "weight": 100,
                "earned": 40,
                "remaining_weight": 60,
                "completion_pct": 40.0,
                "nodes": [],
            }
        ],
        "post_gate_gaps": [],
    }
    mv_data = compute_milestone_views(proj["spec"]["config"], tasks)

    html = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=tasks,
        progress={
            "total": 2,
            "done": 0,
            "completion_pct": 0.0,
            "counts": {"ready": 1, "pending": 1},
            "active_leases": [],
            "escalations": [],
            "goal_catalog": goal_cat,
            "alignment_drifts": [],
            "milestone_views": mv_data,
            "dependency_graph": mv_data["dependency_graph"],
        },
        ready_next_ids={"CORE-1"},
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        group_by="milestone",
        now=2000.0,
    )
    _assert_strict_csp(html)

    # Legacy goal_catalog scorecard panel is 100% preserved!
    assert "已验收 40 / 100 分" in html
    assert "能力分组" in html
    assert "progress-panel-milestone" not in html
    assert 'data-has-milestone-panel="1"' not in html

    # Yet task list CAN switch to milestone / domain views cleanly!
    assert 'data-group-by="milestone"' in html
    assert "里程碑锚点（终局任务）" in html
    assert "当前可立即推进（前沿）" in html
    assert ">依赖: CORE-1</button>" in html
    assert ">阻塞下游: UI-2</button>" in html


def test_assets_define_milestone_view_styles_and_valid_js() -> None:
    for css_tok in (
        ".milestone-view-tabs",
        ".milestone-pill",
        ".milestone-completed-group",
        ".milestone-completed-toggle",
        ".milestone-pill.is-completed",
        ".milestone-footer-row",
        ".milestone-anchor-chip",
        ".board-group-bar",
        ".group-by-switch",
        ".group-by-tab",
        ".task-dep-row",
        ".dep-chip-up",
        ".dep-chip-down",
        ".domain-done-fold",
        ".group-domain-meta",
    ):
        assert css_tok in UI_CSS
    assert "activeGroupBy" in UI_JS
    assert ".domain-done-fold" in UI_JS

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")
    js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "app.js"
    proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def test_completed_milestone_auto_advances_and_folds_into_details(tmp_path: Path) -> None:
    from dcp.server.ui.board import board_blocked_summary
    from dcp.server.ui.milestone_nav import is_milestone_view_completed, resolve_active_milestone_view

    # Strict completion boundary checks (never rely on rounded percentage)
    assert is_milestone_view_completed({"total": 0, "done": 0, "completion_pct": 0.0}) is False
    assert is_milestone_view_completed({"total": 1000, "done": 999, "completion_pct": 100.0}) is False
    assert (
        is_milestone_view_completed(
            {"total": 2, "done": 2, "completion_pct": 100.0, "missing_anchor_ids": ["MISSING-1"]}
        )
        is False
    )
    assert is_milestone_view_completed({"total": 2, "done": 2, "completion_pct": 100.0}) is True

    spec = _make_spec(
        "demo",
        milestone_views=[
            {"id": "phase-1", "name": "Phase 1 Foundation", "anchor_tasks": ["CORE-1"], "default": True},
            {"id": "phase-2", "name": "Phase 2 Delivery", "anchor_tasks": ["REL-3"]},
            {"id": "phase-3", "name": "Phase 3 Launch", "anchor_tasks": ["REL-4"]},
        ],
    )
    app = _make_app(tmp_path, spec)
    # Phase 1: 100% completed
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Foundation anchor", priority=10))
    app.tasks.complete_task("demo", "CORE-1")
    # Phase 2: 1/3 done (CORE-1 done -> CORE-2 blocked -> REL-3 pending)
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-2", title="Blocked prerequisite", priority=20, depends_on=("CORE-1",)))
    app.tasks.block_task("demo", "CORE-2", reason="Waiting on external env")
    app.tasks.add_task("demo", TaskSpec(task_id="REL-3", title="Delivery anchor", priority=25, depends_on=("CORE-2",)))
    # Phase 3: 1/4 done
    app.tasks.add_task("demo", TaskSpec(task_id="REL-4", title="Launch anchor", priority=30, depends_on=("REL-3",)))

    # 1. Default board auto-advances past completed phase-1 to phase-2 and folds phase-1 collapsed
    html = _html(app.dispatch("GET", "/ui/projects/demo"))
    _assert_strict_csp(html)
    assert "按依赖视角查看「Phase 2 Delivery」 ›" in html
    assert 'data-milestone-id="phase-2" aria-current="true"' in html
    assert 'data-milestone-id="phase-3" aria-current="false"' in html
    assert '<details class="milestone-completed-group" data-completed-count="1">' in html
    assert '<details class="milestone-completed-group has-active" data-completed-count="1" open>' not in html
    # Phase-1 lives inside the collapsed <details> after incomplete pills
    assert html.index('data-milestone-id="phase-2"') < html.index('class="milestone-completed-group"')
    assert html.index('class="milestone-completed-group"') < html.index('data-milestone-id="phase-1"')
    # Sidebar progress synced to auto-advanced phase-2 (1/3) rather than completed phase-1 (1/1)
    assert "Phase 2 Delivery：已完成 1/3 项" in html

    # 2. Group-by-milestone bar also auto-advances and folds completed phase-1
    html_ms = _html(app.dispatch("GET", "/ui/projects/demo", query={"group_by": "milestone"}))
    _assert_strict_csp(html_ms)
    assert '<div class="group-bar-milestones" aria-label="里程碑切换">' in html_ms
    assert html_ms.count('<details class="milestone-completed-group" data-completed-count="1">') == 2

    # 3. Explicit ?milestone=phase-1 opens the completed milestone directly and expands the <details>
    html_done = _html(app.dispatch("GET", "/ui/projects/demo", query={"milestone": "phase-1"}))
    _assert_strict_csp(html_done)
    assert "按依赖视角查看「Phase 1 Foundation」 ›" in html_done
    assert "100.0%" in html_done
    assert '<details class="milestone-completed-group has-active" data-completed-count="1" open>' in html_done
    assert 'class="milestone-pill is-completed is-active"' in html_done
    assert 'data-milestone-id="phase-1" aria-current="true" data-milestone-completed="1"' in html_done

    html_done_ms = _html(app.dispatch("GET", "/ui/projects/demo", query={"group_by": "milestone", "milestone": "phase-1"}))
    _assert_strict_csp(html_done_ms)
    assert html_done_ms.count('<details class="milestone-completed-group has-active" data-completed-count="1" open>') == 2

    # 4. Raw progress API keeps full milestone_views contract intact
    prog = app.dispatch("GET", "/v1/projects/demo/progress").body
    assert prog["milestone_views"]["default_view_id"] == "phase-1"
    assert [v["id"] for v in prog["milestone_views"]["views"]] == ["phase-1", "phase-2", "phase-3"]

    # 5. board_blocked_summary follows the auto-advanced active milestone instead of completed default
    tasks_dicts = [t.to_dict() for t in app.tasks.list_tasks("demo")]
    blocked = board_blocked_summary(tasks_dicts, None, prog["milestone_views"], ts_now=5000.0)
    assert [h["task_id"] for h in blocked["heads"]] == ["CORE-2"]

    # 6. When EVERY milestone is completed, fall back to configured default and render flat without empty fold
    app.tasks.complete_task("demo", "CORE-2")
    app.tasks.complete_task("demo", "REL-3")
    app.tasks.complete_task("demo", "REL-4")
    prog_all_done = app.dispatch("GET", "/v1/projects/demo/progress").body
    active_all_done, _ = resolve_active_milestone_view(prog_all_done["milestone_views"])
    assert active_all_done is not None and active_all_done["id"] == "phase-1"

    html_all_done = _html(app.dispatch("GET", "/ui/projects/demo"))
    _assert_strict_csp(html_all_done)
    assert "按依赖视角查看「Phase 1 Foundation」 ›" in html_all_done
    assert "milestone-completed-group" not in html_all_done
    assert 'data-milestone-id="phase-1" aria-current="true" data-milestone-completed="1"' in html_all_done
