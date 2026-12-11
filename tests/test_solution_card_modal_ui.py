"""Tests for compact uniform Solution Cards and floating detail modal (#dlg-solution-card)."""

from __future__ import annotations

import html
import json
import re
import subprocess
from datetime import UTC, datetime

from dcp.server.ui import ASSETS, UI_CSS, UI_JS
from dcp.server.ui.compound import render_compound_inner_html, render_compound_panel

NOW = datetime(2026, 12, 11, tzinfo=UTC).timestamp()


def _sample_overview(cards, *, card_metrics=None, broken_cards=None, solutions_dir="docs/solutions"):
    project = {
        "project_id": "demo-app",
        "enabled": True,
        "effective": {"collect": True, "distill": True, "inject_author": True, "inject_review": False},
        "config": {"auto_create_governance_tasks": True, "solutions_dir": solutions_dir},
        "card_health": {"active": len(cards), "expired": 0, "invalid": 0, "broken_anchor_count": len(broken_cards or [])},
        "card_drift": {"broken_anchor_cards": broken_cards or []},
        "triggers": {"due": False, "fast": {"due": False}, "slow": {"due": False}},
        "velocity": {"done_14d": 6, "done_per_active_day_14d": 1},
        "pending_proposals": [],
        "recent_runs": [],
        "cards": cards,
        "roi_summary": {"card_metrics": card_metrics or {}},
    }
    return {
        "summary": {"total_projects": 1, "enabled_projects": 1, "projects_due": []},
        "projects": [project],
        "global_proposals": [],
        "global_runs": [],
        "global_cards": cards,
    }


def _extract_card_payloads(markup: str) -> list[dict]:
    raw_list = re.findall(
        r'<textarea class="hidden js-solution-card-data" readonly tabindex="-1" aria-hidden="true">(.*?)</textarea>',
        markup,
        re.S,
    )
    return [json.loads(html.unescape(raw)) for raw in raw_list]


def test_compact_card_face_human_title_clean_summary_and_strict_csp():
    cards = [
        {
            "project_id": "demo-app",
            "card_id": "preserve-claim-invariants",
            "title": "保留升级任务的路径锁不变量",
            "status": "active",
            "rel_path": "docs/solutions/core/preserve-claim-invariants.md",
            "plain_summary": "## Context\n\n升级任务保留租约时必须同步更新路径锁与过期清理。",
            "mechanism": "State-only lease checks overlooked preserved claims on escalated tasks.",
            "check": "Escalate a claimed task with `preserve_claim=True` and verify lease expiry clears owner/token.",
            "summary": "## Context\n\n`claim_task` reserves paths.\n\n## Invariant & Verification\n\nRequire `preserve_claim`.",
            "code_anchors": [
                "src/dcp/core/tasks/fsm.py:is_claim_holding_task",
                "src/dcp/core/tasks/board.py:TaskBoard.update_task",
            ],
            "applies_to_paths": ["src/dcp/core/tasks/"],
            "guard_test": "tests/test_lifecycle_core_escalate_consistency.py",
            "evidence_tasks": ["CORE-160"],
            "verified_at": "2026-12-08",
            "expires_at": "2027-01-07",
            "claim_token": "should-never-leak-secret-token",
            "private_secret": "top-secret-value",
        },
        {
            "project_id": "demo-app",
            "card_id": "fallback-id-card",
            "status": "active",
            "expired": True,
            "rel_path": "docs/solutions/pipeline/fallback-id-card.md",
            "mechanism": "## Background\nFallback mechanism summary. Second sentence omitted on card face.",
            "check": "Verify boundary validation.",
            "summary": "## Context\n\nRaw markdown dump that must never show on card face.",
            "applies_to_paths": ["src/dcp/pipeline/"],
            "verified_at": "2026-11-01",
        },
    ]
    overview = _sample_overview(
        cards,
        card_metrics={
            "preserve-claim-invariants": {
                "hit_tasks_30d": 4,
                "first_pass_rate": 1.0,
                "low_effectiveness": False,
                "zero_hit_30d": False,
            }
        },
        broken_cards=[{"card_id": "fallback-id-card", "missing_paths": ["src/dcp/pipeline/"]}],
    )

    inner = render_compound_inner_html(overview, active_pid="demo-app", ts_now=NOW)
    panel = render_compound_panel(overview, active_pid="demo-app", ts_now=NOW)

    # Strict CSP: zero inline styles, event handlers, or script tags
    for doc in (inner, panel):
        assert 'style="' not in doc
        assert "onclick=" not in doc
        assert "<script" not in doc
        # Modal rendered exactly once inside inner HTML (survives both SSR and AJAX reload)
        assert doc.count('id="dlg-solution-card"') == 1
        assert 'class="modal compound-detail-modal" id="dlg-solution-card" aria-labelledby="dlg-sol-title"' in doc

    project_part = inner.split('data-compound-scope-panel="project"', 1)[1].split('data-compound-scope-panel="global"', 1)[0]
    articles = re.findall(r'<article class="compound-solution-card\b.*?</article>', project_part, re.S)
    assert len(articles) == 2

    # Card 1: human-readable title + cleaned summary + compact footer (English slug card_id lives inside detail modal)
    card1 = articles[0]
    face1 = card1.split('<textarea class="hidden js-solution-card-data"', 1)[0].split(">", 1)[1]
    assert '<h3 class="compound-card-title">保留升级任务的路径锁不变量</h3>' in face1
    assert "compound-card-id" not in face1
    assert "preserve-claim-invariants" not in face1
    assert '<p class="compound-card-summary">升级任务保留租约时必须同步更新路径锁与过期清理。</p>' in face1
    assert "## Context" not in face1
    assert "## Invariant" not in face1
    assert "2 个锚点" in face1
    assert "30日命中 4 · 一次通过 100%" in face1
    assert 'class="btn btn-ghost btn-xs js-open-solution-card"' in face1
    assert "查看详情 →" in face1
    assert "src/dcp/core/tasks/fsm.py" not in face1
    assert "<details" not in card1
    assert "compound-anchor-row" not in card1

    # Card 2: fallback to card_id as title (no redundant card_id line), warning badges for expired + broken
    card2 = articles[1]
    face2 = card2.split('<textarea class="hidden js-solution-card-data"', 1)[0].split(">", 1)[1]
    assert '<h3 class="compound-card-title is-mono">fallback-id-card</h3>' in face2
    assert "compound-card-id" not in face2
    assert "已过期" in face2
    assert "锚点失联" in face2
    assert "## Background" not in face2
    assert "## Context" not in face2
    assert "Raw markdown dump" not in face2
    assert "1 个锚点" in face2

    # Structured payload completeness & zero secret leakage
    assert "should-never-leak-secret-token" not in inner
    assert "top-secret-value" not in inner
    payloads = _extract_card_payloads(project_part)
    assert len(payloads) == 2
    p1 = payloads[0]
    expected_keys = {
        "card_id", "title", "project_id", "status", "category_dir", "expired", "broken",
        "plain_summary", "mechanism", "check", "summary", "code_anchors", "applies_to_paths",
        "guard_test", "evidence_tasks", "verified_at", "expires_at", "rel_path", "metrics",
    }
    assert set(p1.keys()) == expected_keys
    assert p1["title"] == "保留升级任务的路径锁不变量"
    assert p1["category_dir"] == "core"
    assert p1["metrics"] == {
        "hit_tasks_30d": 4,
        "first_pass_rate": 1.0,
        "low_effectiveness": False,
        "zero_hit_30d": False,
    }

    # Search attribute includes anchors, paths, guard_test, check, and card_id for filtering
    search_attr = re.search(r'data-search-text="([^"]+)"', card1).group(1)
    search_decoded = html.unescape(search_attr)
    for token in (
        "preserve-claim-invariants",
        "src/dcp/core/tasks/fsm.py:is_claim_holding_task",
        "src/dcp/core/tasks/",
        "tests/test_lifecycle_core_escalate_consistency.py",
        "preserve_claim=true",
        "core-160",
    ):
        assert token in search_decoded


def test_xss_escaping_in_card_and_textarea_payload():
    evil = '</textarea><script>alert("xss")</script><img src=x onerror=alert(1)>'
    card = {
        "project_id": "demo-app",
        "card_id": "xss-card",
        "title": "Title " + evil,
        "status": "active",
        "rel_path": "docs/solutions/sec/xss-card.md",
        "plain_summary": "Plain " + evil,
        "mechanism": "Mech " + evil,
        "check": "Check " + evil,
        "summary": "## Context\n\nSummary " + evil,
        "code_anchors": ["src/a.py:" + evil],
        "applies_to_paths": ["src/a.py"],
        "guard_test": "tests/test_sec.py",
        "evidence_tasks": ["SEC-1"],
        "verified_at": "2026-12-08",
    }
    markup = render_compound_inner_html(_sample_overview([card]), active_pid="demo-app", ts_now=NOW)
    assert '<script>alert("xss")</script>' not in markup
    assert "</textarea><script>" not in markup
    assert "<img src=x" not in markup
    payloads = _extract_card_payloads(markup)
    assert payloads[0]["check"] == "Check " + evil
    assert payloads[0]["code_anchors"] == ["src/a.py:" + evil]


def test_modular_assets_bundled_and_syntax_valid():
    assert ".compound-detail-modal" in UI_CSS
    assert ".compound-detail-modal[open]" in UI_CSS
    assert ".compound-card-foot" in UI_CSS
    assert "-webkit-line-clamp: 3" in UI_CSS
    assert "compound-modal-check" in UI_CSS
    settings_css = ASSETS["settings.css"].data.decode("utf-8")
    assert ".compound-detail-modal" in settings_css
    # Regression guard: hidden solution cards must beat `.compound-card-grid .compound-solution-card { display: flex }`
    assert re.search(
        r"\.compound-card-grid\s+\.compound-solution-card\[hidden\]\s*\{\s*display:\s*none;\s*\}",
        settings_css,
    )
    assert settings_css.index(".compound-card-grid .compound-solution-card {") < settings_css.index(
        ".compound-card-grid .compound-solution-card[hidden]"
    )
    assert "js-open-solution-card" in UI_JS
    assert "js-open-solution-card" in ASSETS["app.js"].data.decode("utf-8")
    proc = subprocess.run(["node", "--check"], input=UI_JS, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr


def test_modal_js_runtime_delegation_xss_safety_and_filtering():
    """Execute compound_modal.js in Node with a lightweight DOM harness to verify live behavior."""
    script = ASSETS["app.js"].data.decode("utf-8")
    module_start = script.index("/* Compound Solution Card floating detail modal")
    modal_js = script[module_start:]

    harness = r"""
const assert = require("node:assert/strict");

class MockNode {
  constructor(tag, attrs = {}) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.className = attrs.class || "";
    this.id = attrs.id || "";
    this.dataset = { ...(attrs.dataset || {}) };
    this.hidden = Boolean(attrs.hidden);
    this.open = Boolean(attrs.open);
    this.value = attrs.value || "";
    this._textContent = attrs.textContent || "";
    this.childNodes = [];
    this.parentNode = null;
    this.isConnected = true;
    this.focused = false;
  }
  get firstChild() { return this.childNodes[0] || null; }
  get textContent() {
    if (!this.childNodes.length) return this._textContent;
    return this.childNodes.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this.childNodes = [];
    this._textContent = String(v ?? "");
  }
  set innerHTML(_) {
    throw new Error("innerHTML must NEVER be used in compound_modal.js!");
  }
  appendChild(child) {
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) this.childNodes.splice(idx, 1);
    child.parentNode = null;
    return child;
  }
  replaceChildren(...nodes) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    for (const n of nodes) this.appendChild(n);
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
    if (k === "open") this.open = true;
  }
  removeAttribute(k) {
    delete this.attrs[k];
    if (k === "open") this.open = false;
  }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  showModal() { this.open = true; this.attrs.open = ""; }
  close() { this.open = false; delete this.attrs.open; }
  focus() { this.focused = true; }
  matches(sel) {
    return sel.split(",").map((s) => s.trim()).some((part) => {
      if (part === "dialog") return this.tagName === "DIALOG";
      if (/^[a-z]+$/i.test(part)) return this.tagName === part.toUpperCase();
      if (part.startsWith("#")) return this.id === part.slice(1);
      if (part.includes("[")) {
        const [clsPart, attrPart] = part.split("[");
        const attrName = attrPart.replace("]", "");
        const hasAttr = attrName === "data-search-text"
          ? Boolean(this.dataset.searchText)
          : this.hasAttribute(attrName);
        if (!hasAttr) return false;
        return !clsPart || this.matches(clsPart);
      }
      if (part.startsWith(".")) {
        const cls = part.slice(1);
        return this.className.split(/\s+/).includes(cls);
      }
      return false;
    });
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const c of node.childNodes) {
        if (c.nodeType === 1) {
          if (c.matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

class MockTextNode {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = String(text);
    this.parentNode = null;
  }
}

const listeners = new Map();
const root = new MockNode("div", { id: "root" });

const document = {
  addEventListener(type, fn) {
    if (!listeners.has(type)) listeners.set(type, []);
    listeners.get(type).push(fn);
  },
  dispatch(type, event) {
    for (const fn of listeners.get(type) || []) fn(event);
  },
  createElement(tag) { return new MockNode(tag); },
  createTextNode(text) { return new MockTextNode(text); },
  getElementById(id) { return root.querySelector("#" + id); },
};
const window = { getSelection: () => "" };

function buildModal() {
  const dlg = new MockNode("dialog", { id: "dlg-solution-card", class: "modal compound-detail-modal" });
  const shell = new MockNode("div", { class: "compound-modal-shell" });
  const closeBtn = new MockNode("button", { class: "js-close-solution-modal" });
  for (const [tag, id] of [
    ["div", "dlg-sol-badges"], ["h2", "dlg-sol-title"], ["div", "dlg-sol-id-row"], ["code", "dlg-sol-card-id"],
    ["section", "dlg-sol-mechanism-sec"], ["p", "dlg-sol-plain"], ["p", "dlg-sol-mechanism"],
    ["section", "dlg-sol-check-sec"], ["div", "dlg-sol-check"],
    ["section", "dlg-sol-summary-sec"], ["div", "dlg-sol-summary"],
    ["section", "dlg-sol-paths-sec"], ["div", "dlg-sol-paths"],
    ["div", "dlg-sol-alerts"], ["dl", "dlg-sol-meta"], ["code", "dlg-sol-relpath"],
  ]) {
    shell.appendChild(new MockNode(tag, { id }));
  }
  shell.appendChild(closeBtn);
  dlg.appendChild(shell);
  return { dlg, closeBtn };
}

function buildCard(payload, searchText) {
  const card = new MockNode("article", {
    class: "compound-solution-card compound-filter-item",
    dataset: {
      project: payload.project_id,
      status: payload.status === "active" && !payload.expired && !payload.broken ? "active" : "other",
      searchText,
    },
  });
  const link = new MockNode("a", { textContent: payload.project_id });
  const summaryP = new MockNode("p", { class: "compound-card-summary", textContent: payload.plain_summary || payload.mechanism });
  const openBtn = new MockNode("button", { class: "js-open-solution-card", textContent: "查看详情 →" });
  const dataEl = new MockNode("textarea", {
    class: "hidden js-solution-card-data",
    value: JSON.stringify(payload),
  });
  card.appendChild(link);
  card.appendChild(summaryP);
  card.appendChild(openBtn);
  card.appendChild(dataEl);
  return { card, link, summaryP, openBtn };
}
"""

    assertions = r"""
const payload1 = {
  card_id: "dcp-preserve-claim",
  title: "保留路径锁 <script>alert(1)</script>",
  project_id: "proj-alpha",
  status: "active",
  category_dir: "core",
  expired: false,
  broken: true,
  plain_summary: "核心摘要：避免升级后丢锁。",
  mechanism: "State-only lease checks overlooked `preserve_claim=True`.",
  check: "Verify `preserve_claim=True` and <img src=x onerror=alert(1)>.",
  summary: "## Context\n\n`claim_task` reserves owned paths.\n\n## Invariant\n\n- Keep reservation intact\n- Release on expiry",
  code_anchors: ["src/core/fsm.py:is_claim_holding_task", "src/core/board.py:update_task"],
  applies_to_paths: ["src/core/tasks/"],
  guard_test: "tests/test_claim.py",
  evidence_tasks: ["CORE-160"],
  verified_at: "2026-12-08",
  expires_at: "2027-01-07",
  rel_path: "docs/solutions/core/preserve-claim.md",
  metrics: { hit_tasks_30d: 5, first_pass_rate: 0.4, low_effectiveness: true, zero_hit_30d: false },
};

const payload2 = {
  card_id: "dup-summary-card",
  title: "dup-summary-card",
  project_id: "proj-alpha",
  status: "active",
  category_dir: "server",
  expired: false,
  broken: false,
  plain_summary: "",
  mechanism: "Avoid stale cache reads.",
  check: "Refresh snapshot before write.",
  summary: "## Context\n\nAvoid stale cache reads.",
  code_anchors: [],
  applies_to_paths: ["src/server/cache.py"],
  guard_test: "",
  evidence_tasks: [],
  verified_at: "2026-12-09",
  expires_at: "",
  rel_path: "docs/solutions/server/cache.md",
  metrics: null,
};

function mountBody() {
  root.replaceChildren();
  const section = new MockNode("section", { class: "compound-section" });
  const searchInput = new MockNode("input", { class: "js-compound-filter", dataset: { filter: "search" } });
  const statusSelect = new MockNode("select", { class: "js-compound-filter", dataset: { filter: "status" } });
  const emptyEl = new MockNode("p", { class: "compound-filter-empty", hidden: true });
  const c1 = buildCard(payload1, "dcp-preserve-claim src/core/fsm.py:is_claim_holding_task tests/test_claim.py core-160");
  const c2 = buildCard(payload2, "dup-summary-card src/server/cache.py refresh snapshot before write");
  section.appendChild(searchInput);
  section.appendChild(statusSelect);
  section.appendChild(emptyEl);
  section.appendChild(c1.card);
  section.appendChild(c2.card);
  const { dlg, closeBtn } = buildModal();
  root.appendChild(section);
  root.appendChild(dlg);
  return { section, searchInput, statusSelect, emptyEl, c1, c2, dlg, closeBtn };
}

let dom = mountBody();

// 1. Clicking project link inside card does NOT open modal
document.dispatch("click", { target: dom.c1.link });
assert.equal(dom.dlg.open, false);

// 2. Clicking card surface opens modal with safely populated DOM (zero innerHTML)
document.dispatch("click", { target: dom.c1.summaryP });
assert.equal(dom.dlg.open, true);
assert.equal(dom.dlg.querySelector("#dlg-sol-title").textContent, payload1.title);
assert.equal(dom.dlg.querySelector("#dlg-sol-id-row").hidden, false);
assert.equal(dom.dlg.querySelector("#dlg-sol-card-id").textContent, "dcp-preserve-claim");
assert.equal(dom.dlg.querySelector("#dlg-sol-mechanism-sec").hidden, false);
assert.equal(dom.dlg.querySelector("#dlg-sol-check-sec").hidden, false);
assert.ok(dom.dlg.querySelector("#dlg-sol-check").textContent.includes("<img src=x onerror=alert(1)>"));
assert.equal(dom.dlg.querySelector("#dlg-sol-summary-sec").hidden, false);
// Prose rendered as h4 headings + paragraphs + list items, no raw '##'
const subheads = dom.dlg.querySelector("#dlg-sol-summary").querySelectorAll(".compound-modal-subhead");
assert.deepEqual(subheads.map((h) => h.textContent), ["Context", "Invariant"]);
assert.equal(dom.dlg.querySelector("#dlg-sol-summary").textContent.includes("##"), false);
// Paths & anchors rendered as clean pills with zero stray '、'
const pills = dom.dlg.querySelector("#dlg-sol-paths").querySelectorAll(".compound-anchor-pill");
assert.deepEqual(pills.map((p) => p.textContent), [
  "src/core/fsm.py:is_claim_holding_task",
  "src/core/board.py:update_task",
  "src/core/tasks/",
  "tests/test_claim.py",
]);
assert.equal(dom.dlg.querySelector("#dlg-sol-paths").textContent.includes("、"), false);
// Alerts + KPIs + evidence task link
assert.equal(dom.dlg.querySelector("#dlg-sol-alerts").hidden, false);
assert.ok(dom.dlg.querySelector("#dlg-sol-alerts").textContent.includes("低通过率或重复返工"));
assert.ok(dom.dlg.querySelector("#dlg-sol-meta").textContent.includes("5 次"));
assert.ok(dom.dlg.querySelector("#dlg-sol-meta").textContent.includes("40%"));
const taskLink = dom.dlg.querySelector("#dlg-sol-meta").querySelector("a");
assert.equal(taskLink.attrs.href, "/ui/projects/proj-alpha?view=tasks&task=CORE-160");
assert.equal(dom.dlg.querySelector("#dlg-sol-relpath").textContent, "docs/solutions/core/preserve-claim.md");

// 3. Backdrop click closes modal and restores focus
document.dispatch("click", { target: dom.dlg });
assert.equal(dom.dlg.open, false);
assert.equal(dom.c1.openBtn.focused, true);

// 4. Simulate AJAX refresh replacing #compound-panel-body DOM completely
dom = mountBody();
document.dispatch("click", { target: dom.c2.openBtn });
assert.equal(dom.dlg.open, true);
assert.equal(dom.dlg.querySelector("#dlg-sol-title").textContent, "dup-summary-card");
// When title === card_id, hide the duplicate monospace id row
assert.equal(dom.dlg.querySelector("#dlg-sol-id-row").hidden, true);
assert.equal(dom.dlg.querySelector("#dlg-sol-card-id").textContent, "");
// Summary duplicates mechanism -> summary section hidden!
assert.equal(dom.dlg.querySelector("#dlg-sol-summary-sec").hidden, true);
assert.ok(dom.dlg.querySelector("#dlg-sol-meta").textContent.includes("按复核周期"));

// 5. Escape closes modal cleanly
document.dispatch("keydown", { key: "Escape" });
assert.equal(dom.dlg.open, false);

// 6. Close button closes modal cleanly
document.dispatch("click", { target: dom.c1.openBtn });
assert.equal(dom.dlg.open, true);
document.dispatch("click", { target: dom.closeBtn });
assert.equal(dom.dlg.open, false);

// 7. Search filtering matches hidden anchors / guard_test / check via data-search-text
dom.searchInput.value = "is_claim_holding_task";
document.dispatch("input", { target: dom.searchInput });
assert.equal(dom.c1.card.hidden, false);
assert.equal(dom.c2.card.hidden, true);
assert.equal(dom.emptyEl.hidden, true);

dom.searchInput.value = "refresh snapshot";
document.dispatch("input", { target: dom.searchInput });
assert.equal(dom.c1.card.hidden, true);
assert.equal(dom.c2.card.hidden, false);

// Status dropdown + search combined
dom.searchInput.value = "";
dom.statusSelect.value = "active";
document.dispatch("change", { target: dom.statusSelect });
assert.equal(dom.c1.card.hidden, true);
assert.equal(dom.c2.card.hidden, false);

console.log("MODAL_JS_OK");
"""
    proc = subprocess.run(
        ["node", "-"],
        input=harness + modal_js + assertions,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "MODAL_JS_OK" in proc.stdout
