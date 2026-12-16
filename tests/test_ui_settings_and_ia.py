"""Public settings, field-level editing and board information architecture."""
import json
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.server import ControlPlaneApp
from dcp.server.proxy_access import TrustedProxyConfig
from dcp.server.ui import ASSETS, UI_JS, build_live_board_state, render_board_page, render_task_details_html
from test_ui_trust import Page

BASE = "/v1/projects/demo"
SETTINGS = BASE + "/settings"
PROJECT = "/ui/projects/demo"
SCOPES = {"tasks": (["demo"], ["tasks:read"]), "project": (["demo"], ["projects:read"]),
          "writer": (["demo"], ["projects:read", "projects:write", "operations:write"]),
          "operator": (["demo"], ["tasks:read", "tasks:write", "projects:read", "projects:write"]),
          "other": (["other"], ["tasks:read", "projects:write"]), "system": (["*"], ["projects:read"])}
SECRET = "private-value-never-public"


def call(app, method, path, actor="tasks", data=None, query=None):
    return app.dispatch(method, path, headers={"Authorization": f"Bearer test-actor-{actor}-credential",
                        "Content-Type": "application/json"}, raw_body=json.dumps(data or {}).encode(), query=query)


@pytest.fixture
def app(tmp_path, monkeypatch):
    auth = Authenticator.from_dict({"principals": [
        {"name": name, "token_env": name.upper(), "projects": projects, "scopes": scopes}
        for name, (projects, scopes) in SCOPES.items()
    ]}, environ={name.upper(): f"test-actor-{name}-credential" for name in SCOPES})
    app = ControlPlaneApp(StateDB(tmp_path / "db"), auth=auth)
    monkeypatch.setenv("TEST_BACKUP_CREDENTIAL", SECRET)
    app.projects.register(ProjectSpec.from_dict({"id": "demo", "private": {"token": SECRET},
        "verify": {"commands": [{"name": "unit", "cmd": ["echo", SECRET], "paths": ["src/**"]}]},
        "protected_paths": ["src/core"], "review": {"post_land": {"enabled": False},
            "signoff": {"human_signoff_labels": ["sign"]}},
        "git_backup": {"token_env": "TEST_BACKUP_CREDENTIAL"}, "operator_notify": {"enabled": True}}))
    yield app
    app.db.close()


def test_claimed_task_detail_is_display_only_and_editable(app):
    app.tasks.add_task("demo", TaskSpec("T-1", "One", owned_paths=("docs/a,b.md",),
                       context={"labels": ["one"], "private": SECRET, "owner_gen": 123}))
    claim = app.tasks.claim_task("demo", "T-1", owner_thread="worker", harness="codex")
    resp = call(app, "GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert resp.status == 200
    assert "claim_token" not in resp.body["task"]
    assert "claim_token" not in json.dumps(resp.body)
    assert claim.claim_token and claim.claim_token not in json.dumps(resp.body)
    assert SECRET not in json.dumps(resp.body)
    task = resp.body["task"]
    assert not {"owner_gen", "context", "owner_thread"} & task.keys()
    assert task["labels"] == ["one"] and task["owned_paths"] == ["docs/a,b.md"]
    assert task["updated_at"] == claim.updated_at
    assert task["expected_description_cas_sha256"] == resp.body["description_cas_sha256"]
    assert "预计修改" in resp.body["html"] and "排他占用" in resp.body["html"]


def test_sections_policy_preview_and_runtime_are_scoped(app):
    for actor in ("tasks", "project"):
        resp = call(app, "GET", SETTINGS, actor)
        assert resp.status == 200
        sections = resp.body["sections"]
        assert set(sections) == {"overview", "tasks", "verify", "review", "execution", "integrations", "patrol"}
        for section in sections.values():
            assert all(set(field) == {"value", "source", "observed_at"} and field["source"] for field in section.values())
        assert sections["integrations"]["git_backup"]["value"]["credential_configured"] is True
        assert SECRET not in json.dumps(resp.body) and "TEST_BACKUP_CREDENTIAL" not in json.dumps(resp.body)
        for name in sections:
            page = call(app, "GET", PROJECT, actor, query={"view": "settings", "section": name})
            assert page.status == 200 and "项目设置" in page.raw_bytes.decode()
            assert SECRET.encode() not in page.raw_bytes and b'data-operation="pause"' not in page.raw_bytes
    plan = call(app, "POST", SETTINGS + "/explain", data={"changed_files": ["src/core/job.py"], "labels": ["sign"]})
    assert plan.status == 200, plan.body
    assert [c["name"] for c in plan.body["verify"]["commands"]] == ["unit"]
    assert plan.body["signoff"]["required"] and plan.body["protected_paths"] == {"src/core": ["src/core/job.py"]}
    assert SECRET not in json.dumps(plan.body) and "cmd" not in plan.body["verify"]["commands"][0]
    assert plan.body["review"]["post_land"]["enabled"] is False
    assert call(app, "GET", SETTINGS, "other").status == 403
    assert call(app, "GET", "/v1/system/overview", "project").status == 403
    overview = call(app, "GET", "/v1/system/overview", "system")
    assert overview.status == 200 and SECRET not in json.dumps(overview.body)
    assert overview.body["storage"]["sqlite_bytes"] > 0 and overview.body["storage"]["core_snapshot"] is None
    assert overview.body["security"]["auth_enabled"] and overview.body["service"]["uptime_seconds"] >= 0
    assert "未知" in call(app, "GET", "/ui/system", "system").raw_bytes.decode()


def test_draft_preview_apply_and_stale_write(app):
    draft = {"changes": {"patrol.enabled": True, "task_display_prefixes": [{"label": "Ops", "prefix": "OPS"}]}}
    preview = call(app, "POST", SETTINGS + "/patch-preview", data=draft)
    assert preview.status == 200, preview.body
    assert tomllib.loads(preview.body["toml"]) == {"patrol": {"enabled": True}, "task_display_prefixes": draft["changes"]["task_display_prefixes"]}
    assert preview.body["diff"].startswith("--- a/project.toml")
    assert "patrol" not in app.projects.get("demo").spec.config
    assert call(app, "PATCH", BASE, "writer", draft).status == 400
    apply = {**draft, "expected_updated_at": preview.body["expected_updated_at"]}
    assert call(app, "PATCH", BASE, data=apply).status == 403
    assert call(app, "PATCH", BASE, "writer", apply).status == 200
    assert app.projects.get("demo").spec.config["verify"]["commands"][0]["cmd"][1] == SECRET
    assert call(app, "PATCH", BASE, "writer", apply).status == 409
    for key in ("verify.commands", "verify.repo_path", "protected_paths", "auth", "compound.solutions_dir", "review.signoff"):
        invalid = {"changes": {key: True}}
        assert call(app, "POST", SETTINGS + "/patch-preview", data=invalid).status == 400
        assert call(app, "PATCH", BASE, "writer", {**invalid, "expected_updated_at": app.projects.get("demo").updated_at}).status == 400
    assert call(app, "POST", SETTINGS + "/patch-preview", data={"changes": {"patrol.enabled": "yes"}}).status == 400


def test_repo_manifest_requires_reviewed_update(app, tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    # Build the fixture tree/ref with plumbing; the task worktree remains untouched.
    def git(*args, input=None):
        return subprocess.run(["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                              *args], input=input, capture_output=True, text=True, check=True).stdout.strip()
    blob = git("hash-object", "-w", "--stdin", input='[project]\nid="demo"\n')
    tree = git("mktree", input=f"100644 blob {blob}\tproject.toml\n")
    git("update-ref", "refs/heads/main", git("commit-tree", tree, "-m", "fixture"))
    spec = app.projects.get("demo").spec
    record = app.projects.update_config(replace(spec, config={**spec.config, "verify": {**spec.config["verify"], "repo_path": str(repo)}}))
    assert call(app, "GET", SETTINGS).body["can_apply_directly"] is False
    draft = {"changes": {"compound.enabled": True}}
    assert call(app, "POST", SETTINGS + "/patch-preview", data=draft).status == 200
    assert call(app, "PATCH", BASE, "writer", {**draft, "expected_updated_at": record.updated_at}).status == 409


def test_operations_and_proxy_origin(app):
    assert call(app, "POST", BASE + "/pause", data={"settings_action": True}).status == 403
    app.proxy_access = TrustedProxyConfig.from_dict({"enabled": True, "origin": "https://proxy.test", "allowed_users": ["tester"]})
    headers = {"Host": "proxy.test", "Origin": "https://proxy.test", "X-Forwarded-User": "tester", "Content-Type": "application/json"}
    def post(path, body):
        return app.dispatch("POST", path, headers=headers, client_host="127.0.0.1", raw_body=json.dumps(body).encode())
    assert post(BASE + "/pause", {"settings_action": True}).body == {"state": "paused"}
    assert post(BASE + "/resume", {"settings_action": True}).body == {"state": "active"}
    notify = {"project_id": "demo", "settings_action": True}
    assert post("/v1/operator-notifications/test", {**notify, "dry_run": True}).body["dry_run"]
    assert post("/v1/operator-notifications/test", notify).body["queued"]
    assert post(BASE + "/patrol/run", {}).status == 409
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "patrol": {"enabled": True}}))
    assert post(BASE + "/patrol/run", {}).status == 200
    headers["Origin"] = "https://other.test"
    assert post(BASE + "/pause", {"settings_action": True}).status == 403


def test_board_navigation_actions_and_badge_units():
    proj = {"project_id": "demo", "default_branch": "trunk", "config": {"verify": {"commands": [{"name": "unit"}]}}}
    task = {"task_id": "A", "title": "Example", "state": "ready", "context": {"goal_alignment": {"track": "goal"}}}
    params = dict(active_project=proj, tasks=[task], progress={"active_leases": [{"path_prefix": "src", "task_id": "B", "owner_thread": "worker"}]},
                  ready_next_ids=set(), operations=[])
    board = Page(render_board_page(projects=[proj], health={}, **params))
    nav = board.root.find(".//nav[@class='sb-nav']")
    assert nav.find("./button[@data-nav-view='infra']/span[last()]").text == "0"
    assert nav.find("./button[@data-nav-view='compound']") is None and nav.find("./button[@data-nav-view='review']") is None
    assert "trunk" in "".join(board.by_id("project-empty").itertext())
    for name in ("new-task", "edit-task", "cancel-task", "worker-prompt", "complete-task", "requeue-task"):
        assert board.by_id(board.by_id("dlg-" + name).get("aria-labelledby")) is not None
    for name in ("form-new-task", "form-edit-task"):
        assert board.by_id(name).find(".//details//textarea[@name='owned_paths']") is not None
    assert build_live_board_state(**params)["counts"]["goal_open_cnt"] == 1
    task["state"] = "cancelled"
    assert build_live_board_state(**params)["counts"]["goal_open_cnt"] == 0
    task["state"] = "ready"
    detail = render_task_details_html({**task, "acceptance": ["End condition"]}, active_pid="demo", task_state_map={})
    assert detail.index("认领任务") < detail.index("End condition")
    assert "高级操作" in detail and "取消任务" in detail
    assert "settings.js" in ASSETS and ASSETS["settings.js"].data.decode() in UI_JS


def test_browser_paths_drafts_and_goal_badge():
    script = Path(__file__).with_name("ui_trust_actions.cjs")
    subprocess.run(["node", str(script), "--settings-regressions"], input=UI_JS, text=True, check=True)


def test_mobile_sheet_refresh_and_force_rework_confirmation():
    script = Path(__file__).with_name("ui_settings_actions.cjs")
    subprocess.run(["node", str(script)], input=UI_JS, text=True, check=True)

def test_manual_acceptance_same_count_in_both_project_switchers():
    project = {"project_id": "demo"}
    tasks = [{"task_id": "manual", "title": "Check equipment", "state": "awaiting_acceptance"}]
    status = {"trigger": {"manual_task_ids": ["manual"], "task_ids": []}}
    params = dict(active_project=project, tasks=tasks, progress={"total": 1}, ready_next_ids=set(),
                  operations=[], acceptance_status=status)
    page = Page(render_board_page(projects=[project, {"project_id": "other"}], health={}, **params))
    assert page.by_id("sidebar-inbox-count").text == "1"
    badges = page.root.findall(".//*[@data-project-count='1']")
    assert len(badges) == 2 and all(b.text == "1 待办" for b in badges)
    assert build_live_board_state(**params)["counts"]["inbox"] == 1


def test_protected_manifest_edit_from_browser_fails_before_full_replace(app):
    spec = app.projects.get("demo").spec.to_dict()
    spec["config"]["verify"]["commands"] = [{"name": "changed", "cmd": ["true"]}]
    # Explicit browser settings submission or proxy browser session MUST go through _apply_settings (400)
    denied_explicit = call(app, "PATCH", BASE, "writer", {**spec, "settings_action": True})
    assert denied_explicit.status == 400
    assert app.projects.get("demo").spec.config["verify"]["commands"][0]["name"] == "unit"
    app.proxy_access = TrustedProxyConfig.from_dict({"enabled": True, "origin": "https://example.test", "allowed_users": ["tester"]})
    denied_proxy = app.dispatch("PATCH", BASE, headers={"Host": "example.test", "Origin": "https://example.test",
        "X-Forwarded-User": "tester", "Content-Type": "application/json"},
        client_host="127.0.0.1", raw_body=json.dumps(spec).encode())
    assert denied_proxy.status == 400
    assert app.projects.get("demo").spec.config["verify"]["commands"][0]["name"] == "unit"
    assert call(app, "POST", SETTINGS + "/patch-preview", "project", {"changes": {"compound.enabled": True}}).status == 403


def test_browser_mutation_endpoints_never_leak_claim_token_or_internal_context(app):
    from dcp.core.tasks import TaskSpec

    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="SEC-1",
            title="Sensitive claimed task",
            owned_paths=("src/a.py",),
            context={"private": "TOPSECRET_VALUE", "labels": ["domain:core"]},
        ),
    )
    claimed = app.tasks.claim_task("demo", "SEC-1", owner_thread="worker-1", harness="codex")
    token = claimed.claim_token
    assert token

    patch_resp = call(app, "PATCH", "/ui/api/projects/demo/tasks/SEC-1", "operator", {"title": "Updated title"})
    assert patch_resp.status == 200
    patch_raw = json.dumps(patch_resp.body)
    assert "claim_token" not in patch_resp.body["task"]
    assert token not in patch_raw
    assert "TOPSECRET_VALUE" not in patch_raw

    spec = app.projects.get("demo").spec.to_dict()
    spec["config"]["review"]["pre_land"] = {"enabled": True, "mode": "gated"}
    app.projects.update_config(ProjectSpec.from_dict(spec))

    waive_resp = call(
        app,
        "POST",
        "/ui/api/projects/demo/tasks/SEC-1/decision",
        "operator",
        {"action": "waive_pre_land", "note": "docs-only", "expected_commit_sha": "a" * 40},
    )
    assert waive_resp.status == 200
    waive_raw = json.dumps(waive_resp.body)
    assert "claim_token" not in waive_resp.body["task"]
    assert token not in waive_raw
    assert "TOPSECRET_VALUE" not in waive_raw

    head_sys = call(app, "HEAD", "/ui/system", "system")
    assert head_sys.status == 200

    app.schedules.upsert(project_id="demo", schedule_id="nightly", kind="patrol", interval_seconds=3600)
    exec_page = call(app, "GET", "/ui/projects/demo", "tasks", query={"view": "settings", "section": "execution"})
    assert exec_page.status == 200
    assert "看板阻塞巡检" in exec_page.raw_bytes.decode("utf-8")


def test_settings_language_inheritance_pure_delete_and_css_bundle(app, tmp_path):
    # 1. Default project language ('en') with empty summary_language_override shows inheritance (NOT "未知")
    patrol_html = call(app, "GET", PROJECT, "writer", query={"view": "settings", "section": "patrol"}).raw_bytes.decode("utf-8")
    assert "继承项目语言（当前为 en）" in patrol_html
    assert "<dt>知识沉淀专属语言覆盖</dt><dd>未知</dd>" not in patrol_html
    assert 'class="text-input settings-lang-input"' in patrol_html
    assert 'id="compound-lang-help"' in patrol_html
    assert 'data-error-for="summary_language" role="alert" hidden' in patrol_html
    assert 'data-error-for="compound.summary_language" role="alert" hidden' in patrol_html
    assert 'id="draft-remove-notice"' in patrol_html
    assert 'id="copy-diff"' in patrol_html
    assert 'style="' not in patrol_html and "onclick=" not in patrol_html

    # 2. Setting project summary_language='zh-CN' updates inherited display & enables patrol status container
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={
        **spec.config,
        "summary_language": "zh-CN",
        "patrol": {"enabled": True},
    }))
    patrol_zh = call(app, "GET", PROJECT, "writer", query={"view": "settings", "section": "patrol"}).raw_bytes.decode("utf-8")
    assert "继承项目语言（当前为 zh-CN）" in patrol_zh
    assert 'id="patrol-run-status" class="patrol-run-status" role="status" aria-live="polite" hidden' in patrol_zh

    # 3. Repo-managed pure-delete preview returns empty toml, non-empty diff, and removed_keys
    repo = tmp_path / "repo-lang"
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    def git(*args, input=None):
        return subprocess.run(
            ["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            input=input, capture_output=True, text=True, check=True,
        ).stdout.strip()
    blob = git("hash-object", "-w", "--stdin", input='[project]\nid="demo"\n')
    tree = git("mktree", input=f"100644 blob {blob}\tproject.toml\n")
    git("update-ref", "refs/heads/main", git("commit-tree", tree, "-m", "fixture"))
    spec2 = app.projects.get("demo").spec
    app.projects.update_config(replace(spec2, config={
        **spec2.config,
        "verify": {**spec2.config["verify"], "repo_path": str(repo)},
        "compound": {"enabled": True, "summary_language": "ja"},
    }))
    clear_prev = call(app, "POST", SETTINGS + "/patch-preview", "writer", {"changes": {"compound.summary_language": ""}})
    assert clear_prev.status == 200, clear_prev.body
    assert clear_prev.body["toml"] == ""
    assert '-compound.summary_language = "ja"' in clear_prev.body["diff"]
    assert clear_prev.body["removed_keys"] == ["compound.summary_language"]

    # 4. Bundled settings.css includes settings_ux_polish.css rules
    settings_css = ASSETS["settings.css"].data.decode("utf-8")
    for token in (".settings-lang-input", "width: 100%", ".field-error", ".patrol-run-status", ".settings-remove-notice"):
        assert token in settings_css


def test_settings_js_pure_delete_inline_validation_and_patrol_inplace_findings():
    settings_js = ASSETS["settings.js"].data.decode("utf-8")
    harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const flush = () => new Promise(resolve => setImmediate(resolve));

class El extends EventTarget {
  constructor(tag, id = "", opts = {}) {
    super();
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.name = opts.name || "";
    this.type = opts.type || "";
    this.value = opts.value || "";
    this.defaultValue = opts.defaultValue ?? this.value;
    this.className = opts.className || "";
    this.dataset = { ...(opts.dataset || {}) };
    this.attrs = { ...(opts.attrs || {}) };
    this.hidden = Boolean(opts.hidden);
    this.disabled = false;
    this.children = [];
    this._text = "";
    this.classes = new Set(this.className.split(/\s+/).filter(Boolean));
    this.classList = {
      add: (...ns) => ns.forEach(n => this.classes.add(n)),
      remove: (...ns) => ns.forEach(n => this.classes.delete(n)),
      contains: n => this.classes.has(n),
      toggle: (n, on) => (on ? this.classes.add(n) : this.classes.delete(n)),
    };
  }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._text; }
  set textContent(v) { this.children = []; this._text = String(v ?? ""); }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = "";
    for (const n of nodes) {
      if (typeof n === "string") {
        const t = new El("span"); t._text = n; this.children.push(t);
      } else if (n) {
        this.children.push(n);
      }
    }
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || ""; }
  removeAttribute(k) { delete this.attrs[k]; }
  focus() { this.focused = true; }
  querySelectorAll(sel) {
    if (sel === "[data-error-for]") return this._errors || [];
    if (sel === "[aria-invalid='true']") return (this.elements || []).filter(e => e.attrs["aria-invalid"] === "true");
    return [];
  }
  querySelector(sel) {
    if (sel === "button") return this._submitBtn || null;
    const mErr = sel.match(/^\[data-error-for="(.+)"\]$/);
    if (mErr) return (this._errors || []).find(e => e.dataset.errorFor === mErr[1]) || null;
    const mName = sel.match(/^\[name="(.+)"\]$/);
    if (mName) return (this.elements || []).find(e => e.name === mName[1]) || null;
    return null;
  }
}

(async () => {
  const ids = new Map();
  const reg = (tag, id, opts) => { const e = new El(tag, id, opts); ids.set(id, e); return e; };
  const statusEl = reg("p", "settings-status");
  const patrolBtn = new El("button", "btn-patrol", { dataset: { operation: "run" } });
  const patrolStatus = reg("div", "patrol-run-status", { hidden: true, attrs: { role: "status" } });

  const draft = reg("form", "settings-draft");
  const submitBtn = new El("button", "btn-preview");
  const projLang = new El("input", "settings-summary-lang", { name: "summary_language", value: "zh-CN", defaultValue: "zh-CN" });
  const compLang = new El("input", "settings-compound-lang", { name: "compound.summary_language", value: "ja", defaultValue: "ja" });
  const errProj = new El("span", "error-summary-language", { hidden: true, dataset: { errorFor: "summary_language" }, attrs: { role: "alert" } });
  const errComp = new El("span", "error-compound-summary-language", { hidden: true, dataset: { errorFor: "compound.summary_language" }, attrs: { role: "alert" } });
  draft.elements = [projLang, compLang];
  draft._errors = [errProj, errComp];
  draft._submitBtn = submitBtn;

  const resultBox = reg("div", "draft-result", { hidden: true });
  const removeNotice = reg("div", "draft-remove-notice", { hidden: true });
  const tomlWrap = reg("label", "draft-toml-wrap");
  const draftToml = reg("textarea", "draft-toml");
  const draftDiff = reg("pre", "draft-diff");
  const copyToml = reg("button", "copy-toml");
  const copyDiff = reg("button", "copy-diff", { hidden: true });

  const doc = Object.assign(new EventTarget(), {
    documentElement: new El("html"),
    body: new El("body", "", { dataset: { settingsProject: "demo", version: "42" } }),
    getElementById: id => ids.get(id) || null,
    querySelectorAll: sel => sel === "[data-operation]" ? [patrolBtn] : [],
    createElement: tag => new El(tag),
    createTextNode: text => { const t = new El("#text"); t._text = String(text); return t; },
  });

  const copied = [];
  const calls = [];
  let reloads = 0;
  let patrolPayload = {
    scanned_at: 1735689600,
    findings: [
      { finding_id: "f1", severity: "high", kind: "stuck" },
      { finding_id: "f2", severity: "medium", kind: "contention" },
    ],
  };
  let previewMode = "pure-delete";

  vm.runInNewContext(SETTINGS_JS, {
    document: doc,
    window: { location: { reload: () => { reloads++; } }, matchMedia: null },
    localStorage: { getItem: () => null, setItem() {} },
    navigator: { clipboard: { writeText: async text => { copied.push(text); } } },
    Event, console, encodeURIComponent,
    fetch: async (url, opts) => {
      const body = opts.body ? JSON.parse(opts.body) : null;
      calls.push({ url, method: opts.method, body });
      if (url.endsWith("/patrol/run")) {
        return { ok: true, status: 200, json: async () => patrolPayload };
      }
      if (url.endsWith("/settings/patch-preview")) {
        if (previewMode === "server-lang-error") {
          return {
            ok: false,
            status: 400,
            json: async () => ({ message: "config.compound.summary_language must be a valid BCP-47 language tag (e.g. en, zh-CN)" }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            toml: "",
            diff: '--- a/project.toml\n+++ b/project.toml\n@@ -1 +0,0 @@\n-compound.summary_language = "ja"\n',
            removed_keys: ["compound.summary_language"],
            expected_updated_at: 42,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });

  // 1. Inline client-side language validation error adjacent to offending field
  projLang.value = "not valid lang!";
  draft.dispatchEvent(new Event("submit"));
  await flush();
  assert.equal(calls.length, 0, "invalid BCP-47 should fail inline before fetch");
  assert.equal(errProj.hidden, false);
  assert.ok(errProj.textContent.includes("BCP-47"));
  assert.equal(projLang.attrs["aria-invalid"], "true");
  assert.equal(errComp.hidden, true);

  // Typing clears the inline error
  projLang.value = "zh-CN";
  draft.dispatchEvent(new Event("input"));
  assert.equal(errProj.hidden, true);
  assert.equal(projLang.attrs["aria-invalid"], undefined);

  // 2. Server-side validation error maps to adjacent field error element
  previewMode = "server-lang-error";
  compLang.value = "xx-YY";
  draft.dispatchEvent(new Event("submit"));
  await flush();
  assert.equal(errComp.hidden, false);
  assert.ok(errComp.textContent.includes("BCP-47"));
  assert.equal(compLang.attrs["aria-invalid"], "true");

  // 3. Pure-delete preview on repo-managed project hides empty TOML, lists removed key, and copies non-empty diff
  previewMode = "pure-delete";
  compLang.value = "";
  draft.dispatchEvent(new Event("input"));
  draft.dispatchEvent(new Event("submit"));
  await flush();
  assert.equal(resultBox.hidden, false);
  assert.equal(removeNotice.hidden, false);
  assert.ok(removeNotice.textContent.includes("compound.summary_language"));
  assert.equal(tomlWrap.hidden, true);
  assert.equal(copyToml.hidden, true);
  assert.equal(copyDiff.hidden, false);
  copyDiff.dispatchEvent(new Event("click"));
  await flush();
  assert.equal(copied.length, 1);
  assert.ok(copied[0].includes('-compound.summary_language = "ja"'));
  assert.equal(statusEl.textContent, "已复制配置差异");

  // Guard: clicking copyToml while TOML is empty never claims success
  copyToml.dispatchEvent(new Event("click"));
  await flush();
  assert.equal(copied.length, 1);
  assert.ok(statusEl.textContent.includes("没有可复制"));

  // 4. Patrol run updates #patrol-run-status in-place with findings + link WITHOUT reloading or wiping unsaved drafts
  projLang.value = "fr";
  patrolBtn.dispatchEvent(new Event("click"));
  await flush();
  assert.equal(reloads, 0);
  assert.equal(projLang.value, "fr", "patrol run must never wipe unsaved settings drafts");
  assert.equal(patrolStatus.hidden, false);
  assert.equal(patrolStatus.classList.contains("is-warn"), true);
  assert.ok(patrolStatus.textContent.includes("2025-01-01 00:00:00 UTC"));
  assert.ok(patrolStatus.textContent.includes("2 项异常"));
  assert.ok(patrolStatus.textContent.includes("高严重度 1 项"));
  const link = patrolStatus.children.find(c => c.tagName === "A");
  assert.ok(link);
  assert.equal(link.href, "/ui/projects/demo?view=inbox#board-health");

  // 5. Patrol run with 0 findings shows clean status without link
  patrolPayload = { scanned_at: 1735689660, findings: [] };
  patrolBtn.dispatchEvent(new Event("click"));
  await flush();
  assert.equal(reloads, 0);
  assert.equal(projLang.value, "fr");
  assert.equal(patrolStatus.classList.contains("is-clean"), true);
  assert.ok(patrolStatus.textContent.includes("2025-01-01 00:01:00 UTC"));
  assert.ok(patrolStatus.textContent.includes("0 项发现"));
  assert.equal(patrolStatus.children.find(c => c.tagName === "A"), undefined);

  console.log("SETTINGS_UX_JS_OK");
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    proc = subprocess.run(
        ["node", "-"],
        input=f"const SETTINGS_JS = {json.dumps(settings_js)};\n" + harness,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "SETTINGS_UX_JS_OK" in proc.stdout


def test_patrol_settings_hides_legacy_distill_knobs_in_lean_mode_and_groups_checkboxes(app):
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={
        **spec.config,
        "compound": {
            "enabled": True, "collect": False, "distill": False,
            "auto_create_governance_tasks": False, "holdout_pct": 0,
            "inject_author": True, "inject_review": True,
        },
    }))
    api = call(app, "GET", SETTINGS, "writer").body["sections"]["patrol"]["compound"]["value"]
    assert set(api) == {
        "enabled", "inject_author", "inject_review", "solutions_dir",
        "card_review_days", "collect", "distill", "summary_language", "summary_language_override",
    }
    html = call(app, "GET", PROJECT, "writer", query={"view": "settings", "section": "patrol"}).raw_bytes.decode("utf-8")
    assert "作者注入（目录与返工自沉淀）" in html
    assert "复审注入（审查目录）" in html
    assert "旧版后台采集与蒸馏开关" in html
    assert "触发快速复盘所需的独立返工案例组数" not in html
    assert "对照组占比" not in html
    assert 'name="compound.inject_author" checked' in html
    assert 'name="compound.inject_review" checked' in html
    assert 'name="compound.collect"' in html and 'name="compound.distill"' in html
    assert 'style="' not in html and "onclick=" not in html

    # Enabling legacy collect/distill surfaces full cadence settings and opens the legacy disclosure.
    app.projects.update_config(replace(spec, config={
        **spec.config,
        "compound": {"enabled": True, "collect": True, "distill": True, "inject_author": True},
    }))
    legacy_api = call(app, "GET", SETTINGS, "writer").body["sections"]["patrol"]["compound"]["value"]
    assert "fast_min_independent_families" in legacy_api and "holdout_pct" in legacy_api
    legacy_html = call(app, "GET", PROJECT, "writer", query={"view": "settings", "section": "patrol"}).raw_bytes.decode("utf-8")
    assert '<details class="settings-advanced" open>' in legacy_html
    assert "提案最少跨任务证据数" in legacy_html

