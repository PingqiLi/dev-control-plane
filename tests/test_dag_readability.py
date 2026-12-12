"""The same wired DAG asset runs in the browser and in its same-origin worker."""

import subprocess

from dcp.server.ui.static import ASSETS


def test_served_graph_trace_geometry_and_async_recovery():
    subprocess.run(["node", "-"], input=ASSETS["dag.js"].data + b"\n" + CHECK.encode(), check=True, timeout=20)


CHECK = r"""
const assert = require("node:assert/strict");
const view = globalThis.DcpDagView;
const dag = globalThis.__DCP_DAG__;
const node = (id, dependsOn=[]) => ({id, title:id, idText:id, state:"ready", bucket:"ready", prioNum:30, dependsOn});
const nodes = [node("A"),node("B",["A"]),node("C",["A"]),node("D",["B","C","A"]),
  node("E",["D"]),node("F",["D"]),node("G",["E"]),node("X"),node("Y",["Z"]),node("Z",["Y"])];
const model = dag._computeGraphModel(nodes, {});
const comp = model.components.find(c => !c.hasCycle);
const ids = set => [...set].sort();
assert.equal(model.totals.isolated, 1);
assert.equal(model.totals.redundantEdges, 1);
assert.deepEqual(ids(view.trace(model,"D","direct",false).upNodes), ["B","C"]);
assert.deepEqual(ids(view.trace(model,"D","direct",true).upNodes), ["A","B","C"]);
assert.deepEqual(ids(view.trace(model,"D","all",false).downNodes), ["E","F","G"]);
const path = view.trace(model,"D","critical",false);
assert.deepEqual(ids(path.upNodes), ["A","B","C"]);
assert.deepEqual(ids(path.downNodes), ["E","G"]);
assert.equal(path.upEdges.size,4);
assert.deepEqual([1,.85,.84,.55,.54,.35,.34].map(view.level),
  ["full","full","compact","compact","id","id","overview"]);
const edge = (from,points) => ({from, points:points.map(([x,y])=>({x,y}))});
const a=edge("A", [[0,0],[0,20],[60,20],[60,60]]);
const b=edge("A", [[0,0],[0,20],[30,20],[30,60]]);
const c=edge("C", [[40,0],[40,60]]);
const gaps = view.wiring([a,b,c]);
assert.equal(gaps.size,1);
assert.equal(view.wiring([a,b]).size,0);
assert.deepEqual([...gaps.get(a).values()].map(ids),[[40]]);
assert.equal(dag._buildEdgeSvgPath(a.points,"TB",5,9,true,gaps.get(a)).match(/M /g).length,2);
for (const direction of ["TB","LR"]) {
  const lay = dag._layoutComponent(comp,direction,true);
  const incoming=lay.coreEdges.filter(e=>e.to==="D").map(e=>e.points.at(-1));
  assert.equal(new Set(incoming.map(p=>direction==="TB"?p.x:p.y)).size,2);
  const fork = dag._computeGraphModel([node("root"),node("l",["root"]),node("r",["root"])],{}).components[0];
  const pos = dag._layoutComponent(fork,direction,true).nodePositions;
  const axis=direction==="TB"?"x":"y";
  assert.equal(pos.get("root")[axis],(pos.get("l")[axis]+pos.get("r")[axis])/2);
}
const workers=[];
globalThis.Worker=class {
  constructor(url) { assert.equal(url, "local.js");workers.push(this); }
  postMessage(job) { this.job=job; }
  terminate() { this.stopped=true; }
};
let fallbacks=0;
const plan = view.planner("local.js", (...args)=>{fallbacks++;return dag._layoutComponent(...args)});
const wide = dag._computeGraphModel(Array.from({length:85},(_,i)=>node("N"+i,i?["N0"]:[])),{}).components;
const seen=[];
const ready=layouts=>seen.push(layouts[0].direction);
plan(wide,"TB",true,ready);
plan(wide,"LR",true,ready);
assert(workers[0].stopped);
workers[0].onmessage({data:[]});
assert.deepEqual(seen,[]);
workers[1].onerror({});
assert.deepEqual(seen,["LR"]);
assert.equal(fallbacks,1);
plan(wide,"LR",true,ready);
assert.equal(workers.length,2);
plan(wide,"TB",true,ready);
const computed = workers[2].job.comps.map(input=>dag._layoutComponent(input,"TB",true));
workers[2].onmessage({data:computed});
assert.equal(fallbacks,1);
assert.deepEqual(seen,["LR","LR","TB"]);
globalThis.Worker = class { constructor() {throw Error("blocked");} };
plan(wide,"TB",false,ready);
assert.equal(fallbacks,2);
"""


def test_browser_focus_zoom_and_large_graph(tmp_path):
    """Check actual SVG geometry, search and the real same-origin worker in WebKit."""
    import json
    import shutil

    import pytest

    from dcp.server.ui import UI_CSP, render_board_page

    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node Playwright with WebKit")
    project = {"project_id": "demo", "config": {}}
    tasks = [
        {"task_id": f"T-{i}", "title": f"验证任务 {i}", "state": "done" if i > 6 else "ready",
         "depends_on": [f"T-{n}" for n in deps], "context": {}, "priority": 10}
        for i, deps in enumerate([[], [0], [0], [1, 2, 0], [3], [3], [4]] + [[k-1] for k in range(7, 135)])
    ]
    fixture = tmp_path / "data.json"
    fixture.write_text(json.dumps({
        "html": render_board_page(projects=[project], active_project=project, tasks=tasks,
                                  progress=None, ready_next_ids=set(), operations=[], health={}),
        "assets": {"/ui/assets/" + name: [asset.content_type, asset.data.decode()]
                   for name, asset in ASSETS.items() if name.endswith((".js", ".css"))},
        "policy": UI_CSP,
    }))
    subprocess.run([node, "-e", BROWSER, str(fixture)], check=True, timeout=65)


BROWSER = r"""
const {webkit} = require("playwright");
const assert = require("node:assert/strict");
const data = require(process.argv[1]);
(async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("http://board.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/") return route.fulfill({contentType:"text/html", body:data.html,
        headers:{"Content-Security-Policy":data.policy}});
      if (!data.assets[path]) return route.fulfill({json:{html:"Task detail"}});
      const [contentType,body] = data.assets[path];
      return route.fulfill({contentType,body});
    });
    const $ = selector => page.locator(selector);
    await page.goto("http://board.test/?layout=dag");
    await $('.dag-node-bg').first().waitFor();
    assert.equal(await $('.dag-layer-edges circle').count(),0);
    assert.equal(await $('.dag-edge-core').count(),7);
    assert.match(await $('.dag-match-counter').innerText(), /7 相连节点 · 7 条依赖/);
    await $('#dag-btn-redundant').click();
    assert.match(await $('.dag-match-counter').innerText(), /8 条依赖/);
    await $('#dag-btn-redundant').click();
    await $('[data-dag-node-id="T-3"]').click();
    await $('[data-trace="direct"]').click();
    assert.equal(await $('.dag-edge.is-direct:not(.hidden)').count(),4);
    await $('[data-trace="all"]').click();
    assert.equal(await $('.dag-edge.is-downstream:not(.hidden)').count(),3);
    await $('[data-trace="critical"]').click();
    assert.equal(await $('.dag-edge.is-downstream:not(.hidden)').count(),2);
    await $('#inspector-close').click();
    for (const expected of ["full","compact","compact","compact","id","id","overview"]) {
      if (expected === "full") await $('.dag-zoom-val').click();
      else await $('.dag-zoom-btn').first().click();
      assert.equal(await $('.dag-canvas-wrap').getAttribute('data-detail'),expected);
    }
    const ready = () => $('.dag-board[aria-busy="false"]').waitFor();
    await $('[data-dag-scope="all"]').click();
    await ready();
    assert.equal(await $('.dag-node').count(),135);
    assert.ok(await $('[data-culled]').count()>60);
    await $('#task-search').fill('T-134');
    await $('#task-search').press('Enter');
    await $('[data-dag-node-id="T-134"] .dag-node-bg').waitFor();
    await $('#task-search').fill('');
    await $('[data-dag-dir="LR"]').click();
    await ready();
    assert.ok(await $('.dag-edge-core').count()>130);
    await $('[data-dag-scope="open"]').click();
    await ready();
    assert.equal(await $('.dag-node').count(),7);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
})().catch(error => {console.error(error);process.exitCode=1});
"""
