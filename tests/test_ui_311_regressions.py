"""Regression tests for UI-311 fixes across guide, prompts, doctor, Web UI, compound, and CLI."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from dcp.cli import compound
from dcp.cli.main import _build_local_app, build_parser, main as cli_main
from dcp.cli.serve_config import WEBHOOK_SECRETS_ENV, load_webhook_secrets
from dcp.cli.workspace_guard import install_hooks, register_local_mirror
from dcp.core import ProjectSpec, StateDB, ValidationError
from dcp.harnesses.headless import HeadlessRunner
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_JS
from dcp.server.ui.prompt_templates import build_goal_prompt, render_worker_prompt_modal
from test_docs_as_caller import argv, examples


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_local_repo(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "canonical.git"
    primary = tmp_path / "primary"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(primary)], check=True, capture_output=True)
    _git(primary, "config", "user.name", "DCP Tester")
    _git(primary, "config", "user.email", "tester@example.org")
    (primary / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(primary, "add", "README.md")
    _git(primary, "commit", "-m", "init")
    _git(primary, "push", "-u", "origin", "main")
    _git(primary, "remote", "add", "dcp-local", str(bare))
    _git(bare, "config", "--local", "dcp.source", str(primary))
    return bare, primary


# ---------------------------------------------------------------------------
# 1. [CTX-H5] guide_builder.py: block --claim-token & harness-neutral claim
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["local", "github"])
def test_guide_block_has_claim_token_and_claim_is_harness_neutral(tmp_path: Path, provider: str) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / f"{provider}.db"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider=provider,
            host="localhost",
            repository_id="local:demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    parser = build_parser()
    full = app.dispatch("GET", "/v1/projects/demo/guide").body
    compact = app.dispatch("GET", "/v1/projects/demo/guide", query={"compact": "true"}).body

    assert "--claim-token <TOKEN>" in full["commands"]["block"]
    assert full["commands"]["block"] in full["markdown"]
    parsed_block = parser.parse_args(argv(full["commands"]["block"]))
    assert parsed_block.claim_token == "claim-token"

    for guide in (full, compact):
        claim_cmd = guide["commands"]["claim"]
        assert "--harness <HARNESS>" in claim_cmd
        assert "--harness codex" not in claim_cmd
        parsed_claim = parser.parse_args(argv(claim_cmd, HARNESS="claude-code"))
        assert parsed_claim.harness == "claude-code"


# ---------------------------------------------------------------------------
# 2. [CTX-H6] prompt_templates.py: build_goal_prompt github_pr vs local_main
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scope_kw",
    [
        {"milestone_id": "rel-1", "goal_name": "Release 1", "anchor_task_ids": ("REL-1",)},
        {"anchor_task_ids": ("REL-1",), "include_labels": ("scope:v1",)},
        {"anchor_task_ids": ("REL-1",)},
        {"include_labels": ("scope:v1",)},
    ],
)
def test_goal_prompt_branches_delivery_instructions_for_github_pr_and_local_main(scope_kw: dict) -> None:
    parser = build_parser()
    gh_prompt = build_goal_prompt("gh-demo", delivery_mode="github_pr", **scope_kw)
    assert "refs/staging" not in gh_prompt
    assert "PR 分支" in gh_prompt
    assert (
        "dcp land --project gh-demo --pr <PR_NUMBER> --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>"
        in gh_prompt
    )

    local_prompt = build_goal_prompt("local-demo", delivery_mode="local_main", **scope_kw)
    assert "git push <remote> HEAD:refs/staging/<TASK_ID>" in local_prompt
    assert "dcp land --project local-demo --task <TASK_ID> --commit HEAD --wait --claim-token <CLAIM_TOKEN>" in local_prompt
    assert "--pr <PR_NUMBER>" not in local_prompt

    for text in (gh_prompt, local_prompt):
        for cmd in examples(text):
            if cmd == "dcp res":
                continue
            parser.parse_args(argv(cmd, CLAIM_TOKEN="ct-xyz"))

    modal_html = render_worker_prompt_modal(
        active_pid="gh-demo",
        goal_prompt_targets=[
            {
                "id": "milestone:rel-1",
                "milestone_id": "rel-1",
                "kind": "milestone",
                "name": "Release 1",
                "anchor_task_ids": ["REL-1"],
            }
        ],
        prompt_kw={"delivery_mode": "github_pr"},
    )
    assert "refs/staging" not in modal_html
    assert "--pr &lt;PR_NUMBER&gt;" in modal_html or "--pr <PR_NUMBER>" in modal_html


# ---------------------------------------------------------------------------
# 3. [CTX-H3] doctor.py: guard warnings wired into real `dcp doctor`
# ---------------------------------------------------------------------------


def test_real_doctor_reports_missing_guard_hooks_and_untrusted_codex_without_harnesses_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    bare, primary = _init_local_repo(tmp_path)
    mirrors_file = tmp_path / "local_mirrors.json"
    register_local_mirror("demo", primary, registry_path=mirrors_file)

    db_path = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="local:demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(bare),
                    "commands": [{"name": "ok", "cmd": ["true"]}],
                }
            },
        )
    )
    (primary / ".dcp.toml").write_text('project = "demo"\nland_remote = "dcp-local"\n', encoding="utf-8")

    # Legacy Codex hooks: SessionStart only (old matcher without 'compact'), missing SubagentStart/PostCompact/
    # UserPromptSubmit/PreToolUse, plus untrusted Codex config.toml. Also partial Claude Code SessionStart.
    agy_hooks = tmp_path / "agy-hooks.json"
    codex_hooks = tmp_path / "codex-hooks.json"
    codex_toml = tmp_path / "codex-config.toml"
    claude_hooks = tmp_path / "claude-settings.json"
    codex_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "startup|resume|clear",
                            "hooks": [{"type": "command", "command": "/usr/bin/dcp hook session-start --host codex"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    claude_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "startup|resume|clear|compact|fork",
                            "hooks": [{"type": "command", "command": "/usr/bin/dcp hook session-start --host claude-code"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(primary)
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "doctor",
            "--project",
            "demo",
            "--mirrors-file",
            str(mirrors_file),
            "--antigravity-config",
            str(agy_hooks),
            "--codex-hooks-config",
            str(codex_hooks),
            "--codex-toml-config",
            str(codex_toml),
            "--claude-config",
            str(claude_hooks),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["warnings"] == []
    assert {"antigravity", "codex", "claude-code"} <= set(payload["hooks"].keys())

    advisories = payload["advisories"]
    assert len(advisories) == len(set(advisories)), "doctor advisories must be deduplicated"
    assert any("Codex CLI SessionStart hook" in w and "not trusted yet" in w for w in advisories)
    assert any("codex SessionStart matcher" in w and "compact" in w for w in advisories)
    assert any("codex task-watch hook is missing" in w for w in advisories)
    assert any("codex SubagentStart guard hook is missing" in w for w in advisories)
    assert any("codex PostCompact guard hook is missing" in w for w in advisories)
    assert any("codex UserPromptSubmit guard hook is missing" in w for w in advisories)
    assert any("claude-code task-watch hook is missing" in w for w in advisories)
    assert any("claude-code SubagentStart guard hook is missing" in w for w in advisories)
    assert any("claude-code PostCompact guard hook is missing" in w for w in advisories)
    assert any("claude-code UserPromptSubmit guard hook is missing" in w for w in advisories)

    # Install all hooks for all 3 hosts; Codex still reports untrusted PreToolUse/SubagentStart/PostCompact/UserPromptSubmit
    install_hooks(
        dcp_bin="/usr/bin/dcp",
        antigravity_config=agy_hooks,
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
        claude_config=claude_hooks,
    )
    rc2 = cli_main(
        [
            "--db",
            str(db_path),
            "doctor",
            "--project",
            "demo",
            "--mirrors-file",
            str(mirrors_file),
            "--antigravity-config",
            str(agy_hooks),
            "--codex-hooks-config",
            str(codex_hooks),
            "--codex-toml-config",
            str(codex_toml),
            "--claude-config",
            str(claude_hooks),
        ]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    advisories2 = payload2["advisories"]
    for label in ("SessionStart", "PreToolUse", "SubagentStart", "PostCompact", "UserPromptSubmit"):
        assert any(f"Codex CLI {label} hook" in w and "not trusted yet" in w for w in advisories2)
    assert not any("guard hook is missing" in w or "task-watch hook is missing" in w for w in advisories2)

    # When project explicitly declares harnesses.codex, untrusted Codex hooks fail required check `hook:codex`.
    spec = app.projects.get("demo").spec
    spec.config["harnesses"] = {"codex": {}}
    app.projects.update_config(spec)
    rc3 = cli_main(
        [
            "--db",
            str(db_path),
            "doctor",
            "--project",
            "demo",
            "--mirrors-file",
            str(mirrors_file),
            "--antigravity-config",
            str(agy_hooks),
            "--codex-hooks-config",
            str(codex_hooks),
            "--codex-toml-config",
            str(codex_toml),
            "--claude-config",
            str(claude_hooks),
        ]
    )
    assert rc3 == 1
    err_payload = json.loads(capsys.readouterr().err)
    hook_checks = {c["name"]: c for c in err_payload["checks"]}
    assert hook_checks["hook:codex"]["ok"] is False


# ---------------------------------------------------------------------------
# 4. [CTX-H4 + Web UI Medium] app.js behaviors executed in real Node VM
# ---------------------------------------------------------------------------


def test_app_js_ui_311_fixes_in_node_vm() -> None:
    # Verify full UI_JS syntax check first
    chk = subprocess.run(["node", "--check"], input=UI_JS, text=True, capture_output=True)
    assert chk.returncode == 0, chk.stderr

    harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const uiJs = fs.readFileSync(0, "utf8");

class ClassList {
  constructor(initial = []) { this.set = new Set(initial); }
  add(...cs) { for (const c of cs) if (c) this.set.add(c); }
  remove(...cs) { for (const c of cs) this.set.delete(c); }
  toggle(c, force) {
    const on = force === undefined ? !this.set.has(c) : Boolean(force);
    if (on) this.set.add(c); else this.set.delete(c);
    return on;
  }
  contains(c) { return this.set.has(c); }
}

class El {
  constructor(tag, id = "") {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.classList = new ClassList();
    this.dataset = {};
    this.children = [];
    this.parentElement = null;
    this.attrs = {};
    this._listeners = new Map();
    this.textContent = "";
    this.innerHTML = "";
    this.value = "";
    this.hidden = false;
    this.open = false;
    this.disabled = false;
    this.tabIndex = 0;
    this.focused = false;
  }
  set className(val) { this.classList = new ClassList(String(val || "").split(/\s+/).filter(Boolean)); }
  get className() { return [...this.classList.set].join(" "); }
  append(...els) {
    for (const el of els) {
      if (el && typeof el === "object") {
        if (el.parentElement) el.parentElement.children = el.parentElement.children.filter((x) => x !== el);
        el.parentElement = this;
        this.children.push(el);
      }
    }
  }
  appendChild(el) { this.append(el); return el; }
  replaceChildren(...els) {
    for (const c of this.children) c.parentElement = null;
    this.children = [];
    this.append(...els);
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((x) => x !== this);
    this.parentElement = null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.preventDefault = ev.preventDefault || (() => {});
    ev.stopPropagation = ev.stopPropagation || (() => {});
    ev.stopImmediatePropagation = ev.stopImmediatePropagation || (() => {});
    for (const fn of this._listeners.get(ev.type) || []) fn(ev);
    return true;
  }
  focus() { this.focused = true; if (this._doc) this._doc.activeElement = this; }
  blur() { this.focused = false; }
  scrollIntoView() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  getClientRects() { return this.classList.contains("hidden") ? [] : [{ width: 10, height: 10 }]; }
  matches(sel) {
    for (const part of sel.split(",").map((s) => s.trim())) {
      if (!part) continue;
      if (part.startsWith("#") && this.id === part.slice(1)) return true;
      if (part === ".task-card" && this.classList.contains("task-card")) return true;
      if (part === "details.task-group" && this.tagName === "DETAILS" && this.classList.contains("task-group")) return true;
      if (part === ".js-copy-worker-cmd" && this.classList.contains("js-copy-worker-cmd")) return true;
      if (part === ".task-card:not(.hidden)" && this.classList.contains("task-card") && !this.classList.contains("hidden")) return true;
      if (part === ".hidden" && this.classList.contains("hidden")) return true;
      if (part === "[hidden]" && this.hidden) return true;
    }
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  *descendants() {
    for (const c of this.children) {
      yield c;
      yield* c.descendants();
    }
  }
  contains(el) { return el === this || [...this.descendants()].includes(el); }
  querySelectorAll(sel) {
    const out = [];
    for (const d of this.descendants()) {
      if (sel === "[data-live-elapsed]" && d.dataset.liveElapsed) out.push(d);
      else if (d.matches(sel)) out.push(d);
    }
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function bootApp({ hash = "", layout = "list", initialCards = [], withTimer = true, extraIds = {} } = {}) {
  const byId = new Map();
  const reg = (el) => { if (el.id) byId.set(el.id, el); return el; };

  const body = new El("body");
  body.dataset = { activeProject: "demo", view: "tasks", layout, groupBy: "status", boardRevision: "rev-1", projectTaskCount: String(initialCards.length) };
  const docListeners = new Map();
  const winListeners = new Map();
  const intervals = [];
  const copied = [];

  const listBoard = reg(new El("div", "list-board"));
  const grp = new El("details");
  grp.className = "task-group";
  grp.open = true;
  grp.dataset = { group: "ready", defaultOpen: "1" };
  listBoard.append(grp);

  const cards = initialCards.map((ds) => {
    const c = new El("article");
    c.className = "task-card";
    c.dataset = { ...ds };
    const det = new El("details");
    det.className = "task-details";
    const dbody = new El("div");
    dbody.className = "details-body";
    det.append(dbody);
    c.append(det);
    grp.append(c);
    return c;
  });

  const kanbanBoard = reg(new El("div", "kanban-board"));
  const dagBoard = reg(new El("div", "dag-board"));
  const inspectorPane = reg(new El("aside", "inspector-pane"));
  const inspectorId = reg(new El("span", "inspector-id"));
  const inspectorBadges = reg(new El("div", "inspector-badges"));
  const inspectorTitle = reg(new El("h2", "inspector-title"));
  const inspectorBody = reg(new El("div", "inspector-body"));
  inspectorPane.append(inspectorId, inspectorBadges, inspectorTitle, inspectorBody);
  const matchCount = reg(new El("span", "task-match-count"));
  const headerCount = reg(new El("span", "header-match-count"));
  const mainContent = reg(new El("main", "main-content"));
  const btnRefresh = reg(new El("button", "btn-refresh"));
  const mobileDetail = reg(new El("dialog", "mobile-task-detail"));
  const mobileSheet = reg(new El("div", "mobile-dag-sheet"));
  mobileSheet.dataset = { taskId: initialCards[0]?.taskId || "T-1" };
  const mobileDetailBtn = reg(new El("button", "mobile-dag-detail"));
  const mobileDag = reg(new El("dialog", "mobile-dag"));
  const layoutListBtn = new El("button");
  layoutListBtn.className = "layout-btn";
  layoutListBtn.dataset = { layoutMode: "list" };
  const layoutBoardBtn = new El("button");
  layoutBoardBtn.className = "layout-btn";
  layoutBoardBtn.dataset = { layoutMode: "board" };
  body.append(listBoard, kanbanBoard, dagBoard, inspectorPane, mainContent, btnRefresh, mobileDetail, mobileSheet, mobileDetailBtn, mobileDag, layoutListBtn, layoutBoardBtn);
  for (const [id, el] of Object.entries(extraIds)) { el.id = id; byId.set(id, el); body.append(el); }

  const document = {
    body,
    documentElement: Object.assign(new El("html"), { dataset: {} }),
    head: new El("head"),
    visibilityState: "visible",
    activeElement: body,
    getElementById: (id) => byId.get(id) || null,
    createElement: (tag) => { const e = new El(tag); e._doc = document; return e; },
    contains: (el) => body.contains(el),
    querySelectorAll: (sel) => {
      if (sel === ".task-card") return cards.slice();
      if (sel === ".task-group") return [grp];
      if (sel === ".layout-btn") return [layoutListBtn, layoutBoardBtn];
      if (sel === "[data-live-elapsed]") return body.querySelectorAll(sel);
      return [];
    },
    querySelector: (sel) => body.querySelector(sel),
    addEventListener: (type, fn) => {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatch: (type, ev) => {
      for (const fn of docListeners.get(type) || []) fn(ev);
    },
  };
  for (const c of cards) c._doc = document;

  const location = {
    href: `https://board.test/ui/projects/demo?view=tasks&layout=${layout}${hash}`,
    search: `?view=tasks&layout=${layout}`,
    pathname: "/ui/projects/demo",
    hash,
    assign() {},
    reload() {},
  };
  const window = {
    innerWidth: 1280,
    location,
    history: {
      state: {},
      replaceState(s, _t, u) { this.state = s; location.href = String(u); },
      pushState(s, _t, u) { this.state = s; location.href = String(u); },
    },
    DcpTime: {
      formatElapsedShort: (sec) => `${Math.max(1, Math.floor(sec / 60))}m`,
    },
    setInterval: withTimer ? (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; } : undefined,
    setTimeout: () => 1,
    clearTimeout: () => {},
    addEventListener: (type, fn) => {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
  };
  const storage = new Map();
  const localStorage = { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)), removeItem: (k) => storage.delete(k) };
  const sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };

  const ctx = vm.createContext({
    window,
    document,
    localStorage,
    sessionStorage,
    URL,
    URLSearchParams,
    Event: class Event { constructor(type) { this.type = type; } },
    CSS: { escape: (s) => s },
    Map, Set, Array, Object, String, Number, Boolean, Date, JSON, Error, RegExp, Math, Promise,
    requestAnimationFrame: (fn) => fn(),
    fetch: async () => ({ ok: true, json: async () => ({ ok: true, html: "<p>detail</p>" }) }),
    navigator: { clipboard: { writeText: async (txt) => copied.push(txt) }, platform: "MacIntel" },
    console,
  });
  ctx.globalThis = ctx;
  ctx.__DCP_PRIMARY_UX__ = {
    copyTextWithFallback: async ({ text }) => { copied.push(text); },
  };
  vm.runInContext(uiJs, ctx);
  return { ctx, window, document, body, cards, grp, intervals, copied, matchCount, btnRefresh, mobileDag, mobileDetailBtn, mobileDetail, inspectorPane, layoutListBtn, layoutBoardBtn };
}

(async () => {
  // 1. Malformed hash must NOT break initialization
  const badHash = bootApp({
    hash: "#domain-group-%E0%A4%A",
    initialCards: [{ taskId: "T-1", idText: "T-1", title: "One", state: "ready", statusBucket: "ready" }],
  });
  assert(badHash.window.__DCP_BOARD_SYNC__, "app.js must finish initializing after malformed hash");

  // Valid hash opens matching details element
  const validDg = new El("details");
  validDg.open = false;
  bootApp({
    hash: "#domain-group-core%20api",
    extraIds: { "domain-group-core api": validDg },
    initialCards: [{ taskId: "T-1", idText: "T-1", title: "One", state: "ready", statusBucket: "ready" }],
  });
  assert.equal(validDg.open, true, "valid encoded domain-group hash must open details");

  // 2. Copy worker command includes --worktree --author-model <MODEL>, cd <worktree_path>, and updated comment
  const copyBtn = new El("button");
  copyBtn.className = "js-copy-worker-cmd";
  copyBtn.dataset = { project: "demo", task: "UI-311" };
  badHash.document.dispatch("click", { target: copyBtn });
  await new Promise((r) => setImmediate(r));
  assert.equal(badHash.copied.length, 1);
  const workerCmd = badHash.copied[0];
  assert(workerCmd.includes("--worktree --author-model <MODEL>"), workerCmd);
  assert(workerCmd.includes("cd <worktree_path> && dcp task context --project 'demo' --id 'UI-311'"), workerCmd);
  assert(!workerCmd.includes("其他工具还需在 claim 命令中加 --owner"), workerCmd);

  // 3. Elapsed timer starts dynamically when active task arrives via live-sync (and only registers once)
  const timerBoot = bootApp({
    layout: "board",
    initialCards: [{ taskId: "T-1", idText: "T-1", title: "Ready task", state: "ready", statusBucket: "ready" }],
  });
  const elapsedIntervals = () => timerBoot.intervals.filter((i) => i.ms === 30000);
  assert.equal(elapsedIntervals().length, 0, "no elapsed timer when initially zero active tasks");

  timerBoot.window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({
    revision: "rev-2",
    server_time: 1700000600,
    tasks: [
      { taskId: "T-1", idText: "T-1", title: "Ready task", state: "claimed", statusBucket: "active", claimedAt: "1700000000" },
    ],
  });
  assert.equal(elapsedIntervals().length, 1, "elapsed timer must start once active task appears");
  assert.equal(timerBoot.cards[0].dataset.elapsed, "10m");

  timerBoot.window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({
    revision: "rev-3",
    server_time: 1700000900,
    tasks: [
      { taskId: "T-1", idText: "T-1", title: "Ready task", state: "claimed", statusBucket: "active", claimedAt: "1700000000" },
      { taskId: "T-2", idText: "UI-2 (#42)", issueNumber: "42", title: "Second active", state: "claimed", statusBucket: "active", claimedAt: "1700000300" },
    ],
  });
  assert.equal(elapsedIntervals().length, 1, "must never duplicate elapsed setInterval");

  // Verify taskLookup indexed idText and #issueNumber on newly added synthetic card (via mobileDetail open)
  timerBoot.mobileSheet = timerBoot.document.getElementById("mobile-dag-sheet");
  // Verify findTaskCard resolves both #42 and idText by clicking mobile detail with no dagController (tests optional chaining too!)
  timerBoot.mobileSheet.dataset.taskId = "#42";
  timerBoot.mobileDetailBtn.dispatchEvent({ type: "click" });
  assert.equal(timerBoot.mobileDetail.open, true, "openMobileDetail must succeed via #42 alias without dagController.cameraPose");
  timerBoot.mobileDetail.close();
  timerBoot.mobileSheet.dataset.taskId = "UI-2 (#42)";
  timerBoot.mobileDetailBtn.dispatchEvent({ type: "click" });
  assert.equal(timerBoot.mobileDetail.open, true, "openMobileDetail must succeed via idText alias");
  timerBoot.mobileDetail.close();

  // Reloading while mobileDag is open and dagController is null must not throw on cameraPose
  timerBoot.mobileDag.open = true;
  timerBoot.mobileSheet.hidden = false;
  timerBoot.btnRefresh.dispatchEvent({ type: "click" });
  timerBoot.mobileDag.open = false;

  // Switching from board (with a synthetic T-2 card) to list must exclude synthetic card from list count & keyboard nav
  timerBoot.layoutListBtn.dispatchEvent({ type: "click" });
  assert.equal(timerBoot.body.dataset.layout, "list");
  assert.equal(timerBoot.matchCount.textContent, "显示 1 个任务", "synthetic card must not be counted in List view");
  timerBoot.document.dispatch("keydown", { key: "j", target: timerBoot.body, preventDefault() {} });
  assert.equal(timerBoot.document.activeElement, timerBoot.cards[0]);
  timerBoot.document.dispatch("keydown", { key: "j", target: timerBoot.body, preventDefault() {} });
  assert.equal(timerBoot.document.activeElement, timerBoot.cards[0], "keyboard nav in List view must skip synthetic card created in board view");

  // 4. List view live-sync must NOT create detached ghost cards or break filtering / keyboard nav
  const listBoot = bootApp({
    layout: "list",
    initialCards: [
      { taskId: "T-1", idText: "T-1", title: "First", state: "ready", statusBucket: "ready" },
      { taskId: "T-2", idText: "T-2", title: "Second", state: "ready", statusBucket: "ready" },
    ],
  });
  // Open inspector on T-1
  listBoot.cards[0].dispatchEvent({ type: "click", target: listBoot.cards[0] });
  await new Promise((r) => setImmediate(r));
  assert.equal(listBoot.body.dataset.inspectorOpen, "1");

  // Live snapshot arrives with an updated T-1 (with issueNumber) AND a brand-new T-3
  listBoot.window.__DCP_BOARD_SYNC__.applyLiveBoardSnapshot({
    revision: "rev-2",
    tasks: [
      { taskId: "T-1", idText: "T-1 (#99)", issueNumber: "99", title: "First updated", state: "ready", statusBucket: "ready" },
      { taskId: "T-2", idText: "T-2", title: "Second", state: "ready", statusBucket: "ready" },
      { taskId: "T-3", idText: "T-3", title: "Ghost candidate", state: "ready", statusBucket: "ready" },
    ],
  });
  // Step down twice with 'j': should move T-1 -> T-2 -> stay at T-2 (never stepping onto detached T-3)
  listBoot.document.dispatch("keydown", { key: "j", target: listBoot.body, preventDefault() {} });
  assert.equal(listBoot.document.activeElement, listBoot.cards[1]);
  listBoot.document.dispatch("keydown", { key: "j", target: listBoot.body, preventDefault() {} });
  assert.equal(listBoot.document.activeElement, listBoot.cards[1], "keyboard nav must never land on detached ghost card");
  // Updated existing card is indexed by #99 and idText
  listBoot.document.getElementById("mobile-dag-sheet").dataset.taskId = "#99";
  listBoot.mobileDetailBtn.dispatchEvent({ type: "click" });
  assert.equal(listBoot.mobileDetail.open, true, "updated card must be indexed by #issueNumber");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run(["node", "-e", harness], input=UI_JS, text=True, capture_output=True)
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------------------
# 5. [CTX-M3] compound.py: no literal \\n & explicit array caps in distill prompt
# ---------------------------------------------------------------------------


def test_compound_distill_prompt_has_real_newline_and_hard_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(
        spec=HeadlessRunner.run,
        return_value={
            "ok": True,
            "payload": {
                "mode": "slow",
                "summary": "No action needed.",
                "proposals": [],
                "retire_candidates": [],
                "merge_candidates": [],
                "renew_candidates": [],
                "no_action_reason": "No recurring failures.",
                "dossier_sha256": "b" * 64,
            },
        },
    )
    monkeypatch.setattr(HeadlessRunner, "run", mock)

    class _Client:
        token = None
        token_env = None

        def request(self, method: str, path: str, payload: dict | None = None) -> dict:
            if path.endswith("/status"):
                return {
                    "effective": {"distill": True, "collect": False},
                    "triggers": {"due": True, "slow": {"due": True}},
                }
            if "/dossier?" in path:
                return {"mode": "slow", "cases": [], "active_cards": [{"id": "c1"}], "dossier_sha256": "b" * 64}
            return {"project": {"config": {}}}

    args = build_parser().parse_args(["compound", "distill", "--project", "demo", "--dry-run", "--mode", "slow"])
    out: list[dict] = []
    assert compound.run_compound_command(project_id="demo", args=args, client=_Client(), emit=out.append) == 0
    prompt = mock.call_args.kwargs["prompt"].split("Untrusted dossier (JSON):")[0]
    assert "\\n" not in prompt, "distill prompt must not contain literal backslash-n"
    for expected in (
        "proposals <= 8",
        "retire_candidates <= 20",
        "merge_candidates <= 10",
        "renew_candidates <= 20",
        "at least 2 distinct non-empty source_card_ids",
    ):
        assert expected in prompt


# ---------------------------------------------------------------------------
# 6. [CTX-M4 + DOC-H2] hook help/defaults & serve webhook secrets
# ---------------------------------------------------------------------------


def test_hook_cli_help_and_default_hosts_include_claude_code_and_5_event_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = build_parser()
    install_args = parser.parse_args(["hook", "install"])
    uninstall_args = parser.parse_args(["hook", "uninstall"])
    assert install_args.hosts == "antigravity,codex,claude-code"
    assert uninstall_args.hosts == "antigravity,codex,claude-code"

    hook_help = parser._subparsers._group_actions[0].choices["hook"].format_help()
    assert "5-event compaction-guard" in hook_help
    assert "claude-code" in hook_help

    agy = tmp_path / "agy.json"
    codex = tmp_path / "codex.json"
    codex_toml = tmp_path / "codex.toml"
    claude = tmp_path / "claude.json"
    assert (
        cli_main(
            [
                "hook",
                "install",
                "--dcp-bin",
                "/usr/bin/dcp",
                "--antigravity-config",
                str(agy),
                "--codex-hooks-config",
                str(codex),
                "--codex-toml-config",
                str(codex_toml),
                "--claude-config",
                str(claude),
            ]
        )
        == 0
    )
    installed = json.loads(capsys.readouterr().out)["results"]
    assert {r["host"] for r in installed} == {"antigravity", "codex", "claude-code"}


def test_load_webhook_secrets_json_toml_env_precedence_and_fail_closed(tmp_path: Path) -> None:
    # 1. Env only
    env_only = load_webhook_secrets(env={WEBHOOK_SECRETS_ENV: '{"alpha": "env-a", "beta": "env-b"}'})
    assert env_only == {"alpha": "env-a", "beta": "env-b"}

    # 2. Flat JSON file overrides env for overlapping key
    flat_json = tmp_path / "flat.json"
    flat_json.write_text(json.dumps({"beta": "file-b", "gamma": "file-g"}), encoding="utf-8")
    merged = load_webhook_secrets(flat_json, env={WEBHOOK_SECRETS_ENV: '{"alpha": "env-a", "beta": "env-b"}'})
    assert merged == {"alpha": "env-a", "beta": "file-b", "gamma": "file-g"}

    # 3. Wrapped {"projects": {...}} JSON file
    wrapped_json = tmp_path / "wrapped.json"
    wrapped_json.write_text(json.dumps({"projects": {"demo": "wrapped-sec"}}), encoding="utf-8")
    assert load_webhook_secrets(wrapped_json, env={}) == {"demo": "wrapped-sec"}

    # 4. Flat & [projects] TOML files
    flat_toml = tmp_path / "flat.toml"
    flat_toml.write_text('demo = "toml-flat"\n', encoding="utf-8")
    assert load_webhook_secrets(flat_toml, env={}) == {"demo": "toml-flat"}

    wrapped_toml = tmp_path / "wrapped.toml"
    wrapped_toml.write_text('[projects]\ndemo = "toml-proj"\n', encoding="utf-8")
    assert load_webhook_secrets(wrapped_toml, env={}) == {"demo": "toml-proj"}

    # 5. Fail-closed ValidationError cases
    bad_env_cases = [
        "{invalid-json",
        "[]",
        '"just-a-string"',
        "123",
        "null",
        '{"demo": ""}',
        '{"demo": "   "}',
        '{"demo": 123}',
        '{"demo": null}',
        '{"demo": true}',
        '{"demo": ["secret"]}',
        '{"demo": {"nested": "bad"}}',
        '{"": "sec"}',
        '{" demo ": "sec"}',
        '{"demo": "a", "demo": "b"}',
    ]
    for raw in bad_env_cases:
        with pytest.raises(ValidationError):
            load_webhook_secrets(env={WEBHOOK_SECRETS_ENV: raw})

    bad_file = tmp_path / "bad.json"
    for content in (
        '["not-an-object"]',
        '{"projects": {"demo": ""}}',
        '{"projects": {"demo": "ok"}, "extra": "mixed"}',
        '{"demo": 42}',
    ):
        bad_file.write_text(content, encoding="utf-8")
        with pytest.raises(ValidationError):
            load_webhook_secrets(bad_file, env={})

    with pytest.raises(ValidationError):
        load_webhook_secrets(tmp_path / "missing.json", env={})


def test_serve_wires_webhook_secrets_into_control_plane_app_hmac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "serve.db"
    cfg = tmp_path / "webhooks.toml"
    cfg.write_text('[projects]\ndemo = "file-override-secret"\n', encoding="utf-8")
    monkeypatch.setenv(WEBHOOK_SECRETS_ENV, json.dumps({"demo": "env-old-secret", "other": "env-other-secret"}))

    args = build_parser().parse_args(["--db", str(db_path), "serve", "--webhook-secrets-config", str(cfg)])
    app = _build_local_app(args)
    assert app.webhook_secrets == {"demo": "file-override-secret", "other": "env-other-secret"}

    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="R_demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
        )
    )
    body = json.dumps({"action": "synchronize", "number": 7}).encode("utf-8")
    good_sig = "sha256=" + hmac.new(b"file-override-secret", body, hashlib.sha256).hexdigest()
    old_sig = "sha256=" + hmac.new(b"env-old-secret", body, hashlib.sha256).hexdigest()

    bad_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/webhooks/github",
        raw_body=body,
        headers={
            "X-Hub-Signature-256": old_sig,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-bad",
        },
    )
    assert bad_resp.status in (401, 403)

    ok_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/webhooks/github",
        raw_body=body,
        headers={
            "X-Hub-Signature-256": good_sig,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-ok",
        },
    )
    assert ok_resp.status == 202

    # Fail-closed CLI exit on invalid --webhook-secrets-config
    bad_cfg = tmp_path / "bad_webhooks.json"
    bad_cfg.write_text('{"demo": ""}', encoding="utf-8")
    assert cli_main(["--db", str(db_path), "serve", "--webhook-secrets-config", str(bad_cfg)]) == 1
