"""Tests for dual-mode Worker (`--limit 4`) & Closed-Loop Control-Theory Goal Prompt modal."""

from __future__ import annotations

import html as html_lib
import json
import re
import subprocess
from pathlib import Path

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.ui import ASSETS, UI_CSS, UI_JS, render_board_page
from dcp.server.ui.chrome import build_worker_prompt as chrome_build_worker_prompt
from dcp.server.ui.prompt_templates import (
    build_goal_prompt,
    build_worker_prompt,
    collect_goal_prompt_targets,
)


def _assert_strict_csp(doc: str) -> None:
    assert 'style="' not in doc
    assert "onclick=" not in doc
    scripts = re.findall(r"<script\b[^>]*>", doc, re.IGNORECASE)
    assert len(scripts) == 2
    assert re.fullmatch(r'<script src="/ui/assets/theme\.js\?v=[0-9a-f]{16}">', scripts[0])
    assert re.fullmatch(r'<script src="/ui/assets/app\.js\?v=[0-9a-f]{16}" defer>', scripts[1])


def _extract_prompt_config(doc: str) -> dict:
    m = re.search(
        r'<textarea class="hidden" id="worker-prompt-config" readonly>(.*?)</textarea>',
        doc,
        re.DOTALL,
    )
    assert m is not None, "missing #worker-prompt-config JSON seed"
    return json.loads(html_lib.unescape(m.group(1)))


def test_worker_prompt_default_limit_4_and_chrome_reexport() -> None:
    assert chrome_build_worker_prompt is build_worker_prompt

    auto_prompt = build_worker_prompt("demo", default_branch="trunk")
    assert "dcp guide --project demo" in auto_prompt
    assert "dcp task next --project demo --limit 4" in auto_prompt
    assert "--limit 1" not in auto_prompt
    assert "`paths`" in auto_prompt and "owned_paths" not in auto_prompt
    assert "dcp task claim --project demo --id <TASK_ID> --worktree --harness <HARNESS>" in auto_prompt
    assert "--author-model <MODEL>" in auto_prompt
    assert "cd <worktree_path>" in auto_prompt
    assert "dcp task context --project demo --id <TASK_ID>" in auto_prompt
    assert "dcp land --project demo --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>" in auto_prompt
    assert "git push <remote> HEAD:refs/staging/<TASK_ID>" in auto_prompt
    assert "--option " in auto_prompt
    assert "严禁直接推送 `trunk`" in auto_prompt
    assert "compound_lessons" not in auto_prompt
    assert "--catalog-governance-reason" not in auto_prompt
    assert "合入前预审" not in auto_prompt

    targeted = build_worker_prompt(
        "demo",
        delivery_mode="github_pr",
        task_id="CORE-42",
        has_compound=True,
        has_goal_catalog=True,
        has_pre_land_review=True,
    )
    assert "dcp task next" not in targeted
    assert "dcp task claim --project demo --id CORE-42 --worktree --harness <HARNESS>" in targeted
    assert "dcp task context --project demo --id CORE-42" in targeted
    assert "dcp land --project demo --pr <PR_NUMBER> --task CORE-42 --commit HEAD --wait" in targeted
    assert "dcp task escalate --project demo --id CORE-42" in targeted
    assert "dcp task block --project demo --id CORE-42" in targeted
    assert (
        'dcp task escalate --project demo --id CORE-42 --claim-token <CLAIM_TOKEN> --reason "<原因>" --question "<问题>"'
        in targeted
    )
    assert (
        'dcp task block --project demo --id CORE-42 --claim-token <CLAIM_TOKEN> --reason "<阻塞与恢复条件>"'
        in targeted
    )
    assert "task.claim_token" in auto_prompt
    assert "--claim-token <CLAIM_TOKEN>" in auto_prompt
    assert (
        'dcp task escalate --project demo --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason "<原因>" --question "<问题>"'
        in auto_prompt
    )
    assert (
        'dcp task block --project demo --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason "<阻塞与恢复条件>"'
        in auto_prompt
    )
    assert "compound_lessons" in targeted
    assert "--catalog-governance-reason" in targeted
    assert "合入前预审返回返工意见" in targeted


def test_goal_prompt_follows_5_part_closed_loop_control_theory() -> None:
    prompt = build_goal_prompt(
        "demo",
        goal_name="Release Gate",
        anchor_task_ids=("OPS-603", "OPS-95"),
        goal_description="全链路回归与发布准入闭环",
        default_branch="release",
        delivery_mode="local_main",
        has_compound=True,
        has_goal_catalog=True,
        has_pre_land_review=True,
    )
    for heading in (
        "## 1. Goal（期望终态 / Reference State）",
        "## 2. Evaluation（闭环观测 / Feedback）",
        "## 3. Controller（调度与 Multi-Agent 并行执行）",
        "## 4. Constraints（运行约束）",
        "## 5. Termination（终止条件）",
    ):
        assert heading in prompt

    # 1. Goal
    assert "项目：`demo`" in prompt
    assert "Release Gate" in prompt
    assert "OPS-603, OPS-95" in prompt
    assert "全链路回归与发布准入闭环" in prompt
    assert "经验证的 `done`" in prompt
    # 2. Evaluation
    assert "dcp task progress --project demo" in prompt
    assert "dcp task next --project demo --limit 4 --anchor OPS-603,OPS-95" in prompt
    assert "dcp status --project demo" in prompt
    assert "dcp status --project demo --operation <OP_ID>" in prompt
    # 3. Controller & Multi-Agent parallelism
    assert "2–4 个子代理/Worker" in prompt
    assert "dcp task claim --project demo --id <TASK_ID> --worktree" in prompt
    assert "dcp res" in prompt
    assert "dcp land --project demo --task <TASK_ID> --commit HEAD --wait" in prompt
    assert "git push <remote> HEAD:refs/staging/<TASK_ID>" in prompt
    # 4. Constraints
    assert "dcp guide --project demo" in prompt
    assert "AGENTS.md" in prompt
    assert "`paths`" in prompt and "owned_paths" not in prompt
    assert "严禁直接推送受保护分支 `release`" in prompt
    assert "compound_lessons" in prompt
    assert "--catalog-governance-reason" in prompt
    assert "合入前预审返回返工意见" in prompt
    assert "dcp task escalate --project demo" in prompt
    assert (
        'dcp task escalate --project demo --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason "<原因>" --question "<问题>"'
        in prompt
    )
    assert (
        'dcp task block --project demo --id <TASK_ID> --claim-token <CLAIM_TOKEN> --reason "<阻塞与恢复条件>"'
        in prompt
    )
    assert (
        'dcp task escalate --project demo --id <TASK_ID> --reason "<原因>" --question "<问题>"'
        in prompt
    )
    assert "已领取任务（claimed）" in prompt
    assert "未领取任务的协调升级（unclaimed）" in prompt
    assert "task.claim_token" in prompt
    # 5. Termination
    assert "- (a)" in prompt and "- (b)" in prompt and "- (c)" in prompt
    assert "禁止提前停止" in prompt

    # Conditional sections stay absent when disabled; GitHub PR land syntax works and never pushes refs/staging
    plain_gh = build_goal_prompt(
        "gh-proj",
        anchor_task_ids=("REL-1",),
        delivery_mode="github_pr",
    )
    assert "dcp land --project gh-proj --pr <PR_NUMBER> --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>" in plain_gh
    assert "refs/staging" not in plain_gh
    assert "PR 分支" in plain_gh
    assert "compound_lessons" not in plain_gh
    assert "--catalog-governance-reason" not in plain_gh
    assert "预审返工" not in plain_gh
    assert "DAG 前置闭包" in plain_gh
    assert "milestone_views.views" not in plain_gh

    # Hybrid milestone view preserves milestone_id + anchors + supplemental labels + exclude_labels + task_ids parity
    hybrid = build_goal_prompt(
        "demo",
        goal_name="Release v1",
        milestone_id="release-v1",
        anchor_task_ids=("OPS-603", "OPS-95"),
        include_labels=("scope:v1", "area:runtime"),
        exclude_labels=("post-gate", "deferred"),
    )
    assert "dcp task next --project demo --limit 4 --milestone release-v1" in hybrid
    assert "<TARGET_TASK_ID>" not in hybrid
    assert "里程碑 ID：`release-v1`" in hybrid
    assert "锚点：`OPS-603, OPS-95`" in hybrid
    assert "补充标签：`scope:v1, area:runtime`" in hybrid
    assert "排除标签：`post-gate, deferred`" in hybrid
    assert "绝不移除锚点 DAG 依赖闭包内的任务" in hybrid
    assert 'milestone_views.views` 中 `id == "release-v1"` 的 `task_ids`' in hybrid
    assert "禁止认领全项目队列中不属于 `task_ids` 的范围外任务" in hybrid
    assert 'milestone_views.views`（`id == "release-v1"`）的权威 `task_ids` 全部验证为 `done`' in hybrid

    # Label-only milestone view includes milestone_id, labels, exclude_labels and task_ids parity without placeholder
    label_only = build_goal_prompt(
        "demo",
        goal_name="V2 Wave",
        milestone_id="v2-wave",
        include_labels=("phase:v2",),
        exclude_labels=("post-gate",),
    )
    assert "phase:v2" in label_only
    assert "post-gate" in label_only
    assert "里程碑 ID：`v2-wave`" in label_only
    assert 'milestone_views.views` 中 `id == "v2-wave"`' in label_only
    assert "<TARGET_TASK_ID>" not in label_only

    # Empty direct build_goal_prompt never exposes a copyable <TARGET_TASK_ID> placeholder
    empty_goal = build_goal_prompt("demo")
    assert "<TARGET_TASK_ID>" not in empty_goal
    assert "请先填写目标任务 ID" in empty_goal


def test_collect_goal_prompt_targets_merges_milestones_and_uncovered_highlights_secret_free() -> None:
    milestone_views_data = {
        "views": [
            {
                "id": "v2-wave",
                "name": "V2 Wave",
                "description": "Label-scoped wave",
                "default": False,
                "anchor_tasks": [],
                "include_labels": ["phase:v2"],
                "exclude_labels": ["post-gate"],
            },
            {
                "id": "release-gate",
                "name": "Release Gate",
                "description": "Primary release anchor closure",
                "default": True,
                "anchor_tasks": ["OPS-603", "OPS-95"],
                "include_labels": [],
                "exclude_labels": [],
            },
            {
                "id": "hybrid-gate",
                "name": "Hybrid Gate",
                "description": "Anchors plus supplemental labels",
                "default": False,
                "anchor_tasks": ["OPS-603"],
                "include_labels": ["scope:v1"],
                "exclude_labels": ["deferred"],
            },
        ]
    }
    tasks = [
        {
            "task_id": "OPS-603",
            "title": "Covered anchor already in milestone",
            "state": "ready",
            "priority": 10,
            "context": {
                "labels": ["dag:highlight:Gate"],
                "claim_token": "SECRET-TOKEN-DO-NOT-LEAK",
            },
        },
        {
            "task_id": "CORE-88",
            "title": "Open highlighted milestone task",
            "state": "claimed",
            "priority": 20,
            "context": {
                "labels": ["dag:highlight:Phase-1"],
                "claim_token": "SECRET-CLAIM-88",
                "owner_thread": "private-session-xyz",
            },
        },
        {
            "task_id": "UI-12",
            "title": "Done highlighted task",
            "state": "done",
            "priority": 30,
            "labels": ["dag:highlight"],
            "context": {},
        },
        {
            "task_id": "OPS-99",
            "title": "Cancelled highlighted task",
            "state": "cancelled",
            "priority": 10,
            "labels": ["dag:highlight:Ignored"],
            "context": {},
        },
    ]

    targets = collect_goal_prompt_targets(tasks, milestone_views_data)
    assert [t["id"] for t in targets] == [
        "milestone:release-gate",
        "milestone:v2-wave",
        "milestone:hybrid-gate",
        "highlight:CORE-88",
        "highlight:UI-12",
    ]
    assert targets[0]["milestone_id"] == "release-gate"
    assert targets[0]["option_label"] == "Release Gate (OPS-603, OPS-95)"
    assert targets[0]["anchor_task_ids"] == ["OPS-603", "OPS-95"]
    assert targets[0]["exclude_labels"] == []
    assert targets[1]["milestone_id"] == "v2-wave"
    assert targets[1]["option_label"] == "V2 Wave (phase:v2)"
    assert targets[1]["include_labels"] == ["phase:v2"]
    assert targets[1]["exclude_labels"] == ["post-gate"]
    assert targets[2]["milestone_id"] == "hybrid-gate"
    assert targets[2]["anchor_task_ids"] == ["OPS-603"]
    assert targets[2]["include_labels"] == ["scope:v1"]
    assert targets[2]["exclude_labels"] == ["deferred"]
    assert targets[2]["option_label"] == "Hybrid Gate (OPS-603 + scope:v1)"
    assert targets[3]["anchor_task_ids"] == ["CORE-88"]
    assert "Phase-1" in targets[3]["option_label"]
    # Covered anchor OPS-603 and cancelled OPS-99 must not appear as highlight targets
    assert all(t["id"] != "highlight:OPS-603" for t in targets)
    assert all(t["id"] != "highlight:OPS-99" for t in targets)
    serialized = json.dumps(targets, ensure_ascii=False)
    assert "SECRET-TOKEN-DO-NOT-LEAK" not in serialized
    assert "SECRET-CLAIM-88" not in serialized
    assert "private-session-xyz" not in serialized


def test_board_http_renders_dual_mode_modal_with_dynamic_targets_and_strict_csp(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="local",
            repository_id="local:demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "milestone_views": [
                    {
                        "id": "release-v1",
                        "name": 'Release v1 </textarea><script>alert(1)</script>',
                        "description": 'Verify closure <img src=x onerror="alert(2)">',
                        "anchor_tasks": ["REL-1", "OPS-2"],
                        "include_labels": ["scope:v1"],
                        "exclude_labels": ["post-gate"],
                        "default": True,
                    }
                ],
            },
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="REL-1", title="Release Anchor", priority=10))
    app.tasks.add_task("demo", TaskSpec(task_id="OPS-2", title="Ops Gate", priority=20))
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="CORE-9",
            title="Critical Core Milestone",
            priority=15,
            labels=("dag:highlight:Core",),
        ),
    )

    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    doc = resp.raw_bytes.decode("utf-8")
    _assert_strict_csp(doc)

    # Dual-mode controls present and XSS-escaped
    assert 'id="prompt-tab-worker"' in doc
    assert 'id="prompt-tab-goal"' in doc
    assert "常规并行 Worker" in doc
    assert "目标闭环 Goal Prompt" in doc
    assert 'id="worker-prompt-goal-select"' in doc
    assert 'id="worker-prompt-goal-task-id"' in doc
    assert 'id="worker-prompt-goal-error"' in doc
    assert 'id="worker-prompt-task-id"' in doc
    assert "<script>alert(1)</script>" not in doc
    assert '<img src=x onerror="alert(2)">' not in doc

    cfg = _extract_prompt_config(doc)
    assert cfg["project_id"] == "demo"
    assert cfg["default_mode"] == "worker"
    assert "dcp task next --project demo --limit 4" in cfg["worker"]["auto"]
    assert "__TASK_ID__" in cfg["worker"]["targeted"]
    assert "__TARGET_ID__" in cfg["goal"]["custom_template"]
    assert [t["id"] for t in cfg["goal"]["targets"]] == ["milestone:release-v1", "highlight:CORE-9"]
    ms_target = cfg["goal"]["targets"][0]
    assert ms_target["milestone_id"] == "release-v1"
    assert ms_target["include_labels"] == ["scope:v1"]
    assert ms_target["exclude_labels"] == ["post-gate"]
    assert "REL-1, OPS-2" in ms_target["prompt"]
    assert "scope:v1" in ms_target["prompt"]
    assert "post-gate" in ms_target["prompt"]
    assert 'id == "release-v1"' in ms_target["prompt"]
    assert "task_ids" in ms_target["prompt"]
    assert "CORE-9" in cfg["goal"]["targets"][1]["prompt"]
    assert "milestone_views.views" not in cfg["goal"]["targets"][1]["prompt"]


def test_board_without_milestones_still_exposes_custom_goal_prompt_mode() -> None:
    proj = {"project_id": "plain", "provider": "local", "default_branch": "main", "config": {}}
    doc = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=[],
        progress={"total": 0},
        ready_next_ids=set(),
        operations=[],
        health={"status": "ok"},
    )
    _assert_strict_csp(doc)
    assert 'id="prompt-tab-goal"' in doc
    assert 'id="worker-prompt-goal-select"' in doc
    assert 'id="worker-prompt-goal-task-id"' in doc
    cfg = _extract_prompt_config(doc)
    assert cfg["goal"]["targets"] == []
    assert cfg["goal"]["default_target_id"] == "__custom__"
    assert "__TARGET_ID__" in cfg["goal"]["custom_template"]


def test_modular_assets_bundled_and_prompt_modal_js_behavior() -> None:
    # 1. Modular CSS & JS loaded via static.py
    assert ".prompt-mode-switch" in ASSETS["settings.css"].data.decode("utf-8")
    assert ".prompt-mode-switch" in UI_CSS
    assert "worker-prompt-config" in ASSETS["app.js"].data.decode("utf-8")
    assert "worker-prompt-config" in UI_JS

    # 2. Full UI_JS passes `node --check`
    chk = subprocess.run(["node", "--check"], input=UI_JS, text=True, capture_output=True)
    assert chk.returncode == 0, chk.stderr

    # 3. Execute prompt_modal.js in Node VM against rendered config
    proj = {
        "project_id": "demo",
        "provider": "local",
        "default_branch": "main",
        "config": {},
    }
    tasks = [
        {"task_id": "REL-9", "title": "Release Signoff", "state": "pending", "priority": 10, "context": {}},
        {
            "task_id": "CORE-7",
            "title": "Highlighted Core",
            "state": "ready",
            "priority": 15,
            "labels": ["dag:highlight:Core"],
            "context": {},
        },
    ]
    mv_data = {
        "views": [
            {
                "id": "rel-v1",
                "name": "Release v1",
                "description": "Ship v1 cleanly",
                "default": True,
                "anchor_tasks": ["REL-9"],
                "include_labels": [],
            }
        ]
    }
    doc = render_board_page(
        projects=[proj],
        active_project=proj,
        tasks=tasks,
        progress={"total": 2, "milestone_views": mv_data},
        ready_next_ids={"CORE-7"},
        operations=[],
        health={"status": "ok"},
    )
    cfg = _extract_prompt_config(doc)
    module_js = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "dcp"
        / "server"
        / "ui"
        / "assets"
        / "modules"
        / "prompt_modal.js"
    ).read_text(encoding="utf-8")

    node_harness = """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const payload = JSON.parse(process.argv[1]);
const script = require("node:fs").readFileSync(0, "utf8");

class ClassList {
  constructor(initial = []) { this.set = new Set(initial); }
  toggle(cls, force) {
    const on = force === undefined ? !this.set.has(cls) : Boolean(force);
    if (on) this.set.add(cls); else this.set.delete(cls);
  }
  add(cls) { this.set.add(cls); }
  contains(cls) { return this.set.has(cls); }
}

class FakeEl {
  constructor(id, { classes = [], dataset = {}, value = "", textContent = "" } = {}) {
    this.id = id;
    this.classList = new ClassList(classes);
    this.dataset = { ...dataset };
    this.value = value;
    this.textContent = textContent;
    this.attrs = {};
    this.focused = false;
    this.disabled = false;
    this.closed = 0;
    this.parent = null;
    this._listeners = [];
  }
  addEventListener(type, fn, capture = false) {
    const useCapture = typeof capture === "boolean" ? capture : Boolean(capture?.capture);
    this._listeners.push({ type, fn, capture: useCapture });
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.defaultPrevented = false;
    ev._stopped = false;
    ev._immediateStopped = false;
    ev.preventDefault = () => { ev.defaultPrevented = true; };
    ev.stopPropagation = () => { ev._stopped = true; };
    ev.stopImmediatePropagation = () => { ev._stopped = true; ev._immediateStopped = true; };

    const chain = [];
    for (let cur = this; cur; cur = cur.parent) chain.unshift(cur);

    // Capture phase (ancestors -> parent)
    for (let i = 0; i < chain.length - 1 && !ev._stopped; i++) {
      const node = chain[i];
      for (const l of node._listeners) {
        if (l.type === ev.type && l.capture) {
          l.fn(ev);
          if (ev._immediateStopped) break;
        }
      }
    }
    if (ev._stopped) return !ev.defaultPrevented;

    // Target phase
    for (const l of this._listeners) {
      if (l.type === ev.type) {
        l.fn(ev);
        if (ev._immediateStopped) break;
      }
    }
    if (ev._stopped) return !ev.defaultPrevented;

    // Bubble phase (parent -> root)
    for (let i = chain.length - 2; i >= 0 && !ev._stopped; i--) {
      const node = chain[i];
      for (const l of node._listeners) {
        if (l.type === ev.type && !l.capture) {
          l.fn(ev);
          if (ev._immediateStopped) break;
        }
      }
    }
    return !ev.defaultPrevented;
  }
  closest(sel) {
    if (sel === "#" + this.id) return this;
    return this.parent ? this.parent.closest(sel) : null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  focus() { this.focused = true; }
  close() { this.closed += 1; }
}

const tabWorker = new FakeEl("prompt-tab-worker", { classes: ["is-active"], dataset: { promptMode: "worker" } });
const tabGoal = new FakeEl("prompt-tab-goal", { dataset: { promptMode: "goal" } });
const workerPanel = new FakeEl("prompt-panel-worker");
const goalPanel = new FakeEl("prompt-panel-goal", { classes: ["hidden"] });
const workerInput = new FakeEl("worker-prompt-task-id");
const goalSelect = new FakeEl("worker-prompt-goal-select", { value: "milestone:rel-v1" });
const goalInput = new FakeEl("worker-prompt-goal-task-id");
const goalError = new FakeEl("worker-prompt-goal-error", { classes: ["hidden"], textContent: "请先填写目标任务 ID" });
const goalMeta = new FakeEl("worker-prompt-goal-meta", { classes: ["hidden"] });
const copyBtn = new FakeEl("btn-copy-prompt");
const statusToast = new FakeEl("status-toast");
const configEl = new FakeEl("worker-prompt-config", { value: JSON.stringify(payload) });
const promptText = new FakeEl("worker-prompt-text", {
  dataset: { autoTemplate: payload.worker.auto, targetedTemplate: payload.worker.targeted },
  textContent: payload.worker.auto,
});
const dlg = new FakeEl("dlg-worker-prompt", { dataset: { promptMode: "worker" } });
copyBtn.parent = dlg;
dlg.querySelectorAll = (sel) => (sel === "[data-prompt-mode]" ? [tabWorker, tabGoal] : []);

// Simulate app.js:3826 bubble/target listener registered before prompt_modal.js runs
let legacyAppJsCopyCalls = 0;
copyBtn.addEventListener("click", () => {
  legacyAppJsCopyCalls += 1;
});

const copiedHistory = [];
let failClipboard = false;
const navigator = {
  clipboard: {
    writeText: async (txt) => {
      if (failClipboard) throw new Error("clipboard denied");
      copiedHistory.push(txt);
    },
  },
};

const byId = new Map([
  [dlg.id, dlg], [configEl.id, configEl], [promptText.id, promptText],
  [workerPanel.id, workerPanel], [goalPanel.id, goalPanel],
  [workerInput.id, workerInput], [goalSelect.id, goalSelect],
  [goalInput.id, goalInput], [goalError.id, goalError], [goalMeta.id, goalMeta],
  [copyBtn.id, copyBtn], [statusToast.id, statusToast],
]);
const document = { getElementById: (id) => byId.get(id) || null };

vm.runInContext(
  script,
  vm.createContext({ document, navigator, Event, Map, Set, Array, JSON, String, Boolean, Error })
);

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
}

(async () => {
  // 1. Initial worker mode uses --limit 4 and enables copy
  assert.equal(dlg.dataset.promptMode, "worker");
  assert.match(promptText.textContent, /--limit 4/);
  assert.equal(workerPanel.classList.contains("hidden"), false);
  assert.equal(goalPanel.classList.contains("hidden"), true);
  assert.equal(copyBtn.disabled, false);
  assert.equal(goalError.classList.contains("hidden"), true);

  // Copy in Worker auto mode preempts app.js listener and shows Worker receipt
  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(legacyAppJsCopyCalls, 0);
  assert.equal(copiedHistory.length, 1);
  assert.match(copiedHistory[0], /--limit 4/);
  assert.equal(statusToast.textContent, "已复制 Worker 执行指令");
  assert.equal(statusToast.classList.contains("error"), false);
  assert.equal(dlg.closed, 1);

  // 2. Targeted worker task ID substitution + targeted Worker receipt + blank restores auto-claim
  workerInput.value = "CORE-77";
  workerInput.dispatchEvent({ type: "input" });
  assert.match(promptText.textContent, /--id CORE-77/);
  assert.doesNotMatch(promptText.textContent, /--limit 4/);
  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(statusToast.textContent, "已复制 Worker 执行指令（CORE-77）");
  assert.equal(dlg.closed, 2);

  workerInput.value = "";
  workerInput.dispatchEvent({ type: "input" });
  assert.match(promptText.textContent, /--limit 4/);
  assert.equal(copyBtn.disabled, false);

  // 3. Switch to Goal tab -> default milestone selected + description shown + Goal receipt
  tabGoal.dispatchEvent({ type: "click" });
  assert.equal(dlg.dataset.promptMode, "goal");
  assert.equal(tabGoal.classList.contains("is-active"), true);
  assert.equal(tabGoal.attrs["aria-selected"], "true");
  assert.equal(workerPanel.classList.contains("hidden"), true);
  assert.equal(goalPanel.classList.contains("hidden"), false);
  assert.match(promptText.textContent, /Release v1/);
  assert.match(promptText.textContent, /REL-9/);
  assert.equal(goalMeta.textContent, "Ship v1 cleanly");
  assert.equal(goalMeta.classList.contains("hidden"), false);
  assert.equal(copyBtn.disabled, false);
  assert.equal(goalError.classList.contains("hidden"), true);

  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(legacyAppJsCopyCalls, 0);
  assert.equal(statusToast.textContent, "已复制 Goal 闭环指令（Release v1）");
  assert.equal(statusToast.classList.contains("error"), false);
  assert.equal(dlg.closed, 3);

  // 4. Switch dropdown to highlighted DAG task
  goalSelect.value = "highlight:CORE-7";
  goalSelect.dispatchEvent({ type: "change" });
  assert.match(promptText.textContent, /CORE-7/);
  assert.doesNotMatch(promptText.textContent, /REL-9/);

  // 5. Type custom target IDs -> switches to __custom__, substitutes normalized IDs, Goal custom receipt
  goalInput.value = "OPS-10， OPS-20  OPS-10";
  goalInput.dispatchEvent({ type: "input" });
  assert.equal(goalSelect.value, "__custom__");
  assert.match(promptText.textContent, /OPS-10, OPS-20/);
  assert.match(promptText.textContent, /--anchor 'OPS-10, OPS-20'/);
  assert.equal(goalMeta.classList.contains("hidden"), true);
  assert.equal(copyBtn.disabled, false);
  assert.equal(goalError.classList.contains("hidden"), true);
  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(statusToast.textContent, "已复制 Goal 闭环指令（OPS-10, OPS-20）");
  assert.equal(dlg.closed, 4);

  // 6. Empty custom input -> inline hint shown, copy disabled, NEVER exposes <TARGET_TASK_ID>
  goalInput.value = "";
  goalInput.dispatchEvent({ type: "input" });
  assert.doesNotMatch(promptText.textContent, /<TARGET_TASK_ID>/);
  assert.equal(promptText.classList.contains("is-empty"), true);
  assert.equal(copyBtn.disabled, true);
  assert.equal(copyBtn.attrs["aria-disabled"], "true");
  assert.equal(goalError.classList.contains("hidden"), false);
  assert.equal(goalError.textContent, "请先填写目标任务 ID");
  assert.equal(goalInput.classList.contains("is-invalid"), true);
  assert.equal(goalInput.attrs["aria-invalid"], "true");

  // Even a forced click while empty custom goal does NOT copy, does NOT close, and preempts app.js
  const beforeCount = copiedHistory.length;
  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(legacyAppJsCopyCalls, 0);
  assert.equal(copiedHistory.length, beforeCount);
  assert.equal(dlg.closed, 4);
  assert.equal(statusToast.textContent, "请先填写目标任务 ID");
  assert.equal(statusToast.classList.contains("error"), true);

  // 7. Re-select milestone restores milestone Goal Prompt, clears custom input & error, re-enables copy
  goalInput.value = "TEMP-1";
  goalSelect.value = "milestone:rel-v1";
  goalSelect.dispatchEvent({ type: "change" });
  assert.equal(goalInput.value, "");
  assert.match(promptText.textContent, /Release v1/);
  assert.equal(copyBtn.disabled, false);
  assert.equal(goalError.classList.contains("hidden"), true);
  assert.equal(goalInput.classList.contains("is-invalid"), false);

  // 8. Clipboard failure shows fallback error notice and keeps dialog open
  failClipboard = true;
  copyBtn.dispatchEvent({ type: "click" });
  await flushMicrotasks();
  assert.equal(legacyAppJsCopyCalls, 0);
  assert.equal(dlg.closed, 4);
  assert.equal(statusToast.classList.contains("error"), true);
  assert.match(statusToast.textContent, /手动全选复制/);
  failClipboard = false;

  // 9. Switch back to Worker mode -> blank input keeps auto-claim & copy enabled
  goalSelect.value = "__custom__";
  goalSelect.dispatchEvent({ type: "change" });
  assert.equal(copyBtn.disabled, true);
  tabWorker.dispatchEvent({ type: "click" });
  assert.equal(dlg.dataset.promptMode, "worker");
  assert.match(promptText.textContent, /--limit 4/);
  assert.equal(copyBtn.disabled, false);
  assert.equal(goalError.classList.contains("hidden"), true);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run(
        ["node", "-e", node_harness, json.dumps(cfg, ensure_ascii=False)],
        input=module_js,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr


def test_prompt_embedded_dcp_commands_parse_with_real_cli() -> None:
    from dcp.cli.main import build_parser
    from test_docs_as_caller import argv, examples

    parser = build_parser()
    samples = [
        build_worker_prompt("demo"),
        build_worker_prompt("demo", task_id="CORE-1", delivery_mode="github_pr"),
        build_goal_prompt(
            "demo",
            goal_name="Release v1",
            milestone_id="release-v1",
            anchor_task_ids=("REL-1",),
            include_labels=("scope:v1",),
            exclude_labels=("post-gate",),
        ),
        build_goal_prompt("demo", anchor_task_ids=("REL-2",), delivery_mode="github_pr"),
    ]
    checked = 0
    for text in samples:
        for cmd in examples(text):
            if cmd == "dcp res":
                continue
            parser.parse_args(argv(cmd, CLAIM_TOKEN="ct-123456"))
            checked += 1
    assert checked >= 12
