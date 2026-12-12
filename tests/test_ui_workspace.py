"""Workspace startup, fallback and large-board regressions."""

import subprocess

from dcp.server.ui import ASSETS, asset_url, render_board_page


def test_before_paint_layout_selection_and_recovery():
    subprocess.run(["node", "-e", """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const script = require("node:fs").readFileSync(0, "utf8");
function boot(search, {grouping="status", width=1440, denied=false, saved="board", restore=false}={}) {
  const dataset = {workspace:"demo", grouping};
  const widths = {};
  const style = {setProperty: (key, value) => widths[key] = value};
  const storage = {dcp_ui_layout_v2:saved, dcp_ui_sidebar_w_v1:"260", dcp_ui_inspector_w_v1:"940"};
  const hooks = {};
  vm.runInNewContext(script, {
    URLSearchParams,
    document: {documentElement:{dataset, style}, addEventListener: (k, fn) => hooks[k] = fn},
    window: {innerWidth:width, location:{search}, setTimeout:fn=>hooks.timeout=fn},
    localStorage: {getItem(k) { if (denied) throw Error("storage disabled"); return storage[k]; }},
    sessionStorage: {getItem: () => restore ? JSON.stringify({tid:"T", at:Date.now()}) : null},
  });
  return {dataset, widths, hooks};
}
const split = boot("?task=T&layout=list");
assert.equal(split.dataset.bootLayout, "list");
assert.equal(split.dataset.bootSplit, "1");
assert.deepEqual(split.widths, {"--sidebar-w":"260px","--inspector-w":"820px"});
split.hooks.DOMContentLoaded();
assert.equal(split.dataset.bootSplit, undefined);
assert.equal(split.dataset.bootLayout, undefined);
const stalled = boot("?task=T", {saved:"dag"});
assert.equal(stalled.dataset.bootLayout, "dag");
stalled.hooks.timeout();
assert.equal(stalled.dataset.bootSplit, undefined);
assert.equal(stalled.dataset.bootLayout, undefined);
assert.equal(boot("", {restore:true, saved:"list"}).dataset.bootSplit, "1");
assert.equal(boot("?task=T", {width:1319, saved:"list"}).dataset.bootSplit, undefined);
assert.equal(boot("?task=T").dataset.bootSplit, undefined);
assert.equal(boot("?task=T", {width:1680}).dataset.bootSplit, "1");
assert.equal(boot("?layout=board", {grouping:"domain"}).dataset.bootLayout, "list");
assert.equal(boot("", {denied:true}).dataset.bootLayout, "board");
assert.equal(boot("?layout=dag", {width:390}).dataset.bootLayout, undefined);
"""], input=ASSETS["theme.js"].data, check=True, timeout=15)


def test_large_board_keeps_search_and_details_without_repeated_empty_markup():
    project = {"project_id": "demo", "provider": "local", "config": {}}
    tasks = [{"task_id": f"T-{i}", "state": "done", "priority": 10, "updated_at": 100 + i,
              "title": 'Review <scope> "quoted"', "owned_paths": ["path/to/source"], "context": {}}
             for i in range(100)]
    markup = render_board_page(projects=[project], active_project=project, tasks=tasks,
                               ready_next_ids=set(), progress=None, operations=[], health={})
    assert markup.index(asset_url("app.js")) < markup.index("</head>")
    assert 'data-workspace="demo" data-grouping="status"' in markup
    assert "phone-board-links" not in markup
    assert markup.count('class="task-card"') == markup.count('data-lazy-detail="1"') == len(tasks)
    assert 'data-task-version="199"' in markup and 'data-task-id="T-99"' in markup
    assert 'data-title="Review &lt;scope&gt; &quot;quoted&quot;"' in markup
    assert "path/to/source" in markup
    assert 'data-patrol-tip=""' not in markup and "prio-glyph" not in markup
    assert 'class="prio-cell badge prio-p0" title="优先级 P0">P0<' in markup
