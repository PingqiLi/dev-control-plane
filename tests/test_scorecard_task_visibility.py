"""Unit tests for UI-20 scorecard task visibility:
1. Per-node linked task completion progress & deduplicated top summary count.
2. Unbound active task detection, exclusions, and warning strip rendering.
3. Strict CSP (zero inline style=/onclick=), XSS escaping, and JS syntax check.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.server.ui import UI_CSS, UI_JS, render_board_page


def _base_project(config: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "project_id": "demo",
        "state": "active",
        "spec": {
            "repository_slug": "org/demo",
            "adapter": "generic.v1",
            "config": dict(config or {}),
        },
    }


def _make_task(
    task_id: str,
    title: str,
    *,
    state: str = "ready",
    priority: int = 50,
    local_number: int | None = None,
    issue_number: int | None = None,
    labels: list[str] | None = None,
    source: str | None = None,
    goal_alignment: dict[str, Any] | None = None,
    human_signoff_pending: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    if local_number is not None:
        ctx["local_number"] = local_number
    if issue_number is not None:
        ctx["issue_number"] = issue_number
    if labels:
        ctx["labels"] = list(labels)
    if source is not None:
        ctx["source"] = source
    if goal_alignment is not None:
        ctx["goal_alignment"] = goal_alignment
    if human_signoff_pending is not None:
        ctx["human_signoff_pending"] = human_signoff_pending
    rec: dict[str, Any] = {
        "task_id": task_id,
        "title": title,
        "state": state,
        "priority": priority,
        "depends_on": [],
        "owned_paths": [],
        "acceptance": [],
        "context": ctx,
        "created_at": 1000.0,
        "updated_at": 1500.0,
    }
    if local_number is not None:
        rec["local_number"] = local_number
    return rec


def _render(
    tasks: list[dict[str, Any]],
    goal_cat: dict[str, Any],
    *,
    scorecard_group: str | None = None,
    config: dict[str, Any] | None = None,
) -> str:
    proj = _base_project(config=config)
    counts: dict[str, int] = {}
    for t in tasks:
        st = str(t.get("state") or "")
        counts[st] = counts.get(st, 0) + 1
    return render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=tasks,
        progress={
            "total": len(tasks),
            "done": counts.get("done", 0),
            "completion_pct": 0.0,
            "counts": counts,
            "active_leases": [],
            "escalations": [],
            "goal_catalog": goal_cat,
            "alignment_drifts": [],
        },
        ready_next_ids=set(),
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        scorecard_group=scorecard_group,
        now=2000.0,
    )


def test_unaccepted_node_linked_task_progress_and_deduplicated_top_summary() -> None:
    goal_cat: dict[str, Any] = {
        "version": "v1",
        "gate_label": "准入进度",
        "earned_weight": 20,
        "total_weight": 100,
        "remaining_weight": 80,
        "completion_pct": 20.0,
        "hard_gates": {"all_passed": True, "items": [], "blocking": []},
        "groups": [
            {
                "id": "G1",
                "code": "CORE",
                "name": "核心能力",
                "weight": 100,
                "earned": 20,
                "remaining_weight": 80,
                "completion_pct": 20.0,
                "nodes": [
                    {
                        "id": "N-BASE",
                        "code": "CORE-00",
                        "kind": "baseline",
                        "weight": 20,
                        "earned": 20,
                        "remaining_weight": 0,
                        "accepted": True,
                        "issues": [100],
                        "tasks": [],
                        "outcome": "基线能力已达标",
                    },
                    {
                        "id": "N-MIX",
                        "code": "CORE-01",
                        "kind": "result",
                        "weight": 40,
                        "earned": 0,
                        "remaining_weight": 40,
                        "accepted": False,
                        "issues": [101, 102],
                        "tasks": ["T-READY", "T-PEND", "T-SHARED"],
                        "outcome": "混合状态节点",
                    },
                    {
                        "id": "N-SHARED",
                        "code": "CORE-02",
                        "kind": "result",
                        "weight": 20,
                        "earned": 0,
                        "remaining_weight": 20,
                        "accepted": False,
                        "issues": [],
                        "tasks": ["T-SHARED"],
                        "outcome": "共享未完成任务节点",
                    },
                    {
                        "id": "N-LANDED",
                        "code": "CORE-03",
                        "kind": "result",
                        "weight": 20,
                        "earned": 0,
                        "remaining_weight": 20,
                        "accepted": False,
                        "issues": [],
                        "tasks": ["T-SIGN"],
                        "outcome": "全部关联任务已合入待验收节点",
                    },
                ],
            }
        ],
        "post_gate_gaps": [],
    }

    tasks = [
        _make_task("gh-101", "Done bound issue", state="done", issue_number=101),
        _make_task("gh-102", "Awaiting bound issue", state="awaiting_acceptance", issue_number=102),
        _make_task("T-READY", "Ready bound task", state="ready"),
        _make_task("T-PEND", "Pending bound task", state="pending"),
        # Shared across N-MIX and N-SHARED -> must be counted ONLY ONCE in top summary!
        _make_task("T-SHARED", "Shared claimed task", state="claimed"),
        # Linked to N-MIX via goal_alignment.unaccepted_items only (not in node.tasks)
        _make_task(
            "T-ALIGN",
            "Goal-alignment linked task",
            state="ready",
            goal_alignment={
                "track": "goal",
                "all_bound_ids": ["N-MIX"],
                "unaccepted_items": [{"id": "N-MIX", "code": "CORE-01", "remaining_weight": 40}],
            },
        ),
        # Signoff-awaiting task counts as landed on N-LANDED
        _make_task(
            "T-SIGN",
            "Signoff awaiting task",
            state="escalated",
            human_signoff_pending={"node_ids": ["N-LANDED"]},
        ),
    ]

    html_overview = _render(tasks, goal_cat)
    # N-MIX has 6 unique linked tasks: gh-101 (done), gh-102 (awaiting_acceptance) = 2 landed;
    # T-READY (ready), T-PEND (pending), T-SHARED (claimed), T-ALIGN (ready) = 4 unfinished.
    assert "关联任务 2/6（未完 4）" in html_overview
    # N-SHARED has 1 linked task: T-SHARED (claimed) = 0 landed, 1 unfinished.
    assert "关联任务 0/1（未完 1）" in html_overview
    # N-LANDED has 1 linked task: T-SIGN (signoff_awaiting) = 1/1 all landed (no 未完 suffix!).
    assert "关联任务 1/1</span>" in html_overview
    assert "均已合入，待验收" in html_overview
    # Top summary deduplicates T-SHARED across N-MIX & N-SHARED -> 4 unique unfinished tasks (NOT 5!)
    assert "未验收节点下尚有 4 项未完成关联任务" in html_overview
    # All tasks are bound -> NO unbound alert!
    assert "未绑定验收项" not in html_overview
    assert 'style="' not in html_overview
    assert "onclick=" not in html_overview

    # Also rendered on the group detail view
    html_group = _render(tasks, goal_cat, scorecard_group="G1")
    assert "关联任务 2/6（未完 4）" in html_group
    assert "关联任务 0/1（未完 1）" in html_group
    assert "关联任务 1/1</span>" in html_group
    assert 'style="' not in html_group


def test_unbound_active_tasks_detection_exclusions_ordering_and_csp() -> None:
    goal_cat: dict[str, Any] = {
        "version": "v1",
        "gate_label": "准入进度",
        "earned_weight": 50,
        "total_weight": 100,
        "remaining_weight": 50,
        "completion_pct": 50.0,
        "hard_gates": {"all_passed": True, "items": [], "blocking": []},
        "groups": [
            {
                "id": "G1",
                "code": "CAP",
                "name": "主干能力",
                "weight": 100,
                "earned": 50,
                "remaining_weight": 50,
                "completion_pct": 50.0,
                "nodes": [
                    {
                        "id": "N-ACC",
                        "code": "CAP-01",
                        "kind": "result",
                        "weight": 50,
                        "earned": 50,
                        "remaining_weight": 0,
                        "accepted": True,
                        "issues": [201],
                        "tasks": ["T-ACC"],
                        "outcome": "已验收节点",
                    },
                    {
                        "id": "N-OPEN",
                        "code": "CAP-02",
                        "kind": "result",
                        "weight": 50,
                        "earned": 0,
                        "remaining_weight": 50,
                        "accepted": False,
                        "issues": [202],
                        "tasks": [],
                        "outcome": "待验收节点",
                    },
                ],
            }
        ],
        "post_gate_gaps": [
            {
                "id": "PG-1",
                "code": "POST-01",
                "title": "投产后演进项",
                "stage": "post_go_live",
                "issues": [301],
                "tasks": ["T-PG-TASK"],
                "summary": "不在本次准入红线内",
            }
        ],
    }

    tasks = [
        # --- MUST BE EXCLUDED (bound or terminal/blocked or explicitly non-gate) ---
        _make_task("gh-201", "Bound to accepted node by issue", state="ready", issue_number=201),
        _make_task("T-ACC", "Bound to accepted node by task id", state="claimed"),
        _make_task("gh-202", "Bound to open node", state="ready", issue_number=202),
        _make_task("gh-301", "Bound to post_gate_gap by issue", state="ready", issue_number=301),
        _make_task("T-PG-TASK", "Bound to post_gate_gap by task id", state="pending"),
        _make_task(
            "T-ALIGN-BOUND",
            "Excluded via goal_alignment.all_bound_ids",
            state="ready",
            goal_alignment={"track": "other", "all_bound_ids": ["N-ACC"]},
        ),
        _make_task(
            "T-PG-TRACK",
            "Excluded via goal_alignment.track=post_gate",
            state="ready",
            goal_alignment={"track": "post_gate", "all_bound_ids": []},
        ),
        _make_task("T-LBL-1", "Excluded via scope:post-promotion", state="ready", labels=["scope:post-promotion"]),
        _make_task("T-LBL-2", "Excluded via roadmap:parked", state="claimed", labels=["Roadmap:Parked"]),
        _make_task("T-LBL-3", "Excluded via post-go-live", state="pending", labels=["Post-Go-Live"]),
        _make_task("T-LBL-4", "Excluded via post_go_live", state="ready", labels=["stage:post_go_live"]),
        _make_task("T-LBL-5", "Excluded via post-gate", state="ready", labels=["post-gate"]),
        _make_task("T-DONE", "Done unbound task excluded", state="done"),
        _make_task("T-BLOCKED", "Blocked unbound task excluded", state="blocked"),
        _make_task("T-CANCELLED", "Cancelled unbound task excluded", state="cancelled"),
        # --- MUST BE FLAGGED AS UNBOUND ACTIVE (5 tasks, priority-ordered) ---
        _make_task("UI-50", "[P2] Fifth unbound awaiting task", state="awaiting_acceptance", priority=60),
        _make_task("CORE-10", "First unbound ready <script>alert(1)</script>", state="ready", priority=10),
        _make_task("raw-local-2", "Second unbound claimed task", state="claimed", priority=20, local_number=7),
        _make_task("OPS-30", "Third unbound pending task", state="pending", priority=30),
        _make_task("gh-404", "Fourth unbound escalated task", state="escalated", priority=40, issue_number=404),
    ]

    html_doc = _render(
        tasks,
        goal_cat,
        config={
            "goal_catalog": {
                "non_gate_labels": [
                    "scope:post-promotion",
                    "roadmap:parked",
                    "post-go-live",
                    "stage:post_go_live",
                ],
            }
        },
    )
    assert "另有 5 项活跃任务未绑定验收项" in html_doc

    strip = html_doc.split('class="unbound-tasks-strip"', 1)[1].split("</details>", 1)[0]
    summary_part, list_part = strip.split("</summary>", 1)

    # First 4 chips shown in summary ordered by priority ascending, plus "+1" overflow badge
    assert "CORE-10" in summary_part
    assert "T-7" in summary_part  # _local_short_id(raw-local-2) -> T-7
    assert "OPS-30" in summary_part
    assert "gh-404" in summary_part
    assert "UI-50" not in summary_part  # 5th item folded into "+1"
    assert '<span class="unbound-more-chip">+1</span>' in summary_part
    assert summary_part.index("CORE-10") < summary_part.index("T-7") < summary_part.index("OPS-30") < summary_part.index("gh-404")

    # Full expandable list contains ALL 5 unbound tasks with titles and state badges, XSS-escaped
    for expected in ("CORE-10", "T-7", "OPS-30", "gh-404", "UI-50", "&lt;script&gt;alert(1)&lt;/script&gt;"):
        assert expected in list_part
    assert "<script>alert(1)</script>" not in html_doc

    # Excluded tasks MUST NEVER appear inside the unbound strip
    for excluded_id in (
        "gh-201",
        "T-ACC",
        "gh-202",
        "gh-301",
        "T-PG-TASK",
        "T-ALIGN-BOUND",
        "T-PG-TRACK",
        "T-LBL-1",
        "T-LBL-2",
        "T-LBL-3",
        "T-LBL-4",
        "T-LBL-5",
        "T-DONE",
        "T-BLOCKED",
        "T-CANCELLED",
    ):
        assert excluded_id not in strip

    # Strict CSP: zero inline styles or inline event handlers
    assert 'style="' not in html_doc
    assert "onclick=" not in html_doc


def test_assets_define_scorecard_visibility_styles_and_valid_js() -> None:
    for css_tok in (
        ".score-task-pill",
        ".unbound-tasks-strip",
        ".unbound-id-chip",
        ".st-progress",
        ".maintenance-tasks-strip",
        ".maint-kind-chip",
        ".maint-kind-pill",
        ".st-maint",
    ):
        assert css_tok in UI_CSS
    assert ".js-jump-task" in UI_JS

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")
    js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "app.js"
    proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def _minimal_goal_cat() -> dict[str, Any]:
    return {
        "version": "v1",
        "gate_label": "准入进度",
        "earned_weight": 60,
        "total_weight": 100,
        "remaining_weight": 40,
        "completion_pct": 60.0,
        "hard_gates": {"all_passed": True, "items": [], "blocking": []},
        "groups": [
            {
                "id": "G1",
                "code": "CAP",
                "name": "主干能力",
                "weight": 100,
                "earned": 60,
                "remaining_weight": 40,
                "completion_pct": 60.0,
                "nodes": [
                    {
                        "id": "N-OPEN",
                        "code": "CAP-01",
                        "kind": "result",
                        "weight": 40,
                        "earned": 0,
                        "remaining_weight": 40,
                        "accepted": False,
                        "issues": [],
                        "tasks": [],
                        "outcome": "待验收节点",
                    },
                ],
            }
        ],
        "post_gate_gaps": [],
    }


def test_unbound_semantic_split_and_maintenance_strip() -> None:
    goal_cat = _minimal_goal_cat()
    tasks = [
        # --- High-signal gate_unbound (amber warning strip) ---
        _make_task("OPS-96", "Uncategorized active task", state="ready", priority=20, labels=["domain:ops"]),
        _make_task("BUG-GATE", "Pre-live gate bug missing binding", state="ready", priority=10, labels=["bug", "scope:pre-live"]),
        _make_task("ROAD-GATE", "Release gate roadmap missing binding", state="claimed", priority=30, labels=["roadmap", "scope:release"]),
        # --- Calm non-gate maintenance (neutral collapsible strip) ---
        _make_task("BUG-1", "Routine bug fix", state="ready", priority=25, labels=["bug", "domain:ops"]),
        _make_task("FOLLOW-1", "P2 edge followup from arbitration", state="ready", priority=40, labels=["review:followup"]),
        _make_task("review-abc123", "Out of scope review defect", state="pending", priority=30, labels=["review:out-of-scope"]),
        _make_task(
            "PROP-1",
            "Proposal without labels <img src=x onerror=alert(1)>",
            state="ready",
            priority=35,
            source="acceptance_proposal",
        ),
        _make_task("OPS-148", "Ops roadmap improvement", state="ready", priority=50, labels=["roadmap", "domain:ops"]),
        _make_task("CHORE-1", "Dependency cleanup chore", state="claimed", priority=60, labels=["chore"]),
        _make_task("MAINT-1", "Scheduled ops maintenance", state="awaiting_acceptance", priority=70, labels=["ops:maintenance"]),
    ]

    gate_cfg = {"goal_catalog": {"gate_scope_labels": ["scope:pre-live"]}}
    html_doc = _render(tasks, goal_cat, config=gate_cfg)
    assert "另有 3 项活跃任务未绑定验收项" in html_doc
    assert "另有 7 项非门禁活跃任务" in html_doc

    amber_strip = html_doc.split('class="unbound-tasks-strip"', 1)[1].split("</details>", 1)[0]
    for tid in ("BUG-GATE", "OPS-96", "ROAD-GATE"):
        assert tid in amber_strip
    for maint_tid in ("BUG-1", "FOLLOW-1", "review-abc123", "PROP-1", "OPS-148", "CHORE-1", "MAINT-1"):
        assert maint_tid not in amber_strip

    maint_strip = html_doc.split('class="maintenance-tasks-strip"', 1)[1].split("</details>", 1)[0]
    maint_summary, maint_list = maint_strip.split("</summary>", 1)
    assert '<span class="badge st-maint">独立维护</span>' in maint_summary
    assert "缺陷修复 1" in maint_summary
    assert "复审跟进 3" in maint_summary
    assert "演进优化 3" in maint_summary
    for maint_tid in ("BUG-1", "FOLLOW-1", "review-abc123", "PROP-1", "OPS-148", "CHORE-1", "MAINT-1"):
        assert f'data-jump-task-id="{maint_tid}"' in maint_list
    assert "&lt;img src=x onerror=alert(1)&gt;" in maint_list
    assert "<img src=x onerror=alert(1)>" not in html_doc
    assert 'style="' not in html_doc
    assert "onclick=" not in html_doc

    # When zero gate-unbound tasks exist, amber strip disappears completely while calm maintenance strip stays visible.
    maint_only_html = _render(tasks[3:], goal_cat, config=gate_cfg)
    assert 'class="unbound-tasks-strip"' not in maint_only_html
    assert "未绑定提醒" not in maint_only_html
    assert 'class="maintenance-tasks-strip"' in maint_only_html
    assert "另有 7 项非门禁活跃任务" in maint_only_html


def test_declarative_goal_catalog_scope_and_non_gate_overrides() -> None:
    goal_cat = _minimal_goal_cat()
    tasks = [
        _make_task("BUG-CUSTOM-GATE", "Custom gate bug", state="ready", priority=10, labels=["bug", "scope:m1-hard"]),
        _make_task("SANDBOX-1", "Explicitly excluded sandbox task", state="ready", priority=20, labels=["track:sandbox"]),
        _make_task("BUG-NORMAL", "Normal non-gate bug", state="ready", priority=30, labels=["bug"]),
    ]
    html_doc = _render(
        tasks,
        goal_cat,
        config={
            "goal_catalog": {
                "gate_scope_labels": ["scope:m1-hard"],
                "non_gate_labels": ["track:sandbox"],
            }
        },
    )
    amber_strip = html_doc.split('class="unbound-tasks-strip"', 1)[1].split("</details>", 1)[0]
    maint_strip = html_doc.split('class="maintenance-tasks-strip"', 1)[1].split("</details>", 1)[0]

    assert "BUG-CUSTOM-GATE" in amber_strip
    assert "SANDBOX-1" not in amber_strip
    assert "SANDBOX-1" not in maint_strip
    assert "BUG-NORMAL" not in amber_strip
    assert "BUG-NORMAL" in maint_strip


def test_acceptance_proposal_normalized_dedup(tmp_path: Path) -> None:
    from dcp.core.db import StateDB
    from dcp.core.projects import ProjectSpec
    from dcp.core.tasks import TaskSpec
    from dcp.server.app import ControlPlaneApp
    from dcp.server.routers.acceptance import AcceptanceRouterMixin

    k1 = AcceptanceRouterMixin._proposal_dedup_key("apps/execution_gateway/ongoing.py 直接依赖 core_trading")
    k2 = AcceptanceRouterMixin._proposal_dedup_key("修复 `apps/execution_gateway/ongoing.py` 直接依赖 `core_trading`。")
    k3 = AcceptanceRouterMixin._proposal_dedup_key("[P1] Fix apps/execution_gateway/ongoing.py 直接依赖 core_trading!")
    assert k1 == k2 == k3
    assert AcceptanceRouterMixin._proposal_dedup_key("Fix") == "fix"
    assert AcceptanceRouterMixin._proposal_dedup_key("修复") == "修复"
    assert AcceptanceRouterMixin._proposal_dedup_key("Prefix validation fails") == "prefix validation fails"

    db = StateDB(tmp_path / "dedup.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    app.tasks.add_task("demo", TaskSpec("SRC-1", "Reviewed task", labels=("domain:ops",)))
    # Pre-existing legacy review-* proposal stored with old raw hash ID before normalization
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "review-legacy1234",
            "apps/execution_gateway/ongoing.py 直接依赖 core_trading",
            labels=("review:out-of-scope",),
            context={"source": "acceptance_proposal"},
        ),
    )

    enqueued_1 = app._auto_enqueue_acceptance_proposals(
        "demo",
        [
            # Near-duplicate of legacy DB task -> MUST be skipped
            {
                "severity": "P1",
                "title": "修复 `apps/execution_gateway/ongoing.py` 直接依赖 `core_trading`。",
                "detail": "Decouple import",
                "source_task_id": "SRC-1",
            },
            # Two near-duplicates in the same batch -> ONLY ONE created
            {
                "severity": "P0",
                "title": "[P0] Fix worker timeout in runner.py!",
                "detail": "Add timeout guard",
                "source_task_id": "SRC-1",
            },
            {
                "severity": "P1",
                "title": "worker timeout in `runner.py`.",
                "detail": "Duplicate phrasing",
                "source_task_id": "SRC-1",
            },
            # Degenerate verb-only title -> still handled cleanly
            {
                "severity": "P1",
                "title": "Fix",
                "detail": "Edge fallback",
                "source_task_id": "SRC-1",
            },
        ],
        reviewed_ids=("SRC-1",),
        now=100.0,
    )
    assert len(enqueued_1) == 2
    created_titles = [app.tasks.get("demo", tid).title for tid in enqueued_1]
    assert "[P0] Fix worker timeout in runner.py!" in created_titles
    assert "Fix" in created_titles

    # Subsequent batch with Chinese verb prefix variant -> MUST be deduplicated against newly enqueued task
    enqueued_2 = app._auto_enqueue_acceptance_proposals(
        "demo",
        [
            {
                "severity": "P1",
                "title": "解决 worker timeout in runner.py。",
                "detail": "Already enqueued",
                "source_task_id": "SRC-1",
            },
        ],
        reviewed_ids=("SRC-1",),
        now=200.0,
    )
    assert enqueued_2 == []
