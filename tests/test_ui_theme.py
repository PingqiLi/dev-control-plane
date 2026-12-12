"""The saved theme must be applied without waiting for the deferred UI bundle."""

import json
import subprocess

from dcp.server.ui import render_board_page, render_error_page
from dcp.server.ui.settings import SYSTEM, render_settings, render_system
from dcp.server.ui.static import ASSETS, asset_url


def test_all_pages_load_blocking_theme_script_before_stylesheets():
    project = {"project_id": "demo", "provider": "local", "config": {}}
    board = dict(tasks=[], progress=None, ready_next_ids=set(), operations=[], health={"status": "ok"})
    settings = {
        "project_id": "demo",
        "expected_updated_at": 1,
        "sections": {"overview": {"state": {"value": "active", "source": "default", "observed_at": 1}}},
    }
    pages = [
        render_board_page(projects=[project], active_project=project, **board),
        render_board_page(projects=[], active_project=None, **board),
        render_settings(settings, "overview", {"manage": False, "preview": False}),
        render_system({key: {} for key in SYSTEM}),
        render_error_page(status=404, title="Missing", message="Missing"),
    ]
    script = f'<script src="{asset_url("theme.js")}"></script>'
    for page in pages:
        head = page.split("</head>", 1)[0]
        assert page.count(script) == 1
        assert head.index(script) < head.index('<link rel="stylesheet"')


def test_theme_before_body_and_after_deferred_controls_load():
    # Run the actual served scripts in two phases. The early script has no body or controls.
    scripts = [ASSETS[name].data.decode() for name in ("theme.js", "settings.js")]
    subprocess.run(["node", "-e", """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const [early, deferred] = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
for (const saved of ["light", "dark", "system", "invalid", null, "denied"]) {
  for (const dark of [true, false]) {
    const dataset = {};
    const document = {documentElement: {dataset}};
    const media = {matches: dark, addEventListener(_, fn) { this.change = fn; }};
    const localStorage = {
      getItem(key) {
        if (saved === "denied") throw Error("storage disabled");
        return key === "dcp_ui_theme" ? saved : null;
      },
      setItem(key, value) {
        if (saved === "denied") throw Error("storage disabled");
        this[key] = value;
      },
    };
    const context = vm.createContext({document, localStorage, window: {matchMedia: () => media}});
    vm.runInContext(early, context);
    const expected = ["light", "dark"].includes(saved) ? saved : "system";
    assert.equal(dataset.theme, expected);
    assert.equal(dataset.systemScheme, dark ? "dark" : "light");
    const button = {dataset: {}, setAttribute() {}, addEventListener(_, fn) { this.click = fn; }};
    document.body = {dataset: {}};
    document.getElementById = () => null;
    document.querySelectorAll = selector => selector === ".js-toggle-theme" ? [button] : [];
    vm.runInContext(deferred, context);
    assert.equal(button.dataset.themeMode, expected);
    media.matches = !dark;
    media.change();
    assert.equal(dataset.systemScheme, dark ? "light" : "dark");
    assert.equal(dataset.theme, expected);
    button.click();
    const next = {system: "light", light: "dark", dark: "system"}[expected];
    assert.equal(dataset.theme, next);
    if (saved !== "denied") assert.equal(localStorage.dcp_ui_theme, next);
  }
}
"""], text=True, input=json.dumps(scripts), check=True)
