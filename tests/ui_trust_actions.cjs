// Exercise the shipped event handlers with isolated tab history and a stubbed HTTP transport.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const script = fs.readFileSync(0, "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element extends EventTarget {
  constructor(data = {}) {
    super();
    this.dataset = data;
    this.selectors = new Map();
    this.classes = new Set();
    this.classList = {
      add: (...names) => names.forEach(name => this.classes.add(name)),
      remove: name => this.classes.delete(name),
      contains: name => this.classes.has(name),
      toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name),
    };
  }
  querySelectorAll(selector) { return this.selectors.get(selector) || []; }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  closest(selector) { return this.querySelector(selector); }
  append(...items) { this.textContent = (this.textContent || "") + items.map(x => x.textContent ?? x).join(""); }
  replaceChildren() { this.textContent = ""; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  reset() {}
  scrollIntoView() { this.scrolled = true; }
  setAttribute() {}
  focus() {}
}

const history = {replaceState(next) { this.state = next; }};
const requests = [];
const response = data => ({ok: true, json: async () => data});
function openPage({savedDrafts = new Map(), width = 1280, search = "", hasTask = false, layout = "", inspector = false, failDetailRead = 0, warnings = []} = {}) {
  const el = () => new Element();
  const edit = new Element({project: "demo", initTitle: "Old", initPriority: "60", initRetries: "",
    initAcceptance: "[]", initExploratoryAcceptance: "[]", initDepends: "[]", initPaths: "[]"});
  const notice = el(), retry = el(), dismiss = el(), message = el();
  const preview = el(), confirm = el(), dialog = el(), details = el(), status = el();
  const newTask = new Element({project: "demo"}), toast = el(), dag = el();
  const pane = el(), inspectorBody = el(), stale = el(), detail = new Element({lazyDetail: "1"}), cached = el();
  const card = new Element({taskId: inspector ? "T-1" : "A", title: "hello"});
  if (inspector) {
    card.selectors.set("details.task-details", [detail]);
    detail.selectors.set(".details-body", [cached]);
  }
  const down = {task_id: "A", title: "Down", reason: "missing evidence"};
  const up = {task_id: "B", title: "Up", reason: "accepted"};
  const held = {task_id: "C", title: "Held", reason: "split reservation"};
  const closes = [{...up, issue_number: 42}];
  const versions = {A: 12.5, B: 13.5, C: 14.5};
  notice.classList.add("hidden");
  notice.selectors.set("button", [retry]);
  notice.selectors.set("span", [message]);
  const row = new Element({taskId: "A", version: "12.5"});
  const action = new Element({project: "demo"});
  const records = el();
  records.selectors.set(".acceptance-row", [row]);
  action.selectors.set(".acceptance-records", [records]);
  const risk = new Element({optionAction: "cancel_task", consequence: "取消任务"});
  const form = new Element({task: "T-1"});
  const submit = el();
  form.selectors.set('button[type="submit"]', [submit]);
  risk.selectors.set(".js-decision-form", [form]);
  const target = el();
  target.id = (search.includes("view=infra") ? "delivery-operation-" : "operation-") + "x&y";
  const list = el(), empty = el(), noMatch = el(), clear = el(), searchBox = el();
  searchBox.value = hasTask ? "missing" : "";
  const ids = new Map(Object.entries({
    "form-new-task": newTask, "status-toast": toast, "dag-board": dag,
    "preview-calibration": preview, "confirm-calibration": confirm, "dlg-calibration": dialog,
    "calibration-details": details, "calibration-status": status, "github-retry": retry, "github-dismiss": dismiss,
    "form-edit-task": edit, "edit-task-sync-gh": {checked: true}, "github-writeback": notice,
    "list-board": list, "project-empty": empty, "list-empty-state": noMatch, "btn-empty-clear": clear,
    "task-search": searchBox, [target.id]: target,
  }));
  if (inspector) {
    ids.set("inspector-pane", pane);
    ids.set("inspector-update", stale);
    ids.set("inspector-body", inspectorBody);
  }
  const nav = new Element({navView: "inbox"});
  const goalBadge = el();
  const decisionCard = new Element({attentionTask: "A", decisionId: "d", expectedUpdatedAt: "2"});
  const draftNote = Object.assign(el(), {value: "", defaultValue: ""});
  decisionCard.selectors.set("input, textarea", [draftNote]);
  const selectors = new Map([
    [".attention-item[data-attention-task]", [decisionCard]],
    [".js-reconcile-goal", [action]], [".option-card .opt-input", [risk]], [".sb-nav .js-nav-view", [nav, new Element({navView: "infra"})]],
    [".js-clear-filters", [clear]], [".task-card", hasTask ? [card] : []],
  ]);
  const document = Object.assign(new EventTarget(), {
    body: new Element({activeProject: "demo"}), documentElement: el(), getElementById: id => ids.get(id),
    querySelectorAll: sel => selectors.get(sel) || [], querySelector: sel => sel.includes('data-nav-view="goal"') && sel.includes(".sb-badge") ? goalBadge : null, createElement: el,
  });
  let reloads = 0, detailReads = 0;
  const delays = [];
  const window = Object.assign(new EventTarget(), {history, innerWidth: width, setTimeout: () => 1, location: {
    search, href: "http://board.test/ui/projects/demo" + search, reload: () => { reloads++; },
  }});
  const storage = {getItem: key => key === "dcp_ui_layout_v2" ? layout : null, setItem() {}, removeItem() {}};
  const fields = {title: "New", task_id: "T-1", priority: "60", max_auto_retries: ""};
  vm.runInNewContext(script, {document, window, URL, URLSearchParams, history, Event,
    localStorage: storage, sessionStorage: {getItem: k => savedDrafts.get(k), setItem: (k, v) => savedDrafts.set(k, v), removeItem: k => savedDrafts.delete(k)}, clearTimeout, setTimeout: (fn, delay) => { delays.push(delay); return 1; },
    requestAnimationFrame: fn => fn(), FormData: class {has(key) {return key in fields;} get(key) {return fields[key] || "";}}, console,
    fetch: async (url, opts) => {
      const body = opts.body && JSON.parse(opts.body);
      requests.push({url, body, method: opts.method});
      if (url.endsWith("/tasks")) return response({task: {task_id: "T-1"}, warnings});
      if (url.endsWith("/live-state")) return response({tasks: inspector ? [card.dataset] : []});
      if (url.endsWith("/detail")) {
        if (++detailReads === failDetailRead) return {ok: false, json: async () => ({error: "offline"})};
        return response({html: detailReads === 1 ? "旧详情" : "已更新详情"});
      }
      if (url.endsWith("/preview")) return response({
        demote_to_awaiting_acceptance: [down], promote_to_done: [up], github_close_candidates: closes,
        skipped: {demote_to_awaiting_acceptance: [held], promote_to_done: []}, expected_versions: versions, snapshot: "v1",
      });
      if (url.endsWith("/full")) return response({
        reconciled: {demote_to_awaiting_acceptance: {changed: [down], skipped: [held]}, promote_to_done: {changed: [up], skipped: []}},
        github_close_candidates: closes,
      });
      if (url.endsWith("/reconcile")) return response({reconciled: {
        calibrated_to_awaiting_acceptance: [], skipped: [{task_id: "A", reason: "任务版本已变化"}],
      }});
      if ("title" in body) return response({changed: true, diff: {title: {}}, github_sync: {synced: false, error: "HTTP 503"}});
      return response({changed: false, github_sync: {synced: true}});
    },
  });
  return {document, form, submit, risk, edit, action, row, retry, message, notice, list, empty, noMatch, clear,
    target, window, confirm, preview, dialog, details, status, dismiss, inspectorBody, stale, detail,
    fields, goalBadge, draftNote, dag, newTask, toast, delays, reloads: () => reloads};
}

(async () => {
  if (process.argv.includes("--settings-regressions")) {
    const savedDrafts = new Map();
    const p = openPage({savedDrafts});
    const paths = ["docs/a,b.md", "src/x，y.py"];
    p.fields.owned_paths = paths.join("\n");
    p.draftNote.value = "unsubmitted decision";
    p.newTask.dispatchEvent(new Event("submit"));
    await flush();
    assert.deepEqual(requests.at(-1).body.owned_paths, paths);
    assert.equal(p.reloads(), 1);
    const reopened = openPage({savedDrafts});
    assert.equal(reopened.draftNote.value, "unsubmitted decision");
    reopened.edit.dataset.initPaths = JSON.stringify(paths);
    reopened.fields.owned_paths = paths.join("\n");
    reopened.edit.dispatchEvent(new Event("submit"));
    await flush();
    assert(!("owned_paths" in requests.at(-1).body));
    reopened.fields.owned_paths += "\nnotes/z,w\n";
    reopened.edit.dispatchEvent(new Event("submit"));
    await flush();
    assert.deepEqual(requests.at(-1).body.owned_paths, [...paths, "notes/z,w"]);
    reopened.window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: [], counts: {goal_open_cnt: 7}});
    assert.equal(reopened.goalBadge.textContent, "7");
    return;
  }
  for (const [width, layout] of [[1280, "board"], [390, "list"]]) {
    const p = openPage({width});
    assert.equal(p.document.body.dataset.layout, layout);
    assert.equal(p.list.classList.contains("hidden"), layout !== "list");
    assert(!p.empty.classList.contains("hidden") && p.noMatch.classList.contains("hidden"));
  }
  const savedDag = openPage({layout: "dag"});
  assert.equal(savedDag.document.body.dataset.layout, "dag");
  assert(!savedDag.empty.classList.contains("hidden"));
  assert([savedDag.dag, savedDag.list, savedDag.noMatch].every(el => el.classList.contains("hidden")));
  for (const view of ["inbox", "infra"]) {
    const deep = openPage({search: "?view=" + view + "&operation_id=x%26y"});
    assert.equal(deep.document.body.dataset.view, view);
    assert(deep.target.scrolled && deep.target.classList.contains("operation-target"));
    deep.window.location.search = "?view=tasks";
    deep.window.dispatchEvent(new Event("popstate"));
    assert(!deep.target.classList.contains("operation-target"));
  }
  const filtered = openPage({hasTask: true, search: "?q=missing"});
  assert(!filtered.noMatch.classList.contains("hidden") && !filtered.clear.classList.contains("hidden"));
  filtered.clear.dispatchEvent(new Event("click"));
  assert(filtered.noMatch.classList.contains("hidden"));
  for (const version of [undefined, "", "  ", "NaN", "Infinity"]) {
    const invalid = openPage();
    invalid.row.dataset.version = version;
    const count = requests.length;
    invalid.action.dispatchEvent(new Event("click"));
    await flush();
    assert.equal(requests.length, count);
    assert(invalid.toast.textContent.includes("任务版本缺失"));
  }

  const p = openPage();
  const before = requests.length;
  p.preview.dispatchEvent(new Event("click"));
  await flush();
  assert.equal(requests.length, before + 1);
  assert.equal(requests.at(-1).method, "GET");
  assert(p.dialog.open && !p.confirm.disabled);
  for (const label of ["将转回待验收（1）A · Down", "将晋升为完成（1）B · Up", "将排队关闭的 GitHub Issue（1）B · Up · #42"])
    assert(p.details.textContent.includes(label));
  p.dialog.close();
  assert.equal(requests.length, before + 1);
  p.preview.dispatchEvent(new Event("click"));
  await flush();
  p.confirm.dispatchEvent(new Event("click"));
  await flush();
  assert.deepEqual(requests.at(-1), {method: "POST", url: "/ui/api/projects/demo/goal-catalog/reconcile/full",
    body: {mode: "full_project", confirmed: true, expected_versions: {A: 12.5, B: 13.5, C: 14.5}, snapshot: "v1"}});
  for (const text of ["已转回待验收（1）A · Down", "转回待验收 · 已跳过（1）C · Held",
    "已晋升为完成（1）B · Up", "晋升为完成 · 已跳过（0）", "#42"]) assert(p.details.textContent.includes(text));
  assert(p.confirm.disabled && p.status.textContent === "校准完成。");

  for (const [hidden, warnings, reloads, delay] of [[false, [], 1, 0], [true, [], 0, 400], [false, ["需核对"], 0, 2500]]) {
    const created = openPage({warnings});
    created.empty.classList.toggle("hidden", hidden);
    created.newTask.dispatchEvent(new Event("submit"));
    await flush();
    assert.equal(created.reloads(), reloads);
    if (delay) assert(created.delays.includes(delay));
    if (warnings.length) assert(created.toast.textContent.includes(warnings[0]));
  }
  p.form.selectors.set(".opt-input:checked", [p.risk]);
  p.risk.dispatchEvent(new Event("change"));
  assert.equal(p.submit.textContent, "T-1 · 取消任务");
  p.action.dispatchEvent(new Event("click"));
  await flush();
  assert.deepEqual(requests.at(-1).body, {task_ids: ["A"], expected_versions: {A: 12.5},
    promote_accepted: false, auto_calibrate_premature_done: true});
  assert(p.row.textContent.includes("已跳过：任务版本已变化") && p.action.disabled);
  p.edit.dispatchEvent(new Event("submit"));
  await flush();
  assert.deepEqual(requests.at(-1).body, {title: "New", sync_github: true});
  assert.equal(p.reloads(), 1);
  const failedState = history.state;
  const dismissed = openPage();
  const count = requests.length;
  dismissed.dismiss.dispatchEvent(new Event("click"));
  assert.equal(requests.length, count);
  assert(dismissed.notice.classList.contains("hidden") && !history.state.githubWriteback);

  history.state = failedState;
  const refreshed = openPage({hasTask: true, inspector: true, layout: "list", search: "?task=T-1", failDetailRead: 2});
  await flush();
  assert.equal(refreshed.inspectorBody.innerHTML, "旧详情");
  refreshed.window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: [{taskId: "T-1", title: "hello", taskVersion: "2"}]});
  await flush();
  assert(!refreshed.stale.classList.contains("hidden"));
  assert(refreshed.message.textContent.includes("本地已保存，GitHub 回写失败：HTTP 503"));
  assert(!refreshed.notice.classList.contains("hidden"));
  await refreshed.retry.onclick();
  assert.deepEqual(requests.at(-3), {method: "PATCH", url: "/ui/api/projects/demo/tasks/T-1", body: {sync_github: true}});
  assert(requests.at(-2).url.endsWith("/live-state") && requests.at(-1).url.endsWith("/detail"));
  assert(refreshed.notice.classList.contains("hidden") && refreshed.stale.classList.contains("hidden"));
  assert.equal(refreshed.inspectorBody.innerHTML, "已更新详情");

  history.state = failedState;
  const draft = openPage({hasTask: true, inspector: true, layout: "list", search: "?task=T-1"});
  await flush();
  draft.inspectorBody.innerHTML = "未提交草稿";
  draft.inspectorBody.dispatchEvent(new Event("input"));
  await draft.retry.onclick();
  assert.equal(draft.inspectorBody.innerHTML, "未提交草稿");
  assert(!draft.stale.classList.contains("hidden") && !draft.detail.dataset.loaded);
})().catch(error => { console.error(error); process.exitCode = 1; });
