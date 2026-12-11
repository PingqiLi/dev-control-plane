"""Tests for TaskBoard FSM state buckets, goal blocked-chain alerts, modals, and operator notification health UI."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.ui import (
    UI_CSS,
    UI_JS,
    _classify_task_bucket,
    render_board_page,
    render_task_details_html,
)
from dcp.server.ui.delivery import render_status_and_review_panel


def _make_app(tmp_path: Path) -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.sqlite3")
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
            config={
                "operator_notify": {
                    "enabled": True,
                    "transport": "pull_relay",
                    "max_per_24h": 20,
                    "taskboard_base_url": "https://dcp.local",
                }
            },
        )
    )
    return app


def test_unified_task_buckets_evidence_wait_and_parked() -> None:
    ev_task = {
        "task_id": "T-1",
        "state": "awaiting_acceptance",
        "context": {"evidence_wait": {"reason": "等待夜间回归采样完成", "earliest_check_at": "2026-12-03T08:00Z"}},
    }
    assert _classify_task_bucket(
        ev_task, reviewing_ids=set(), queued_ids=set(), manual_ids=set()
    ) == ("evidence_wait", "等待运行期证据", "st-awaiting")
    # Active reviewing still takes precedence over evidence_wait
    assert _classify_task_bucket(
        ev_task, reviewing_ids={"T-1"}, queued_ids=set(), manual_ids=set()
    ) == ("reviewing", "AI 正在复审", "st-claimed")

    ext_blk = {"task_id": "T-2", "state": "blocked", "context": {"block_kind": "external_wait"}}
    assert _classify_task_bucket(
        ext_blk, reviewing_ids=set(), queued_ids=set(), manual_ids=set()
    ) == ("blocked", "等待外部条件", "st-blocked")

    parked_blk = {"task_id": "T-3", "state": "blocked", "context": {"block_kind": "parked"}}
    assert _classify_task_bucket(
        parked_blk, reviewing_ids=set(), queued_ids=set(), manual_ids=set()
    ) == ("parked", "远期搁置", "st-pending")


@pytest.mark.parametrize("goal_states", [("cancelled",), ("cancelled", "done")])
def test_other_ready_stays_open_when_goals_are_terminal(goal_states: tuple[str, ...]) -> None:
    tasks = [
        {"task_id": state, "title": state, "state": state,
         "context": {"goal_alignment": {"track": "goal"}, "rework_priority": True}}
        for state in goal_states
    ]
    tasks.extend(
        {"task_id": f"R-{i}", "title": "Ready", "state": "ready", "context": {"rework_priority": True}}
        for i in range(13)
    )
    project = {"project_id": "demo", "config": {}}
    page = render_board_page(
        projects=[project], active_project=project, tasks=tasks, selected_task="cancelled",
        progress={"goal_catalog": {}}, ready_next_ids=set(), operations=[], health={},
    )
    goal_nav = page.split('data-nav-view="goal">', 1)[1].split("</button>", 1)[0]
    assert '<span class="sb-badge">0</span>' in goal_nav
    assert 'data-group="other_ready" data-default-open="1" open' in page
    for task_id, state, terminal, rework in [
        ("R-0", "ready", "0", "1"), *((s, s, "1", "0") for s in goal_states),
    ]:
        card = re.search(fr'<article class="task-card"[^>]*data-task-id="{task_id}"[^>]*>', page)
        assert card is not None
        for attr, value in (("is-terminal", terminal), ("is-rework", rework), ("rework", rework),
                            ("status-bucket", state), ("state", state)):
            assert f'data-{attr}="{value}"' in card[0]


def test_goal_blocked_banner_inbox_and_parked_silence() -> None:
    now = 2_000_000.0
    tasks: list[dict] = [
        # Chain 1: H-1 -> G-1
        {
            "task_id": "H-1",
            "title": "链头一：隔离库性能回放授权",
            "state": "blocked",
            "priority": 10,
            "blocked_reason": "等待在隔离克隆库另起 Dev 运行授权",
            "updated_at": now - 60,
            "context": {
                "block_kind": "external_wait",
                "blocked_since": now - 7200,
                "goal_alignment": {"track": "goal"},
            },
        },
        {
            "task_id": "G-1",
            "title": "下游目标一",
            "state": "pending",
            "priority": 20,
            "depends_on": ["H-1"],
            "context": {"goal_alignment": {"track": "goal"}},
        },
        # Chain 2: H-2 -> Mid-2 (also blocked, should NOT be double-counted as head) -> G-2
        {
            "task_id": "H-2",
            "title": "链头二：放弃旧故障运行",
            "state": "blocked",
            "priority": 10,
            "blocked_reason": "需确认是否放弃旧故障记录并重新发起",
            "context": {
                "block_kind": "external_wait",
                "blocked_since": now - 14400,
                "goal_alignment": {"track": "goal"},
            },
        },
        {
            "task_id": "MID-2",
            "title": "中间阻塞节点",
            "state": "blocked",
            "priority": 20,
            "depends_on": ["H-2"],
            "blocked_reason": "卡在等 H-2",
            "context": {"block_kind": "external_wait", "goal_alignment": {"track": "goal"}},
        },
        {
            "task_id": "G-2",
            "title": "下游目标二",
            "state": "pending",
            "priority": 20,
            "depends_on": ["MID-2"],
            "context": {"goal_alignment": {"track": "goal"}},
        },
        # Chain 3: H-3 -> G-3
        {
            "task_id": "H-3",
            "title": "链头三：协调停写切点",
            "state": "blocked",
            "priority": 15,
            "blocked_reason": "需协调停写切点与物理归档",
            "context": {
                "block_kind": "external_wait",
                "blocked_since": now - 3600,
                "goal_alignment": {"track": "goal"},
            },
        },
        {
            "task_id": "G-3",
            "title": "下游目标三",
            "state": "pending",
            "priority": 20,
            "depends_on": ["H-3"],
            "context": {"goal_alignment": {"track": "goal"}},
        },
        # Noise 1: parked item (even on goal track, stays silent!)
        {
            "task_id": "PARK-1",
            "title": "远期搁置特性",
            "state": "blocked",
            "priority": 60,
            "blocked_reason": "暂不实施，留待下季度评估",
            "context": {"block_kind": "parked", "goal_alignment": {"track": "goal"}},
        },
        # Noise 2: future defer_until (not yet due)
        {
            "task_id": "DEFER-1",
            "title": "定时延后观测项",
            "state": "blocked",
            "priority": 40,
            "blocked_reason": "等待定时窗口到期",
            "defer_until": now + 7200,
            "context": {"block_kind": "external_wait", "goal_alignment": {"track": "goal"}},
        },
        # Evidence wait item
        {
            "task_id": "EV-1",
            "title": "夜间批处理验证",
            "state": "awaiting_acceptance",
            "priority": 30,
            "context": {
                "evidence_wait": {"reason": "等待定时任务产出日志", "earliest_check_at": "2026-12-03"},
                "goal_alignment": {"track": "goal"},
            },
        },
    ]
    # Add filler tasks (>12 total) so default long-tail folding rules are exercised
    for idx in range(5):
        tasks.append({"task_id": f"D-{idx}", "title": f"已完成任务 {idx}", "state": "done", "priority": 80, "context": {}})

    proj = {"project_id": "demo", "spec": {"provider": "local", "config": {}}}
    html = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=tasks,
        progress={"total": len(tasks), "done": 5, "completion_pct": 33.3, "counts": {"blocked": 6, "pending": 3, "awaiting_acceptance": 1, "done": 5}},
        ready_next_ids=set(),
        operations=[],
        health={},
        now=now,
    )

    # 1. Banner shows exact 3 root-cause heads and filters out MID-2, PARK-1, DEFER-1
    assert 'id="goal-blocked-banner"' in html
    banner = html.split('id="goal-blocked-banner"', 1)[1].split("</section>", 1)[0]
    assert "<strong>3</strong> 条外部阻塞链头卡住核心主线" in banner
    for hid in ("H-1", "H-2", "H-3"):
        assert f'data-jump-task-id="{hid}"' in banner
    assert "PARK-1" not in banner
    assert "DEFER-1" not in banner
    assert "MID-2" not in banner

    # 2. Inbox renders blocked-heads-section with one-click unblock/escalate/block buttons and sidebar badge = 3 (not 0!)
    assert 'id="blocked-heads-section"' in html
    assert 'id="attention-section"' not in html
    assert 'data-blocked-heads-count="3"' in html
    assert 'id="sidebar-inbox-count">3<' in html
    assert "3 条主线阻塞" in html
    heads_sec = html.split('<section class="card attention-banner blocked-heads-banner" id="blocked-heads-section"', 1)[1].split("</section>", 1)[0]
    for hid in ("H-1", "H-2", "H-3"):
        assert f'id="blocked-head-{hid}"' in heads_sec
        assert f'class="btn btn-primary btn-sm js-quick-unblock" data-project="demo" data-task="{hid}"' in heads_sec
        assert f'class="btn btn-ghost btn-sm js-quick-escalate" data-project="demo" data-task="{hid}"' in heads_sec
        assert f'class="btn btn-ghost btn-sm js-quick-block" data-project="demo" data-task="{hid}"' in heads_sec

    # 3. Group folding: blocked group with goal heads stays OPEN; parked group stays CLOSED; evidence_wait is separate bucket
    blk_grp = re.search(r'<details class="task-group" data-group="blocked"[^>]*>', html)
    assert blk_grp is not None
    assert 'data-default-open="1" open' in blk_grp.group(0)

    park_grp = re.search(r'<details class="task-group" data-group="parked"[^>]*>', html)
    assert park_grp is not None
    assert 'data-default-open="0">' in park_grp.group(0)

    ev_grp = re.search(r'<details class="task-group" data-group="evidence_wait"[^>]*>', html)
    assert ev_grp is not None
    assert 'data-status-bucket="evidence_wait"' in html
    assert 'value="evidence_wait"' in html
    assert 'value="parked"' in html
    assert "<script>" not in html


def test_modals_decision_actions_and_task_details_fsm() -> None:
    now = 3_000_000.0
    esc_task = {
        "task_id": "ESC-1",
        "title": "需拍板的阻塞方案",
        "state": "escalated",
        "priority": 10,
        "escalation_reason": "需确认授权方案",
        "updated_at": now - 120,
        "context": {
            "decision_id": "dec-1",
            "decision_questions": [
                {
                    "id": "q1",
                    "question": "如何处置该阻塞链头？",
                    "options": [
                        {"id": "opt1", "label": "授权并解除阻塞", "action": "approve_and_unblock", "recommended": True},
                        {"id": "opt2", "label": "直接取消任务", "action": "cancel_task"},
                    ],
                }
            ],
        },
    }
    proj = {"project_id": "demo", "spec": {"provider": "local", "config": {}}}
    page = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=[esc_task],
        progress={"total": 1, "done": 0, "completion_pct": 0.0, "counts": {"escalated": 1}},
        ready_next_ids=set(),
        operations=[],
        health={},
        now=now,
    )
    # Modals present with required FSM fields
    assert 'id="dlg-block-task"' in page
    assert 'name="block_kind"' in page
    assert 'id="dlg-unblock-task"' in page
    assert 'id="form-unblock-task"' in page
    assert 'id="dlg-escalate-task"' in page
    assert 'id="form-escalate-task"' in page
    assert 'value="approve_and_unblock"' in page
    assert 'value="cancel_task"' in page
    # Decision card pre-selected approve_and_unblock submit button label
    assert "批准并解除阻塞" in page

    # Details drawer for blocked task with real blocked_since duration, evidence_wait, rebuttals & notifications
    blocked_detail_task = {
        "task_id": "BLK-1",
        "title": "等待外部环境",
        "state": "blocked",
        "priority": 20,
        "blocked_reason": "缺少隔离环境授权",
        "updated_at": now - 60,  # touched 1m ago, but actually blocked for 3d!
        "context": {
            "block_kind": "external_wait",
            "blocked_since": now - 3 * 86400,
            "evidence_wait": {
                "reason": "等待夜间任务产出对账日志",
                "commit_sha": "abcdef1234567890",
                "earliest_check_at": "2026-12-03T01:00Z",
                "evidence_refs": ["logs/reconcile.json"],
            },
            "rework_rebuttals": [
                {
                    "finding_id": "F-101",
                    "commit_sha": "1234567890abcdef",
                    "summary": "已由单测覆盖边界条件",
                    "evidence": "tests/test_edge.py::test_ok",
                    "at": now - 300,
                }
            ],
        },
    }
    notifications = [
        {
            "notification_id": "ntf-1",
            "state": "submitted",
            "event_kind": "task_escalated",
            "subject": "[DCP][demo] 需决策：BLK-1",
            "provider_id": "resend_msg_01999",
            "updated_at": now - 180,
        }
    ]
    det_html = render_task_details_html(
        blocked_detail_task,
        active_pid="demo",
        task_state_map={"BLK-1": "blocked"},
        now=now,
        task_notifications=notifications,
    )
    assert "<h4>外部阻塞原因</h4><p class=\"detail-text\">缺少隔离环境授权</p>" in det_html
    assert "真实阻塞时长：3d" in det_html
    assert "external_wait" in det_html
    assert "<h4>等待运行期证据</h4>" in det_html
    assert "logs/reconcile.json" in det_html
    assert "<h4>返工申诉记录（1）</h4>" in det_html
    assert "F-101" in det_html
    assert "<h4>最近邮件通知回执（1）</h4>" in det_html
    assert "resend_msg_01999" in det_html
    assert "js-quick-escalate" in det_html
    assert "上报决策" in det_html


@pytest.mark.parametrize(
    ("status", "expected_text"),
    [
        ("disabled", None),
        ("ok", None),
        ("degraded", "通知中继离线或超时"),
        ("paused", "通知中继暂停发送"),
        ("attention", "通知回执需核实"),
    ],
)
def test_notify_health_pill_states(status: str, expected_text: str | None) -> None:
    now = 4_000_000.0
    proj = {"project_id": "demo", "spec": {"provider": "local", "config": {}}}
    health_payload = {
        "enabled": status != "disabled",
        "transport": "pull_relay",
        "status": status,
        "pending_count": 2 if status != "ok" else 0,
        "delivering_count": 0,
        "uncertain_count": 1 if status == "attention" else 0,
        "failed_24h_count": 0,
        "submitted_24h_count": 3,
        "max_per_24h": 20,
        "relay_last_seen_at": now - 900 if status == "degraded" else now - 15,
        "last_submitted_at": now - 600,
        "last_provider_id": "prov-123",
        "last_error": "relay_paused" if status == "paused" else None,
    }
    page = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=[],
        progress={"total": 0, "done": 0, "completion_pct": 0.0, "counts": {}},
        ready_next_ids=set(),
        operations=[],
        health={},
        notify_health=health_payload,
        now=now,
    )
    if expected_text is None:
        assert 'id="notify-health-pill"' not in page
    else:
        assert 'id="notify-health-pill"' in page
        assert f'data-notify-status="{status}"' in page
        assert expected_text in page


def test_router_ui_board_and_detail_wire_notify_health_and_receipts(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-1",
            title="关键卡点任务",
            priority=10,
            context={"goal_alignment": {"track": "goal"}},
        ),
    )
    esc_resp = app.dispatch(
        "POST",
        "/ui/api/projects/demo/tasks/T-1/escalate",
        raw_body=json.dumps({
            "reason": "需要决策是否放行",
            "escalation_kind": "human_decision",
            "questions": [
                {
                    "id": "operator_question",
                    "question": "是否批准放行？",
                    "options": [{"label": "批准并解除阻塞", "action": "approve_and_unblock", "recommended": True}],
                }
            ],
        }).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert esc_resp.status == 200
    assert esc_resp.body["task"]["state"] == "escalated"
    board_resp = app.dispatch("GET", "/ui/projects/demo")
    assert board_resp.status == 200
    board_html = board_resp.raw_bytes.decode("utf-8")
    assert 'id="notify-health-pill"' in board_html
    # Relay hasn't sent heartbeat yet -> degraded warning is shown on board!
    assert 'data-notify-status="degraded"' in board_html

    detail_resp = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert detail_resp.status == 200
    assert len(detail_resp.body["notifications"]) == 1
    assert "最近邮件通知回执（1）" in detail_resp.body["html"]


def test_ui_js_syntax_kanban_and_dag_new_buckets_and_mobile_css() -> None:
    # 1. JS syntax check (mirrors verification gate)
    subprocess.run(["node", "--check"], input=UI_JS, text=True, check=True)

    # 2. CSS contains mobile 375px / 44px touch rules for new components
    assert ".goal-blocked-banner" in UI_CSS
    assert ".notify-health-pill" in UI_CSS
    assert ".blocked-head-card" in UI_CSS
    assert ".goal-blocked-actions .btn { width: 100%; min-height: 44px; }" in UI_CSS

    # 3. Execute real UI_JS in Node with evidence_wait + parked + blocked-head-card
    dom = r"""
const assert = require("node:assert/strict");
class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tagName = tag;
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    const classes = new Set();
    this.classList = {
      add: name => classes.add(name),
      remove: name => classes.delete(name),
      toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
      contains: name => classes.has(name)
    };
  }
  get childElementCount() { return this.children.length; }
  set textContent(text) { this.text = text; this.children = []; }
  get textContent() { return (this.text || "") + this.children.map(e => e.textContent ?? e).join(""); }
  set className(names) { for (const name of names.split(" ")) if (name) this.classList.add(name); }
  append(...els) { this.children.push(...els); }
  appendChild(el) { this.append(el); return el; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "class") this.className = v; }
  getAttribute(k) { return this.attributes[k] ?? null; }
  closest() { return null; }
  getBoundingClientRect() { return {left: 0, right: 1000, width: 1000, height: 600}; }
  *descendants() {
    for (const el of this.children) {
      if (el instanceof Element) { yield el; yield* el.descendants(); }
    }
  }
  querySelectorAll(sel) {
    if (sel.startsWith(".")) return [...this.descendants()].filter(el => el.classList.contains(sel.slice(1)));
    return [];
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const board = new Element("section"), sbBadge = new Element("span");
const blockedHeadCard = new Element("article");
blockedHeadCard.className = "attention-item blocked-head-card";
blockedHeadCard.dataset = { blockedHeadTask: "BLK-1" };

const ids = new Map([
  ["kanban-board", board],
  ["sidebar-inbox-count", sbBadge],
]);
const cards = [
  ["EV-1", "awaiting_acceptance", "evidence_wait", "等待运行期证据"],
  ["PARK-1", "blocked", "parked", "远期搁置"],
  ["BLK-1", "blocked", "blocked", "等待外部条件"],
  ["MERGED-1", "blocked", "parked", "已归拢"],
].map(([id, state, bucket, label]) => {
  const card = new Element("article");
  card.dataset = {
    taskId: id, state, statusBucket: bucket, search: id.toLowerCase(), bucketLabel: label,
    depends: "[]", prioNum: "20", title: id,
  };
  return card;
});
global.document = Object.assign(new EventTarget(), {
  body: new Element("body"), documentElement: new Element("html"),
  getElementById: id => ids.get(id) || null,
  querySelectorAll: sel => {
    if (sel === ".task-card") return cards;
    if (sel === "#blocked-heads-section .blocked-head-card:not(.is-resolved)") return [blockedHeadCard];
    if (sel === "#blocked-heads-section .blocked-head-card") return [blockedHeadCard];
    return board.querySelectorAll(sel);
  },
  querySelector: () => null,
  createElement: tag => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  createDocumentFragment: () => new Element("fragment"),
});
global.window = Object.assign(new EventTarget(), {
  location: new URL("https://example.invalid/?layout=board"), innerWidth: 1200,
  setTimeout: () => 1, clearTimeout() {},
});
global.requestAnimationFrame = fn => fn();
"""
    checks = r"""
assert.equal(sbBadge.textContent, "1");
const reviewCol = board.children.find(el => el.dataset.stage === "review");
const evCard = reviewCol.querySelectorAll(".kanban-card").find(el => el.dataset.taskId === "EV-1");
assert(evCard, "EV-1 should be placed in review column");
assert.equal(evCard.querySelector(".kanban-sub-badge").textContent, "等待运行期证据");

const todoCol = board.children.find(el => el.dataset.stage === "todo");
const folds = todoCol.querySelectorAll(".kanban-subfold").map(el => el.children[0].textContent);
assert.deepEqual(folds, ["等待外部条件1", "远期搁置1", "已归拢1"]);

const merged = todoCol.querySelectorAll(".kanban-card").find(el => el.dataset.taskId === "MERGED-1");
assert.equal(merged.querySelector(".kanban-sub-badge").textContent, "已归拢");

const graph = new Element("section");
const dag = window.__DCP_DAG__.createController({container: graph, cards});
dag.setScopeMode("all");
const allText = graph.textContent;
assert(allText.includes("等运行证据"), "DAG should render evidence_wait badge");
assert(allText.includes("远期搁置"), "DAG should render parked badge");

// Projected flags win even if the raw state or old rework flag disagrees.
const projectionCards = [
  {taskId: "closed", state: "ready", isTerminal: "1", rework: "1", isRework: "0"},
  {taskId: "open", state: "done", isTerminal: "0", statusBucket: "ready", isRework: "1"},
  {taskId: "open-plain", state: "done", isTerminal: "0", statusBucket: "ready", isRework: "0"},
  {taskId: "hidden", state: "ready", statusBucket: "cancelled"},
  {taskId: "old-ready", state: "ready", rework: "1", depends: '["hidden","missing"]'},
  {taskId: "old-done", state: "done", rework: "1"},
].map(dataset => ({dataset}));
const projected = window.__DCP_DAG__.createController({container: new Element("section"), cards: projectionCards});
projected.setScopeMode("all");
assert.equal(projected.getTaskRelations("closed").node.rework, false);
assert.equal(projected.getTaskRelations("open").node.rework, true);
assert.equal(projected.getTaskRelations("open").status, "待开发");
assert.equal(projected.getTaskRelations("open-plain").node.rework, false);
assert.equal(projected.getTaskRelations("open-plain").status, "待开发");
assert.equal(projected.getTaskRelations("hidden"), null);
assert.equal(projected.getTaskRelations("old-ready").node.rework, true);
assert.deepEqual(projected.getTaskRelations("old-ready").before, []);
assert.equal(projected.getTaskRelations("old-done").node.rework, false);
projected.setScopeMode("open");
assert.equal(projected.isTaskInScope("open"), true);
assert.equal(projected.isTaskInScope("closed"), false);
assert.equal(projected.isTaskInScope("old-ready"), true);
assert.equal(projected.isTaskInScope("old-done"), false);
"""
    subprocess.run(["node", "-"], input=dom + UI_JS + checks, text=True, check=True)


def test_project_overviews_count_shared_blocked_downstream_once(tmp_path, monkeypatch):
    from dataclasses import replace
    from dcp.server.routers import ui

    app = _make_app(tmp_path)
    other = replace(app.projects.get("demo").spec, project_id="other", repository_id="other")
    app.projects.register(other)
    for pid in ("demo", "other"):
        for tid, deps in (("left", ()), ("right", ()), ("join", ("left", "right")), ("goal", ("join",))):
            app.tasks.add_task(pid, TaskSpec(task_id=tid, title=tid, depends_on=deps,
                                            context={"goal_alignment": {"track": "goal"}}))
        for tid in ("left", "right"):
            app.tasks.block_task(pid, tid, reason="waiting for input")

    def capture_board(*, projects, active_project, **kwargs):
        for project in [*projects, active_project]:
            summary = project["ui_summary"]
            assert summary["goal_blocked_heads_count"] == 2
            assert {h["task_id"]: h["downstream_count"] for h in summary["goal_blocked_heads"]} == {"left": 2, "right": 2}
            assert summary["goal_blocked_downstream_count"] == 2
        return "checked project summaries"

    monkeypatch.setattr(ui, "render_board_page", capture_board)
    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200 and resp.raw_bytes == b"checked project summaries"


def test_consolidated_into_bucket_and_preland_review_ui(tmp_path: Path) -> None:
    from dataclasses import replace

    app = _make_app(tmp_path)
    cur = app.projects.get("demo").spec
    app.projects.update_config(
        replace(
            cur,
            config={
                **cur.config,
                "review": {"pre_land": {"mode": "shadow", "executor": "remote_pull"}},
            },
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-UMB", title="主归拢任务", priority=30))
    app.tasks.add_task("demo", TaskSpec(task_id="T-CHILD", title="归拢子任务", priority=60))
    app.tasks.block_task("demo", "T-CHILD", reason="consolidated_into:T-UMB")
    app.tasks.update_task_context("demo", "T-CHILD", {"consolidated_into": "T-UMB"})

    app.tasks.add_task("demo", TaskSpec(task_id="T-PL", title="合入前评审中任务", priority=20))
    app.tasks.add_task("demo", TaskSpec(task_id="T-REJ", title="合入前打回任务", priority=25))

    from dcp.core.db import PRE_LAND_QUEUE, PRE_LAND_REPORT

    app.db.kv_cas_put(
        "demo",
        PRE_LAND_QUEUE,
        "1" * 64,
        {
            "fingerprint": "1" * 64,
            "task_id": "T-PL",
            "operation_id": "op-pl",
            "commit_sha": "a" * 40,
            "status": "claimed",
            "mode": "shadow",
            "claimed_by": "runner-1",
            "lease_until": 9999999999.0,
            "created_at": 200.0,
            "updated_at": 200.0,
        },
        now=200.0,
    )
    app.db.kv_cas_put(
        "demo",
        PRE_LAND_REPORT,
        "2" * 64,
        {
            "fingerprint": "2" * 64,
            "task_id": "T-REJ",
            "operation_id": "op-rej",
            "commit_sha": "b" * 40,
            "verdict": "reject",
            "mode": "shadow",
            "would_block": True,
            "elapsed_s": 42.0,
            "created_at": 190.0,
        },
        now=190.0,
    )

    assert app.tasks.get("demo", "T-CHILD").state == "blocked"
    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    html = resp.raw_bytes.decode("utf-8")

    # Consolidated child is folded under parked ("已归拢") rather than external blocker ("等待外部条件")
    assert 'data-task-id="T-CHILD"' in html
    assert 'data-task-id="T-CHILD" data-state="blocked" data-block-kind="external_wait"' in html
    assert 'data-status-bucket="parked" data-bucket-label="已归拢"' in html
    assert "已归拢至 T-UMB" in html

    # Pre-land panel & task card attributes are surfaced cleanly
    assert 'id="pre-land-review-panel"' in html
    assert "影子观察（不阻断合入）" in html
    assert "合入前复审中" in html
    assert 'data-preland-status="claimed" data-preland-label="合入前复审中"' in html
    assert 'data-preland-status="reject" data-preland-label="合入前打回"' in html


def _review_card(status, *, wait_hours=6):
    result = render_status_and_review_panel(
        active_pid="demo", tasks=[], acceptance_status={}, pre_land_status=status,
        acc_pol={}, acc_trg={"batch_size": 10, "max_wait_hours": wait_hours},
        acc_ip=None, last_rep=None, run_state_reported=True, trigger_reported=True,
        reviewing_cnt=0, queued_cnt=1, manual_cnt=0, ts_now=1000,
    )
    return ET.fromstring(result.review_panel_html)


@pytest.mark.parametrize(("hours", "expected"), [(0.0833, "5 分钟"), (1, "1 小时"), (6, "6 小时")])
def test_review_wait_threshold_units(hours, expected):
    card = _review_card(None, wait_hours=hours)
    assert f"满 10 个或最早一项等满 {expected}可启动" in "".join(card.find("summary").itertext())


def test_pre_land_queue_and_history_show_distinct_rows_for_same_task():
    card = _review_card({
        "mode": "gated", "executor": "remote_pull",
        "queue_counts": {"pending": 1, "claimed": 1, "completed": 2, "failed": 1},
        "queue": [
            {"task_id": "T-2", "status": "pending", "created_at": 820},
            {"task_id": "T-3", "status": "completed"},
            {"task_id": "T-1", "status": "claimed", "commit_sha": "a" * 40,
             "claimed_by": "worker<&>", "created_at": 820, "updated_at": 940},
        ],
        "summary": {"total_reviews": 1, "verdict_counts": {"error": 1}},
        "reviews": [{"task_id": "T-1", "verdict": "error", "infra_reason": "timeout",
                     "commit_sha": "b" * 40, "recorded_at": 400, "worker_id": "old-slot",
                     "findings_count": 2}],
    })
    panel = card.find('.//*[@id="pre-land-review-panel"]')
    queue, history = panel.findall("section")
    assert [queue.findtext("h5"), history.findtext("h5")] == ["当前预审队列", "最近预审记录"]
    assert "评审中 1 · 排队 1 · 已完成 2 · 失败 1" in "".join(queue.itertext())
    claimed, pending = queue.findall("ul/li")
    for row, tid, label in [(claimed, "T-1", "评审中"), (pending, "T-2", "排队中")]:
        assert row.findtext('.//code[@class="tid"]') == tid
        assert label in row.itertext()
    for value in ("aaaaaaaa", "worker<&>", "1 分钟前"):
        assert value in claimed.itertext()
    assert "3 分钟前" in pending.itertext()
    record, = history.findall("ul/li")
    for value in ("T-1", "等待超时", "bbbbbbbb", "old-slot", "2 项问题", "10 分钟前"):
        assert value in record.itertext()


@pytest.mark.parametrize(("mode", "executor", "mode_label", "executor_label"), [
    ("gated", "remote_pull", "门禁拦截", "远程拉取"),
    ("enforce", "local", "门禁拦截", "本地执行"),
    ("shadow", "remote_pull", "影子观察（不阻断合入）", "远程拉取"),
])
def test_pre_land_verdict_totals_and_mode_specific_badges(mode, executor, mode_label, executor_label):
    verdicts = ["error", "infra_error", "uncertain", "reject", "pass", "needs_human"]
    card = _review_card({
        "mode": mode, "executor": executor,
        "summary": {
            "total_reviews": 104, "would_block_count": 78,
            "verdict_counts": {"pass": 26, "reject": 26, "needs_human": 2,
                               "error": 30, "infra_error": 15, "uncertain": 5},
        },
        "reviews": [
            {"task_id": f"T-{i}", "verdict": verdict, "would_block": verdict != "pass",
             "infra_reason": "timeout" if verdict == "infra_error" else None}
            for i, verdict in enumerate(verdicts)
        ],
    })
    panel = card.find('.//*[@id="pre-land-review-panel"]')
    assert mode_label in panel.findtext("p") and executor_label in panel.findtext("p")
    queue, history = panel.findall("section")
    assert "当前无排队或进行中的预审" in queue.itertext()
    stats = history.findtext("p")
    assert "累计 104 次（通过 26 / 打回 26 / 需人工 2 / 异常/超时 45 / 结果待定 5）" in stats
    assert ("拟拦截 78 次" in stats) == (mode == "shadow")
    rows = history.findall("ul/li")
    assert len(rows) == 5
    expected = [("预审异常", "st-blocked"), ("等待超时", "st-blocked"), ("结果待定", "st-blocked"),
                ("打回", "st-escalated"), ("通过", "st-done")]
    for row, (label, style) in zip(rows, expected, strict=True):
        assert row.findtext(f'.//span[@class="badge {style}"]') == label
        assert ("拟拦截" in row.itertext()) == (mode == "shadow" and label != "通过")
    if mode != "shadow":
        assert "拟拦截" not in "".join(panel.itertext())


def test_pre_land_needs_human_verdict():
    card = _review_card({
        "mode": "gated", "summary": {"total_reviews": 1, "verdict_counts": {"needs_human": 1}},
        "reviews": [{"task_id": "T-1", "verdict": "needs_human"}],
    })
    assert card.findtext('.//section/ul/li//span[@class="badge st-escalated"]') == "需人工"


@pytest.mark.parametrize(("hours", "total", "expected"), [
    (2.0, 0, "近 2 小时：暂无预审记录"),
    (2.0, 8, "近 2 小时：8 次（通过 2 / 打回 4 / 异常 2，超时率 12.5%） · 多次打回 2 项"),
    (0.5, 0, "近 30 分钟：暂无预审记录"),
])
def test_pre_land_window_health_precedes_cumulative_stats(hours, total, expected):
    card = _review_card({
        "mode": "gated",
        "summary": {"total_reviews": 30, "verdict_counts": {"pass": 10, "reject": 10, "error": 10}},
        "recent_window": {
            "window_hours": hours, "total_reviews": total,
            "verdict_counts": {"pass": 2, "reject": 4, "error": 1, "infra_error": 1} if total else {},
            "timeout_rate": 0.125 if total else None,
            "multi_reject_tasks": [{"task_id": "A", "rejects": 2}, {"task_id": "B", "rejects": 2}] if total else [],
        },
    })
    history = card.find('.//*[@id="pre-land-review-panel"]/section[@aria-labelledby="pre-land-history-title"]')
    recent, cumulative = history.findall("p")[:2]
    assert recent.text == expected
    assert cumulative.text == "累计 30 次（通过 10 / 打回 10 / 异常/超时 10 / 结果待定 0）"
