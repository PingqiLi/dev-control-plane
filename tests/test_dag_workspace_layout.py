"""Milestone routing and available graph space at desktop widths."""
import json
import re
import shutil
import subprocess

import pytest

from dcp.core import TaskSpec
from dcp.server.ui import ASSETS
from test_milestone_ui_views import _html, _make_app, _make_spec, _seed_milestone_dag


@pytest.fixture
def board(tmp_path):
    spec = _make_spec("demo", milestone_views=[
        {"id": "release", "name": "Release", "anchor_tasks": ["REL-9"], "default": True},
        {"id": "next", "name": "Next", "include_labels": ["phase:v2"]},
    ])
    app = _make_app(tmp_path, spec)
    try:
        _seed_milestone_dag(app)
        return _html(app.dispatch("GET", "/ui/projects/demo", query={"layout": "dag"}))
    finally:
        app.db.close()


def test_milestone_routing_before_lazy_dag_assets(board):
    # Keep a single panel for navigation back to lists or progress without a reload.
    assert board.count('class="card progress-panel progress-panel-milestone"') == 1
    assert 'data-nav-view="scorecard"' in board and 'data-views="scorecard tasks"' in board
    assert 'data-has-milestone-panel="1"' in board and 'id="inbox-nudge"' in board
    shell = ASSETS["app.css"].data.decode()
    assert 'body[data-has-milestone-panel="1"][data-view="tasks"]:not([data-layout="dag"]) .slot-overview' in shell
    assert 'body[data-view="tasks"][data-layout="dag"] .slot-nudge { display: none; }' in shell


def test_graph_recovers_space_and_preserves_navigation(board, tmp_path):
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node Playwright with WebKit")
    fixture = tmp_path / "board.json"
    fixture.write_text(json.dumps({
        "html": board,
        "assets": {"/ui/assets/" + name: [asset.content_type, asset.data.decode()]
                   for name, asset in ASSETS.items() if name.endswith((".js", ".css"))},
    }))
    subprocess.run([node, "-e", WEBKIT_CHECK, str(fixture)], check=True, timeout=60)


WEBKIT_CHECK = r"""
const {webkit} = require("playwright");
const assert = require("node:assert/strict");
const fixture = require(process.argv[1]);
(async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 800}});
    page.setDefaultTimeout(5000);
    await page.route("**/*", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/") return route.fulfill({contentType: "text/html", body: fixture.html});
      if (!fixture.assets[path]) return route.fulfill({json: {}});
      const [contentType, body] = fixture.assets[path];
      return route.fulfill({contentType, body});
    });
    await page.goto("http://board.test/?view=tasks&layout=dag");
    const canvas = page.locator(".dag-canvas-wrap");
    const panel = page.locator(".progress-panel-milestone");
    for (const width of [1280, 1024]) {
      await page.setViewportSize({width, height: 800});
      await canvas.waitFor();
      assert.equal(await panel.isVisible(), false);
      assert.ok((await canvas.boundingBox()).height > 520);
      assert.equal(await page.locator("#inbox-nudge").isVisible(), false);
      assert.ok((await page.locator(".dag-tray").boundingBox()).y < 800);
    }
    for (const layout of ["board", "list", "dag"]) {
      await page.locator('[data-layout-mode="' + layout + '"]').click();
      assert.equal(await panel.isVisible(), layout !== "dag");
      assert.equal(await page.locator("#inbox-nudge").isVisible(), layout !== "dag");
    }
    await page.locator('.sb-nav [data-nav-view="scorecard"]').click();
    assert.ok(await panel.locator(".js-open-milestone-modal").isVisible());
    await page.locator('.sb-nav [data-nav-view="tasks"]').click();
    await canvas.waitFor();
    assert.equal(await panel.isVisible(), false);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_isolated_tray_details_content_is_bounded_and_scrollable():
    dag_css = ASSETS["dag.css"].data.decode("utf-8")
    details_content_block = re.search(r"\.dag-tray\[open\]::details-content\s*\{([^}]*)\}", dag_css)
    assert details_content_block is not None, "Expected .dag-tray[open]::details-content rule in dag.css"
    body = details_content_block.group(1)
    for decl in ("display: flex", "flex-direction: column", "flex: 1 1 auto", "min-height: 0", "overflow: hidden"):
        assert decl in body, f"Missing {decl!r} inside .dag-tray[open]::details-content"

    # Never force display: flex on closed <details class="dag-tray">::details-content
    assert re.search(r"\.dag-tray::details-content\b", dag_css) is None

    # Grid keeps sparse rows top-packed in tray-only mode and scrollable when bounded
    assert "align-content: start;" in dag_css
    assert "overflow-y: auto;" in dag_css

    # Fallback for engines without ::details-content keeps the tray itself scrollable with sticky header
    fallback = re.search(r"@supports\s+not\s+selector\(::details-content\)\s*\{([\s\S]*)\}\s*$", dag_css)
    assert fallback is not None, "Expected @supports not selector(::details-content) fallback"
    fb_body = fallback.group(1)
    assert ".dag-tray[open]" in fb_body and "overflow-y: auto;" in fb_body
    assert ".dag-tray[open] > .dag-tray-summary" in fb_body and "position: sticky;" in fb_body
    assert ".dag-tray[open] > .dag-tray-grid" in fb_body and "overflow-y: visible;" in fb_body


def test_isolated_tray_scrolls_to_bottom_card_with_pinned_summary(tmp_path):
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node Playwright with WebKit")

    def _render_case(subdir: str, *, with_connected: bool, iso_count: int) -> str:
        case_dir = tmp_path / subdir
        case_dir.mkdir(parents=True, exist_ok=True)
        app = _make_app(case_dir, _make_spec("demo"))
        try:
            if with_connected:
                app.tasks.add_task("demo", TaskSpec(task_id="CORE-101", title="Connected root", priority=10))
                app.tasks.add_task("demo", TaskSpec(task_id="CORE-102", title="Connected child", priority=15, depends_on=("CORE-101",)))
            for i in range(1, iso_count + 1):
                app.tasks.add_task("demo", TaskSpec(task_id=f"ISO-{i}", title=f"Isolated task #{i} in docked tray", priority=20))
            return _html(app.dispatch("GET", "/ui/projects/demo", query={"layout": "dag"}))
        finally:
            app.db.close()

    fixture = tmp_path / "tray_scroll.json"
    fixture.write_text(json.dumps({
        "cases": {
            "mixed": _render_case("mixed", with_connected=True, iso_count=32),
            "tray_only_many": _render_case("tray_only_many", with_connected=False, iso_count=60),
            "tray_only_sparse": _render_case("tray_only_sparse", with_connected=False, iso_count=2),
        },
        "assets": {"/ui/assets/" + name: [asset.content_type, asset.data.decode()]
                   for name, asset in ASSETS.items() if name.endswith((".js", ".css"))},
    }))
    subprocess.run([node, "-e", WEBKIT_TRAY_SCROLL_CHECK, str(fixture)], check=True, timeout=60)


WEBKIT_TRAY_SCROLL_CHECK = r"""
const {webkit} = require("playwright");
const assert = require("node:assert/strict");
const fixture = require(process.argv[1]);
(async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 900}});
    page.setDefaultTimeout(5000);
    await page.route("**/*", route => {
      const path = new URL(route.request().url()).pathname;
      const caseMatch = path.match(/^\/case\/([^/]+)$/);
      if (caseMatch) return route.fulfill({contentType: "text/html", body: fixture.cases[caseMatch[1]]});
      if (!fixture.assets[path]) return route.fulfill({json: {}});
      const [contentType, body] = fixture.assets[path];
      return route.fulfill({contentType, body});
    });

    async function assertTrayScrollsToLastCard(caseName, lastTaskId, openViaClick) {
      await page.goto("http://board.test/case/" + caseName + "?view=tasks&layout=dag");
      const tray = page.locator(".dag-tray");
      const summary = page.locator(".dag-tray-summary");
      const grid = page.locator(".dag-tray-grid");
      const lastCard = page.locator(`.dag-tray-card[data-task-id="${lastTaskId}"]`);
      await tray.waitFor();
      if (openViaClick) await summary.click();
      assert.equal(await tray.evaluate(el => el.open), true);

      const supportsDetailsContent = await page.evaluate(() => CSS.supports("selector(::details-content)"));
      const trayBox = await tray.boundingBox();
      const summaryBox = await summary.boundingBox();
      const gridBox = await grid.boundingBox();
      assert.ok(trayBox && summaryBox && gridBox);
      if (supportsDetailsContent) {
        assert.ok(gridBox.y + gridBox.height <= trayBox.y + trayBox.height + 1.5,
          `grid bottom ${gridBox.y + gridBox.height} must stay within tray bottom ${trayBox.y + trayBox.height}`);
        const metrics = await grid.evaluate(el => ({sh: el.scrollHeight, ch: el.clientHeight}));
        assert.ok(metrics.sh > metrics.ch + 50, `expected grid overflow, got ${JSON.stringify(metrics)}`);
      }

      const targetX = gridBox.x + gridBox.width / 2;
      const targetY = Math.min(trayBox.y + trayBox.height - 20, summaryBox.y + summaryBox.height + 40);
      await page.mouse.move(targetX, targetY);
      for (let i = 0; i < 10; i++) await page.mouse.wheel(0, 600);
      await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));

      const afterSummary = await summary.boundingBox();
      const afterLast = await lastCard.boundingBox();
      assert.ok(Math.abs(afterSummary.y - trayBox.y) <= 2.5,
        `summary must stay pinned at tray top: summary=${afterSummary.y} tray=${trayBox.y}`);
      assert.ok(afterLast.y >= afterSummary.y + afterSummary.height - 1,
        `last card top ${afterLast.y} must be below pinned summary ${afterSummary.y + afterSummary.height}`);
      assert.ok(afterLast.y + afterLast.height <= trayBox.y + trayBox.height + 1.5,
        `last card bottom ${afterLast.y + afterLast.height} must scroll inside tray bottom ${trayBox.y + trayBox.height}`);

      if (openViaClick) {
        await summary.click();
        assert.equal(await tray.evaluate(el => el.open), false);
        const closedBox = await tray.boundingBox();
        assert.ok(closedBox.height < 60, `closed tray must collapse cleanly, got height=${closedBox.height}`);
      }
    }

    await assertTrayScrollsToLastCard("mixed", "ISO-32", true);
    await assertTrayScrollsToLastCard("tray_only_many", "ISO-60", false);

    // Sparse tray-only mode must not stretch cards vertically to fill empty stage space
    await page.goto("http://board.test/case/tray_only_sparse?view=tasks&layout=dag");
    const firstCard = page.locator('.dag-tray-card[data-task-id="ISO-1"]');
    await firstCard.waitFor();
    const sparseBox = await firstCard.boundingBox();
    assert.ok(sparseBox.height < 160, `sparse tray card must not stretch vertically, got ${sparseBox.height}`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
