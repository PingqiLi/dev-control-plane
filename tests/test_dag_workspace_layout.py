"""Milestone routing and available graph space at desktop widths."""
import json
import shutil
import subprocess

import pytest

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
