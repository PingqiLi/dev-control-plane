"""Exercise the served mobile DAG with WebKit when Node Playwright is available."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dcp.server.ui import ASSETS, render_board_page, render_task_details_html


def test_mobile_dag_navigation_and_touch(tmp_path: Path):
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node Playwright with WebKit")

    project = {"project_id": "demo", "config": {}}
    tasks = [
        {"task_id": tid, "title": title, "state": state, "depends_on": deps, "priority": 10, "acceptance": ["验证验收标准"]}
        for tid, title, state, deps in [
            ("A", "准备测试数据", "done", []),
            ("B", "验证任务状态同步", "claimed", ["A"]),
            ("C", "更新任务看板", "ready", ["B"]),
            ("D", "生成验证报告", "ready", ["B"]),
        ]
    ]
    fixture = tmp_path / "board.json"
    fixture.write_text(json.dumps({
        "html": render_board_page(projects=[project], active_project=project, tasks=tasks,
                                  progress=None, ready_next_ids=set(), operations=[], health={}),
        "assets": {"/ui/assets/" + name: [asset.content_type, asset.data.decode()]
                   for name, asset in ASSETS.items() if name.endswith((".js", ".css"))},
        "detail": {t["task_id"]: render_task_details_html(t, active_pid="demo", task_state_map={})
                   for t in tasks},
    }))
    subprocess.run([node, "-e", WEBKIT_CHECK, str(fixture)], check=True, timeout=70)


WEBKIT_CHECK = r"""
const {webkit} = require("playwright");
const assert = require("node:assert/strict");
const fixture = require(process.argv[1]);
(async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 430, height: 932}, isMobile: true, hasTouch: true});
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    page.setDefaultTimeout(4500);
    const assetRequests = [];
    await page.route("http://board.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (fixture.assets[path]) assetRequests.push(path);
      const tid = path.match(/tasks\/([^/]+)\/detail$/)?.[1];
      if (tid) return route.fulfill({json: {html: fixture.detail[tid]}});
      const [contentType, body] = fixture.assets[path] || ["text/html", fixture.html];
      return route.fulfill({contentType, body});
    });
    const url = "http://board.test/?view=tasks";
    await page.goto(url);
    const at = selector => page.locator(selector);
    async function tapRefresh(header) {
      const button = at(header).getByRole("button", {name: "刷新", exact: true});
      const before = page.url();
      await Promise.all([page.waitForEvent("load"), button.tap()]);
      assert.equal(page.url(), before);
      assert.equal(await page.evaluate(() => performance.getEntriesByType("navigation")[0].type), "reload");
    }
    await page.setViewportSize({width: 320, height: 700});
    await tapRefresh(".topbar-right");
    await page.setViewportSize({width: 430, height: 932});
    await at("#task-search").fill("验证");
    assert(!assetRequests.includes("/ui/assets/dag.js") && !assetRequests.includes("/ui/assets/dag.css"));
    await at("#mobile-dag-open").tap();
    const dialog = at("#mobile-dag");
    const canvas = at(".dag-canvas-wrap");
    const sheet = at("#mobile-dag-sheet");
    const scale = at(".dag-zoom-val");
    const transform = () => at(".dag-viewport").getAttribute("transform");
    await at('[data-dag-node-id="B"]').tap();
    assert.match(await sheet.innerText(), /验证任务状态同步/);
    await at(".dag-zoom-btn").last().tap();
    const cameraBeforeDetail = await transform();
    await sheet.getByRole("button", {name: "查看任务详情"}).tap();
    const detail = at("#mobile-task-detail");
    await detail.getByText("验证验收标准", {exact:true}).waitFor();
    assert(await detail.getByRole("button", {name:"编辑任务"}).isVisible());
    assert.equal(await page.evaluate(() => document.activeElement.id), "inspector-title");
    await page.goBack();
    await detail.waitFor({state:"hidden"});
    assert.equal(await transform(), cameraBeforeDetail);
    assert.equal(await at('[data-dag-node-id="B"]').getAttribute("tabindex"), "0");
    assert.match(await sheet.innerText(), /验证任务状态同步/);
    await sheet.getByRole("button", {name: "A · 准备测试数据"}).tap();
    assert.match(await sheet.locator("h2").innerText(), /准备测试数据/);
    await at("#mobile-dag-expand").tap();
    assert.equal(await at("#mobile-dag-expand").getAttribute("aria-expanded"), "true");
    await at("#mobile-dag-collapse").tap();
    await at(".dag-camera").getByText("全图").tap();
    const initial = await transform();
    await at(".dag-zoom-btn").last().tap();
    assert.notEqual(await transform(), initial);
    await scale.tap();
    assert.equal(await scale.innerText(), "100%");
    const box = await canvas.boundingBox();
    const point = (type, pointerId, x, y) => canvas.dispatchEvent(type, {
      pointerId, pointerType:"touch", button:0, clientX:box.x+x, clientY:box.y+y, bubbles:true
    });
    // Synthetic pointer IDs cannot be captured by a real UA. Browser-generated taps above exercise capture.
    await canvas.evaluate(el => {el.setPointerCapture = () => {}});
    await point("pointerdown",1,110,160); await point("pointerdown",2,220,160);
    await point("pointermove",2,285,160); await point("pointerup",2,285,160);
    await point("pointerup",1,110,160);
    assert.ok(parseInt(await scale.innerText()) > 100);
    assert.equal(await sheet.isVisible(), false);
    const afterPinch = await transform();
    await point("pointerdown",3,100,150); await point("pointermove",3,140,180);
    await point("pointercancel",3,140,180);
    assert.notEqual(await transform(), afterPinch);
    await at("#mobile-dag-search-toggle").tap();
    await at("#mobile-dag-search input").fill("报告");
    await at(".mobile-dag-results button").tap();
    assert.match(await sheet.locator("h2").innerText(), /生成验证报告/);
    if (process.env.DAG_SCREENSHOT) await page.screenshot({path:process.env.DAG_SCREENSHOT});
    await page.setViewportSize({width: 932, height: 430});
    assert.equal(await dialog.isVisible(), true);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await at("#mobile-dag-more").tap();
    assert.equal(await at("#mobile-dag-options").isVisible(), true);
    await at("#mobile-dag-back").tap();
    await dialog.waitFor({state:"hidden"});
    assert.equal(await at("#task-search").inputValue(), "验证");
    await page.goto(url + "&layout=dag&task=C");
    await tapRefresh(".mobile-dag-head");
    assert.match(await sheet.locator("h2").innerText(), /更新任务看板/);
    await at("#mobile-dag-back").tap();
    assert.equal(await dialog.isVisible(), false);
    await page.setViewportSize({width:1366, height:900});
    await page.goto(url + "&layout=dag&task=B");
    assert.equal(await dialog.isVisible(), false);
    assert.equal(await at("#inspector-pane").isVisible(), true);
    assert.equal(await canvas.isVisible(), true);
    assert.deepEqual(errors, []);
  } finally {await browser.close();}
})().catch(e => {console.error(e);process.exitCode=1;});
"""
