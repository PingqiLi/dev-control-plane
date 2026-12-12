// Exercise the shipped controllers and browser event handlers with the shortcut suite's DOM.
const assert = require("node:assert/strict");
const path = require("node:path");
const click = el => el.dispatchEvent(new Event("click"));
const key = (el, code) => el.dispatchEvent(Object.assign(new Event("keydown", {cancelable: true}), {key: code}));
const nodes = page => page.dagBoard.querySelectorAll(".dag-node");
const graph = page => page.dagBoard.querySelector(".dag-viewport");
const selected = page => nodes(page).filter(n => n.getAttribute("tabindex") === "0");
const flush = () => new Promise(resolve => setImmediate(resolve));

async function checkInspectorFocus(boot) {
  for (const tag of ["input", "textarea", "select"]) {
    const p = boot({urlStr: "https://board.test/?view=tasks&layout=list", size: 1});
    click(p.cards[0]);
    await flush();
    const field = document.createElement(tag);
    field.value = "draft";
    p.controls["inspector-body"].append(field);
    field.focus();
    p.controls["inspector-body"].dispatchEvent(new Event("input"));
    p.press("Escape");
    assert.equal(document.activeElement, p.body);
    assert.equal(p.body.dataset.inspectorOpen, "1");
    assert.equal(p.controls["inspector-body"].children.at(-1).value, "draft");
    p.press("Escape");
    assert(!p.body.dataset.inspectorOpen);
    assert.equal(document.activeElement, p.cards[0]);
  }

  for (const layout of ["dag", "board", "list"]) {
    for (const remaining of [0, 1, 3]) {
      const p = boot({urlStr: "https://board.test/?view=tasks&layout=" + layout, size: 4});
      const opener = layout === "list" ? p.cards[0] : layout === "dag" ? nodes(p)[0] : p.kanbanBoard.querySelector(".kanban-card");
      if (layout === "dag") key(opener, "Enter");
      else click(opener);
      const tid = layout === "dag" ? opener.getAttribute("data-dag-node-id") : opener.dataset.taskId;
      await flush();
      if (remaining === 1) p.controls["inspector-body"].dispatchEvent(new Event("input"));
      const tasks = p.cards.filter(c => c.dataset.taskId !== tid).slice(0, remaining).map(c => ({...c.dataset}));
      window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks});
      if (layout === "list") opener.remove(); // SSR task groups can be replaced independently.
      assert(!document.contains(opener));
      assert.equal(p.body.dataset.inspectorOpen, "1", layout + " with " + remaining + " remaining");
      if (remaining === 3 && layout !== "dag") {
        const first = layout === "board" ? p.kanbanBoard.querySelector(".kanban-card") : p.cards[1];
        first.classList.add("hidden");
      }
      p.press("Escape");
      assert(!p.body.dataset.inspectorOpen);
      const target = !remaining ? document.getElementById("main-content")
        : layout === "dag" ? p.dagBoard.querySelector('.dag-node[tabindex="0"], .dag-tray-card[tabindex="0"]')
        : layout === "board" ? p.kanbanBoard.querySelectorAll(".kanban-card").find(c => !c.classList.contains("hidden"))
        : p.cards.find(c => !c.dataset.liveRemoved && !c.classList.contains("hidden"));
      assert(target);
      assert.equal(document.activeElement, target);
    }
  }
}

async function checkClaim(boot, layout, {overlappingPoll = false, draft = false} = {}) {
  const p = boot({urlStr: "https://board.test/?view=tasks&layout=" + layout, size: 2, revision: "1"});
  const paths = [];
  const tasks = p.cards.map(c => ({...c.dataset}));
  tasks[0].state = "claimed";
  tasks[0].statusBucket = "active";
  let releasePoll;
  global.fetch = async url => {
    paths.push(url);
    if (overlappingPoll && paths.length === 1) {
      await new Promise(resolve => { releasePoll = resolve; });
      return {ok: true, json: async () => ({revision: "1"})};
    }
    const payload = url.endsWith("/live-state") ? {tasks, revision: "2"} : {revision: "2"};
    return {ok: true, json: async () => payload};
  };
  if (draft) {
    click(p.cards[0]);
    await flush();
    p.controls["inspector-body"].innerHTML = "未提交草稿";
    p.controls["inspector-body"].dispatchEvent(new Event("input"));
  }
  if (overlappingPoll) window.__DCP_BOARD_SYNC__.checkBoardVersion();
  const claim = document.createElement("button");
  claim.className = "js-claim-task";
  Object.assign(claim.dataset, {project: "alpha", task: "T-0"});
  const event = new Event("click");
  Object.defineProperty(event, "target", {value: claim});
  document.dispatchEvent(event);
  await flush();
  if (overlappingPoll) {
    assert(paths.shift().endsWith("/board-version"));
    releasePoll();
    await flush();
  }
  assert.equal(claim.textContent, "已认领");
  assert(paths[0].endsWith("/claim") && paths[1].endsWith("/board-version"));
  if (layout === "list") {
    if (draft) {
      await new Promise(resolve => setTimeout(resolve, 0));
      assert.equal(p.reloads(), 0);
      assert.equal(p.controls["inspector-body"].innerHTML, "未提交草稿");
      p.press("Escape");
    }
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(p.reloads(), 1);
  } else {
    assert(paths[2].endsWith("/live-state"));
    assert.equal(p.cards[0].dataset.state, "claimed");
    assert.equal(p.reloads(), 0);
  }
}

module.exports = async function checkNavigation(boot) {
  await checkInspectorFocus(boot);
  for (const layout of ["board", "dag", "list"]) await checkClaim(boot, layout);
  await checkClaim(boot, "board", {overlappingPoll: true});
  await checkClaim(boot, "list", {draft: true});
  for (const scope of ["global", "project"]) {
    const p = boot({urlStr: "https://board.test/?view=compound&scope=" + scope, size: 2});
    for (const link of p.groupLinks) assert(!new URL(link.href).searchParams.has("scope"));
    assert.equal(new URL(p.href()).searchParams.get("scope"), scope);
    const [status, domain, milestone, dag, back] = p.groupLinks.map(link => new URL(link.href));
    assert(!status.searchParams.has("layout"));
    assert.equal(dag.searchParams.get("layout"), "dag");
    for (const dest of [domain, milestone, back]) assert.equal(dest.searchParams.get("layout"), "list");
    const tasks = boot({urlStr: status.href, size: 2});
    assert.equal(tasks.body.dataset.layout, "board");
    assert.equal(tasks.kanbanBoard.querySelectorAll(".kanban-card").length, 2);
  }
  const invalid = boot({urlStr: "https://board.test/?state=bogus&scope=project", size: 2});
  for (const id of ["filter-status", "filter-scope"]) assert.equal(invalid.controls[id].value, "all");
  assert.equal(invalid.kanbanBoard.querySelectorAll(".kanban-card").length, 2);

  const original = invalid.kanbanBoard.querySelector(".kanban-card");
  click(original);
  assert(original.classList.contains("is-selected"));
  const search = invalid.controls["task-search"];
  search.value = original.dataset.taskId === "T-0" ? "Task 1" : "Task 0";
  // Keep the drawer open while its selected card is detached by filtering.
  invalid.controls["inspector-body"].dispatchEvent(new Event("input"));
  search.dispatchEvent(new Event("input"));
  assert(!document.contains(original));
  invalid.press("Escape");
  search.value = "";
  search.dispatchEvent(new Event("input"));
  assert(invalid.kanbanBoard.contains(original) && !original.classList.contains("is-selected"));

  const list = boot({urlStr: "https://board.test/?view=tasks&layout=list", lazy: true});
  assert.equal(document.head.children.length, 0);
  assert.equal(list.requests.length, 0);
  const compoundTab = list.navBtns.find(btn => btn.dataset.navView === "compound");
  click(compoundTab);
  click(compoundTab);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(list.requests, ["/ui/api/compound/overview?active_pid=alpha"]);
  assert.equal(list.compoundBody.innerHTML, "<p>loaded panel</p>");
  const compound = boot({urlStr: "https://board.test/?view=compound&scope=global", lazy: true});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(compound.requests.length, 1);
  assert.equal(compound.compoundPanel.dataset.compoundScope, "global");
  assert.equal(compound.compoundBody.innerHTML, "<p>loaded panel</p>");

  const milestone = boot({urlStr: "https://board.test/?group_by=milestone&milestone=M2", groupBy: "milestone"});
  milestone.press("g");
  const entry = new URL(milestone.assignedUrls[0], milestone.href());
  entry.searchParams.set("state", "ready");
  entry.searchParams.set("scope", "goal");
  const page = boot({urlStr: entry.href, size: 100, lazy: true});
  const controls = page.controls;
  click(page.layouts[2]);
  assert.equal(document.head.children.filter(el => el.tagName === "script").length, 1);
  assert.equal(document.head.children.filter(el => el.tagName === "link").length, 1);
  const engine = path.resolve(process.argv[1], "dag.js");
  let layoutCalls = 0;
  let graphModel;
  const source = require("node:fs").readFileSync(path.join(process.argv[1], "dag_view.js"), "utf8") + require("node:fs").readFileSync(engine, "utf8");
  const signature = "function layoutComponent(comp, direction, compact = false) {";
  // Count real layout invocations without adding production-only instrumentation.
  const toolbar = "function renderToolbar(model, compFrames) {";
  new Function("countLayout", "observeModel", source.replace(signature, signature + "countLayout();")
    .replace(toolbar, toolbar + "observeModel(model);"))(() => layoutCalls++, model => { graphModel = model; });
  for (const el of document.head.children) el.onload();
  await new Promise(resolve => setImmediate(resolve));

  const first = nodes(page)[0];
  const backUrl = () => new URL(page.dagBoard.querySelector(".dag-back-group-link").href);
  assert.equal(backUrl().searchParams.get("scope"), "goal");
  assert.equal(backUrl().searchParams.get("state"), "ready");
  assert.equal(nodes(page).length, 100);
  assert.equal(page.dagBoard.querySelector(".dag-svg").getAttribute("role"), "group");
  assert.deepEqual(selected(page), [first]);
  for (const [code, index] of [["ArrowRight", 1], ["End", 99], ["ArrowLeft", 98], ["Home", 0]]) {
    key(selected(page)[0], code);
    assert.equal(document.activeElement, nodes(page)[index]);
    assert.deepEqual(selected(page), [nodes(page)[index]]);
  }
  for (const code of ["Enter", " "]) {
    key(first, code);
    assert.equal(document.activeElement, controls["inspector-title"]);
    page.press("Escape");
    assert.equal(document.activeElement, first);
  }

  const initialLayouts = layoutCalls;
  assert(initialLayouts > 0);
  const frame = graph(page);
  const links = page.dagBoard.querySelectorAll(".dag-edge");
  const snapshot = page.cards.map(c => ({...c.dataset}));
  snapshot[1].state = "claimed";
  snapshot[1].statusBucket = "active";
  const changed = nodes(page)[1];
  const transform = frame.getAttribute("transform");
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: snapshot});
  assert.equal(nodes(page)[0], first);
  assert.equal(nodes(page)[1], changed);
  assert.equal(changed.getAttribute("data-dag-state"), "claimed");
  assert.equal(graph(page), frame);
  assert.equal(layoutCalls, initialLayouts);
  assert.deepEqual(page.dagBoard.querySelectorAll(".dag-edge"), links);
  assert.equal(frame.getAttribute("transform"), transform);
  assert.equal(graphModel.totals.active, 1);
  assert.equal(graphModel.components[0].activeCount, 1);
  assert.equal(backUrl().searchParams.get("scope"), "goal");
  snapshot[1].state = "ready";
  snapshot[1].statusBucket = "ready";
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: snapshot});
  assert.equal(graphModel.totals.active, 0);
  assert.equal(graphModel.components[0].activeCount, 0);
  snapshot[2].depends = '["T-0"]';
  snapshot.at(-1).depends = "[]";
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: snapshot});
  assert.notEqual(graph(page), frame);
  assert(layoutCalls > initialLayouts);
  const rebuiltFrame = graph(page);
  snapshot.at(-1).state = "claimed";
  snapshot.at(-1).statusBucket = "active";
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: snapshot});
  assert.equal(graph(page), rebuiltFrame);
  assert.equal(graphModel.components[0].activeCount, 0);
  assert.equal(graphModel.totals.active, 1, "the scope total includes active isolated tasks");

  const count = page.entries();
  for (const q of ["Ta", "Task 8"]) {
    controls["task-search"].value = q;
    controls["task-search"].dispatchEvent(new Event("input"));
  }
  assert.equal(page.entries(), count);
  const dagUrl = page.href();
  click(page.layouts[0]);
  assert.equal(page.entries(), count + 1);
  assert.equal(page.body.dataset.layout, "list");
  page.back();
  assert.equal(page.href(), dagUrl);
  for (const p of [page, boot({urlStr: dagUrl, size: 100})]) {
    assert.equal(p.body.dataset.layout, "dag");
    assert.equal(p.controls["task-search"].value, "Task 8");
    assert.equal(p.controls["filter-status"].value, "ready");
    assert.equal(p.controls["filter-scope"].value, "goal");
    assert.equal(new URL(p.href()).searchParams.get("milestone"), "M2");
  }

  const isolated = boot({urlStr: dagUrl, size: 100});
  const noEdges = isolated.cards.map(card => ({...card.dataset, depends: "[]"}));
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: noEdges});
  const tray = isolated.dagBoard.querySelectorAll(".dag-tray-card");
  assert.equal(tray.length, 100);
  assert.equal(tray.filter(el => el.getAttribute("tabindex") === "0").length, 1);
  key(tray[0], "End");
  assert.equal(document.activeElement, tray.at(-1));
  noEdges[0].state = "claimed";
  noEdges[0].statusBucket = "active";
  window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({tasks: noEdges});
  assert.deepEqual(isolated.dagBoard.querySelectorAll(".dag-tray-card"), tray);

  const mobile = boot({urlStr: "https://board.test/?view=tasks&layout=dag&task=T-2", size: 8, innerWidth: 390});
  assert(mobile.mobileDag.open && !mobile.mobileSheet.hidden);
  const button = mobile.controls["mobile-dag-detail"];
  const zoom = mobile.dagBoard.querySelectorAll(".dag-zoom-btn").at(-1);
  click(zoom);
  const before = graph(mobile).getAttribute("transform");
  click(button);
  assert(mobile.controls["mobile-task-detail"].open);
  assert.equal(document.activeElement, mobile.controls["inspector-title"]);
  assert.equal(document.activeElement.textContent, "Task 2");
  const field = document.createElement("textarea");
  mobile.controls["inspector-body"].append(field);
  field.focus();
  const cancel = () => mobile.controls["mobile-task-detail"].dispatchEvent(new Event("cancel", {cancelable: true}));
  cancel();
  assert(mobile.controls["mobile-task-detail"].open && document.activeElement !== field);
  cancel();
  assert(!mobile.controls["mobile-task-detail"].open && mobile.mobileDag.open);
  assert.equal(document.activeElement, button);
  assert.equal(graph(mobile).getAttribute("transform"), before);
  assert.equal(mobile.mobileSheet.dataset.taskId, "T-2");
  assert(nodes(mobile).find(el => el.getAttribute("data-dag-node-id") === "T-2").classList.contains("is-selected"));
  click(button);
  click(mobile.controls["inspector-close"]);
  assert(!mobile.controls["mobile-task-detail"].open && document.activeElement === button);
};
