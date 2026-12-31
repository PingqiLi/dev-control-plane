"""TaskBoard opens only supported local sessions, independent of display truncation."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp
from dcp.server.ui import ASSETS
from dcp.server.ui.common import _render_escalation_source_html
from dcp.server.ui.details import render_task_details_html

ROOT = Path(__file__).resolve().parents[1]
CODEX = "018ed598-7b32-72ab-9e50-a39cf6c9cd85"
AGY = "6faec7ea-1110-4bb7-8f21-c0c95067138e"


def _board(tmp_path, codex=CODEX, agy=AGY):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    try:
        app.projects.register(ProjectSpec.from_dict({"project": {"id": "demo"}}))
        tasks = app.tasks
        tasks.add_task("demo", TaskSpec("UI-1", "执行中的任务", priority=10))
        tasks.claim_task("demo", "UI-1", owner_thread=codex, harness="codex")
        tasks.add_task("demo", TaskSpec("UI-2", "下游任务", depends_on=("UI-1",)))
        tasks.add_task("demo", TaskSpec("UI-3", "独立任务", priority=20))
        tasks.claim_task("demo", "UI-3", owner_thread=agy, harness="antigravity")
        tasks.add_task("demo", TaskSpec("UI-4", "待决策任务", priority=30))
        tasks.escalate_task(
            "demo", "UI-4", reason="需要选择", actor="worker",
            escalation_meta={"source_kind": "session", "session_id": codex, "harness": "codex"},
        )
        api = "/ui/api/projects/demo"
        return {
            "html": app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode(),
            "live": app.dispatch("GET", f"{api}/live-state").body,
            "detail": app.dispatch("GET", f"{api}/tasks/UI-3/detail").body,
            "assets": {"/ui/assets/" + name: [asset.content_type, asset.data.decode()]
                       for name, asset in ASSETS.items() if name.endswith((".js", ".css"))},
        }
    finally:
        app.db.close()


def test_markers_follow_source_and_owner_not_labels(tmp_path):
    fixture = _board(tmp_path)
    html = fixture["html"]
    assert f'data-session-harness="Codex" data-session-id="{CODEX}"' in html
    assert f'data-session-harness="Antigravity" data-session-id="{AGY}"' in fixture["detail"]["html"]
    active = next(ds for ds in fixture["live"]["tasks"] if ds["taskId"] == "UI-1")
    assert (active["owner"], active["activeHarness"]) == (CODEX, "Codex")
    source = {"source_kind": "session", "harness": "codex", "session_id": CODEX}
    task = {"task_id": "UI-5", "title": "历史决定", "state": "done", "owner_thread": AGY,
            "context": {"last_owner_harness": "antigravity", "human_decisions": [{"escalation_source": source}]}}
    detail = render_task_details_html(task, active_pid="demo", task_state_map={"UI-5": "done"})
    assert f'data-session-id="{CODEX}"' in detail
    assert f'data-session-id="{AGY}"' in detail and "上次执行者" in detail and "当前执行者" not in detail
    for kind in ("ui", "api", "acceptance"):
        markup = _render_escalation_source_html({"escalation_meta": dict(source, source_kind=kind)})
        assert "data-session-id" not in markup
    bad_source = dict(source, session_id='a" onclick="bad', session_label="<script>")
    bad = _render_escalation_source_html({"escalation_meta": bad_source})
    assert "onclick=" in bad and '" onclick=' not in bad and "<script>" not in bad


def test_link_targets_reject_untrusted_input_and_other_platforms():
    node = shutil.which("node")
    if not node:
        pytest.skip("requires Node")
    subprocess.run([node, "-e", r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(process.argv[1], "utf8");
const [codex, agy] = process.argv.slice(2);
function links(platform, maxTouchPoints = 0) {
  const context = { navigator: {platform, maxTouchPoints},
    document: {createElement: () => ({setAttribute(key, val) { this[key] = val; }})} };
  vm.runInNewContext(source, context);
  return context.DcpSessionLinks.create;
}
const create = links("MacIntel");
assert.equal(create("Codex", codex.toUpperCase()).href, "codex://threads/" + codex);
assert.equal(create("antigravity", agy).href, "dcp-session://antigravity/" + agy);
for (const bad of [undefined, "", "../" + codex, codex + "?prompt=x", codex + "#x",
    codex + "\n", codex.slice(0, 20), "javascript:alert(1)", codex.replace("-", "/")])
  assert.equal(create("Codex", bad), null);
for (const other of ["", "unknown", "Codex · " + codex, "__proto__", "constructor", "HTTP"])
  assert.equal(create(other, codex), null);
for (const device of [links("Linux x86_64"), links("MacIntel", 5), links("iPhone")])
  assert.equal(device("Codex", codex), null);
""", str(ROOT / "src/dcp/server/ui/assets/session_links.js"), CODEX, AGY], check=True)


def test_click_and_refresh_across_task_views(tmp_path):
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node Playwright with WebKit")
    fixture = tmp_path / "sessions.json"
    fixture.write_text(json.dumps(_board(tmp_path)))
    subprocess.run([node, "-e", WEBKIT_CHECK, str(fixture), CODEX, AGY], check=True, timeout=60)


WEBKIT_CHECK = r"""
const {webkit} = require("playwright");
const assert = require("node:assert/strict");
const data = require(process.argv[1]);
const codex = "codex://threads/" + process.argv[2], agy = "dcp-session://antigravity/" + process.argv[3];
(async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 900}});
    page.setDefaultTimeout(4500);
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.addInitScript(() => {
      Object.defineProperty(navigator, "platform", {value: "MacIntel"});
      Object.defineProperty(navigator, "userAgentData", {value: undefined});
      window.opened = [];
      document.addEventListener("click", ev => {
        const link = ev.target.closest("a.session-link");
        if (link) { window.opened.push(link.getAttribute("href")); ev.preventDefault(); }
      }, true);
    });
    await page.route("**/*", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/") return route.fulfill({contentType:"text/html", body:data.html});
      if (path.endsWith("/detail")) return route.fulfill({json:data.detail});
      if (path.endsWith("/live-state")) return route.fulfill({json:data.live});
      if (!data.assets[path]) return route.fulfill({json:{}});
      const [contentType, body] = data.assets[path];
      return route.fulfill({contentType, body});
    });
    const link = sel => page.locator(sel + " a.session-link").first();
    async function activate(el, href, keyboard = false) {
      const before = await page.getAttribute("body", "data-inspector-open");
      assert.equal(await el.getAttribute("href"), href);
      await page.evaluate(() => { window.opened = []; });
      if (keyboard) await el.press("Enter");
      else await el.click();
      assert.deepEqual(await page.evaluate(() => window.opened), [href]);
      assert.equal(await page.getAttribute("body", "data-inspector-open"), before);
    }
    const open = layout => page.goto("http://board.test/?view=tasks&layout=" + layout);
    await open("list");
    await activate(link(".row-assignee"), codex);
    await activate(link(".chip-source"), codex);
    await page.locator('.task-card[data-task-id="UI-3"] .task-title').click();
    await activate(link("#inspector-pane .detail-prop-row"), agy);
    await page.goto("http://board.test/?view=inbox");
    await activate(link(".attention-item .attention-source"), codex);
    await open("board");
    await activate(link('.kanban-card[data-task-id="UI-1"]'), codex, true);
    await open("dag");
    const foot = link('[data-dag-node-id="UI-1"]');
    await activate(foot, codex);
    await activate(foot, codex, true);
    const tray = link('.dag-tray-card[data-task-id="UI-3"]');
    if (!(await tray.isVisible())) await page.locator(".dag-tray-summary").click();
    await activate(tray, agy);
    const ds = data.live.tasks.find(t => t.taskId === "UI-1");
    Object.assign(ds, {owner:process.argv[3], activeHarness:"Antigravity", assignee:"Antigravity · " + process.argv[3]});
    await page.evaluate(live => window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot(live), data.live);
    await activate(foot, agy);
    await page.locator('[data-dag-node-id="UI-1"] .dag-node-bg').first().click();
    assert.equal(await page.getAttribute("body", "data-inspector-open"), "1");
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift")
def test_mac_opener_matches_only_exact_local_links(tmp_path):
    main = tmp_path / "main.swift"
    main.write_text(r'''
import Foundation
let id = "6faec7ea-1110-4bb7-8f21-c0c95067138e"
let url = "dcp-session://antigravity/" + id
precondition(conversationID(url) == id)
for other in [url + "/more", url + "?prompt=x", url + "#x", "file:///tmp/" + id,
              "dcp-session://codex/" + id, "dcp-session://antigravity/user"] {
    precondition(conversationID(other) == nil)
}
let doc = URL(string: "http://127.0.0.1:1234/")!
let base = "http://127.0.0.1:1234/c/" + id
precondition(matchesConversation(URL(string: base)!, in: doc, id: id))
for other in [base + "#x", base + "?x", base + "/more", "http://127.0.0.1:88/c/" + id,
              "http://example.org/c/" + id, "http://127.0.0.1:1234/c/other"] {
    precondition(!matchesConversation(URL(string: other)!, in: doc, id: id))
}
''')
    out = tmp_path / "check"
    subprocess.run(["swiftc", "-D", "TESTING", str(ROOT / "scripts/macos/SessionOpener.swift"),
                    str(main), "-o", str(out)], check=True, timeout=60)
    subprocess.run([out], check=True)
