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
    assert len(scripts) == 1
    assert re.fullmatch(r'<script src="/ui/assets/app\.js\?v=[0-9a-f]{16}" defer>', scripts[0])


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
    assert "owned_paths" in auto_prompt
    assert "dcp task claim --project demo --id <TASK_ID> --worktree --harness <HARNESS>" in auto_prompt
    assert "cd <worktree_path>" in auto_prompt
    assert "dcp task context --project demo --id <TASK_ID>" in auto_prompt
    assert "dcp land --project demo --task <TASK_ID> --commit HEAD --wait" in auto_prompt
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
    assert "dcp task next --project demo --limit 4" in prompt
    assert "dcp status --project demo" in prompt
    assert "dcp status --project demo --operation <OP_ID>" in prompt
    # 3. Controller & Multi-Agent parallelism
    assert "2–4 个子代理/Worker" in prompt
    assert "dcp task claim --project demo --id <TASK_ID> --worktree" in prompt
    assert "dcp res" in prompt
    assert "dcp land --project demo --task <TASK_ID> --commit HEAD --wait" in prompt
    # 4. Constraints
    assert "dcp guide --project demo" in prompt
    assert "AGENTS.md" in prompt
    assert "owned_paths" in prompt
    assert "严禁直接推送受保护分支 `release`" in prompt
    assert "compound_lessons" in prompt
    assert "--catalog-governance-reason" in prompt
    assert "合入前预审返回返工意见" in prompt
    assert "dcp task escalate --project demo" in prompt
    # 5. Termination
    assert "- (a)" in prompt and "- (b)" in prompt and "- (c)" in prompt
    assert "禁止提前停止" in prompt

    # Conditional sections stay absent when disabled; GitHub PR land syntax works
    plain_gh = build_goal_prompt(
        "gh-proj",
        anchor_task_ids=("REL-1",),
        delivery_mode="github_pr",
    )
    assert "dcp land --project gh-proj --pr <PR_NUMBER> --task <TASK_ID> --commit HEAD --wait" in plain_gh
    assert "compound_lessons" not in plain_gh
    assert "--catalog-governance-reason" not in plain_gh
    assert "预审返工" not in plain_gh

    # Label-only milestone view renders cleanly without placeholder anchor ID
    label_only = build_goal_prompt("demo", goal_name="V2 Wave", include_labels=("phase:v2",))
    assert "phase:v2" in label_only
    assert "<TARGET_TASK_ID>" not in label_only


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
            },
            {
                "id": "release-gate",
                "name": "Release Gate",
                "description": "Primary release anchor closure",
                "default": True,
                "anchor_tasks": ["OPS-603", "OPS-95"],
                "include_labels": [],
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
        "highlight:CORE-88",
        "highlight:UI-12",
    ]
    assert targets[0]["option_label"] == "Release Gate (OPS-603, OPS-95)"
    assert targets[0]["anchor_task_ids"] == ["OPS-603", "OPS-95"]
    assert targets[1]["option_label"] == "V2 Wave (phase:v2)"
    assert targets[2]["anchor_task_ids"] == ["CORE-88"]
    assert "Phase-1" in targets[2]["option_label"]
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
    assert "REL-1, OPS-2" in cfg["goal"]["targets"][0]["prompt"]
    assert "CORE-9" in cfg["goal"]["targets"][1]["prompt"]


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

class FakeEl extends EventTarget {
  constructor(id, { classes = [], dataset = {}, value = "", textContent = "" } = {}) {
    super();
    this.id = id;
    this.classList = new ClassList(classes);
    this.dataset = { ...dataset };
    this.value = value;
    this.textContent = textContent;
    this.attrs = {};
    this.focused = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  focus() { this.focused = true; }
}

const tabWorker = new FakeEl("prompt-tab-worker", { classes: ["is-active"], dataset: { promptMode: "worker" } });
const tabGoal = new FakeEl("prompt-tab-goal", { dataset: { promptMode: "goal" } });
const workerPanel = new FakeEl("prompt-panel-worker");
const goalPanel = new FakeEl("prompt-panel-goal", { classes: ["hidden"] });
const workerInput = new FakeEl("worker-prompt-task-id");
const goalSelect = new FakeEl("worker-prompt-goal-select", { value: "milestone:rel-v1" });
const goalInput = new FakeEl("worker-prompt-goal-task-id");
const goalMeta = new FakeEl("worker-prompt-goal-meta", { classes: ["hidden"] });
const configEl = new FakeEl("worker-prompt-config", { value: JSON.stringify(payload) });
const promptText = new FakeEl("worker-prompt-text", {
  dataset: { autoTemplate: payload.worker.auto, targetedTemplate: payload.worker.targeted },
  textContent: payload.worker.auto,
});
const dlg = new FakeEl("dlg-worker-prompt", { dataset: { promptMode: "worker" } });
dlg.querySelectorAll = (sel) => (sel === "[data-prompt-mode]" ? [tabWorker, tabGoal] : []);

const byId = new Map([
  [dlg.id, dlg], [configEl.id, configEl], [promptText.id, promptText],
  [workerPanel.id, workerPanel], [goalPanel.id, goalPanel],
  [workerInput.id, workerInput], [goalSelect.id, goalSelect],
  [goalInput.id, goalInput], [goalMeta.id, goalMeta],
]);
const document = { getElementById: (id) => byId.get(id) || null };

vm.runInContext(script, vm.createContext({ document, Event, Map, Set, Array, JSON, String, Boolean }));

// 1. Initial worker mode uses --limit 4
assert.equal(dlg.dataset.promptMode, "worker");
assert.match(promptText.textContent, /--limit 4/);
assert.equal(workerPanel.classList.contains("hidden"), false);
assert.equal(goalPanel.classList.contains("hidden"), true);

// 2. Targeted worker task ID substitution
workerInput.value = "CORE-77";
workerInput.dispatchEvent(new Event("input"));
assert.match(promptText.textContent, /--id CORE-77/);
assert.doesNotMatch(promptText.textContent, /--limit 4/);
workerInput.value = "";
workerInput.dispatchEvent(new Event("input"));
assert.match(promptText.textContent, /--limit 4/);

// 3. Switch to Goal tab -> default milestone selected + description shown
tabGoal.dispatchEvent(new Event("click"));
assert.equal(dlg.dataset.promptMode, "goal");
assert.equal(tabGoal.classList.contains("is-active"), true);
assert.equal(tabGoal.attrs["aria-selected"], "true");
assert.equal(workerPanel.classList.contains("hidden"), true);
assert.equal(goalPanel.classList.contains("hidden"), false);
assert.match(promptText.textContent, /Release v1/);
assert.match(promptText.textContent, /REL-9/);
assert.equal(goalMeta.textContent, "Ship v1 cleanly");
assert.equal(goalMeta.classList.contains("hidden"), false);

// 4. Switch dropdown to highlighted DAG task
goalSelect.value = "highlight:CORE-7";
goalSelect.dispatchEvent(new Event("change"));
assert.match(promptText.textContent, /CORE-7/);
assert.doesNotMatch(promptText.textContent, /REL-9/);

// 5. Type custom target IDs -> switches to __custom__ and substitutes normalized IDs
goalInput.value = "OPS-10， OPS-20  OPS-10";
goalInput.dispatchEvent(new Event("input"));
assert.equal(goalSelect.value, "__custom__");
assert.match(promptText.textContent, /OPS-10, OPS-20/);
assert.equal(goalMeta.classList.contains("hidden"), true);

// 6. Empty custom input -> shows <TARGET_TASK_ID> placeholder
goalInput.value = "";
goalInput.dispatchEvent(new Event("input"));
assert.match(promptText.textContent, /<TARGET_TASK_ID>/);

// 7. Re-select milestone restores milestone Goal Prompt and clears custom input
goalInput.value = "TEMP-1";
goalSelect.value = "milestone:rel-v1";
goalSelect.dispatchEvent(new Event("change"));
assert.equal(goalInput.value, "");
assert.match(promptText.textContent, /Release v1/);

// 8. Switch back to Worker mode
tabWorker.dispatchEvent(new Event("click"));
assert.equal(dlg.dataset.promptMode, "worker");
assert.match(promptText.textContent, /--limit 4/);
"""
    res = subprocess.run(
        ["node", "-e", node_harness, json.dumps(cfg, ensure_ascii=False)],
        input=module_js,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr
