"""Regression tests for UI-220 primary workspace & inspector UX fixes."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dcp.server.ui import ASSETS, UI_CSS, UI_JS, render_board_page

ROOT = Path(__file__).resolve().parents[1]
POLISH_JS = ROOT / "src/dcp/server/ui/assets/modules/primary_ux_polish.js"
POLISH_CSS = ROOT / "src/dcp/server/ui/assets/modules/primary_ux_polish.css"


def test_primary_ux_assets_bundled_strict_csp_and_node_syntax() -> None:
    app_js = ASSETS["app.js"].data.decode("utf-8")
    dag_js = ASSETS["dag.js"].data.decode("utf-8")
    settings_css = ASSETS["settings.css"].data.decode("utf-8")

    assert "__DCP_PRIMARY_UX__" in app_js
    assert "__DCP_PRIMARY_UX__" in UI_JS
    assert ".dcp-copy-fallback" in settings_css
    assert ".dcp-copy-fallback" in UI_CSS

    polish_css = POLISH_CSS.read_text(encoding="utf-8")
    polish_js = POLISH_JS.read_text(encoding="utf-8")
    for text in (polish_css, polish_js):
        assert "http://" not in text and "https://" not in text
        assert "onclick=" not in text
        assert 'style="' not in text

    node = shutil.which("node")
    if node:
        for name, source in (("app.js", app_js), ("dag.js", dag_js)):
            chk = subprocess.run([node, "--check"], input=source, text=True, capture_output=True)
            assert chk.returncode == 0, f"{name} syntax error:\n{chk.stderr}"


def test_css_overrides_narrow_inbox_toolbar_and_1280_overlay_drawer() -> None:
    """Fixes 4 & 5: CSS cascade overrides settings.css:371 and app.css:441 cleanly."""
    settings_css = ASSETS["settings.css"].data.decode("utf-8")

    # Fix 4: primary_ux_polish.css is appended AFTER settings.css:371
    hide_idx = settings_css.index('body[data-view="inbox"][data-manual-count="0"] .slot-tasks { display: none; }')
    att_keep = 'body[data-view="inbox"][data-manual-count="0"][data-attention-count]:not([data-attention-count="0"]) .slot-tasks'
    blk_keep = 'body[data-view="inbox"][data-manual-count="0"][data-blocked-heads-count]:not([data-blocked-heads-count="0"]) .slot-tasks'
    flt_keep = 'body[data-view="inbox"][data-manual-count="0"][data-sub-filtering="1"] .slot-tasks'
    assert settings_css.index(att_keep) > hide_idx
    assert settings_css.index(blk_keep) > hide_idx
    assert settings_css.index(flt_keep) > hide_idx
    assert 'body[data-view="inbox"][data-manual-count="0"] .slot-tasks > #list-board' in settings_css
    # Ensure #task-workspace and #list-empty-state are NOT collapsed by the empty list rule
    assert ".slot-tasks > #task-workspace" not in settings_css
    assert ".slot-tasks > #list-empty-state" not in settings_css

    # Fix 5: 960px..1319px overlay inspector starts below 50px .main-header AFTER app.css
    app_overlay_idx = UI_CSS.index("@media (min-width: 960px) and (max-width: 1319px)")
    polish_css = POLISH_CSS.read_text(encoding="utf-8")
    media_match = re.search(
        r"@media\s*\(min-width:\s*960px\)\s*and\s*\(max-width:\s*1319px\)\s*\{(.*?)\n\}",
        polish_css,
        re.DOTALL,
    )
    assert media_match is not None
    block = media_match.group(1)
    assert 'body[data-inspector-open="1"] .inspector-pane' in block
    assert "top: var(--topbar-height, 50px);" in block
    assert "bottom: 0;" in block
    assert "height: auto;" in block
    assert UI_CSS.rindex("top: var(--topbar-height, 50px);") > app_overlay_idx

    # Board HTML still loads settings.css AFTER app.css
    html = render_board_page(
        projects=[{"project_id": "demo", "repository_slug": "org/demo"}],
        active_project={"project_id": "demo", "repository_slug": "org/demo"},
        tasks=[],
        progress={"total": 0, "by_state": {}},
        ready_next_ids=set(),
        operations=[],
        health={},
    )
    assert html.index("/ui/assets/app.css") < html.index("/ui/assets/settings.css")


def test_edit_task_modal_immediate_loading_and_request_sequence_guard() -> None:
    """Fix 1: Clicking edit task immediately opens #dlg-edit-task in loading state and ignores late responses/errors."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class El {
  constructor(tag, id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this.value = "";
    this.textContent = "";
    this.placeholder = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
    this.type = tag === "input" ? "text" : (tag === "button" ? "button" : "");
    this.name = "";
    const classes = new Set();
    this._classes = classes;
    this.classList = {
      add: (...ns) => ns.forEach((n) => n && classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      toggle: (n, on) => (on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n))),
      contains: (n) => classes.has(n),
    };
  }
  get className() { return [...this._classes].join(" "); }
  set className(s) { this._classes.clear(); for (const n of String(s || "").split(/\s+/)) if (n) this._classes.add(n); }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return i >= 0 ? (this.parentNode.children[i + 1] || null) : null;
  }
  append(...els) {
    for (const el of els) {
      if (el instanceof El) { el.parentNode = this; this.children.push(el); }
    }
  }
  appendChild(el) { this.append(el); return el; }
  prepend(el) { el.parentNode = this; this.children.unshift(el); }
  after(el) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    el.parentNode = this.parentNode;
    this.parentNode.children.splice(idx + 1, 0, el);
  }
  insertBefore(el, ref) {
    el.parentNode = this;
    const idx = ref ? this.children.indexOf(ref) : -1;
    if (idx >= 0) this.children.splice(idx, 0, el);
    else this.children.push(el);
    return el;
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, ev = {}) {
    for (const fn of (this.listeners.get(type) || [])) fn(ev);
  }
  showModal() { this.open = true; }
  close() {
    if (!this.open) return;
    this.open = false;
    this.dispatch("close");
  }
  *descendants() {
    for (const c of this.children) { yield c; yield* c.descendants(); }
  }
  querySelectorAll(sel) {
    const parts = sel.split(",").map((s) => s.trim());
    return [...this.descendants()].filter((el) => parts.some((p) => {
      if (p.startsWith(".")) return el.classList.contains(p.slice(1));
      if (p === 'button[type="submit"]') return el.tagName === "BUTTON" && el.type === "submit";
      if (p === '[name="max_auto_retries"]') return el.name === "max_auto_retries";
      return el.tagName.toLowerCase() === p;
    }));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const byId = new Map();
function reg(tag, id, extra = {}) {
  const el = Object.assign(new El(tag, id), extra);
  if (id) byId.set(id, el);
  return el;
}

const dlgEdit = reg("dialog", "dlg-edit-task");
const formEdit = reg("form", "form-edit-task");
formEdit.dataset.githubProvider = "0";
const meta = reg("div"); meta.classList.add("edit-task-meta");
const idLabel = reg("code", "edit-task-id-label");
const idInput = reg("input", "edit-task-id", { type: "hidden", name: "task_id" });
const errBox = reg("div", "edit-task-error"); errBox.classList.add("hidden");
const descWarn = reg("div", "edit-task-desc-warn"); descWarn.classList.add("hidden");
const titleInput = reg("input", "edit-task-title", { name: "title" });
const prioInput = reg("input", "edit-task-priority", { name: "priority" });
const labelsInput = reg("input", "edit-task-labels", { name: "labels" });
const descInput = reg("textarea", "edit-task-description", { name: "description" });
const acInput = reg("textarea", "edit-task-acceptance", { name: "acceptance" });
const depInput = reg("input", "edit-task-depends", { name: "depends_on" });
const pathInput = reg("textarea", "edit-task-paths", { name: "owned_paths" });
const expAcInput = reg("textarea", "edit-task-exploratory-acceptance", { name: "exploratory_acceptance" });
const reasonInput = reg("input", "edit-task-reason", { name: "reason" });
const retriesInput = reg("input", "", { name: "max_auto_retries" });
const ghWrap = reg("div", "edit-task-gh-wrap"); ghWrap.classList.add("hidden");
const ghChk = reg("input", "edit-task-sync-gh", { type: "checkbox" });
const ghLabel = reg("span", "edit-task-gh-label");
const advDetails = reg("details");
const submitBtn = reg("button", "", { type: "submit", textContent: "保存变更" });
const cancelBtn = reg("button", "", { type: "button", textContent: "取消" }); cancelBtn.classList.add("js-close-dialog");
formEdit.elements = { max_auto_retries: retriesInput };
formEdit.append(errBox, meta, idLabel, idInput, descWarn, titleInput, prioInput, labelsInput, descInput, acInput, depInput, pathInput, expAcInput, reasonInput, retriesInput, ghWrap, ghChk, ghLabel, advDetails, submitBtn, cancelBtn);
dlgEdit.append(formEdit);

const pendingFetches = [];
const errors = [];
const context = vm.createContext({
  document: {
    body: Object.assign(new El("body"), { dataset: {} }),
    getElementById: (id) => {
      if (byId.has(id)) return byId.get(id);
      return [...formEdit.descendants()].find((el) => el.id === id) || null;
    },
    createElement: (tag) => new El(tag),
    querySelectorAll: () => [],
    querySelector: () => null,
  },
  window: { setTimeout, clearTimeout },
  fetch: (url) => new Promise((resolve, reject) => pendingFetches.push({ url, resolve, reject })),
  AbortController,
  console,
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const ux = context.__DCP_PRIMARY_UX__;
assert(ux && typeof ux.openEditTaskDialog === "function");

const setDialogError = (_id, msg) => {
  errBox.textContent = String(msg || "");
  errBox.classList.toggle("hidden", !msg);
  errors.push(String(msg || ""));
};

(async () => {
  // 1. Clicking Edit on Task A opens #dlg-edit-task IMMEDIATELY in loading state with submit disabled
  const btnA = { dataset: { project: "demo", task: "TASK-A" } };
  const pA = ux.openEditTaskDialog(btnA, { setDialogError });
  assert.equal(dlgEdit.open, true, "Dialog must open immediately on click");
  assert.equal(idLabel.textContent, "TASK-A");
  assert.equal(idInput.value, "TASK-A");
  assert.equal(submitBtn.disabled, true, "Submit button must be disabled while loading");
  assert.equal(cancelBtn.disabled, false, "Cancel button must stay enabled while loading");
  assert.equal(ux.canSubmitEditTask(formEdit), false, "Submit guard must reject Enter submit while loading");
  const loadingEl = formEdit.querySelector(".edit-task-loading");
  assert(loadingEl && !loadingEl.classList.contains("hidden") && loadingEl.textContent.includes("正在加载任务详情"));

  // 2. User closes dialog and opens Task B while Task A's fetch is still in flight
  dlgEdit.close();
  const btnB = { dataset: { project: "demo", task: "TASK-B" } };
  const pB = ux.openEditTaskDialog(btnB, { setDialogError });
  assert.equal(dlgEdit.open, true);
  assert.equal(idLabel.textContent, "TASK-B");
  assert.equal(submitBtn.disabled, true);
  assert.equal(pendingFetches.length, 2);

  // Task B resolves fast
  pendingFetches[1].resolve({
    ok: true,
    status: 200,
    json: async () => ({
      task: { task_id: "TASK-B", title: "Title B", priority: 20, max_auto_retries: 3, labels: [], depends_on: [], owned_paths: [], acceptance: [] },
      description: "Desc B",
      description_status: "complete",
    }),
  });
  await pB;
  assert.equal(titleInput.value, "Title B");
  assert.equal(idInput.value, "TASK-B");
  assert.equal(submitBtn.disabled, false);
  assert.equal(ux.canSubmitEditTask(formEdit), true);
  assert(loadingEl.classList.contains("hidden"));

  // User starts typing a draft in Task B
  titleInput.value = "User Draft B";

  // 3. Task A's late response arrives -> MUST NOT overwrite Task B or user's draft!
  pendingFetches[0].resolve({
    ok: true,
    status: 200,
    json: async () => ({
      task: { task_id: "TASK-A", title: "Stale Title A", priority: 90, max_auto_retries: 1, labels: [], depends_on: [], owned_paths: [], acceptance: [] },
      description: "Stale Desc A",
      description_status: "complete",
    }),
  });
  await pA;
  assert.equal(idInput.value, "TASK-B");
  assert.equal(idLabel.textContent, "TASK-B");
  assert.equal(titleInput.value, "User Draft B", "Late response must NOT overwrite active task draft");
  assert.equal(descInput.value, "Desc B");
  assert.equal(errBox.textContent, "");

  // 4. Reopen Task C, close immediately, then Task C fails late -> MUST NOT open dialog or pollute error box
  dlgEdit.close();
  const pC = ux.openEditTaskDialog({ dataset: { project: "demo", task: "TASK-C" } }, { setDialogError });
  dlgEdit.close();
  pendingFetches[2].reject(new Error("late network timeout"));
  await pC;
  assert.equal(dlgEdit.open, false);
  assert.equal(errBox.textContent, "", "Late error for closed dialog must be ignored");

  // 5. Active dialog error displays inside #edit-task-error and keeps submit disabled
  const pD = ux.openEditTaskDialog({ dataset: { project: "demo", task: "TASK-D" } }, { setDialogError });
  pendingFetches[3].reject(new Error("boom 500"));
  await pD;
  assert.equal(dlgEdit.open, true);
  assert.match(errBox.textContent, /boom 500/);
  assert.equal(submitBtn.disabled, true);
  assert.equal(ux.canSubmitEditTask(formEdit), false);

  console.log("FIX1_EDIT_RACE_PASSED");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", script, str(POLISH_JS)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Fix 1 test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "FIX1_EDIT_RACE_PASSED" in proc.stdout


def test_desktop_url_sync_dep_jump_and_issue_hydration_in_node() -> None:
    """Fixes 2 & 3: #42 resolves to canonical B, Cmd/Ctrl opens native link, desktop URL replaceState/pushState & restore guard."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    app_js = ASSETS["app.js"].data.decode("utf-8")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const fullJs = fs.readFileSync(0, "utf8");
function slice(start, end) {
  const a = fullJs.indexOf(start);
  const b = fullJs.indexOf(end, a + 1);
  assert(a >= 0 && b > a, `Missing slice ${start} .. ${end}`);
  return fullJs.slice(a, b);
}

// 1. Test hydrateFrontmatterDepChips + taskLookup + canonical #42 -> B while explicit gh-42 stays literal
{
  const polishStart = fullJs.indexOf("/* Primary Workspace & Inspector UX helpers");
  assert(polishStart >= 0);
  const polishCode = fullJs.slice(polishStart);

  const chipHash = {
    dataset: { depIssue: "42", jumpTaskId: "#42" },
    attributes: { href: "?view=tasks&task=%2342" },
    classes: new Set(["chip", "fm-dep-chip", "js-jump-task"]),
    title: "跳转到任务 #42",
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] || null; },
    classList: {
      toggle(c, on) { if (on) chipHash.classes.add(c); else chipHash.classes.delete(c); },
    },
  };
  const chipExplicitGh = {
    dataset: { jumpTaskId: "gh-42" },
    attributes: { href: "?view=tasks&task=gh-42" },
    classes: new Set(["chip", "fm-dep-chip", "js-jump-task"]),
  };

  const cardA = { dataset: { taskId: "A", idText: "A", issueNumber: "", aliases: "", state: "ready" } };
  const cardB = { dataset: { taskId: "B", idText: "UI·#42", issueNumber: "42", aliases: "#42", state: "done" } };
  const cards = [cardA, cardB];

  // Run actual taskLookup + findTaskCard logic from app.js
  const lookupSnippet = slice("  const taskLookup = new Map", "  const cardById = taskLookup;");
  const findSnippet = slice("  function findTaskCard(id)", "  function revealTask(card)");
  const ctx = vm.createContext({
    cards,
    document: { body: { dataset: {} }, querySelectorAll: () => [], getElementById: () => null },
    window: { location: { href: "https://board.test/ui/projects/demo?view=tasks&layout=list&q=foo" }, history: { state: null, replaceState() {} } },
  });
  vm.runInContext(lookupSnippet + "\n" + findSnippet + "\n" + polishCode, ctx);

  assert.equal(ctx.findTaskCard("#42"), cardB, "#42 must resolve to canonical task B");
  assert.equal(ctx.findTaskCard("UI·#42"), cardB, "idText UI·#42 must resolve to canonical task B");
  assert.equal(ctx.findTaskCard("gh-42"), null, "Explicit gh-42 must NOT silently alias task B");

  const fakeRoot = { querySelectorAll: (sel) => (sel === ".fm-dep-chip[data-dep-issue]" ? [chipHash] : []) };
  ctx.__DCP_PRIMARY_UX__.hydrateFrontmatterDepChips(fakeRoot, ctx.findTaskCard);
  assert.equal(chipHash.dataset.jumpTaskId, "B");
  assert.equal(chipHash.attributes.href, "?view=tasks&task=B");
  assert(chipHash.classes.has("chip-dep-done"));
  assert.equal(chipExplicitGh.dataset.jumpTaskId, "gh-42");
  assert.equal(chipExplicitGh.attributes.href, "?view=tasks&task=gh-42");
}

// 2. Test desktop URL sync: replaceState on card click & prev/next, pushState on dep chip jump, skip write-back during restoreUrlSelection, preserve view/layout/q/state
{
  const startUrl = "https://board.test/ui/projects/demo?view=tasks&layout=list&q=alpha&state=ready";
  const entries = [startUrl];
  let idx = 0;
  let replaceCount = 0;
  let pushCount = 0;
  let popHandler = null;
  let selectedTaskId = null;

  const cardA = { dataset: { taskId: "A", idText: "A", title: "Task A", state: "ready" }, classList: { contains: () => false }, querySelector: () => null, scrollIntoView() {} };
  const cardB = { dataset: { taskId: "B", idText: "#42", issueNumber: "42", aliases: "#42", title: "Task B", state: "done" }, classList: { contains: () => false }, querySelector: () => null, scrollIntoView() {} };
  const byId = new Map([["A", cardA], ["B", cardB], ["#42", cardB]]);

  const polishStart = fullJs.indexOf("/* Primary Workspace & Inspector UX helpers");
  const polishCode = fullJs.slice(polishStart);
  const jumpHandler = fullJs.slice(fullJs.indexOf("    const jumpTaskBtn =")).split("\n  });", 1)[0];
  const routing = slice("  let inlineUrlDetails", "  // Overview shortcut");

  const ctx = vm.createContext({
    URL,
    URLSearchParams,
    document: { body: { dataset: { view: "tasks" } }, getElementById: () => null, querySelectorAll: () => [], querySelector: () => null },
    window: {
      get location() { return new URL(entries[idx]); },
      history: {
        state: null,
        replaceState(_, __, url) { replaceCount += 1; entries[idx] = url.href; },
        pushState(_, __, url) { pushCount += 1; entries.splice(++idx, Infinity, url.href); },
      },
      addEventListener(name, cb) { if (name === "popstate") popHandler = cb; },
    },
    savedView: "",
    isDesktopShell: () => true,
    mobileDetail: null,
    statusSelect: null,
    scopeSelect: null,
    searchInput: null,
    writeBoardUrl: () => {},
    selectedTaskId: null,
    closeInspector: () => { ctx.selectedTaskId = null; },
    setActiveView: (v) => { ctx.document.body.dataset.view = v; },
    findTaskCard: (id) => byId.get(id) || null,
    openInspectorForCard(card) {
      ctx.selectedTaskId = card.dataset.taskId;
      if (ctx.selectedTaskId && ctx.isDesktopShell() && !ctx.restoringUrlSelection) {
        ctx.__DCP_PRIMARY_UX__.syncInspectorTaskUrl(ctx.selectedTaskId);
      }
    },
    revealTask(card) {
      ctx.openInspectorForCard(card);
    },
    getSelected: () => ctx.selectedTaskId,
    setSelected: (v) => { ctx.selectedTaskId = v; },
  });
  vm.runInContext(polishCode, ctx);
  // Expose restoringUrlSelection & routing & jump inside ctx
  vm.runInContext(`
    ${routing.replace("let restoringUrlSelection = false;", "var restoringUrlSelection = false;")}
    function doJump(btn, mods = {}) {
      let prevented = false;
      const e = { target: { closest: () => btn }, preventDefault() { prevented = true; }, stopPropagation() {}, ...mods };
      (() => {
        ${jumpHandler}
      })();
      return prevented;
    }
  `, ctx);

  // Initial restoreUrlSelection ran with no ?task -> zero task write-back
  assert.equal(entries.length, 1);
  assert.equal(ctx.window.location.searchParams.get("task"), null);

  // Active desktop card click -> replaceState syncs task=A and preserves view/layout/q/state
  replaceCount = 0; pushCount = 0;
  ctx.openInspectorForCard(cardA);
  assert.equal(replaceCount, 1);
  assert.equal(pushCount, 0);
  assert.equal(entries.length, 1);
  assert.equal(ctx.window.location.searchParams.get("task"), "A");
  assert.equal(ctx.window.location.searchParams.get("layout"), "list");
  assert.equal(ctx.window.location.searchParams.get("q"), "alpha");
  assert.equal(ctx.window.location.searchParams.get("state"), "ready");

  // Prev/next stepping -> replaceState updates task=B without bloating history
  ctx.openInspectorForCard(cardB);
  assert.equal(replaceCount, 2);
  assert.equal(pushCount, 0);
  assert.equal(entries.length, 1);
  assert.equal(ctx.window.location.searchParams.get("task"), "B");

  // Reset to A, then Cmd+click / Ctrl+click / middle-click on dep chip MUST NOT preventDefault (native new tab!)
  ctx.openInspectorForCard(cardA);
  const chipBtn = { dataset: { jumpTaskId: "#42" }, closest: () => null, getAttribute: () => "?view=tasks&task=B" };
  assert.equal(ctx.doJump(chipBtn, { metaKey: true }), false, "Cmd+click must allow native new tab");
  assert.equal(ctx.doJump(chipBtn, { ctrlKey: true }), false, "Ctrl+click must allow native new tab");
  assert.equal(ctx.doJump(chipBtn, { button: 1 }), false, "Middle-click must allow native new tab");

  // Normal left-click on #42 dep chip -> pushState with canonical task=B (preserving q/layout/state!)
  replaceCount = 0; pushCount = 0;
  assert.equal(ctx.doJump(chipBtn, { button: 0 }), true);
  assert.equal(pushCount, 1, "Dependency jump must use pushState");
  assert.equal(entries.length, 2);
  assert.equal(ctx.window.location.searchParams.get("task"), "B");
  assert.equal(ctx.window.location.searchParams.get("q"), "alpha");
  assert.equal(ctx.window.location.searchParams.get("layout"), "list");

  // Browser Back -> popstate calls restoreUrlSelection -> restores A WITHOUT calling replaceState for task!
  replaceCount = 0; pushCount = 0;
  idx -= 1;
  popHandler();
  assert.equal(ctx.getSelected(), "A");
  assert.equal(replaceCount, 0, "restoreUrlSelection must skip task URL write-back");
  assert.equal(pushCount, 0);
}

console.log("FIX2_FIX3_URL_AND_DEP_CHECKS_PASSED");
"""
    proc = subprocess.run([node, "-e", script], input=app_js, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Fixes 2 & 3 test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "FIX2_FIX3_URL_AND_DEP_CHECKS_PASSED" in proc.stdout


def test_narrow_inbox_filter_and_clear_removes_q_from_url() -> None:
    """Fix 4: Narrow-viewport Inbox with manualCount=0 & decision cards sets subFiltering=1, reveals reset banner, and clearing removes q."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    app_js = ASSETS["app.js"].data.decode("utf-8")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const fullJs = fs.readFileSync(0, "utf8");
function slice(start, end) {
  const a = fullJs.indexOf(start);
  const b = fullJs.indexOf(end, a + 1);
  assert(a >= 0 && b > a, `Missing slice ${start} .. ${end}`);
  return fullJs.slice(a, b);
}

class FakeNode {
  constructor() {
    this.dataset = {};
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.classes = new Set();
    this.classList = {
      add: (...ns) => ns.forEach((n) => this.classes.add(n)),
      remove: (...ns) => ns.forEach((n) => this.classes.delete(n)),
      toggle: (n, on) => (on ? this.classes.add(n) : this.classes.delete(n)),
      contains: (n) => this.classes.has(n),
    };
  }
}

const body = new FakeNode();
body.dataset = { view: "inbox", manualCount: "0", attentionCount: "1", blockedHeadsCount: "0", projectTaskCount: "1" };
const statusSelect = Object.assign(new FakeNode(), { value: "all", options: [] });
const scopeSelect = Object.assign(new FakeNode(), { value: "all" });
const searchInput = Object.assign(new FakeNode(), { value: "unmatched-term" });
const listEmptyEl = new FakeNode(); listEmptyEl.classList.add("hidden");
const listEmptyTitleEl = new FakeNode();
const listEmptySubEl = new FakeNode();
const btnEmptyClear = new FakeNode(); btnEmptyClear.classList.add("hidden");
const btnEmptyAllTasks = new FakeNode(); btnEmptyAllTasks.classList.add("hidden");

const escCard = new FakeNode();
escCard.dataset = { taskId: "DEC-1", statusBucket: "escalated", scope: "other", search: "dec-1 approval needed", title: "Approval needed" };
const attItem = new FakeNode();
attItem.dataset = { attentionTask: "DEC-1" };
attItem.textContent = "Approval needed";

let currentUrl = new URL("https://board.test/ui/projects/demo?view=inbox&q=unmatched-term");
const applyCode = slice("  function matchesBoardView", "  function setLayoutMode");

const ctx = vm.createContext({
  URL,
  URLSearchParams,
  document: {
    body,
    querySelectorAll: (sel) => {
      if (sel === "#attention-section .attention-item") return [attItem];
      if (sel === "#blocked-heads-section .blocked-head-card") return [];
      return [];
    },
  },
  window: {
    get location() { return currentUrl; },
    history: {
      state: null,
      replaceState(_st, _t, url) { currentUrl = new URL(url.href); },
      pushState(_st, _t, url) { currentUrl = new URL(url.href); },
    },
  },
  activeGroupBy: "status",
  urlLayoutOverride: null,
  userPreferredLayout: "list",
  lastSyncedUrlSearch: "",
  compoundPanel: null,
  isDesktopShell: () => false,
  effectiveLayoutMode: () => "list",
  statusSelect,
  scopeSelect,
  searchInput,
  matchCountEl: new FakeNode(),
  headerCountEl: new FakeNode(),
  listEmptyEl,
  listEmptyTitleEl,
  listEmptySubEl,
  btnEmptyClear,
  btnEmptyAllTasks,
  cards: [escCard],
  allGroups: [],
  domainDoneFolds: [],
  groupSnapshot: null,
  foldSnapshot: null,
  suppressGroupPersist: false,
  selectedTaskId: null,
  updateFilterPopoverBadge: () => {},
  saveCurrentViewFilters: () => {},
  findTaskCard: (id) => (id === "DEC-1" ? escCard : null),
  getOpenAttentionCount: () => 1,
  getOpenBlockedHeadsCount: () => 0,
  syncInboxCounts: () => {},
  applyEffectiveLayout: () => {},
  inspectorHasDraft: () => false,
  closeInspector: () => {},
});
vm.runInContext(applyCode, ctx);

// Initial narrow Inbox with ?q=unmatched-term: hides non-matching decision card, marks subFiltering=1, shows reset banner
ctx.applyFilters("replaceState");
assert.equal(body.dataset.subFiltering, "1");
assert.equal(attItem.classList.contains("hidden"), true);
assert.equal(listEmptyEl.classList.contains("hidden"), false, "Empty filter banner must be visible");
assert.equal(listEmptyTitleEl.textContent, "没有匹配的任务");
assert.equal(btnEmptyClear.classList.contains("hidden"), false, "清除筛选 button must be visible");
assert.equal(currentUrl.searchParams.get("q"), "unmatched-term");

// Clearing filters restores decision card, hides empty banner, and removes q from URL
searchInput.value = "";
statusSelect.value = "all";
scopeSelect.value = "all";
ctx.applyFilters();
assert.equal(body.dataset.subFiltering, "0");
assert.equal(attItem.classList.contains("hidden"), false);
assert.equal(listEmptyEl.classList.contains("hidden"), true);
assert.equal(currentUrl.searchParams.has("q"), false, "Clearing filters must remove q from URL");

console.log("FIX4_NARROW_INBOX_PASSED");
"""
    proc = subprocess.run([node, "-e", script], input=app_js, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Fix 4 test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "FIX4_NARROW_INBOX_PASSED" in proc.stdout


def test_inspector_copy_task_id_and_clipboard_denied_fallback() -> None:
    """Fix 8: Inspector '复制任务 ID' button keeps external Issue link intact and shares read-only fallback with '复制开工指令'."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class El {
  constructor(tag, id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this.value = "";
    this.textContent = "";
    this.readOnly = false;
    this.focused = false;
    this.selected = false;
    this.selectionRange = null;
    const classes = new Set();
    this._classes = classes;
    this.classList = {
      add: (...ns) => ns.forEach((n) => n && classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      toggle: (n, on) => (on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n))),
      contains: (n) => classes.has(n),
    };
  }
  get className() { return [...this._classes].join(" "); }
  set className(s) { this._classes.clear(); for (const n of String(s || "").split(/\s+/)) if (n) this._classes.add(n); }
  get firstChild() { return this.children[0] || null; }
  append(...els) { for (const el of els) { if (el instanceof El) { el.parentNode = this; this.children.push(el); } } }
  appendChild(el) { this.append(el); return el; }
  prepend(el) { el.parentNode = this; this.children.unshift(el); }
  after(el) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    el.parentNode = this.parentNode;
    this.parentNode.children.splice(idx + 1, 0, el);
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async click() {
    for (const fn of (this.listeners.get("click") || [])) {
      await fn({ target: this, stopPropagation() {}, preventDefault() {} });
    }
  }
  focus() { this.focused = true; }
  select() { this.selected = true; }
  setSelectionRange(a, b) { this.selectionRange = [a, b]; }
  closest(sel) {
    const parts = sel.split(",").map((s) => s.trim());
    let cur = this;
    while (cur) {
      for (const p of parts) {
        if (p.startsWith("#") && cur.id === p.slice(1)) return cur;
        if (p.startsWith(".") && cur.classList.contains(p.slice(1))) return cur;
        if (cur.tagName.toLowerCase() === p) return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }
  *descendants() { for (const c of this.children) { yield c; yield* c.descendants(); } }
  querySelectorAll(sel) {
    return [...this.descendants()].filter((e) => sel.startsWith(".") ? e.classList.contains(sel.slice(1)) : e.tagName.toLowerCase() === sel);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const inspectorPane = new El("aside", "inspector-pane");
const header = new El("div"); header.classList.add("inspector-header");
const inspectorIdEl = new El("span", "inspector-id");
const issueLink = new El("a");
issueLink.classList.add("id-link");
issueLink.attributes.href = "https://github.com/org/repo/issues/42";
issueLink.textContent = "#42 ↗";
inspectorIdEl.append(issueLink);
header.append(inspectorIdEl);

const scroll = new El("div"); scroll.classList.add("inspector-scroll");
const title = new El("h2", "inspector-title");
const body = new El("div", "inspector-body");
const actions = new El("div"); actions.classList.add("actions-row", "detail-actions");
const workerBtn = new El("button"); workerBtn.classList.add("js-copy-worker-cmd"); workerBtn.textContent = "复制开工指令";
actions.append(workerBtn);
body.append(actions);
scroll.append(title, body);
inspectorPane.append(header, scroll);

let allowClipboard = true;
const copiedTexts = [];
const toasts = [];
const showToast = (msg, isErr) => toasts.push({ msg, isErr });

const ctx = vm.createContext({
  document: {
    body: Object.assign(new El("body"), { dataset: {} }),
    getElementById: (id) => ({ "inspector-pane": inspectorPane, "inspector-id": inspectorIdEl }[id] || null),
    createElement: (tag) => new El(tag),
    querySelectorAll: () => [],
    querySelector: (sel) => (sel === "#inspector-pane .inspector-scroll" ? scroll : null),
  },
  window: { setTimeout: () => 1, clearTimeout: () => {} },
  navigator: {
    clipboard: {
      writeText: async (text) => {
        if (!allowClipboard) throw new Error("NotAllowedError");
        copiedTexts.push(text);
      },
    },
  },
  console,
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const ux = ctx.__DCP_PRIMARY_UX__;

(async () => {
  // 1. Render '复制任务 ID' next to #inspector-id while keeping external Issue link intact
  ux.renderInspectorIdCopyButton(inspectorIdEl, "B", { showToast });
  assert.equal(inspectorIdEl.children.length, 2);
  assert.equal(inspectorIdEl.children[0], issueLink, "External Issue link must remain intact");
  const copyIdBtn = inspectorIdEl.querySelector(".js-copy-task-id");
  assert(copyIdBtn && copyIdBtn.textContent === "复制任务 ID");
  assert.equal(copyIdBtn.dataset.taskId, "B");

  // 2. Success path: copies canonical task ID 'B', shows nearby '已复制' feedback, no fallback box
  allowClipboard = true;
  await copyIdBtn.click();
  assert.deepEqual(copiedTexts, ["B"]);
  assert.equal(copyIdBtn.textContent, "已复制");
  assert(copyIdBtn.classList.contains("is-copied"));
  assert.equal(inspectorPane.querySelector(".dcp-copy-fallback"), null);

  // 3. Clipboard denied on '复制任务 ID': renders focused, pre-selected read-only <input> inside drawer, NO raw toast dump
  allowClipboard = false;
  toasts.length = 0;
  await copyIdBtn.click();
  const idFallback = inspectorPane.querySelector(".dcp-copy-fallback");
  assert(idFallback, "Must render fallback box inside inspector drawer when clipboard denied");
  const idField = idFallback.querySelector("input");
  assert(idField && idField.readOnly === true && idField.getAttribute("readonly") === "");
  assert.equal(idField.value, "B");
  assert.equal(idField.focused, true);
  assert.equal(idField.selected, true);
  assert.deepEqual(idField.selectionRange, [0, 1]);
  assert.equal(toasts.length, 0, "Must NOT dump text via showToast on clipboard denial");

  // 4. Clipboard denied on '复制开工指令': renders focused, pre-selected read-only <textarea> inside drawer, NO showToast(cmd, false)
  const workerCmd = "# hint\ndcp task claim --project 'demo' --id 'B' --harness \"${DCP_HARNESS:-codex}\"";
  const ok = await ux.copyTextWithFallback({
    text: workerCmd,
    button: workerBtn,
    container: inspectorPane,
    label: "B 开工指令",
    multiline: true,
    showToast,
  });
  assert.equal(ok, false);
  const fallbacks = inspectorPane.querySelectorAll(".dcp-copy-fallback");
  assert.equal(fallbacks.length, 1, "Previous fallback must be replaced cleanly");
  const cmdField = fallbacks[0].querySelector("textarea");
  assert(cmdField && cmdField.readOnly === true && cmdField.getAttribute("readonly") === "");
  assert.equal(cmdField.value, workerCmd);
  assert.equal(cmdField.focused, true);
  assert.equal(cmdField.selected, true);
  assert.deepEqual(cmdField.selectionRange, [0, workerCmd.length]);
  assert.equal(toasts.length, 0, "Must NOT call showToast(cmd, false) on clipboard denial");

  // Close button dismisses fallback and returns focus to trigger button
  const closeBtn = fallbacks[0].querySelector(".dcp-copy-fallback-close");
  assert(closeBtn);
  await closeBtn.click();
  assert.equal(inspectorPane.querySelector(".dcp-copy-fallback"), null);
  assert.equal(workerBtn.focused, true);

  // Success path on '复制开工指令' shows nearby '已复制'
  allowClipboard = true;
  const ok2 = await ux.copyTextWithFallback({
    text: workerCmd,
    button: workerBtn,
    container: inspectorPane,
    label: "B 开工指令",
    multiline: true,
    showToast,
  });
  assert.equal(ok2, true);
  assert.equal(workerBtn.textContent, "已复制");
  assert(workerBtn.classList.contains("is-copied"));

  console.log("FIX8_COPY_FALLBACK_PASSED");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", script, str(POLISH_JS)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Fix 8 test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "FIX8_COPY_FALLBACK_PASSED" in proc.stdout
