// End-to-end Node test exercising shipped dag.js + app.js together for DAG search navigation,
// off-screen auto-reveal, cross-scope jumping, minimap beacons, and parked-leaf spine clustering.
const assert = require("node:assert/strict");
const path = require("node:path");

class Element extends EventTarget {
  constructor(tagName) {
    super();
    this.tagName = tagName;
    this.dataset = {};
    this.children = [];
    this.attributes = {};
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
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === "class") this.className = value;
  }
  getAttribute(key) { return this.attributes[key] ?? null; }
  append(...elements) { for (const el of elements) this.appendChild(el); }
  appendChild(el) {
    if (typeof el === "string") {
      const span = new Element("#text");
      span.text = el;
      this.children.push(span);
      return span;
    }
    this.children.push(el);
    el.parentElement = this;
    return el;
  }
  replaceChildren(...elements) { this.children = []; this.append(...elements); }
  prepend(...elements) {
    for (let i = elements.length - 1; i >= 0; i -= 1) {
      const el = elements[i];
      el.parentElement = this;
      this.children.unshift(el);
    }
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
  }
  *descendants() {
    for (const el of this.children) {
      yield el;
      yield* el.descendants();
    }
  }
  contains(el) { return el === this || [...this.descendants()].includes(el); }
  matches(selector) {
    if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
    return this.tagName.toLowerCase() === selector.toLowerCase();
  }
  querySelectorAll(selector) {
    return [...this.descendants()].filter((el) => el.matches(selector));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (selector.split(",").some((s) => cur.matches(s.trim()))) return cur;
      cur = cur.parentElement || null;
    }
    return null;
  }
  getBoundingClientRect() { return this.rect || { left: 100, right: 1100, width: 1000, height: 600 }; }
  scrollIntoView(options) { lastScroll = [this, options?.block]; }
  focus() { document.activeElement = this; }
  blur() { if (document.activeElement === this) document.activeElement = body; }
  select() {}
}

const board = new Element("section");
const input = new Element("input");
const status = new Element("select");
const inspector = new Element("aside");
const inspectorTitle = new Element("h2");
const mobileSearch = new Element("div");
const mobileInput = new Element("input");
const mobileResults = new Element("div");
mobileResults.className = "mobile-dag-results";
mobileSearch.append(mobileInput, mobileResults);
const body = new Element("body");
body.dataset.activeProject = "demo";
const ids = new Map([
  ["dag-board", board],
  ["task-search", input],
  ["filter-status", status],
  ["inspector-pane", inspector],
  ["inspector-title", inspectorTitle],
  ["mobile-dag-search", mobileSearch],
]);

let lastScroll;
const timers = new Map();
let nextTimerId = 1;
const frames = [];
input.value = "";
status.value = "all";
inspector.rect = { left: 800, right: 1200, width: 400 };

function card(taskId, title, state, depends = [], extra = {}) {
  const el = new Element("article");
  const statusBucket = extra.statusBucket || (state === "claimed" || state === "verifying" ? "active" : state);
  const idText = extra.idText || taskId;
  const aliases = extra.aliases || "";
  const search = [taskId, idText, aliases, title, extra.extraSearch || ""].filter(Boolean).join(" ").toLowerCase();
  el.dataset = {
    taskId,
    idText,
    aliases,
    title,
    state,
    statusBucket,
    depends: JSON.stringify(depends),
    prioNum: String(extra.prioNum ?? 30),
    search,
    ...extra,
  };
  return el;
}

const cards = [
  card("A-10", "mentions A-1 and old/key", "ready", [], { prioNum: 40 }),
  card("A-1", "First linked task", "ready", [], { prioNum: 20 }),
  card("B", "Second linked task", "pending", ["A-1"], { prioNum: 30 }),
  card("Done", "Archive old task", "done", ["B"], { idText: "#17", aliases: "old/key legacy", prioNum: 30 }),
  card("Tray", "Archive isolated task", "ready", [], { aliases: "T-99", extraSearch: "scripts/sandbox.py", prioNum: 25 }),
  card("Cycle", "Archive cyclic task", "pending", ["Loop"], { prioNum: 30 }),
  card("Loop", "Other cyclic task", "pending", ["Cycle"], { prioNum: 30 }),
  // Wide fan-out from B with off-screen sibling FAR-1 + parked leaves so we can test off-screen auto-reveal
  card("HUB-MID", "Hub middle child", "pending", ["B"], { prioNum: 30 }),
  card("FAR-1", "Remote prereq target", "ready", [], { aliases: "T-351", prioNum: 30 }),
  card("FAR-CHILD", "Depends on remote prereq", "pending", ["B", "FAR-1"], { prioNum: 30 }),
  card("PARK-1", "Parked leaf 1", "blocked", ["B"], { statusBucket: "parked", prioNum: 80 }),
  card("PARK-2", "Parked leaf 2", "blocked", ["B"], { statusBucket: "parked", prioNum: 80 }),
  card("PARK-3", "Parked leaf 3", "blocked", ["B"], { statusBucket: "parked", prioNum: 80 }),
  card("PARK-4", "Parked leaf 4", "blocked", ["B"], { statusBucket: "parked", prioNum: 80 }),
  card("PARK-5", "Parked leaf 5", "blocked", ["B"], { statusBucket: "parked", prioNum: 80 }),
];

global.CSS = { escape: (s) => String(s) };
global.document = Object.assign(new EventTarget(), {
  body,
  documentElement: new Element("html"),
  activeElement: body,
  visibilityState: "visible",
  getElementById: (id) => ids.get(id) || null,
  querySelectorAll: (selector) => (selector === ".task-card" ? cards : []),
  querySelector: () => null,
  createElement: (tag) => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
});
global.window = Object.assign(new EventTarget(), {
  location: new URL("https://example.invalid/?layout=dag"),
  innerWidth: 1200,
  setTimeout: (fn) => {
    const id = nextTimerId++;
    timers.set(id, fn);
    return id;
  },
  clearTimeout: (id) => { timers.delete(id); },
});
global.setTimeout = global.window.setTimeout;
global.clearTimeout = global.window.clearTimeout;
global.requestAnimationFrame = (fn) => frames.push(fn);

for (const file of ["time.js", "dag.js", "app.js"]) {
  require(path.resolve(process.argv[2], file));
}

function flushTimers() {
  const fns = [...timers.values()];
  timers.clear();
  for (const fn of fns) fn();
}
function type(value) {
  input.focus();
  input.value = value;
  input.dispatchEvent(new Event("input"));
}
function key(el, keyName, options) {
  const event = Object.assign(new Event("keydown", { cancelable: true, bubbles: true }), { key: keyName, ...options });
  el.dispatchEvent(event);
  return event.defaultPrevented;
}
const find = (predicate) => [...board.descendants()].find(predicate);
const findAll = (predicate) => [...board.descendants()].filter(predicate);
const button = (label) => find((el) => el.tagName === "button" && el.textContent === label);
const click = (el) => el.dispatchEvent(new Event("click"));
const target = () => board.querySelector(".is-search-target");
const targetId = () => target()?.attributes["data-dag-node-id"] || target()?.dataset.taskId;
const node = (id) => find((el) => el.attributes["data-dag-node-id"] === id);
const nav = () => board.querySelector(".dag-search-nav");
const numbers = (el) => el.attributes.transform.match(/-?[\d.]+/g).map(Number);

assert.equal(body.dataset.layout, "dag");
assert(key(document, "/"));
assert.equal(document.activeElement, input);
assert(!node("Done"), "Done node must not be mounted in default open scope");

// 1. Cross-scope match notice + IME guard + Enter switches to all scope and centers exact alias match
type("archive");
assert(!node("Done"), "Typing cross-scope query does not abruptly rebuild scope before user confirms");
assert.equal(nav().classList.contains("hidden"), false);
assert.match(nav().querySelector(".dag-search-status").textContent, /3/);

type("  OlD/Key ");
assert(!key(input, "Enter", { isComposing: true }), "IME composition Enter must be ignored");
assert(!target());
assert(key(input, "Enter"), "Enter must jump immediately and expand to all scope for exact done alias");
assert.equal(targetId(), "Done");
assert.equal(target(), node("Done"));
assert(find((el) => el.dataset.dagScope === "all").classList.contains("is-active"));
assert.equal(document.activeElement, input, "Jumping must keep focus inside search input");
assert(!body.dataset.inspectorOpen, "Jumping must not forcibly open Inspector drawer");
assert.deepEqual(lastScroll, [board.querySelector(".dag-canvas-wrap"), "center"]);

// 2. Minimap match layer highlights matched node & active search target
const mmMatches = findAll((el) => el.classList.contains("dag-mm-search-target-ring"));
assert.equal(mmMatches.length, 1, "Minimap must draw prominent target ring for active search target");

// 3. Canonical ID beats title mention; unrelated selection must NOT dim search target!
type("a-1");
key(input, "Enter");
assert.equal(targetId(), "A-1");
key(node("A-1"), "Enter"); // Inspect A-1
assert.equal(body.dataset.inspectorOpen, "1");
assert.equal(inspectorTitle.textContent, "First linked task");

const beforeDone = node("Done");
for (let i = 0; i < 6; i++) click(button("−"));
const viewport = () => board.querySelector(".dag-viewport");
assert(numbers(viewport())[2] < 0.72);

type("#17");
click(button("下一项"));
assert.equal(target(), beforeDone, "Query changes reuse the current graph DOM");
assert.equal(targetId(), "Done");
assert.equal(inspectorTitle.textContent, "First linked task");
while (frames.length) frames.shift()(); // Pending Inspector callback must NOT steal camera
const [tx, ty, scale] = numbers(viewport());
const [x, y] = numbers(beforeDone);
const rect = beforeDone.querySelector(".dag-node-bg").attributes;
assert(scale >= 0.9);
assert(Math.abs(tx + (x + Number(rect.width) / 2) * scale - 350) < 0.5);
assert(Math.abs(ty + (y + Number(rect.height) / 2) * scale - 300) < 0.5);
assert(!beforeDone.classList.contains("is-dimmed"), "Search target must NEVER be dimmed by unrelated selection");
assert(node("A-1").classList.contains("is-selected"));
assert(node("B").classList.contains("is-dimmed"));

// 4. Narrow canvas protection beside an open Inspector drawer
for (let i = 0; i < 6; i++) click(button("+"));
inspector.rect = { left: 360, right: 1100, width: 740 };
key(input, "Enter");
const [narrowTx, , narrowScale] = numbers(viewport());
assert(Number(rect.width) * narrowScale <= 260, "Card must fit inside narrow visible canvas width");
assert(Math.abs(narrowTx + (x + Number(rect.width) / 2) * narrowScale - 130) < 0.5);

// 5. Off-screen debounced auto-reveal: push PARK-5 off-screen, type PARK-5 without pressing Enter
inspector.rect = { left: 800, right: 1200, width: 400 };
type("FAR-1");
key(input, "Enter");
assert.equal(targetId(), "FAR-1");
// Zoom in so PARK-5 is well off-screen to the right
for (let i = 0; i < 4; i++) click(button("+"));
type("PARK-5");
assert(!target(), "Before debounce, search target is not forced immediately on keystroke");
flushTimers();
assert.equal(targetId(), "PARK-5", "Debounced auto-reveal must pan to off-screen match automatically");
assert.equal(document.activeElement, input);

// 6. Multi-keyword search + cycling through canvas, cycle warning panel, and isolated tray
// Ranked order: non-terminal open tasks first ("Tray" prio 25, "Cycle" prio 30), then terminal ("Done")
type("task archive");
key(input, "Enter", { shiftKey: true });
assert.equal(targetId(), "Done");
click(button("上一项"));
assert.equal(targetId(), "Cycle");
assert(board.querySelector(".dag-cycle-warnings").contains(target()));
assert.deepEqual(lastScroll, [target(), "center"]);
click(button("上一项"));
assert.equal(targetId(), "Tray");
assert.equal(board.querySelector(".dag-tray").open, true, "Jumping to isolated task must open tray");
assert.deepEqual(lastScroll, [target(), "center"]);
assert.equal(findAll((el) => el.classList.contains("is-search-target")).length, 1);
click(button("下一项"));
assert.equal(targetId(), "Cycle");
key(input, "Enter");
assert.equal(targetId(), "Done");
key(input, "Enter");
assert.equal(targetId(), "Tray", "Cycling wraps past the end back to top match");
key(input, "Enter", { shiftKey: true });
assert.equal(targetId(), "Done");

// 7. Filtering out the active search target clears it; clear search preserves status filter
status.value = "ready";
status.dispatchEvent(new Event("change"));
assert(!target(), "Active done search target clears when status filter excludes it");
key(input, "Enter");
assert.equal(targetId(), "Tray");
click(button("清除搜索"));
assert(!target());
assert.equal(status.value, "ready", "Clear search must preserve status filter");
assert.equal(input.value, "");
assert(nav().classList.contains("hidden"));
assert(node("B").classList.contains("is-dimmed"));
assert.equal(body.dataset.inspectorOpen, "1");

type("no-such-task");
key(input, "Enter");
assert(!target());
assert(button("下一项").disabled && button("上一项").disabled);
assert(key(input, "Escape"), "Escape on non-empty search clears search query");
assert.equal(input.value, "");
assert(!key(input, "Escape"), "Escape on empty search falls through to shell shortcut");
assert(nav().classList.contains("hidden"));

// 8. Mobile search matches aliases & paths in data-search
mobileInput.value = "T-99";
mobileInput.dispatchEvent(new Event("input"));
assert.match(mobileResults.textContent, /Archive isolated task/);
mobileInput.value = "sandbox.py";
mobileInput.dispatchEvent(new Event("input"));
assert.match(mobileResults.textContent, /Archive isolated task/);

console.log("dag_search_ui.cjs OK");
