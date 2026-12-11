"""Tests for goal-bound progress model, strict cancelled exclusion, and visual Milestone editor."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.pipeline.goal_catalog import compute_goal_alignment, parse_goal_catalog
from dcp.pipeline.issue_sync import compute_overall_progress
from dcp.pipeline.milestone_views import compute_milestone_views
from dcp.server import ControlPlaneApp
from dcp.server.ui import render_board_page
from dcp.server.ui.category_progress import render_task_progress_legend


def _make_app(tmp_path: Path) -> ControlPlaneApp:
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "writer", "token_env": "WRITER_TOK", "projects": ["demo"], "scopes": ["tasks:read", "projects:read", "projects:write"]},
                {"name": "reader", "token_env": "READER_TOK", "projects": ["demo"], "scopes": ["tasks:read", "projects:read"]},
            ]
        },
        environ={"WRITER_TOK": "test-writer-token-0123456789", "READER_TOK": "test-reader-token-0123456789"},
    )
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"), auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="local",
            repository_id="local:demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"delivery_mode": "local_main"},
        )
    )
    return app


def test_cancelled_tasks_excluded_across_core_pipeline_and_legend(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Ship core", priority=10))
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-2", title="Ship UI", priority=20))
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-3", title="Dropped spike", priority=30))
    app.tasks.complete_task("demo", "CORE-1")
    app.tasks.complete_task("demo", "CORE-2")
    app.tasks.cancel_task("demo", "CORE-3", reason="superseded")

    # 1. TaskBoard.progress_summary excludes cancelled from total & completion_pct
    summary = app.tasks.progress_summary("demo")
    assert summary["total"] == 2
    assert summary["done"] == 2
    assert summary["cancelled"] == 1
    assert summary["completion_pct"] == 100.0
    assert summary["counts"]["cancelled"] == 1

    # 2. compute_overall_progress ignores cancelled local-only tasks
    tasks_list = app.tasks.list_tasks("demo")
    overall = compute_overall_progress(tasks_list, {"open": 0, "closed": 1})
    assert overall is not None
    assert overall["total"] == 3  # 1 gh closed + 2 non-cancelled local
    assert overall["done"] == 3
    assert overall["completion_pct"] == 100.0

    # 3. compute_goal_alignment tracks exclude cancelled tasks
    catalog = parse_goal_catalog(
        {
            "version": "1",
            "groups": [
                {"id": "G1", "code": "G1", "name": "Core", "nodes": [{"id": "N1", "code": "G1-01", "outcome": "OK", "weight": 10, "tasks": ["CORE-1"]}]}
            ],
        },
        source_path="inline",
    )
    alignment = compute_goal_alignment(catalog, tasks_list)
    assert alignment["tracks"]["goal"]["total"] + alignment["tracks"]["other"]["total"] == 2

    # 4. render_task_progress_legend never renders a cancelled swatch
    legend = render_task_progress_legend([t.to_dict() for t in tasks_list])
    assert "已完成 2" in legend
    assert "已取消" not in legend


def test_no_goal_project_renders_inventory_without_progress_bar_or_cancelled_in_denominator() -> None:
    proj = {
        "project_id": "dcp",
        "provider": "local",
        "config": {
            "task_display_prefixes": [{"label": "domain:core", "prefix": "CORE"}],
        },
    }
    tasks = [
        {"task_id": "CORE-1", "title": "Done 1", "state": "done", "priority": 10, "context": {"labels": ["domain:core"]}},
        {"task_id": "CORE-2", "title": "Done 2", "state": "done", "priority": 20, "context": {"labels": ["domain:core"]}},
        {"task_id": "CORE-3", "title": "Cancelled item", "state": "cancelled", "priority": 30, "context": {"labels": ["domain:core"]}},
    ]
    prog = {"total": 2, "done": 2, "cancelled": 1, "completion_pct": 100.0, "counts": {"done": 2, "cancelled": 1}}
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids=set(), operations=[], health={"status": "ok"},
    )
    assert "progress-panel-no-goal" in html
    assert "当前无在途任务" in html
    assert "累计已完成 <b>2</b> 项" in html
    assert "另有 1 项已取消（不计入统计）" in html
    assert 'role="progressbar"' not in html
    assert "99.1%" not in html
    # Neutral sidebar badge (no misleading green 2/3 or 2/2)
    assert '<span class="sb-badge" title="尚未设定目标 · 当前在途 0 项 · 累计已完成 2 项（另有 1 项已取消）">未设目标</span>' in html
    # Strict CSP & Milestone editor modal present
    assert 'id="dlg-milestones"' in html
    assert 'style="' not in html and "onclick=" not in html


def test_milestone_views_takes_priority_over_non_scored_goal_catalog_with_verifying_and_scorecard() -> None:
    proj = {
        "project_id": "proj-x",
        "provider": "local",
        "config": {
            "goal_catalog": {"progress_mode": "tasks"},
            "milestone_views": [
                {"id": "go-live", "name": "Go-Live Gate", "anchor_tasks": ["LIVE-1"], "default": True},
                {"id": "strat", "name": "Strategy Freeze", "anchor_tasks": ["STRAT-1"]},
            ],
        },
    }
    tasks = [
        {"task_id": "BASE-1", "title": "Base done", "state": "done", "priority": 10, "depends_on": [], "context": {}},
        {"task_id": "STRAT-1", "title": "Strategy freeze", "state": "verifying", "priority": 20, "depends_on": ["BASE-1"], "context": {"labels": ["dag:highlight:Strategy"]}},
        {"task_id": "LIVE-1", "title": "Go-Live Gate", "state": "pending", "priority": 10, "depends_on": ["STRAT-1"], "context": {"labels": ["dag:highlight:Go-Live"]}},
        {"task_id": "BUG-99", "title": "Unrelated bug outside gate", "state": "ready", "priority": 50, "depends_on": [], "context": {}},
        {"task_id": "CANC-1", "title": "Cancelled prereq", "state": "cancelled", "priority": 50, "depends_on": [], "context": {}},
    ]
    mv_data = compute_milestone_views(proj["config"], tasks)
    goal_cat = {
        "version": "1",
        "gate_label": "Go-Live Gate",
        "total_weight": 10,
        "earned_weight": 0,
        "remaining_weight": 10,
        "completion_pct": 0.0,
        "hard_gates": {"all_passed": False, "items": [{"id": "N1", "code": "LIVE-01", "kind": "node", "passed": False, "earned": 0, "weight": 10}]},
        "groups": [{"id": "LIVE", "code": "LIVE", "name": "上线验收", "weight": 10, "earned": 0, "nodes": [{"id": "N1", "code": "LIVE-01", "outcome": "Go live", "weight": 10, "earned": 0, "accepted": False, "tasks": ["LIVE-1"]}]}],
    }
    prog = {
        "total": 4, "done": 1, "cancelled": 1, "completion_pct": 25.0,
        "counts": {"done": 1, "verifying": 1, "pending": 1, "ready": 1, "cancelled": 1},
        "goal_catalog": goal_cat,
        "milestone_views": mv_data,
        "dependency_graph": mv_data["dependency_graph"],
    }
    html = render_board_page(
        projects=[proj], active_project=proj, tasks=tasks, progress=prog,
        ready_next_ids={"BUG-99"}, operations=[], health={"status": "ok"},
    )
    # Milestone view takes primary progress panel (1/3 = 33.3%, NOT 1/4 = 25%!)
    assert "progress-panel-milestone" in html
    assert 'data-has-milestone-panel="1"' in html
    assert "Go-Live Gate" in html
    assert "Strategy Freeze" in html
    assert "33.3%" in html
    assert "已完成 1 / 3 项" in html
    # Verifying task included in active segment & legend
    assert "进行中 1" in html
    # Outside bug noted separately, never in denominator
    assert "闭环外演进 1 项" in html
    # Hard gate & capability scorecard still coexist cleanly
    assert "未达生产准入门槛" in html
    assert 'id="goal-scorecard"' in html
    assert "管理目标" in html


def test_settings_api_and_ui_support_milestone_views_preview_apply_and_clear(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="CORE-1", title="Base", priority=10))
    app.tasks.complete_task("demo", "CORE-1")
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="REL-2",
            title="Release Gate",
            priority=10,
            depends_on=("CORE-1",),
            context={"labels": ["dag:highlight:Go-Live"], "private": "NEVER_LEAK_SECRET"},
        ),
    )

    def req(method: str, path: str, actor: str = "writer", body: dict | None = None, query: dict | None = None):
        tok = "test-writer-token-0123456789" if actor == "writer" else "test-reader-token-0123456789"
        return app.dispatch(
            method, path,
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            raw_body=json.dumps(body or {}).encode(),
            query=query,
        )

    # 1. Settings JSON includes milestone_views field & secret-free anchor candidates
    s_resp = req("GET", "/v1/projects/demo/settings", "reader")
    assert s_resp.status == 200
    assert s_resp.body["sections"]["tasks"]["milestone_views"]["value"] == []
    cands = s_resp.body["milestone_anchor_candidates"]
    assert [c["id"] for c in cands] == ["REL-2", "CORE-1"]
    assert cands[0]["hl"] == "Go-Live" and cands[0]["sink"] is True
    assert "NEVER_LEAK_SECRET" not in json.dumps(s_resp.body)

    # 2. Settings HTML (?view=settings&section=tasks) renders visual milestone editor modal cleanly
    page_resp = req("GET", "/ui/projects/demo", "reader", query={"view": "settings", "section": "tasks"})
    assert page_resp.status == 200
    page_html = page_resp.raw_bytes.decode("utf-8")
    assert 'id="dlg-milestones"' in page_html
    assert "管理里程碑目标" in page_html
    assert "NEVER_LEAK_SECRET" not in page_html
    assert not re.search(r'\bstyle="|\bonclick=', page_html)

    # 3. Preview generates valid parseable TOML for milestone_views
    mv_payload = [{"id": "go-live", "name": "Go-Live Gate", "description": "上线前闭环", "anchor_tasks": ["REL-2"], "default": True}]
    prev = req("POST", "/v1/projects/demo/settings/patch-preview", "writer", {"changes": {"milestone_views": mv_payload}})
    assert prev.status == 200, prev.body
    parsed_toml = tomllib.loads(prev.body["toml"])
    assert parsed_toml["milestone_views"][0]["id"] == "go-live"
    assert parsed_toml["milestone_views"][0]["anchor_tasks"] == ["REL-2"]

    # 4. PATCH applies milestone_views cleanly and live board immediately renders Go-Live Gate (1/2 = 50.0%)
    patch_ok = req(
        "PATCH", "/v1/projects/demo", "writer",
        {"changes": {"milestone_views": mv_payload}, "expected_updated_at": prev.body["expected_updated_at"]},
    )
    assert patch_ok.status == 200, patch_ok.body
    board_resp = req("GET", "/ui/projects/demo", "reader")
    board_html = board_resp.raw_bytes.decode("utf-8")
    assert "Go-Live Gate" in board_html
    assert "50.0%" in board_html
    assert "已完成 1 / 2 项" in board_html

    # 5. Clearing milestone_views ([]) removes it cleanly and returns to no-goal inventory panel
    s2 = req("GET", "/v1/projects/demo/settings", "writer")
    patch_clear = req(
        "PATCH", "/v1/projects/demo", "writer",
        {"changes": {"milestone_views": []}, "expected_updated_at": s2.body["expected_updated_at"]},
    )
    assert patch_clear.status == 200, patch_clear.body
    assert "milestone_views" not in app.projects.get("demo").spec.config
    board2 = req("GET", "/ui/projects/demo", "reader").raw_bytes.decode("utf-8")
    assert "progress-panel-no-goal" in board2
    assert 'role="progressbar"' not in board2

    # 6. Invalid milestone_views rejected with 400
    bad = req("POST", "/v1/projects/demo/settings/patch-preview", "writer", {"changes": {"milestone_views": [{"bogus": 1}]}})
    assert bad.status == 400


def test_milestone_modal_css_hides_empty_status_line_and_scrolls_cleanly() -> None:
    from dcp.server.ui import ASSETS

    css = ASSETS["settings.css"].data.decode("utf-8")
    assert ".ms-status-line:empty { display: none; }" in css
    assert ".ms-modal {" in css and "overflow-y: auto;" in css
    assert ".ms-modal-foot {" in css and "border-top:" in css


def test_dual_milestone_include_cancelled_toml_preview_and_js_draft_preservation(tmp_path: Path) -> None:
    import subprocess
    from dcp.server.ui import ASSETS

    # 1. Backend patch-preview TOML preserves per-milestone include_cancelled independently
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="A-1", title="Anchor A", priority=10))
    app.tasks.add_task("demo", TaskSpec(task_id="B-1", title="Anchor B", priority=20))
    dual_payload = [
        {"id": "alpha", "name": "Alpha", "anchor_tasks": ["A-1"], "include_cancelled": True, "default": True},
        {"id": "beta", "name": "Beta", "anchor_tasks": ["B-1"], "include_cancelled": False, "default": False},
    ]
    prev = app.dispatch(
        "POST", "/v1/projects/demo/settings/patch-preview",
        headers={"Authorization": "Bearer test-writer-token-0123456789", "Content-Type": "application/json"},
        raw_body=json.dumps({"changes": {"milestone_views": dual_payload}}).encode(),
    )
    assert prev.status == 200, prev.body
    parsed = tomllib.loads(prev.body["toml"])
    assert parsed["milestone_views"][0]["id"] == "alpha"
    assert parsed["milestone_views"][0].get("include_cancelled") is True
    assert parsed["milestone_views"][1]["id"] == "beta"
    assert not parsed["milestone_views"][1].get("include_cancelled", False)

    # 2. Execute shipped settings.js in Node to verify Fix 1 (include_cancelled) & Fix 2 (open/switch/add/reset/late-GET drafts)
    settings_js = ASSETS["settings.js"].data.decode("utf-8")
    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const flush = () => new Promise(resolve => setImmediate(resolve));

class El extends EventTarget {
  constructor(tag, id = "") {
    super();
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.className = "";
    this.dataset = {};
    this.attrs = {};
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
    this.children = [];
    this._text = "";
    this.classes = new Set();
    this.classList = {
      add: (...ns) => ns.forEach(n => this.classes.add(n)),
      remove: (...ns) => ns.forEach(n => this.classes.delete(n)),
      contains: n => this.classes.has(n),
      toggle: (n, on) => (on ? this.classes.add(n) : this.classes.delete(n)),
    };
  }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._text; }
  set textContent(v) { this.children = []; this._text = String(v ?? ""); }
  append(...items) {
    for (const item of items) {
      if (typeof item === "string") {
        const t = new El("span"); t._text = item; this.children.push(t);
      } else if (item) {
        item.parentNode = this; this.children.push(item);
      }
    }
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "open") this.open = true; }
  removeAttribute(k) { delete this.attrs[k]; if (k === "open") this.open = false; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event("close")); }
  focus() { this.focused = true; }
  matches(sel) {
    return sel.split(",").map(s => s.trim()).some(part => {
      if (part.startsWith(".")) return this.className.split(/\s+/).includes(part.slice(1));
      if (part.startsWith("#")) return this.id === part.slice(1);
      return false;
    });
  }
  closest(sel) {
    let cur = this;
    while (cur) { if (cur.matches(sel)) return cur; cur = cur.parentNode; }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (c.matches(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function makeEditorEnv(seed, fetchHandler) {
  const ids = new Map();
  const reg = (tag, id) => { const e = new El(tag, id); ids.set(id, e); return e; };
  const dlg = reg("dialog", "dlg-milestones");
  const closeBtn = new El("button"); closeBtn.className = "js-close-dialog"; dlg.append(closeBtn);
  const seedEl = reg("textarea", "milestone-editor-seed");
  seedEl.value = JSON.stringify(seed);
  const listEl = reg("div", "ms-list");
  const formEl = reg("form", "form-milestone-edit");
  const nameIn = reg("input", "ms-name");
  const idIn = reg("input", "ms-id");
  const descIn = reg("input", "ms-desc");
  const incIn = reg("input", "ms-inc-labels");
  const excIn = reg("input", "ms-exc-labels");
  const defIn = reg("input", "ms-is-default");
  const searchIn = reg("input", "ms-anchor-search");
  const selectedEl = reg("div", "ms-anchor-selected");
  const countEl = reg("span", "ms-anchor-count");
  const candEl = reg("div", "ms-anchor-candidates");
  const previewEl = reg("div", "ms-closure-preview");
  const statusEl = reg("p", "ms-status");
  const tomlBox = reg("div", "ms-toml-box");
  const tomlText = reg("textarea", "ms-toml-text");
  const saveAllBtn = reg("button", "ms-save-all");
  const addNewBtn = reg("button", "ms-add-new");
  const resetBtn = reg("button", "ms-reset-item");
  const copyTomlBtn = reg("button", "ms-copy-toml");

  const doc = Object.assign(new EventTarget(), {
    documentElement: new El("html"),
    body: new El("body"),
    getElementById: id => ids.get(id) || null,
    querySelectorAll: () => [],
    createElement: tag => new El(tag),
  });
  doc.body.dataset.activeProject = seed.project_id;
  let reloads = 0;
  const win = { location: { reload: () => { reloads++; } }, matchMedia: null };
  const ctx = {
    document: doc, window: win, localStorage: { getItem: () => null, setItem() {} },
    navigator: { clipboard: { writeText: async () => {} } },
    fetch: fetchHandler, Event, console, encodeURIComponent,
  };
  vm.runInNewContext(SETTINGS_JS, ctx);
  return {
    doc, dlg, closeBtn, listEl, formEl, nameIn, idIn, descIn, incIn, excIn, defIn,
    candEl, statusEl, tomlBox, tomlText, saveAllBtn, addNewBtn, resetBtn,
    reloads: () => reloads,
    openWith(milestoneId) {
      const btn = new El("button");
      btn.className = "js-open-milestone-modal";
      btn.dataset = { project: seed.project_id, milestoneId };
      const ev = new Event("click");
      Object.defineProperty(ev, "target", { value: btn });
      doc.dispatchEvent(ev);
    },
  };
}

(async () => {
  const seed = {
    project_id: "demo",
    views: [
      { id: "alpha", name: "Alpha", description: "A desc", anchor_tasks: ["A-1"], include_labels: [], exclude_labels: [], include_cancelled: true, default: true },
      { id: "beta", name: "Beta", description: "B desc", anchor_tasks: ["B-1"], include_labels: [], exclude_labels: [], include_cancelled: false, default: false },
    ],
    tasks: [
      { id: "A-1", disp: "A-1", title: "Task A", state: "ready", deps: [], hl: "", sink: true },
      { id: "B-1", disp: "B-1", title: "Task B", state: "done", deps: [], hl: "", sink: true },
      { id: "C-1", disp: "C-1", title: "Task C", state: "ready", deps: [], hl: "", sink: true },
    ],
  };

  // Controlled deferred live GET to simulate late hydrateLiveSettings arrival
  let resolveLateGet;
  const requests = [];
  let canApplyDirectly = true;
  const env = makeEditorEnv(seed, async (url, opts = {}) => {
    const method = opts.method || "GET";
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, url, body });
    if (method === "GET") {
      return new Promise(resolve => {
        resolveLateGet = () => resolve({
          ok: true,
          json: async () => ({
            expected_updated_at: 99,
            can_apply_directly: canApplyDirectly,
            sections: {
              tasks: {
                milestone_views: {
                  value: [
                    { id: "alpha", name: "Alpha Server", description: "Fresh A desc", anchor_tasks: ["A-1"], include_labels: [], exclude_labels: [], include_cancelled: true, default: true },
                    { id: "beta", name: "Beta Server", description: "Fresh B desc", anchor_tasks: ["B-1"], include_labels: [], exclude_labels: [], include_cancelled: false, default: false },
                  ],
                },
              },
            },
            milestone_anchor_candidates: seed.tasks,
          }),
        });
      });
    }
    if (url.endsWith("/settings/patch-preview")) {
      return { ok: true, json: async () => ({ toml: "milestone_views = []" }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  });

  // A. Open modal from non-default milestone "beta" -> must select beta (NOT alpha!)
  env.openWith("beta");
  assert.equal(env.nameIn.value, "Beta");
  assert.equal(env.idIn.value, "beta");

  // B. User starts editing beta BEFORE late hydrateLiveSettings resolves
  env.nameIn.value = "Beta Draft Edited";
  env.nameIn.dispatchEvent(new Event("input"));

  // Late GET finishes now: MUST NOT clobber Beta's edited name or jump back to index 0!
  resolveLateGet();
  await flush();
  assert.equal(env.nameIn.value, "Beta Draft Edited");
  assert.equal(env.idIn.value, "beta");

  // C. Switch to alpha -> untouched alpha received fresh server value "Alpha Server"
  const listBtns = () => env.listEl.querySelectorAll(".ms-list-select");
  listBtns()[0].dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "Alpha Server");
  assert.equal(env.descIn.value, "Fresh A desc");

  // Switch back to beta -> Beta's unsaved draft is STILL preserved!
  listBtns()[1].dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "Beta Draft Edited");

  // D. Click "+ 新增目标" -> enter draft "Gamma Draft", switch to alpha, switch back to "+ 新增目标"
  env.addNewBtn.dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "");
  env.nameIn.value = "Gamma Draft";
  env.nameIn.dispatchEvent(new Event("input"));
  listBtns()[0].dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "Alpha Server");
  env.addNewBtn.dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "Gamma Draft");

  // E. Clicking "清空当前表单" explicitly discards Gamma draft (and Beta draft remains intact!)
  env.resetBtn.dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "");
  env.addNewBtn.dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "");
  listBtns()[1].dispatchEvent(new Event("click"));
  assert.equal(env.nameIn.value, "Beta Draft Edited");

  // F. Close and reopen modal -> Beta draft still preserved across open/close!
  env.closeBtn.dispatchEvent(new Event("click"));
  assert.equal(env.dlg.open, false);
  env.openWith("beta");
  assert.equal(env.nameIn.value, "Beta Draft Edited");
  resolveLateGet();
  await flush();
  assert.equal(env.nameIn.value, "Beta Draft Edited");

  // G. Edit Alpha too, add a new milestone Gamma with anchor C-1, and save via PATCH:
  //    alpha MUST keep include_cancelled=true, beta MUST keep include_cancelled=false, new gamma MUST default false!
  listBtns()[0].dispatchEvent(new Event("click"));
  env.nameIn.value = "Alpha Renamed";
  env.nameIn.dispatchEvent(new Event("input"));
  env.addNewBtn.dispatchEvent(new Event("click"));
  env.nameIn.value = "Gamma";
  env.idIn.value = "gamma";
  env.nameIn.dispatchEvent(new Event("input"));
  // Toggle C-1 candidate anchor
  const cRow = env.candEl.querySelectorAll(".ms-cand-row").find(r => r.textContent.includes("C-1"));
  assert.ok(cRow);
  cRow.dispatchEvent(new Event("click"));

  env.saveAllBtn.dispatchEvent(new Event("click"));
  await flush();
  const patchReq = requests.find(r => r.method === "PATCH");
  assert.ok(patchReq, "expected PATCH request");
  const savedMvs = patchReq.body.changes.milestone_views;
  assert.equal(savedMvs.length, 3);
  assert.equal(savedMvs[0].id, "alpha");
  assert.equal(savedMvs[0].name, "Alpha Renamed");
  assert.equal(savedMvs[0].include_cancelled, true);
  assert.equal(savedMvs[1].id, "beta");
  assert.equal(savedMvs[1].name, "Beta Draft Edited");
  assert.equal(savedMvs[1].include_cancelled, false);
  assert.equal(savedMvs[2].id, "gamma");
  assert.equal(savedMvs[2].include_cancelled, false);
  assert.equal(env.reloads(), 1);

  // H. Repo-managed preview (can_apply_directly: false) also preserves per-milestone include_cancelled
  canApplyDirectly = false;
  const envRepo = makeEditorEnv(seed, async (url, opts = {}) => {
    const method = opts.method || "GET";
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, url, body });
    if (method === "GET") {
      return {
        ok: true,
        json: async () => ({
          expected_updated_at: 100,
          can_apply_directly: false,
          sections: { tasks: { milestone_views: { value: seed.views } } },
          milestone_anchor_candidates: seed.tasks,
        }),
      };
    }
    return { ok: true, json: async () => ({ toml: "milestone_views = [{ id = \"alpha\", include_cancelled = true }]" }) };
  });
  envRepo.openWith("beta");
  await flush();
  envRepo.nameIn.value = "Beta Repo";
  envRepo.nameIn.dispatchEvent(new Event("input"));
  envRepo.saveAllBtn.dispatchEvent(new Event("click"));
  await flush();
  const previewReq = requests.find(r => r.method === "POST" && r.url.endsWith("/settings/patch-preview"));
  assert.ok(previewReq, "expected patch-preview POST");
  assert.equal(previewReq.body.changes.milestone_views[0].include_cancelled, true);
  assert.equal(previewReq.body.changes.milestone_views[1].include_cancelled, false);
  assert.equal(envRepo.tomlBox.classList.contains("hidden"), false);

  console.log("MILESTONE_EDITOR_JS_OK");
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    proc = subprocess.run(
        ["node", "-"],
        input=f"const SETTINGS_JS = {json.dumps(settings_js)};\n" + harness,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "MILESTONE_EDITOR_JS_OK" in proc.stdout
