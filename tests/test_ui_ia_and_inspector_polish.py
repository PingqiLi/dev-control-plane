"""Regression tests for Web UI IA, DAG docked tray, inspector hierarchy, non-scored progress mode, delivery, and compound views."""

from __future__ import annotations

from dcp.server.ui import UI_CSS, UI_JS, render_board_page, render_task_details_html
from dcp.server.ui.compound import render_compound_inner_html
from dcp.server.ui.delivery import render_delivery_panel
from dcp.server.ui.scorecard import is_scored_goal_catalog


def _sample_catalog() -> dict:
    return {
        "version": "1.0",
        "gate_label": "准入计分卡进度",
        "total_weight": 100,
        "earned_weight": 60,
        "remaining_weight": 40,
        "completion_pct": 60.0,
        "hard_gates": {
            "all_passed": False,
            "items": [
                {"id": "G1", "code": "G1", "kind": "group", "passed": True, "earned": 60, "weight": 60},
                {"id": "G2", "code": "G2", "kind": "group", "passed": False, "earned": 0, "weight": 40},
            ],
        },
        "groups": [
            {
                "id": "G1",
                "code": "G1",
                "name": "基础能力",
                "weight": 60,
                "earned": 60,
                "remaining_weight": 0,
                "completion_pct": 100.0,
                "nodes": [
                    {"id": "N-1", "code": "CORE-01", "kind": "deliverable", "weight": 60, "earned": 60, "remaining_weight": 0, "accepted": True, "outcome": "完成核心管线"},
                ],
            },
            {
                "id": "G2",
                "code": "G2",
                "name": "发布验收",
                "weight": 40,
                "earned": 0,
                "remaining_weight": 40,
                "completion_pct": 0.0,
                "nodes": [
                    {"id": "N-2", "code": "REL-01", "kind": "deliverable", "weight": 40, "earned": 0, "remaining_weight": 40, "accepted": False, "outcome": "完成生产演练", "tasks": ["T-1"]},
                ],
            },
        ],
        "post_gate_gaps": [
            {"id": "PG-1", "code": "PG-1", "title": "后续优化", "summary": "非阻断项", "stage": "post_gate"},
        ],
    }


def test_non_scored_goal_catalog_hides_all_score_labels_and_keeps_sidebar_badge_compact() -> None:
    assert is_scored_goal_catalog({"goal_catalog": {"progress_mode": "tasks"}}) is False
    assert is_scored_goal_catalog({"goal_catalog": {"scoring": False}}) is False
    assert is_scored_goal_catalog({"goal_catalog": {"progress_mode": "weight"}}) is True
    assert is_scored_goal_catalog({}) is True

    proj = {"project_id": "demo", "provider": "local", "config": {"goal_catalog": {"progress_mode": "tasks"}}}
    tasks = [
        {"task_id": "T-1", "title": "发布前验证", "state": "ready", "priority": 20, "depends_on": ["T-2"], "context": {"goal_alignment": {"track": "goal", "remaining_weight": 40, "unaccepted_items": [{"id": "N-2", "code": "REL-01", "remaining_weight": 40, "outcome": "完成生产演练"}]}}},
        {"task_id": "T-2", "title": "已完成前置任务", "state": "done", "priority": 40, "depends_on": [], "context": {}},
        {"task_id": "T-3", "title": "闭环外维护任务", "state": "ready", "priority": 80, "depends_on": [], "context": {}},
    ]
    progress = {
        "total": 3, "done": 1, "completion_pct": 33.3,
        "counts": {"done": 1, "ready": 2},
        "goal_catalog": _sample_catalog(),
    }
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=progress,
        ready_next_ids={"T-1", "T-3"}, operations=[], health={"status": "ok"},
    )
    assert 'data-nav-view="scorecard" data-view-label="进度概览"' in html
    assert '<span class="sb-nav-text">准入计分卡</span>' not in html
    # Goal closure includes T-1 + prerequisite T-2 (1/2 = 50.0%), excluding non-gate T-3
    assert '<span class="sb-badge sb-badge-done" title="已完成 1/2 项（50.0%）">1/2</span>' in html
    assert "闭环外另有 1 项在途任务" in html
    assert "已验收 0 / 1 项" in html
    assert "已验收 0 / 40 分" not in html
    assert "待验收 40 分" not in html
    assert "剩余 40 分" not in html
    assert "不计入准入评分" not in html
    assert "G2 · 待验收" in html
    assert "white-space: nowrap;" in UI_CSS and "flex-shrink: 0;" in UI_CSS

    detail_unscored = render_task_details_html(
        tasks[0], active_pid="demo", task_state_map={"T-1": "ready"}, scored_catalog=False,
    )
    assert "40 分" not in detail_unscored
    detail_scored = render_task_details_html(
        tasks[0], active_pid="demo", task_state_map={"T-1": "ready"}, scored_catalog=True,
    )
    assert "40 分" in detail_scored


def test_inspector_hierarchy_collapses_long_spec_paths_acs_and_audit_history() -> None:
    long_desc = "## 背景\n\n" + "\n".join(f"- 约束项 {i}：" + "说明文字" * 20 for i in range(12))
    task = {
        "task_id": "OPS-99",
        "title": "复杂长规格多路径任务",
        "state": "ready",
        "priority": 10,
        "depends_on": [f"DEP-{i}" for i in range(8)],
        "owned_paths": [f"src/mod_{i}/file.py" for i in range(6)],
        "acceptance": [f"验收条件 {i}：确保全链路通过验证" for i in range(5)],
        "context": {
            "labels": ["domain:ops", "track:goal", "a", "b", "c", "d"],
            "edit_history": [{"at": 1700000000, "actor": "operator", "changed_fields": ["title"], "reason": f"edit-{i}"} for i in range(6)],
            "recent_commits": [{"commit_sha": "abcdef123456", "subject": "feat: update", "landed_at": 1700000000}],
            "human_notes": [{"at": 1700000000, "note": "注意回滚脚本"}],
        },
    }
    html = render_task_details_html(
        task,
        active_pid="demo",
        task_state_map={"OPS-99": "ready"},
        description_info={"status": "complete", "text": long_desc, "cas_sha256": "abc"},
        now=1700000100.0,
    )
    assert 'class="detail-block detail-props-card"' in html
    assert "+ 其余 3 条路径" in html
    assert "+ 其余 2 项依赖" in html
    assert "展开其余 2 条验收标准" in html
    assert "js-toggle-desc-expand" in html and "is-collapsible is-collapsed" in html
    assert "detail-accordion" in html
    # Low-frequency actions tucked inside 高级操作 while primary CTA remains at top
    adv_idx = html.index("<summary>高级操作</summary>")
    assert html.index("认领任务") < adv_idx
    assert html.index("标记外部阻塞") > adv_idx and html.index("上报决策") > adv_idx
    assert "js-toggle-desc-expand" in UI_JS


def test_dag_docked_tray_and_delivery_and_compound_upgrades() -> None:
    assert "dag-stage" in UI_JS and "dag-btn-isolated-tray" in UI_JS
    assert ".dag-stage" in UI_CSS and ".dag-tray-toggle-hint" in UI_CSS

    delivery_html = render_delivery_panel(
        active_project={"project_id": "demo", "default_branch": "main"},
        spec={"default_branch": "main"},
        proj_cfg={},
        tasks=[],
        operations=[],
        active_ops=[],
        recent_history_ops=[],
        leases=[],
        ts_now=1700000100.0,
    )
    assert '<details class="card collapsible-card infra-drawer" open>' in delivery_html
    assert "delivery-overview-grid" in delivery_html
    assert "流水线空闲" in delivery_html

    overview = {
        "summary": {"total_projects": 1, "enabled_projects": 1, "projects_due": []},
        "projects": [{
            "project_id": "demo",
            "enabled": True,
            "effective": {"collect": True, "distill": True, "inject_author": True, "inject_review": False},
            "config": {"auto_create_governance_tasks": True, "solutions_dir": "docs/solutions"},
            "card_health": {"active": 2, "expired": 0, "invalid": 0, "broken_anchor_count": 0},
            "card_drift": {"broken_anchor_cards": []},
            "triggers": {"due": False, "fast": {"due": False}, "slow": {"due": False}},
            "velocity": {"done_14d": 5, "done_per_active_day_14d": 1},
            "pending_proposals": [],
            "recent_runs": [],
            "cards": [
                {"project_id": "demo", "card_id": "card-1", "status": "active", "mechanism": "Avoid silent truncation.", "check": "Test bounds", "applies_to_paths": ["src/a.py"], "verified_at": "2026-12-10", "rel_path": "docs/solutions/core/card-1.md"},
            ],
            "roi_summary": {"injected_first_pass_rate": 0.8, "holdout_first_pass_rate": 0.6, "injected_done_30d": 5},
        }],
        "global_proposals": [], "global_runs": [], "global_cards": [],
    }
    comp_html = render_compound_inner_html(overview, active_pid="demo", ts_now=1700000100.0)
    assert "compound-pulse-grid" in comp_html
    assert "compound-card-grid" in comp_html
    assert "is-compact" in comp_html
    assert "立即采集信号" in comp_html


def test_theme_toggle_uses_svg_icons_without_text_clutter() -> None:
    proj = {"project_id": "demo", "provider": "local", "config": {}}
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=[], progress={"total": 0},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert "theme-icon-btn js-toggle-theme" in html
    assert "theme-icon-light" in html and "theme-icon-dark" in html and "theme-icon-system" in html
    assert "theme-icon-btn" in UI_CSS
    assert "themeMode" in UI_JS
    assert 'querySelector?.(".theme-label")' in UI_JS


def test_sidebar_system_link_at_bottom_and_single_line_footer() -> None:
    proj = {"project_id": "demo", "provider": "github", "config": {}}
    html = render_board_page(
        projects=[proj, {"project_id": "other", "provider": "local", "config": {}}],
        active_project=proj, tasks=[], progress={"total": 0},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    proj_sec = html.split('<div class="sb-projects-section">', 1)[1].split("</div><nav", 1)[0]
    proj_head = proj_sec.split('<div class="sb-group-head">', 1)[1].split("</div>", 1)[0]
    assert "/ui/system" not in proj_head
    assert "sb-group-num" in proj_head
    assert '<div class="sb-system-section">' in html
    sys_sec = html.split('<div class="sb-system-section">', 1)[1].split("</div>", 1)[0]
    assert 'href="/ui/system"' in sys_sec and "系统运行" in sys_sec
    assert "sb-system-link" in sys_sec
    assert 'class="sb-prompt-btn js-trigger-prompt"' in html and "<span>Worker 指令</span>" in html
    assert '<div class="sb-footer-icons">' in html
    assert 'sb-icon-btn js-trigger-sync' in html
    assert 'sb-icon-btn js-trigger-refresh' in html
    assert 'sb-icon-btn" aria-label="项目与运行信息"' in html


def test_worker_prompt_is_v1_accurate_project_aware_and_supports_task_id() -> None:
    plain_proj = {"project_id": "demo", "provider": "local", "default_branch": "trunk", "config": {}}
    html = render_board_page(
        projects=[plain_proj], active_project=plain_proj, tasks=[], progress={"total": 0},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert 'id="worker-prompt-task-id"' in html
    assert "data-auto-template=" in html and "data-targeted-template=" in html
    assert "dcp guide --project demo" in html
    assert "dcp task next --project demo --limit 4" in html
    assert "--worktree --harness" in html
    assert "cd &lt;worktree_path&gt;" in html
    assert "dcp task context --project demo --id &lt;TASK_ID&gt;" in html
    assert "dcp land --project demo --task &lt;TASK_ID&gt; --commit HEAD --wait" in html
    assert "dcp task escalate --project demo" in html
    assert "dcp task block --project demo" in html
    assert "严禁直接推送 `trunk`" in html
    # No goal_catalog / compound / pre-land -> no irrelevant noise
    assert "自刷分数" not in html
    assert "compound_lessons" not in html
    assert "--catalog-governance-reason" not in html

    gh_proj = {"project_id": "ghdemo", "provider": "github", "default_branch": "main", "config": {}}
    gh_html = render_board_page(
        projects=[gh_proj], active_project=gh_proj, tasks=[], progress={"total": 0},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert "dcp land --project ghdemo --pr &lt;PR_NUMBER&gt; --task &lt;TASK_ID&gt; --commit HEAD --wait" in gh_html

    full_proj = {
        "project_id": "full",
        "provider": "local",
        "default_branch": "main",
        "config": {"compound": {"enabled": True}, "review": {"pre_land": {"enabled": True, "mode": "gated"}}},
    }
    goal_cat = {"version": "1", "total_weight": 10, "earned_weight": 0, "remaining_weight": 10, "completion_pct": 0.0, "groups": []}
    full_html = render_board_page(
        projects=[full_proj], active_project=full_proj, tasks=[],
        progress={"total": 0, "goal_catalog": goal_cat},
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert "compound_lessons" in full_html
    assert "--catalog-governance-reason" in full_html
    assert "合入前预审返回返工意见" in full_html
    assert "__TASK_ID__" in full_html
    assert "worker-prompt-task-id" in UI_JS


def test_category_progress_cards_and_drilldown_without_goal_catalog() -> None:
    proj = {
        "project_id": "demo",
        "provider": "local",
        "config": {
            "task_display_prefixes": [
                {"label": "domain:core", "prefix": "CORE"},
                {"label": "domain:ui", "prefix": "UI"},
                {"label": "domain:ops", "prefix": "OPS"},
            ],
        },
    }
    tasks = [
        {"task_id": "CORE-1", "title": "Core done 1", "state": "done", "priority": 20, "context": {"labels": ["domain:core"]}},
        {"task_id": "CORE-2", "title": "Core cancelled", "state": "cancelled", "priority": 20, "context": {"labels": ["domain:core"]}},
        {"task_id": "UI-1", "title": "UI done", "state": "done", "priority": 30, "context": {"labels": ["domain:ui"]}},
        {"task_id": "UI-2", "title": "UI active work", "state": "claimed", "priority": 10, "context": {"labels": ["domain:ui"]}},
        {"task_id": "OPS-1", "title": "Ops ready", "state": "ready", "priority": 20, "context": {"labels": ["domain:ops"]}},
    ]
    prog = {"total": 4, "done": 2, "cancelled": 1, "completion_pct": 50.0, "counts": {"done": 2, "claimed": 1, "ready": 1, "cancelled": 1}}
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids={"OPS-1"}, operations=[], health={"status": "ok"},
    )
    # Without a goal/milestone, top panel shows inventory + CTA instead of a misleading `%` bar
    assert "progress-panel-no-goal" in html
    assert "未设定目标" in html
    assert "+ 设定目标" in html
    assert 'role="progressbar"' not in html
    assert "另有 1 项已取消（不计入统计）" in html
    assert 'id="category-progress"' in html
    assert "按类别分布" in html
    assert 'data-category="UI"' in html and 'data-category="OPS"' in html and 'data-category="CORE"' in html
    # Open categories (UI, OPS) sort before delivered CORE; cancelled excluded from CORE count
    assert html.index('data-category="UI"') < html.index('data-category="CORE"')
    assert "累计已完成 <b>1</b> 项" in html
    assert 'href="/ui/projects/demo?view=scorecard&amp;category=UI#category-progress"' in html

    detail_html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids={"OPS-1"}, operations=[], health={"status": "ok"},
        scorecard_category="UI",
    )
    assert 'data-view="scorecard"' in detail_html
    assert 'class="card category-progress-card score-detail"' in detail_html
    assert "← 全部任务类别" in detail_html
    assert 'href="/ui/projects/demo?view=tasks&amp;group_by=domain#domain-group-UI"' in detail_html
    assert 'data-jump-task-id="UI-2"' in detail_html and "UI active work" in detail_html


def test_category_progress_coexists_with_non_scored_goal_catalog() -> None:
    proj = {
        "project_id": "demo",
        "provider": "local",
        "config": {
            "goal_catalog": {"progress_mode": "tasks"},
            "task_display_prefixes": [{"label": "domain:ops", "prefix": "OPS"}],
        },
    }
    tasks = [
        {"task_id": "OPS-1", "title": "Ops done", "state": "done", "priority": 20, "context": {"labels": ["domain:ops"]}},
    ]
    goal_cat = {
        "version": "1",
        "total_weight": 10,
        "earned_weight": 10,
        "remaining_weight": 0,
        "completion_pct": 100.0,
        "groups": [{"id": "G1", "code": "G1", "name": "Ops Group", "weight": 10, "earned": 10, "nodes": [{"id": "N1", "code": "N1", "outcome": "OK", "weight": 10, "earned": 10, "accepted": True}]}],
    }
    prog = {"total": 1, "done": 1, "completion_pct": 100.0, "counts": {"done": 1}, "goal_catalog": goal_cat}
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert 'id="category-progress"' in html and 'id="goal-scorecard"' in html
    assert html.index('id="category-progress"') < html.index('id="goal-scorecard"')
    # Router passes scorecard_group="" for ?view=scorecard without &group= — must still render category cards
    empty_grp_html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids=set(), operations=[], health={"status": "ok"},
        scorecard_group="",
    )
    assert 'id="category-progress"' in empty_grp_html and 'id="goal-scorecard"' in empty_grp_html
    grp_html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids=set(), operations=[], health={"status": "ok"},
        scorecard_group="G1",
    )
    assert 'id="goal-scorecard"' in grp_html and 'id="category-progress"' not in grp_html


