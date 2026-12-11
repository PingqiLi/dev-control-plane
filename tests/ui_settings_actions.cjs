const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const script = fs.readFileSync(0, "utf8");
function section(start, end) {
  const a = script.indexOf(start), b = script.indexOf(end, a + 1);
  assert(a >= 0 && b > a);
  return script.slice(a, b);
}

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.hidden = false;
  }
  append(...children) { this.children.push(...children); }
  replaceChildren() { this.children = []; }
  querySelectorAll(tag) { return this.children.filter(el => el.tag === tag); }
  focus() { document.activeElement = this; }
}
const title = new Element("h2"), relations = new Element("div"), taskId = new Element("strong");
const mobileSheet = new Element("sheet"), mobileExpand = new Element("button");
mobileSheet.querySelector = selector => ({"h2": title, ".mobile-dag-task-id": taskId, ".mobile-dag-relations": relations}[selector]);
const confirm = Object.assign(new Element("dialog"), {
  querySelector: () => ({}), showModal() { this.open = true; },
  choose(value) { this.returnValue = value; this.open = false; this.dispatchEvent(new Event("close")); },
});
const document = {createElement: tag => new Element(tag), getElementById: id => id === "dlg-requeue-task" && confirm};
const button = {dataset: {project: "demo", task: "A", forceRework: "1"}};
const requests = [];
const node = (id, title) => ({id, idText: id, title});
let task = {node: node("A", "Before"), status: "ready", before: [node("B", "dependency")], after: []};
const context = vm.createContext({
  mobileSheet, mobileExpand, document, dagController: {getTaskRelations: () => task},
  target: {closest: () => button}, postJson: async (url, body) => { requests.push({url, body}); return {}; },
  recordRecentFocus() {}, showToast() {}, scheduleReload() {},
});
vm.runInContext(section("  function mobileTaskLink", "  function renderMobileSearch"), context);
context.showMobileTask("A", true);
relations.querySelectorAll("button")[0].focus();
task = {node: node("A", "After"), status: "done", before: [node("B", "renamed")], after: [node("C", "new dependent")]};
context.showMobileTask("A", true);
assert.equal(title.textContent, "After");
assert.match(taskId.textContent, /done/);
assert.equal(mobileSheet.hidden, false);
assert.equal(document.activeElement, relations.querySelectorAll("button")[0]);
assert.match(document.activeElement.textContent, /renamed/);
assert.match(relations.querySelectorAll("button")[1].textContent, /new dependent/);
assert.match(section("  function applyLiveBoardSnapshot", "  async function syncLiveDagState"),
  /ctrl\.syncCards\([\s\S]+showMobileTask\(mobileSheet\.dataset\.taskId, true\)/);

vm.runInContext("async function rework() {" + section("    const requeueBtn =", "    const blockBtn =") + "}", context);
(async () => {
  let pending = context.rework();
  assert(confirm.open && requests.length === 0);
  confirm.choose("cancel");
  await pending;
  assert.equal(requests.length, 0);
  pending = context.rework();
  confirm.choose("confirm");
  await pending;
  assert.equal(requests.length, 1);
  assert.equal(requests[0].body.force_code_rework, true);
})().catch(error => { console.error(error); process.exitCode = 1; });

async function testWakeSettlement() {
  let click;
  let outcome;
  let refreshed;
  let feedback;
  let status = 200;
  const timeline = {dataset: {project: "demo", task: "T-1"}};
  const controls = ["delivered", "failed"].map(value => ({dataset: {a2aReconcile: value}}));
  const item = {dataset: {message: "message:1"}, querySelectorAll: () => controls};
  for (const control of controls) {
    control.closest = selector => selector === ".detail-a2a-card" ? timeline :
      selector === "[data-message]" ? item : control;
  }
  let networkFail = false;
  const board = vm.createContext({
    document: {addEventListener: (name, listener) => { if (name === "click") click = listener; }},
    fetch: async (url, options) => {
      if (networkFail) throw new TypeError("network down");
      assert.equal(url, "/ui/api/projects/demo/messages/message%3A1/reconcile");
      assert.equal(options.method, "POST");
      outcome = JSON.parse(options.body).outcome;
      assert(controls.every(control => control.disabled));
      return {ok: status === 200, status, json: async () => {
        if (status !== 200) throw Error("non-JSON response");
        return {};
      }};
    },
    showToast: (message, error) => { feedback = {message, error}; },
    refreshTask: task => { refreshed = task; },
  });
  vm.runInContext(section("function bindA2aTimeline", '(function () {'), board);
  vm.runInContext(section("  async function requestJson", "  async function patchJson"), board);
  vm.runInContext("bindA2aTimeline(postJson, showToast, refreshTask)", board);
  // Null target or incomplete DOM ancestors should be safely ignored without throwing.
  await click({target: null});
  const orphan = {dataset: {a2aReconcile: "delivered"}, closest: sel => sel === "[data-a2a-reconcile]" ? orphan : null};
  await click({target: orphan});
  const missingMsg = {dataset: {a2aReconcile: "delivered"}, closest: sel => sel === ".detail-a2a-card" ? timeline : sel === "[data-message]" ? {dataset: {}} : missingMsg};
  await click({target: missingMsg});
  assert.equal(refreshed, undefined);
  // Network error must re-enable buttons and surface an error toast.
  networkFail = true;
  await click({target: controls[0]});
  assert.equal(feedback.error, true);
  assert(controls.every(control => control.disabled === false));
  networkFail = false;
  for (const [code, button] of [[403, controls[0]], [200, controls[1]], [200, controls[0]]]) {
    status = code;
    controls.forEach(control => { control.disabled = false; });
    refreshed = null;
    await click({target: button});
    assert.equal(outcome, button.dataset.a2aReconcile);
    assert.equal(refreshed, code === 200 ? "T-1" : null);
    assert.equal(feedback.error, code !== 200);
    assert(controls.every(control => control.disabled === (code === 200)));
  }
  assert.match(section("  globalThis.bindA2aTimeline", "  function highlightSelectedCard"),
    /refreshInspectorBody\(card,\s*\{\s*retryStale:\s*true\s*\}\)/);
}
testWakeSettlement().catch(error => { console.error(error); process.exitCode = 1; });
