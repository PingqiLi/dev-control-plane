"""Regression tests for resizable left sidebar & right inspector drawer (UI-225)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from dcp.server.ui.static import ASSETS

_MODULE_JS = Path("src/dcp/server/ui/assets/modules/pane_resizer.js")
_MODULE_CSS = Path("src/dcp/server/ui/assets/modules/pane_resizer.css")


def test_pane_resizer_assets_bundled_and_csp_clean() -> None:
    """pane_resizer CSS/JS must bundle into served settings.css and app.js cleanly."""
    css = ASSETS["settings.css"].data.decode("utf-8")
    js = ASSETS["app.js"].data.decode("utf-8")

    # CSS custom properties, hit area, overlay topbar alignment, and DAG overlay sync
    assert "--sidebar-w" in css
    assert "--inspector-w" in css
    assert ".pane-resizer-sidebar" in css
    assert ".pane-resizer-inspector" in css
    assert "cursor: col-resize;" in css
    assert "body.is-pane-resizing" in css
    assert "top: var(--topbar-height, 50px);" in css
    assert 'html body[data-layout="dag"][data-inspector-open="1"] .dag-minimap' in css
    assert 'html body[data-inspector-open="1"] .board-stale-banner' in css
    # Container-query .main-header compaction when user widens inspector in split mode
    assert "container-name: app-main;" in css
    assert "@container app-main (max-width: 740px)" in css
    assert "@container app-main (max-width: 580px)" in css
    assert "@container app-main (max-width: 450px)" in css
    assert ".main-header .js-trigger-new-task" in css

    # JS module bundled & no inline style attributes / CDN links
    assert "__dcpPaneResizerCore" in js
    raw_js = _MODULE_JS.read_text(encoding="utf-8")
    raw_css = _MODULE_CSS.read_text(encoding="utf-8")
    assert "https://" not in raw_css and "http://" not in raw_css
    assert "https://" not in raw_js and "http://" not in raw_js
    assert 'setAttribute("style"' not in raw_js


def test_pane_resizer_js_behavior_drag_clamp_persist_keyboard_and_reset() -> None:
    """Exercise drag, clamping, localStorage persistence, dblclick/Home reset, resize & mobile."""
    script = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");

function makeElement(tag, initial = {}) {
  const attrs = Object.assign({}, initial.attrs || {});
  const listeners = new Map();
  const classes = new Set(initial.classes || []);
  const children = [];
  const styleMap = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    dataset: Object.assign({}, initial.dataset || {}),
    children,
    title: "",
    style: {
      setProperty(k, v) { styleMap.set(k, String(v)); },
      removeProperty(k) { styleMap.delete(k); },
      getPropertyValue(k) { return styleMap.get(k) || ""; },
      _map: styleMap,
    },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    appendChild(child) { children.push(child); return child; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type) || [];
      listeners.set(type, arr.filter(x => x !== fn));
    },
    dispatchEvent(ev) {
      const arr = listeners.get(ev.type) || [];
      for (const fn of [...arr]) fn(ev);
    },
    getBoundingClientRect() {
      return { width: initial.rectWidth || 0 };
    },
    setPointerCapture(id) { el._captured = id; },
    releasePointerCapture(id) { el._released = id; },
    querySelector(sel) {
      if (sel === ".app-sidebar") return initial.sidebar || null;
      if (sel === ".inspector-pane") return initial.inspector || null;
      return null;
    },
    set className(val) {
      classes.clear();
      String(val).split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    get className() { return [...classes].join(" "); },
  };
  return el;
}

const storage = new Map();
const winListeners = new Map();
const sidebar = makeElement("aside", { rectWidth: 224 });
const inspector = makeElement("aside", { rectWidth: 420 });
const shell = makeElement("div", { sidebar, inspector });
const docEl = makeElement("html");
const body = makeElement("body", { dataset: { layout: "list", inspectorOpen: "1" } });

const sandbox = {
  window: {
    innerWidth: 1440,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = winListeners.get(type) || [];
      winListeners.set(type, arr.filter(x => x !== fn));
    },
    dispatchEvent(ev) {
      const arr = winListeners.get(ev.type) || [];
      for (const fn of [...arr]) fn(ev);
    },
  },
  document: {
    readyState: "complete",
    documentElement: docEl,
    body,
    querySelector(sel) { return sel === ".app-shell" ? shell : null; },
    createElement(tag) { return makeElement(tag); },
    addEventListener() {},
  },
  MutationObserver: undefined,
};
sandbox.globalThis = sandbox;
sandbox.window.window = sandbox.window;

const code = fs.readFileSync("src/dcp/server/ui/assets/modules/pane_resizer.js", "utf8");
vm.runInNewContext(code, sandbox);

const api = sandbox.window.__dcpPaneResizer;
const core = sandbox.window.__dcpPaneResizerCore;
assert.ok(api, "resizer API should initialize");
assert.equal(sidebar.children.length, 1);
assert.equal(inspector.children.length, 1);

const sbHandle = api.handles.sidebar;
const inspHandle = api.handles.inspector;
assert.equal(sbHandle.getAttribute("role"), "separator");
assert.equal(sbHandle.getAttribute("aria-orientation"), "vertical");
assert.equal(inspHandle.getAttribute("role"), "separator");

// 1. Drag sidebar right by +80px (224 -> 304) and verify persistence & CSS var
sbHandle.dispatchEvent({ type: "pointerdown", pointerType: "mouse", button: 0, clientX: 224, pointerId: 1, preventDefault() {} });
assert.equal(body.classList.contains("is-pane-resizing"), true);
sandbox.window.dispatchEvent({ type: "pointermove", clientX: 304, pointerId: 1 });
sandbox.window.dispatchEvent({ type: "pointerup", pointerId: 1 });
assert.equal(body.classList.contains("is-pane-resizing"), false);
assert.equal(docEl.style.getPropertyValue("--sidebar-w"), "304px");
assert.equal(storage.get("dcp_ui_sidebar_w_v1"), "304");

// 2. Drag sidebar far right -> clamped to SIDEBAR_MAX (340)
sbHandle.dispatchEvent({ type: "pointerdown", pointerType: "mouse", button: 0, clientX: 304, pointerId: 2, preventDefault() {} });
sandbox.window.dispatchEvent({ type: "pointermove", clientX: 900, pointerId: 2 });
sandbox.window.dispatchEvent({ type: "pointerup", pointerId: 2 });
assert.equal(docEl.style.getPropertyValue("--sidebar-w"), "340px");

// 3. Drag inspector left by 200px (420 -> 620) in split mode (1440px, sidebar 340, main>=360 -> max 740)
inspHandle.dispatchEvent({ type: "pointerdown", pointerType: "mouse", button: 0, clientX: 1020, pointerId: 3, preventDefault() {} });
sandbox.window.dispatchEvent({ type: "pointermove", clientX: 820, pointerId: 3 });
sandbox.window.dispatchEvent({ type: "pointerup", pointerId: 3 });
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "620px");
assert.equal(storage.get("dcp_ui_inspector_w_v1"), "620");

// 4. Drag inspector further left -> preserves MAIN_MIN=360 (1440 - 340 - 360 = 740)
inspHandle.dispatchEvent({ type: "pointerdown", pointerType: "mouse", button: 0, clientX: 820, pointerId: 4, preventDefault() {} });
sandbox.window.dispatchEvent({ type: "pointermove", clientX: 100, pointerId: 4 });
sandbox.window.dispatchEvent({ type: "pointerup", pointerId: 4 });
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "740px");

// 5. Window shrinks to 1320px split mode -> re-clamps to preserve 360px center without destroying stored preference
sandbox.window.innerWidth = 1320;
sandbox.window.dispatchEvent({ type: "resize" });
const effSb1320 = parseInt(docEl.style.getPropertyValue("--sidebar-w"), 10);
const effInsp1320 = parseInt(docEl.style.getPropertyValue("--inspector-w"), 10);
assert.ok(effSb1320 + effInsp1320 <= 1320 - 360, `center squeezed: ${effSb1320} + ${effInsp1320}`);

// 6. Overlay mode at 1280px (960-1319px) -> inspector allowed up to 68% (~860px) while sidebar stays 340px
sandbox.window.innerWidth = 1280;
sandbox.window.dispatchEvent({ type: "resize" });
assert.equal(core.isOverlayMode(1280, "list"), true);
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "740px");

// 7. Mobile (<960px) removes CSS custom properties cleanly
sandbox.window.innerWidth = 768;
sandbox.window.dispatchEvent({ type: "resize" });
assert.equal(docEl.style.getPropertyValue("--sidebar-w"), "");
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "");

// 8. Return to 1600px, test keyboard fine-tuning and dblclick / Home reset
sandbox.window.innerWidth = 1600;
sandbox.window.dispatchEvent({ type: "resize" });
sbHandle.dispatchEvent({ type: "dblclick", preventDefault() {} });
assert.equal(docEl.style.getPropertyValue("--sidebar-w"), "");
assert.equal(storage.has("dcp_ui_sidebar_w_v1"), false);

// Keyboard ArrowLeft widens inspector by 16px (740 -> 756)
inspHandle.dispatchEvent({ type: "keydown", key: "ArrowLeft", shiftKey: false, preventDefault() {}, stopPropagation() {} });
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "756px");

// Keyboard Home resets inspector to default
inspHandle.dispatchEvent({ type: "keydown", key: "Home", preventDefault() {}, stopPropagation() {} });
assert.equal(docEl.style.getPropertyValue("--inspector-w"), "");
assert.equal(storage.has("dcp_ui_inspector_w_v1"), false);

// 9. Kanban overlay at 1440px (1320-1679px, layout=board)
body.dataset.layout = "board";
assert.equal(core.isOverlayMode(1440, "board"), true);
assert.equal(core.isOverlayMode(1680, "board"), false);

console.log(JSON.stringify({ ok: true }));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert json.loads(proc.stdout.strip()) == {"ok": True}
