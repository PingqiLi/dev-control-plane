"""TaskBoard state presentation after landing, rejection, and deferral."""

from html import escape
import re
import subprocess

import pytest

from dcp.server.ui import UI_CSS, UI_JS, render_board_page, render_task_details_html
from dcp.server.ui.task_tree import task_link


def details(state, context, **fields):
    task = {"task_id": "T-1", "state": state, "context": context, **fields}
    return render_task_details_html(task, active_pid="demo", task_state_map={}, now=1000)


HISTORICAL_REWORK = "历史合入回执（已打回返工，尚未完成）"


@pytest.mark.parametrize(("state", "context", "heading"), [
    ("done", {"rework_priority": True}, "完成回执"),
    ("awaiting_acceptance", {"last_acceptance_review": {"verdict": "reject"}}, "待验收交付回执"),
    ("claimed", {"rework_priority": True}, HISTORICAL_REWORK),
    ("pending", {"rework_priority": True}, HISTORICAL_REWORK),
    ("blocked", {"rework_priority": True}, HISTORICAL_REWORK),
    ("ready", {"review_reject_count": "2"}, HISTORICAL_REWORK),
    ("ready", {"last_acceptance_review": {"verdict": "reject"}}, HISTORICAL_REWORK),
    ("ready", {"review_reject_count": "0"}, "历史合入回执（任务未完成）"),
    ("cancelled", {}, "历史合入回执（任务已取消）"),
    ("cancelled", {"review_reject_count": 1}, "历史合入回执（任务已取消）"),
])
def test_receipt_heading_and_disclosure(state, context, heading):
    html = details(state, {**context, "completion_summary": {"commit_sha": "<landed>"}})
    visible, raw = html.split("<summary>技术详情 / 原始回执</summary>", 1)
    assert f"<h4>{heading}</h4>" in visible
    assert '<pre class="code-box">' not in visible
    assert raw.index('<pre class="code-box">') < raw.index("</details>")
    assert "&lt;landed&gt;" in raw
    assert ("<h4>完成回执</h4>" in visible) == (state == "done")
    assert ("代码已合入，等待独立验收，任务尚未完成" in visible) == (state == "awaiting_acceptance")


@pytest.mark.parametrize(("state", "badge", "rework_hint"), [
    ("claimed", "st-claimed", "返工高优"),
    ("verifying", "st-claimed", "返工高优"),
    ("ready", "st-ready", "返工高优"),
    ("escalated", "st-escalated", "返工高优"),
    ("pending", "st-pending", "待上游依赖满足后优先返工"),
    ("blocked", "st-blocked", "待解除外部阻塞后优先返工"),
    ("awaiting_acceptance", "st-awaiting", None),
    ("done", "st-done", None),
    ("cancelled", "st-pending", None),
])
def test_state_metadata_and_list_card(state, badge, rework_hint):
    context = {"rework_priority": True}
    html = details(state, context, blocked_reason="**独有原因**", defer_until=4600)
    meta = html.split('class="detail-meta">')[1].split("</div>", 1)[0]
    for hint in ("返工高优", "待上游依赖满足后优先返工", "待解除外部阻塞后优先返工"):
        assert (hint in meta) == (hint == rework_hint)
    for text in ("<h4>外部阻塞原因</h4>", "独有原因", "1 小时后自动唤醒"):
        assert (text in html) == (state == "blocked")

    task = {"state": state, "task_id": "T-1", "title": "上游", "context": context}
    downstream = {"state": "pending", "task_id": "T-2", "title": "下游", "depends_on": ["T-1"]}
    project = {"project_id": "demo"}
    page = render_board_page(
        projects=[project], active_project=project, tasks=[task, downstream], progress={}, operations=[],
        ready_next_ids=set(), health={}, now=1000, group_by="domain", selected_task="T-1",
    )
    card = re.search(r'<article class="task-card"[^>]*data-task-id="T-1".*?</article>', page, re.S)[0]
    attrs, body = card.split(">", 1)
    assert f'data-bucket-cls="{badge}"' in attrs
    active_rework = rework_hint == "返工高优"
    assert f'data-rework="{int(active_rework)}"' in attrs
    chips = body.split('<div class="task-meta-left">')[1].split("</div>", 1)[0]
    assert ("返工高优" in chips) == active_rework
    if state != "done":
        assert 'title="本任务阻塞了下游任务 T-2 · 下游">阻塞下游: T-2</button>' in card
    else:
        assert "阻塞下游:" not in card
    if state in {"pending", "blocked", "cancelled"}:
        assert f'class="badge {badge}"' in task_link("demo", task, "task-link")
    if state == "blocked":
        assert ".st-blocked {" in UI_CSS


@pytest.mark.parametrize(("defer_until", "wakeup"), [(None, False), (999, False), (1000, False), (4600, True)])
def test_full_external_block_reason_and_future_wakeup(defer_until, wakeup):
    reason = "请核实" * 80 + " <外部条件> & 答复"
    html = details("blocked", {}, blocked_reason=f"**{reason}**", defer_until=defer_until)
    assert f'<h4>外部阻塞原因</h4><p class="detail-text">{escape(reason)}</p>' in html
    assert ("自动唤醒" in html) == wakeup


def test_ui_js_syntax():
    subprocess.run(["node", "--check"], input=UI_JS, text=True, check=True)


def test_kanban_inspector_and_dag_runtime():
    # Run the shipped bundle with the same task-card dataset consumed by all three views.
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
  set className(names) { for (const name of names.split(" ")) this.classList.add(name); }
  append(...els) {
    for (const el of els) {
      if (el instanceof Element) { el.remove(); el.parentElement = this; }
      this.children.push(el);
    }
  }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(el => el !== this);
    this.parentElement = null;
  }
  insertBefore(el, ref) {
    el.remove();
    this.children.splice(this.children.indexOf(ref), 0, el);
    el.parentElement = this;
  }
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
    return [...this.descendants()].filter(el => el.classList.contains(sel.slice(1)));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const board = new Element("section"), badges = new Element("div"), search = new Element("input");
search.value = "";
const ids = new Map([
  ["kanban-board", board], ["inspector-pane", new Element("aside")],
  ["inspector-badges", badges], ["task-search", search]
]);
const cards = [
  ["ready", "ready"], ["claimed", "active"], ["verifying", "active"], ["escalated", "escalated"],
  ["pending", "pending"], ["blocked", "blocked"], ["awaiting_acceptance", "review_queued"],
  ["done", "done"], ["cancelled", "cancelled"],
].map(([state, bucket]) => {
  const card = new Element("article");
  card.dataset = {
    taskId: state, state, statusBucket: bucket, search: state, bucketLabel: ({claimed: "执行中", verifying: "验证中"})[state] || state,
    depends: state === "ready" ? "[]" : '["ready"]',
    rework: "1", // stale metadata exercises the DAG's defensive gate
  };
  if (state === "blocked") card.dataset.bucketCls = "st-blocked";
  return card;
});
global.document = Object.assign(new EventTarget(), {
  body: new Element("body"), documentElement: new Element("html"),
  getElementById: id => ids.get(id) || null,
  querySelectorAll: sel => sel === ".task-card" ? cards : board.querySelectorAll(sel),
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
const todo = () => board.children.find(el => el.dataset.stage === "todo");
const folds = () => todo().querySelectorAll(".kanban-subfold").map(el => [
  el.children[0].textContent, el.querySelectorAll(".kanban-card").map(card => card.dataset.taskId)
]);
assert.equal(todo().querySelector(".group-count").textContent, "5");
assert.deepEqual(folds(), [
  ["等待上游依赖1", ["pending"]], ["等待外部条件1", ["blocked"]], ["其他状态1", ["cancelled"]]
]);
for (const [state, label] of [["claimed", "执行中"], ["verifying", "验证中"]]) {
  const card = board.querySelectorAll(".kanban-card").find(el => el.dataset.taskId === state);
  assert.equal(card.querySelector(".kanban-sub-badge").textContent, label);
  assert.equal(card.querySelector(".kanban-card-foot").querySelector(".chip-rework").textContent, "返工高优");
}
for (const [id, cls] of [["blocked", "st-blocked"], ["pending", "st-pending"]]) {
  const card = board.querySelectorAll(".kanban-card").find(el => el.dataset.taskId === id);
  card.dispatchEvent(new Event("click"));
  const badge = badges.children.at(-1);
  assert.equal(badge.textContent, id);
  assert(badge.classList.contains(cls));
}
const [pendingFold, blockedFold] = todo().querySelectorAll(".kanban-subfold");
assert.equal(pendingFold.open, false);
assert.equal(blockedFold.open, false);
blockedFold.open = true;
blockedFold.dispatchEvent(new Event("toggle"));
search.value = "pending";
search.dispatchEvent(new Event("input"));
assert.deepEqual(folds(), [["等待上游依赖1", ["pending"]]]);
assert.equal(todo().querySelector(".group-count").textContent, "1");

search.value = "";
search.dispatchEvent(new Event("input"));
const restored = todo().querySelectorAll(".kanban-subfold");
assert.deepEqual(restored.map(el => el.open), [false, true, false]);

const graph = new Element("section");
const dag = window.__DCP_DAG__.createController({container: graph, cards});
dag.setScopeMode("all");
for (const card of cards) {
  const state = card.dataset.state;
  const node = [...graph.descendants()].find(el => el.getAttribute("data-dag-node-id") === state);
  if (state === "cancelled") {
    assert.equal(node, undefined);
  } else {
    assert(node, state);
    assert.equal(node.textContent.includes("返工"), ["ready", "claimed", "verifying", "escalated"].includes(state), state);
  }
}
"""
    subprocess.run(["node", "-"], input=dom + UI_JS + checks, text=True, check=True)
