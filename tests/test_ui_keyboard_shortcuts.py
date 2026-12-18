"""Tests for global UI keyboard navigation shortcuts (G -> DAG, K -> Kanban, L -> List, Cmd+1..9 -> switch project)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_CSP, UI_CSS, UI_JS, UI_SECURITY_HEADERS


def _register_project(app: ControlPlaneApp, pid: str) -> None:
    app.projects.register(
        ProjectSpec(
            project_id=pid,
            provider="local",
            host="localhost",
            repository_id=f"local/{pid}",
            repository_slug=f"org/{pid}",
            default_branch="main",
            adapter="generic.v1",
            config={"task_display_prefixes": [{"label": "domain:core", "prefix": "CORE"}]},
        )
    )


def test_project_switcher_shortcut_markup_csp_and_tooltips(tmp_path: Path) -> None:
    """Multi-project UI renders 1-based data-project-index/id, kbd hints, updated tooltips, and strict CSP."""
    app = ControlPlaneApp(StateDB(tmp_path / "shortcuts_multi.sqlite3"))
    for pid in ("alpha", "beta", "gamma"):
        _register_project(app, pid)
    app.tasks.add_task("alpha", TaskSpec(task_id="CORE-1", title="First task", labels=("domain:core",)))

    resp = app.dispatch("GET", "/ui/projects/alpha")
    assert resp.status == 200
    assert resp.headers.get("Content-Security-Policy") == UI_CSP
    for k, v in UI_SECURITY_HEADERS.items():
        assert resp.headers.get(k) == v

    html = resp.raw_bytes.decode("utf-8")
    assert 'style="' not in html
    assert "onclick=" not in html

    # Sidebar project switcher attributes + subtle ⌘1..3 hints
    for idx, pid in enumerate(("alpha", "beta", "gamma"), start=1):
        assert f'href="/ui/projects/{pid}" data-project-index="{idx}" data-project-id="{pid}"' in html
        assert f'<kbd class="sb-proj-kbd" aria-hidden="true">⌘{idx}</kbd>' in html
        assert f"(⌘{idx})" in html

    # Updated layout and inspector tooltips (k freed from inspector-prev -> Kanban, l freed -> List)
    assert 'data-layout-mode="board" title="4 列全景看板 (k 任意页面直达 / b 切换列表)"' in html
    assert 'data-layout-mode="list" title="每行一项任务，便于逐条浏览 (l 任意页面直达 / b 切换看板)"' in html
    assert 'data-layout-mode="dag" title="交互式任务依赖图 (g 任意页面直达)"' in html
    assert 'id="inspector-prev" title="上一条任务 (↑)"' in html
    assert "(k / ↑)" not in html
    assert ".sb-proj-kbd" in UI_CSS
    assert "switchToProjectByIndex" in UI_JS
    assert "jumpToProjectLayout" in UI_JS

    # Single-project workspace omits ⌘1 visual clutter while keeping data-project-index/id
    single_app = ControlPlaneApp(StateDB(tmp_path / "shortcuts_single.sqlite3"))
    _register_project(single_app, "solo")
    single_resp = single_app.dispatch("GET", "/ui/projects/solo")
    assert single_resp.status == 200
    single_html = single_resp.raw_bytes.decode("utf-8")
    assert 'href="/ui/projects/solo" data-project-index="1" data-project-id="solo"' in single_html
    assert 'class="sb-proj-kbd"' not in single_html


def test_global_keyboard_shortcuts_spa_views_and_guards_via_node() -> None:
    """Exercise real dag.js + app.js for G->DAG, K->Kanban, Cmd+1..9, Alt/Ctrl fallbacks, and input/modal guards."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    repo_root = Path(__file__).resolve().parents[1]
    assets_dir = repo_root / "src" / "dcp" / "server" / "ui" / "assets"
    script = r"""
const assert = require("node:assert/strict");
const path = require("node:path");

class Element extends EventTarget {
  constructor(tagName) {
    super();
    this.tagName = tagName;
    this.dataset = {};
    this.children = [];
    this.attributes = {};
    this.style = {};
    this.open = false;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.scrollTop = 0;
    const names = new Set();
    this.classList = {
      add: (...xs) => xs.forEach((n) => n && names.add(n)),
      remove: (...xs) => xs.forEach((n) => n && names.delete(n)),
      contains: (name) => names.has(name),
      toggle: (name, on) => {
        const next = on === undefined ? !names.has(name) : !!on;
        if (next) names.add(name);
        else names.delete(name);
        return next;
      },
    };
  }
  set className(value) {
    this.attributes.class = String(value || "");
    for (const name of String(value || "").split(/\s+/)) {
      if (name) this.classList.add(name);
    }
  }
  get className() { return this.attributes.class || ""; }
  set textContent(value) { this.text = String(value ?? ""); this.children = []; }
  get textContent() {
    if (this.children.length === 0) return this.text || "";
    return this.children.map((c) => c.textContent).join("");
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "class") this.className = v; if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  append(...els) { for (const el of els) this.appendChild(el); }
  appendChild(el) {
    if (typeof el === "string") {
      const t = new Element("#text"); t.text = el; this.children.push(t); return t;
    }
    this.children.push(el);
    el.parentElement = this;
    return el;
  }
  replaceChildren(...els) { this.children = []; this.append(...els); }
  prepend(...els) {
    for (let i = els.length - 1; i >= 0; i--) {
      els[i].parentElement = this;
      this.children.unshift(els[i]);
    }
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
  }
  *descendants() {
    for (const c of this.children) { yield c; yield* c.descendants(); }
  }
  contains(el) { return el === this || [...this.descendants()].includes(el); }
  matches(sel) {
    for (const part of sel.split(",").map((s) => s.trim())) {
      if (part.startsWith(".")) {
        if (this.classList.contains(part.slice(1))) return true;
      } else if (part.startsWith("#")) {
        if (this.id === part.slice(1)) return true;
      } else if (this.tagName.toLowerCase() === part.toLowerCase()) {
        return true;
      }
    }
    return false;
  }
  querySelectorAll(sel) { return [...this.descendants()].filter((el) => el.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) {
    let cur = this;
    while (cur) { if (cur.matches(sel)) return cur; cur = cur.parentElement || null; }
    return null;
  }
  getBoundingClientRect() { return { left: 0, right: 1200, width: 1200, height: 700 }; }
  scrollIntoView() {}
  focus() { document.activeElement = this; }
  blur() { if (document.activeElement === this) document.activeElement = body; }
  select() {}
}

const body = new Element("body");
body.dataset.activeProject = "alpha";
body.dataset.view = "scorecard";
body.dataset.layout = "list";
body.dataset.groupBy = "status";

const listBoard = new Element("section"); listBoard.id = "list-board";
const kanbanBoard = new Element("section"); kanbanBoard.id = "kanban-board"; kanbanBoard.classList.add("hidden");
const dagBoard = new Element("section"); dagBoard.id = "dag-board"; dagBoard.classList.add("hidden");
const searchInput = new Element("input"); searchInput.id = "task-search";
const statusSelect = new Element("select"); statusSelect.id = "filter-status"; statusSelect.value = "all"; statusSelect.options = [];
const scopeSelect = new Element("select"); scopeSelect.id = "filter-scope"; scopeSelect.value = "all"; scopeSelect.options = [];
const filterPopover = new Element("details"); filterPopover.id = "filter-popover";
const sbMoreMenu = new Element("details"); sbMoreMenu.id = "sb-more-menu";
const topbarMenu = new Element("details"); topbarMenu.id = "topbar-menu";
const compoundPanel = new Element("section"); compoundPanel.id = "compound-panel"; compoundPanel.dataset.compoundScope = "project";
const viewTitle = new Element("h1"); viewTitle.id = "main-view-title";
const dlgNewTask = new Element("dialog"); dlgNewTask.id = "dlg-new-task";

const navViews = ["inbox", "tasks", "goal", "review", "scorecard", "infra", "compound"];
const navBtns = navViews.map((v) => {
  const b = new Element("button");
  b.className = "sb-nav-item js-nav-view";
  b.dataset.navView = v;
  return b;
});
const layoutBtns = ["board", "list", "dag"].map((m) => {
  const b = new Element("button");
  b.className = "layout-btn";
  b.dataset.layoutMode = m;
  return b;
});
const projLinks = ["alpha", "beta", "gamma"].map((pid, i) => {
  const a = new Element("a");
  a.className = "sb-proj-item" + (pid === "alpha" ? " is-active" : "");
  a.setAttribute("href", `/ui/projects/${pid}`);
  a.setAttribute("aria-current", pid === "alpha" ? "page" : "false");
  a.dataset.projectIndex = String(i + 1);
  a.dataset.projectId = pid;
  return a;
});

function makeCard(id, title, state, bucket) {
  const c = new Element("article");
  c.className = "task-card";
  c.dataset.taskId = id;
  c.dataset.idText = id;
  c.dataset.title = title;
  c.dataset.state = state;
  c.dataset.statusBucket = bucket;
  c.dataset.bucketLabel = bucket;
  c.dataset.bucketCls = "st-ready";
  c.dataset.prio = "P1";
  c.dataset.prioNum = "10";
  c.dataset.deps = "";
  c.dataset.search = `${id} ${title}`.toLowerCase();
  return c;
}
const cards = [
  makeCard("CORE-1", "Alpha task", "ready", "ready"),
  makeCard("CORE-2", "Beta task", "claimed", "active"),
];

const ids = new Map([
  ["list-board", listBoard],
  ["kanban-board", kanbanBoard],
  ["dag-board", dagBoard],
  ["task-search", searchInput],
  ["filter-status", statusSelect],
  ["filter-scope", scopeSelect],
  ["filter-popover", filterPopover],
  ["sb-more-menu", sbMoreMenu],
  ["topbar-menu", topbarMenu],
  ["compound-panel", compoundPanel],
  ["main-view-title", viewTitle],
  ["dlg-new-task", dlgNewTask],
]);

const store = new Map();
global.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
global.sessionStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
global.CSS = { escape: (s) => String(s) };
global.HTMLDetailsElement = class HTMLDetailsElement {};

const assignedUrls = [];
let currentUrl = new URL("https://example.invalid/ui/projects/alpha?view=scorecard&layout=board");
const loc = {
  get href() { return currentUrl.href; },
  set href(v) { assignedUrls.push(String(v)); },
  get pathname() { return currentUrl.pathname; },
  get search() { return currentUrl.search; },
  assign(v) { assignedUrls.push(String(v)); },
};
const hist = {
  state: null,
  replaceState(st, _title, nextUrl) {
    this.state = st;
    currentUrl = new URL(String(nextUrl), currentUrl.href);
  },
  pushState(st, _title, nextUrl) {
    this.state = st;
    currentUrl = new URL(String(nextUrl), currentUrl.href);
  },
};

let navPlatform = "MacIntel";
Object.defineProperty(global, "navigator", {
  configurable: true,
  value: { get platform() { return navPlatform; }, get userAgent() { return navPlatform; } },
});

global.document = Object.assign(new EventTarget(), {
  body,
  documentElement: new Element("html"),
  activeElement: body,
  visibilityState: "visible",
  getElementById: (id) => ids.get(id) || null,
  querySelectorAll: (sel) => {
    if (sel === ".task-card") return cards;
    if (sel === ".sb-nav .js-nav-view" || sel === ".js-nav-view") return navBtns;
    if (sel === ".layout-btn") return layoutBtns;
    if (sel === ".sb-proj-item") return projLinks;
    if (sel === "dialog[open]") return dlgNewTask.open ? [dlgNewTask] : [];
    return [];
  },
  querySelector: (sel) => {
    if (sel === "dialog[open]") return dlgNewTask.open ? dlgNewTask : null;
    if (sel === ".score-detail") return null;
    return null;
  },
  createElement: (tag) => new Element(tag),
  createElementNS: (_ns, tag) => new Element(tag),
});
global.window = Object.assign(new EventTarget(), {
  location: loc,
  history: hist,
  innerWidth: 1280,
  setTimeout: () => 1,
  clearTimeout: () => {},
});
global.location = loc;
global.history = hist;
global.requestAnimationFrame = (fn) => fn();

const assetsDir = process.argv[1];
require(path.resolve(assetsDir, "time.js"));
require(path.resolve(assetsDir, "dag.js"));
require(path.resolve(assetsDir, "app.js"));

function press(keyName, opts = {}, target = document) {
  const ev = Object.assign(new Event("keydown", { cancelable: true, bubbles: true }), {
    key: keyName,
    code: opts.code || "",
    metaKey: !!opts.metaKey,
    ctrlKey: !!opts.ctrlKey,
    altKey: !!opts.altKey,
    shiftKey: !!opts.shiftKey,
    repeat: !!opts.repeat,
    isComposing: !!opts.isComposing,
    keyCode: opts.keyCode || 0,
  });
  target.dispatchEvent(ev);
  return ev.defaultPrevented;
}

// Initial state: scorecard view (from URL)
assert.equal(body.dataset.view, "scorecard");

// 1. G from scorecard -> jumps directly to current project's DAG, clears stale ?layout=board, closes popovers
filterPopover.open = true;
sbMoreMenu.open = true;
assert.equal(press("g"), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "dag");
assert.equal(dagBoard.classList.contains("hidden"), false);
assert.equal(kanbanBoard.classList.contains("hidden"), true);
assert.equal(store.get("dcp_ui_layout_v2"), "dag");
assert.equal(filterPopover.open, false);
assert.equal(sbMoreMenu.open, false);
assert.equal(currentUrl.searchParams.get("view"), "tasks");
assert.equal(currentUrl.searchParams.get("layout"), "dag");

// 2. Pressing G again while already on tasks+DAG is idempotent (does NOT toggle away)
assert.equal(press("G", { shiftKey: true }), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "dag");

// 3. Pressing K from DAG -> jumps directly to Kanban
assert.equal(press("k"), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "board");
assert.equal(kanbanBoard.classList.contains("hidden"), false);
assert.equal(dagBoard.classList.contains("hidden"), true);
assert.equal(store.get("dcp_ui_layout_v2"), "board");

// 4. Pressing K again while already on tasks+Kanban is idempotent
assert.equal(press("K", { shiftKey: true }), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "board");

// 4b. Pressing L from Kanban -> jumps directly to List, and L again is idempotent
assert.equal(press("l"), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "list");
assert.equal(listBoard.classList.contains("hidden"), false);
assert.equal(kanbanBoard.classList.contains("hidden"), true);
assert.equal(dagBoard.classList.contains("hidden"), true);
assert.equal(store.get("dcp_ui_layout_v2"), "list");
assert.equal(currentUrl.searchParams.get("view"), "tasks");
assert.equal(currentUrl.searchParams.get("layout"), "list");
assert.equal(press("L", { shiftKey: true }), true);
assert.equal(body.dataset.view, "tasks");
assert.equal(body.dataset.layout, "list");

// 5. G, K, and L work from EVERY non-tasks view (inbox, goal, review, scorecard, infra, compound)
for (const viewName of ["inbox", "goal", "review", "scorecard", "infra", "compound"]) {
  const navBtn = navBtns.find((b) => b.dataset.navView === viewName);
  navBtn.dispatchEvent(new Event("click"));
  assert.equal(body.dataset.view, viewName);

  assert.equal(press("g"), true, `g must jump to DAG from ${viewName}`);
  assert.equal(body.dataset.view, "tasks");
  assert.equal(body.dataset.layout, "dag");

  navBtn.dispatchEvent(new Event("click"));
  assert.equal(body.dataset.view, viewName);

  assert.equal(press("l"), true, `l must jump to List from ${viewName}`);
  assert.equal(body.dataset.view, "tasks");
  assert.equal(body.dataset.layout, "list");

  navBtn.dispatchEvent(new Event("click"));
  assert.equal(body.dataset.view, viewName);

  assert.equal(press("k"), true, `k must jump to Kanban from ${viewName}`);
  assert.equal(body.dataset.view, "tasks");
  assert.equal(body.dataset.layout, "board");
}

// 6. Existing b shortcut still toggles Board <-> List, ArrowDown/ArrowUp still navigate cards, and K jumps from List back to Board
assert.equal(press("b"), true);
assert.equal(body.dataset.layout, "list");
assert.equal(press("ArrowDown"), true);
assert.equal(document.activeElement, cards[0]);
assert.equal(press("j"), true);
assert.equal(document.activeElement, cards[1]);
assert.equal(press("ArrowUp"), true);
assert.equal(document.activeElement, cards[0]);
document.activeElement = body;
assert.equal(press("k"), true);
assert.equal(body.dataset.layout, "board");

// 7. Input / textarea / select / contenteditable / IME guards block g, k, and l
const textarea = new Element("textarea");
const editableDiv = new Element("div");
editableDiv.setAttribute("contenteditable", "true");
for (const field of [searchInput, textarea, statusSelect, editableDiv]) {
  document.activeElement = field;
  assert.equal(press("g"), false, `g must be ignored inside ${field.tagName}`);
  assert.equal(body.dataset.layout, "board");
  assert.equal(press("k"), false, `k must be ignored inside ${field.tagName}`);
  assert.equal(press("l"), false, `l must be ignored inside ${field.tagName}`);
  assert.equal(body.dataset.layout, "board");
}
document.activeElement = body;
assert.equal(press("g", { isComposing: true }), false);
assert.equal(press("l", { isComposing: true }), false);
assert.equal(body.dataset.layout, "board");

// 8. Cmd+1..9 cross-project switching (macOS)
assignedUrls.length = 0;
// Cmd+1 (active project alpha): prevented, no reload
assert.equal(press("1", { metaKey: true, code: "Digit1" }), true);
assert.deepEqual(assignedUrls, []);
// Cmd+2 -> /ui/projects/beta (including Numpad2, while key-repeat is suppressed)
assert.equal(press("2", { metaKey: true, code: "Digit2" }), true);
assert.deepEqual(assignedUrls, ["/ui/projects/beta"]);
assignedUrls.length = 0;
assert.equal(press("2", { metaKey: true, code: "Numpad2" }), true);
assert.deepEqual(assignedUrls, ["/ui/projects/beta"]);
assignedUrls.length = 0;
assert.equal(press("2", { metaKey: true, code: "Digit2", repeat: true }), true);
assert.deepEqual(assignedUrls, []);
// Cmd+3 works even when focused inside search input
assignedUrls.length = 0;
document.activeElement = searchInput;
assert.equal(press("3", { metaKey: true, code: "Digit3" }), true);
assert.deepEqual(assignedUrls, ["/ui/projects/gamma"]);
document.activeElement = body;
// Cmd+5 (out of range) -> not prevented, no navigation
assignedUrls.length = 0;
assert.equal(press("5", { metaKey: true, code: "Digit5" }), false);
assert.deepEqual(assignedUrls, []);
// Ctrl+2 on macOS must NOT hijack macOS Spaces
assert.equal(press("2", { ctrlKey: true, code: "Digit2" }), false);
assert.deepEqual(assignedUrls, []);

// 9. Alt/Option+2 fallback works outside input (even when key is macOS dead symbol '™'), ignored inside input
assert.equal(press("™", { altKey: true, code: "Digit2" }), true);
assert.deepEqual(assignedUrls, ["/ui/projects/beta"]);
assignedUrls.length = 0;
document.activeElement = searchInput;
assert.equal(press("™", { altKey: true, code: "Digit2" }), false);
assert.deepEqual(assignedUrls, []);
document.activeElement = body;

// 10. Non-macOS Ctrl+2 switches projects
navPlatform = "Linux x86_64";
assignedUrls.length = 0;
assert.equal(press("2", { ctrlKey: true, code: "Digit2" }), true);
assert.deepEqual(assignedUrls, ["/ui/projects/beta"]);
navPlatform = "MacIntel";

// 11. Open modal dialog blocks G, K, L, and Cmd+2
dlgNewTask.open = true;
assignedUrls.length = 0;
assert.equal(press("g"), false);
assert.equal(press("l"), false);
assert.equal(body.dataset.layout, "board");
assert.equal(press("2", { metaKey: true, code: "Digit2" }), false);
assert.deepEqual(assignedUrls, []);
dlgNewTask.open = false;
"""
    subprocess.run([node_bin, "-e", script, str(assets_dir)], check=True, timeout=30)


def test_global_keyboard_shortcuts_subpages_and_mobile_via_node() -> None:
    """Exercise G/K/Cmd+N on .score-detail, group_by=milestone, and mobile #mobile-dag."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    repo_root = Path(__file__).resolve().parents[1]
    assets_dir = repo_root / "src" / "dcp" / "server" / "ui" / "assets"
    script = r"""
const assert = require("node:assert/strict");
const path = require("node:path");

function runScenario({ urlStr, groupBy = "status", hasScoreDetail = false, innerWidth = 1280, useProjTabsOnly = false, size = 0, lazy = false, revision = "" }) {
  class Element extends EventTarget {
    constructor(tagName) {
      super();
      this.tagName = tagName;
      this.dataset = {};
      this.children = [];
      this.attributes = {};
      this.style = {};
      this.open = false;
      this.hidden = false;
      this.value = "";
      const names = new Set();
      this.classList = {
        add: (...xs) => xs.forEach((n) => n && names.add(n)),
        remove: (...xs) => xs.forEach((n) => n && names.delete(n)),
        contains: (name) => names.has(name),
        toggle: (name, on) => {
          const next = on === undefined ? !names.has(name) : !!on;
          if (next) names.add(name);
          else names.delete(name);
          return next;
        },
      };
    }
    set className(v) { this.attributes.class = String(v || ""); for (const n of String(v || "").split(/\s+/)) if (n) this.classList.add(n); }
    get className() { return this.attributes.class || ""; }
    set textContent(v) { this.text = String(v ?? ""); this.children = []; }
    get textContent() { return this.children.length === 0 ? (this.text || "") : this.children.map((c) => c.textContent).join(""); }
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === "id") this.id = String(v); if (k === "class") this.className = v; }
    getAttribute(k) { return this.attributes[k] ?? null; }
    removeAttribute(k) { delete this.attributes[k]; }
    append(...els) { for (const el of els) this.appendChild(el); }
    appendChild(el) {
      if (typeof el === "string") { const t = new Element("#text"); t.text = el; this.children.push(t); return t; }
      el.remove();
      this.children.push(el); el.parentElement = this; return el;
    }
    remove() {
      if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(el => el !== this);
      this.parentElement = null;
    }
    insertBefore(el, ref) {
      if (el.parentElement) el.parentElement.children = el.parentElement.children.filter((c) => c !== el);
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, el);
      else this.children.push(el);
      el.parentElement = this;
      return el;
    }
    replaceChildren(...els) { this.children = []; this.append(...els); }
    prepend(...els) { for (let i = els.length - 1; i >= 0; i--) { els[i].parentElement = this; this.children.unshift(els[i]); } }
    *descendants() { for (const c of this.children) { yield c; yield* c.descendants(); } }
    contains(el) { return el === this || [...this.descendants()].includes(el); }
    matches(sel) {
      for (const p of sel.split(",").map((s) => s.trim())) {
        const tabStop = p.match(/^\.(dag-node|dag-tray-card)\[tabindex="0"\]$/);
        if (tabStop && this.classList.contains(tabStop[1]) && this.getAttribute("tabindex") === "0") return true;
        if (p === "[data-live-removed='1']" && this.dataset.liveRemoved === "1") return true;
        if (p.startsWith(".") && this.classList.contains(p.slice(1))) return true;
        if (p.startsWith("#") && this.id === p.slice(1)) return true;
        if (this.tagName.toLowerCase() === p.toLowerCase()) return true;
      }
      return false;
    }
    querySelectorAll(sel) { return [...this.descendants()].filter((el) => el.matches(sel)); }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    closest(sel) { let c = this; while (c) { if (c.matches(sel)) return c; c = c.parentElement || null; } return null; }
    getBoundingClientRect() { return { left: 0, right: innerWidth, width: innerWidth, height: 700 }; }
    showModal() { this.open = true; }
    close() { this.open = false; }
    scrollIntoView() {}
    focus() { document.activeElement = this; }
    blur() { if (document.activeElement === this) document.activeElement = document.body; }
  }

  const body = new Element("body");
  body.dataset.activeProject = "alpha";
  body.dataset.view = hasScoreDetail ? "scorecard" : "compound";
  body.dataset.layout = "list";
  body.dataset.groupBy = groupBy;
  body.dataset.projectTaskCount = "1";
  body.dataset.boardRevision = revision;

  const container = new Element("main"); container.id = "main-content"; container.setAttribute("tabindex", "-1");
  const dagBoard = new Element("section"); dagBoard.id = "dag-board"; dagBoard.classList.add("hidden");
  const mobileDag = new Element("dialog"); mobileDag.id = "mobile-dag";
  const mobileSheet = new Element("section"); mobileSheet.id = "mobile-dag-sheet"; mobileSheet.hidden = true;
  const mobileSearch = new Element("div"); mobileSearch.id = "mobile-dag-search"; mobileSearch.hidden = true;
  const mobileSearchToggle = new Element("button"); mobileSearchToggle.id = "mobile-dag-search-toggle";
  const mobileMore = new Element("button"); mobileMore.id = "mobile-dag-more";
  const mobileExpand = new Element("button"); mobileExpand.id = "mobile-dag-expand";
  mobileDag.append(mobileSearch, mobileSheet);
  container.append(dagBoard, mobileDag);

  const listBoard = new Element("section"); listBoard.id = "list-board";
  const kanbanBoard = new Element("section"); kanbanBoard.id = "kanban-board"; kanbanBoard.classList.add("hidden");
  container.append(listBoard, kanbanBoard);
  const compoundPanel = new Element("section"); compoundPanel.id = "compound-panel"; compoundPanel.dataset.compoundScope = "project";
  const scoreDetail = hasScoreDetail ? new Element("section") : null;
  if (scoreDetail) scoreDetail.className = "score-detail";

  const navBtns = ["tasks", "scorecard", "compound"].map((v) => {
    const b = new Element("button"); b.className = "sb-nav-item js-nav-view"; b.dataset.navView = v; return b;
  });
  const projTabs = ["alpha", "beta"].map((pid, idx) => {
    const a = new Element("a");
    a.className = useProjTabsOnly ? ("proj-tab" + (pid === "alpha" ? " active" : "")) : ("sb-proj-item" + (pid === "alpha" ? " is-active" : ""));
    a.setAttribute("href", `/ui/projects/${pid}`);
    a.dataset.projectIndex = String(idx + 1);
    a.dataset.projectId = pid;
    return a;
  });

  const ids = new Map([
    ["main-content", container],
    ["list-board", listBoard],
    ["kanban-board", kanbanBoard],
    ["dag-board", dagBoard],
    ["mobile-dag", mobileDag],
    ["mobile-dag-sheet", mobileSheet],
    ["mobile-dag-search", mobileSearch],
    ["mobile-dag-search-toggle", mobileSearchToggle],
    ["mobile-dag-more", mobileMore],
    ["mobile-dag-expand", mobileExpand],
    ["compound-panel", compoundPanel],
  ]);

  const cards = Array.from({length: size}, (_, index) => {
    const card = new Element("article");
    card.className = "task-card";
    listBoard.append(card);
    card.dataset = {taskId: "T-" + index, state: "ready", statusBucket: "ready", title: "Task " + index,
      scope: "goal", search: "task " + index, depends: JSON.stringify(index ? ["T-" + (index - 1)] : [])};
    return card;
  });
  const controls = {};
  for (const [id, tag] of Object.entries({"task-search":"input", "filter-status":"select", "filter-scope":"select",
    "inspector-title":"h2", "inspector-pane":"aside", "inspector-body":"section", "inspector-close":"button",
    "mobile-dag-detail":"button", "mobile-task-detail":"dialog"})) {
    controls[id] = new Element(tag);
    ids.set(id, controls[id]);
  }
  container.append(controls["inspector-pane"]);
  controls["filter-status"].options = ["all", "ready", "active"].map(value => ({value}));
  controls["filter-scope"].options = ["all", "goal"].map(value => ({value}));
  const groupLinks = [
    ["group-by-tab", "?group_by=status"], ["group-by-tab", "?group_by=domain"],
    ["milestone-pill", "?group_by=milestone&milestone=M2"], ["group-bar-dag-link", "?layout=dag"],
    ["dag-back-group-link", "?group_by=milestone"],
  ].map(([cls, href]) => {
    const link = new Element("a"); link.className = cls; link.href = href; return link;
  });
  container.append(...groupLinks);
  body.append(container);
  controls["inspector-pane"].append(controls["inspector-title"], controls["inspector-body"]);
  for (const cls of ["mobile-dag-task-id", "mobile-dag-relations", "mobile-dag-sheet-body"]) {
    const el = new Element("div"); el.className = cls; mobileSheet.append(el);
  }
  mobileSheet.append(new Element("h2"), controls["mobile-dag-detail"]);
  const layouts = ["list", "board", "dag"].map(mode => {
    const btn = new Element("button"); btn.dataset.layoutMode = mode; return btn;
  });
  const compoundBody = new Element("div");
  ids.set("compound-panel-body", compoundBody);
  const compoundBadge = new Element("span");
  const requests = [];
  global.fetch = async url => {
    requests.push(url);
    return {ok: true, json: async () => ({active_pid:"alpha", html:"<p>loaded panel</p>",
      projects:[{project_id:"alpha", card_health:{active:1}, pending_proposals:[]}], summary:{projects_due:[]}})};
  };
  const store = new Map([["dcp_ui_layout_v2", "board"]]);
  global.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  };
  global.sessionStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
  global.CSS = { escape: (s) => String(s) };
  global.HTMLDetailsElement = class HTMLDetailsElement {};

  const assignedUrls = [];
  let reloads = 0;
  const historyStack = [{ state: null, url: new URL(urlStr) }];
  let histIdx = 0;
  const loc = {
    get href() { return historyStack[histIdx].url.href; },
    set href(v) { assignedUrls.push(String(v)); },
    get pathname() { return historyStack[histIdx].url.pathname; },
    get search() { return historyStack[histIdx].url.search; },
    assign(v) { assignedUrls.push(String(v)); },
    reload() { reloads++; },
  };
  const hist = {
    get state() { return historyStack[histIdx].state; },
    replaceState(st, _t, u) { historyStack[histIdx] = { state: st, url: new URL(String(u), loc.href) }; },
    pushState(st, _t, u) {
      historyStack.splice(histIdx + 1);
      historyStack.push({ state: st, url: new URL(String(u), loc.href) });
      histIdx = historyStack.length - 1;
    },
    back() {
      if (histIdx > 0) {
        histIdx -= 1;
        window.dispatchEvent(new Event("popstate"));
      }
    },
  };

  Object.defineProperty(global, "navigator", {
    configurable: true,
    value: { platform: "MacIntel", userAgent: "MacIntel" },
  });

  global.document = Object.assign(new EventTarget(), {
    body,
    head: new Element("head"),
    contains: el => body.contains(el),
    documentElement: new Element("html"),
    activeElement: body,
    visibilityState: "visible",
    getElementById: (id) => ids.get(id) || null,
    querySelectorAll: (sel) => {
      if (sel === ".task-card") return cards;
      if (sel === ".kanban-card" || sel.includes(".group-by-tab")) return body.querySelectorAll(sel);
      if (sel === ".layout-btn") return layouts;
      if (sel === ".sb-nav .js-nav-view" || sel === ".js-nav-view") return navBtns;
      if (sel === ".sb-proj-item") return useProjTabsOnly ? [] : projTabs;
      if (sel === ".proj-tab") return useProjTabsOnly ? projTabs : [];
      if (sel === "dialog[open]") return mobileDag.open ? [mobileDag] : [];
      return [];
    },
    querySelector: (sel) => {
      if (sel === ".score-detail") return scoreDetail;
      if (sel.includes('data-nav-view="compound"') && sel.includes(".sb-badge")) return compoundBadge;
      if (sel === "dialog[open]") return mobileDag.open ? mobileDag : null;
      return null;
    },
    createElement: (tag) => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
  });
  global.window = Object.assign(new EventTarget(), {
    location: loc,
    history: hist,
    innerWidth,
    scrollY: 0,
    scrollTo: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
  });
  global.location = loc;
  global.history = hist;
  global.requestAnimationFrame = (fn) => fn();

  const assetsDir = process.argv[1];
  for (const f of lazy ? ["time.js", "app.js"] : ["time.js", "dag.js", "app.js"]) {
    const p = path.resolve(assetsDir, f);
    delete require.cache[require.resolve(p)];
    require(p);
  }

  function press(keyName, opts = {}) {
    const ev = Object.assign(new Event("keydown", { cancelable: true, bubbles: true }), {
      key: keyName,
      code: opts.code || "",
      metaKey: !!opts.metaKey,
      ctrlKey: !!opts.ctrlKey,
      altKey: !!opts.altKey,
      shiftKey: !!opts.shiftKey,
    });
    document.dispatchEvent(ev);
    return ev.defaultPrevented;
  }

  return { body, mobileDag, mobileSheet, dagBoard, controls, cards, layouts, assignedUrls, store, press,
    navBtns, requests, compoundBody, compoundPanel, groupLinks, kanbanBoard, reloads: () => reloads,
    href: () => loc.href, back: () => hist.back(), entries: () => historyStack.length };
}

// Scenario A: .score-detail subpage -> G jumps via URL to tasks+dag, K to tasks+board, L to tasks+list
{
  const s = runScenario({ urlStr: "https://example.invalid/ui/projects/alpha?view=scorecard&group=G1", hasScoreDetail: true });
  assert.equal(s.press("g"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=dag"]);
  assert.equal(s.store.get("dcp_ui_layout_v2"), "dag");

  s.assignedUrls.length = 0;
  assert.equal(s.press("k"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=board"]);
  assert.equal(s.store.get("dcp_ui_layout_v2"), "board");

  s.assignedUrls.length = 0;
  assert.equal(s.press("l"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=list"]);
  assert.equal(s.store.get("dcp_ui_layout_v2"), "list");
}

// Scenario B: group_by=milestone -> G/K preserve from_group_by & milestone, L switches in-place to tasks list without losing grouping
{
  const s = runScenario({
    urlStr: "https://example.invalid/ui/projects/alpha?group_by=milestone&milestone=M2",
    groupBy: "milestone",
  });
  s.navBtns.find(btn => btn.dataset.navView === "compound").dispatchEvent(new Event("click"));
  assert.equal(s.body.dataset.view, "compound");
  assert.equal(s.press("l"), true);
  assert.deepEqual(s.assignedUrls, []);
  assert.equal(s.body.dataset.view, "tasks");
  assert.equal(s.store.get("dcp_ui_layout_v2"), "list");
  // Pressing L again while already on milestone list is idempotent
  assert.equal(s.press("l"), true);
  assert.deepEqual(s.assignedUrls, []);

  assert.equal(s.press("g"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=dag&from_group_by=milestone&milestone=M2"]);

  s.assignedUrls.length = 0;
  s.layouts.find(btn => btn.dataset.layoutMode === "board").dispatchEvent(new Event("click"));
  assert.equal(s.assignedUrls[0], "/ui/projects/alpha?view=tasks&layout=board&from_group_by=milestone&milestone=M2");
  s.assignedUrls.length = 0;
  assert.equal(s.press("k"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=board&from_group_by=milestone&milestone=M2"]);
}

// Scenario B2: group_by=domain -> G preserves from_group_by=domain, K goes to tasks+board
{
  const s = runScenario({
    urlStr: "https://example.invalid/ui/projects/alpha?group_by=domain",
    groupBy: "domain",
  });
  assert.equal(s.press("g"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=dag&from_group_by=domain"]);
  s.assignedUrls.length = 0;
  s.layouts.find(btn => btn.dataset.layoutMode === "board").dispatchEvent(new Event("click"));
  assert.equal(s.assignedUrls[0], "/ui/projects/alpha?view=tasks&layout=board&from_group_by=domain");
  s.assignedUrls.length = 0;
  assert.equal(s.press("k"), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/alpha?view=tasks&layout=board&from_group_by=domain"]);
}

// Scenario C: mobile viewport -> G opens #mobile-dag from compound, K leaves #mobile-dag back to tasks, Cmd+2 uses .proj-tab fallback
{
  const s = runScenario({
    urlStr: "https://example.invalid/ui/projects/alpha?view=compound",
    innerWidth: 390,
    useProjTabsOnly: true,
  });
  assert.equal(s.body.dataset.view, "compound");
  assert.equal(s.mobileDag.open, false);

  assert.equal(s.press("g"), true);
  assert.equal(s.body.dataset.view, "tasks");
  assert.equal(s.mobileDag.open, true);

  // Cmd+2 works even while #mobile-dag is open and only .proj-tab exists
  assert.equal(s.press("2", { metaKey: true, code: "Digit2" }), true);
  assert.deepEqual(s.assignedUrls, ["/ui/projects/beta"]);

  // K closes #mobile-dag and returns to tasks (board preference)
  assert.equal(s.press("k"), true);
  assert.equal(s.mobileDag.open, false);
  assert.equal(s.body.dataset.view, "tasks");
  assert.equal(s.store.get("dcp_ui_layout_v2"), "board");

  // Re-open #mobile-dag via G, then L closes #mobile-dag and stores list preference
  assert.equal(s.press("g"), true);
  assert.equal(s.mobileDag.open, true);
  assert.equal(s.press("l"), true);
  assert.equal(s.mobileDag.open, false);
  assert.equal(s.body.dataset.view, "tasks");
  assert.equal(s.store.get("dcp_ui_layout_v2"), "list");
}
require(path.resolve(process.argv[1], "../../../../..", "tests/ui_incremental_sync.cjs"))(runScenario)
  .catch(err => { console.error(err); process.exitCode = 1; });

"""
    subprocess.run([node_bin, "-e", script, str(assets_dir)], check=True, timeout=30)
