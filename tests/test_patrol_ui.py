"""Regression coverage for the operator-facing patrol and decision UI."""

import json
from pathlib import Path
import re
import subprocess

import pytest

from dcp.server.ui import UI_CSS, UI_JS, render_attention_section, render_board_page, render_task_details_html


UI = Path(__file__).resolve().parents[1] / "src/dcp/server/ui"


def board(patrol, tasks=(), *, enabled=True, operations=()):
    project = {"project_id": "demo", "provider": "local", "config": {"patrol": {"enabled": enabled}}}
    return render_board_page(
        projects=[project], active_project=project, tasks=list(tasks), progress={}, operations=list(operations),
        ready_next_ids=set(), health={}, patrol_state=patrol, patrol_enabled=enabled, now=300,
    )


def task(**overrides):
    return {"task_id": "T-1", "title": "任务", "state": "claimed", "updated_at": 200, "context": {}, **overrides}


def test_decision_option_identity_detail_and_versions():
    questions = [{"id": "q", "question": "如何继续？", "options": [
        {"id": 'opt-"2"', "label": "继续", "action": "apply_guidance_and_requeue", "detail": "执行 <检查>"},
        {"label": "等待"},
    ]}]
    ctx = {"decision_id": "dec-1", "decision_questions": questions}

    def attention(t):
        return render_attention_section(
            active_pid="demo", escalated_tasks=[t], uncertain_ops=[], label_prefix_rules=[],
            catalog_prefixes=set(), node_code_by_id={}, ts_now=300,
        )

    t = task(state="escalated", context=ctx)
    html = attention(t)
    assert 'data-option-id="opt-&quot;2&quot;"' in html and 'data-option-id="等待"' in html
    assert '<span class="opt-detail">执行 &lt;检查&gt;</span>' in html
    article = re.search(r"<article[^>]+>", html)[0]
    assert 'data-decision-id="dec-1"' in article and 'data-expected-updated-at="200"' in article
    assert "js-quick-complete" in html
    detail = render_task_details_html(t, active_pid="demo", task_state_map={})
    button = re.search(r'<button[^>]*js-quick-complete[^>]*>', detail)[0]
    assert 'data-decision-id="dec-1"' in button and 'data-expected-updated-at="200"' in button


def test_shipped_assets_use_decision_term_and_valid_javascript():
    for path in UI.rglob("*"):
        if path.suffix in {".py", ".js", ".css", ".html"}:
            assert "拍板" not in path.read_text(), path
    subprocess.run(["node", "--check"], input=UI_JS, text=True, check=True)


def test_browser_submits_option_ids_snapshots_complete_version_and_refreshes_on_conflict():
    def section(start, end):
        a = UI_JS.index(start)
        return UI_JS[a:UI_JS.index(end, a)]

    code = """
const assert = require("node:assert/strict");
const card = {dataset: {decisionId: "first", expectedUpdatedAt: "2.5"}};
const options = ["opt-a", "opt-b"].map(id => ({dataset: {optionId: id}, value: "同名"}));
const group = {dataset: {qid: "q", question: "选择"}, querySelectorAll: () => options, querySelector: () => null};
const form = {dataset: {project: "p", task: "t"}, closest: () => card, querySelector: () => null,
  querySelectorAll: () => [group], addEventListener: (_, cb) => {form.submit = cb}};
const event = {preventDefault() {}};
const complete = {dataset: {}, addEventListener: (_, cb) => {complete.submit = cb}};
const dialog = {open: false, showModal() {this.open = true}, close() {this.open = false}};
const elements = {"dlg-complete-task": dialog, "form-complete-task": complete,
                  "complete-task-id": {}, "complete-task-id-label": {}};
const document = {querySelectorAll: () => [form], getElementById: id => elements[id]};
const target = {closest: () => ({dataset: form.dataset, closest: () => card})};
let pendingCompleteCard, pendingCompleteVersion, preserveDecisionDrafts = false, state = "blocked", conflict = false;
let messages = [], settled = [], requests = [], reloads = [];
const showToast = (...args) => messages.push(args);
const resolveAttentionCard = (...args) => settled.push(args);
const scheduleReload = delay => reloads.push(delay);
const setDialogError = () => {}, lockSubmission = () => () => {};
const dlgComplete = dialog;
const fetch = async (url, init) => {
  requests.push([url, JSON.parse(init.body)]);
  return {ok: !conflict, status: conflict ? 409 : 200,
          json: async () => conflict ? {message: "版本已更新"} : {task: {state}}};
};
"""
    code += section("  async function requestJson", "  async function patchJson")
    code += section("  function decisionVersion", "  // Live answered-question")
    code += section('  for (const form of document.querySelectorAll(".js-decision-form"))', "  // Human Signoff")
    code += "function openComplete() {" + section("    const completeBtn =", "    const requeueBtn =") + "}"
    code += section('  const formComplete =', "  // Live minute-level")
    code += """
(async () => {
  await form.submit(event);
  const [url, body] = requests[0];
  assert.equal(url, "/ui/api/projects/p/tasks/t/decision");
  assert.equal(body.decision_id, "first");
  assert.equal(body.expected_updated_at, 2.5);
  assert.deepEqual(body.answers.map(a => [a.question_id, a.option_id, a.selected]),
                   [["q", "opt-a", ["同名"]], ["q", "opt-b", ["同名"]]]);
  assert.equal(settled[0][2], "等待外部条件");
  openComplete();
  card.dataset.decisionId = "second";
  card.dataset.expectedUpdatedAt = "3";
  state = "awaiting_acceptance";
  await complete.submit(event);
  assert.deepEqual(requests[1], ["/ui/api/projects/p/tasks/t/complete",
    {decision_id: "first", expected_updated_at: 2.5, sync_github: false}]);
  assert.equal(settled[1][2], "待验收");
  openComplete();
  conflict = true;
  await complete.submit(event);
  assert.equal(requests.length, 3);
  assert.equal(settled.length, 2);
  assert.equal(reloads.length, 3);
  assert.equal(dialog.open, false);
  assert.match(messages.at(-1)[0], /刷新/);
  assert.equal(messages.at(-1)[1], true);
})().catch(err => {console.error(err); process.exitCode = 1});
"""
    subprocess.run(["node", "-"], input=code, text=True, check=True)


def test_board_refresh_restores_only_drafts_for_unchanged_decisions():
    draft_code = UI_JS[UI_JS.index("  const draftKey ="):UI_JS.index("  let reloadTimer;")]
    script = """
const assert = require("node:assert/strict");
const entries = new Map();
const sessionStorage = {
  setItem: (key, value) => entries.set(key, value), getItem: key => entries.get(key),
  removeItem: key => entries.delete(key)
};
function card(id) {
  const field = {type: "text", value: "未提交说明", defaultValue: "", dispatchEvent() {}};
  return {dataset: {attentionTask: id, decisionId: "dec", expectedUpdatedAt: "10"},
          querySelectorAll: () => [field], field};
}
const cards = [card("A"), card("B")];
const document = {body: {dataset: {activeProject: "p"}}, querySelectorAll: () => cards};
""" + draft_code + """
decisionDrafts(false);
for (const c of cards) c.field.value = "";
cards[1].dataset.expectedUpdatedAt = "11";
decisionDrafts(true);
assert.equal(cards[0].field.value, "未提交说明");
assert.equal(cards[1].field.value, "");
assert.equal(entries.size, 0);
"""
    subprocess.run(["node", "-"], input=script, text=True, check=True)


def test_board_strip_only_for_live_bottlenecks(tmp_path):
    from dcp.core import TaskSpec
    from test_patrol import _make_app

    app, _ = _make_app(tmp_path)
    def page():
        return app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert "开发瓶颈</h2>" not in page()
    app.tasks.add_task("demo", TaskSpec("A", "root"))
    app.tasks.add_task("demo", TaskSpec("B", "leaf", depends_on=("A",)))
    app.tasks.block_task("demo", "A", reason="upstream")
    html = page()
    assert "开发瓶颈</h2>" in html and "受阻下游 1" in html and "打开任务" in html
    assert 'data-patrol-tip="A 阻塞依赖链"' in html
    live = app.dispatch("GET", "/ui/api/projects/demo/live-state").body
    assert {t["taskId"] for t in live["tasks"] if t["patrolTip"]} == {"A", "B"}
    assert "开发瓶颈</h2>" in live["health_html"]
    assert live["counts"]["bottlenecks"] == 1
    assert 'id="sidebar-bottlenecks">瓶颈 1</span>' in html
    assert "巡检发现" not in html
    app.tasks.unblock_task("demo", "A")
    assert "开发瓶颈</h2>" not in page()
    assert app.dispatch("GET", "/ui/api/projects/demo/live-state").body["counts"]["bottlenecks"] == 0


def test_compound_hides_other_slots_and_board_health_in_a_separate_rule():
    selectors = [
        'body[data-view="compound"] .container > .view-slot:not(.slot-compound)',
        'body[data-view="compound"] .slot-overview',
        'body[data-view="compound"] #board-health',
    ]
    hiding_rule = r",\s*".join(map(re.escape, selectors)) + r"\s*\{\s*display:\s*none;\s*\}"
    assert re.search(hiding_rule, UI_CSS)
    assert re.search(r"}\s*\.compound-shell\s*\{\s*min-width:\s*0;\s*overflow-wrap:\s*anywhere;"
                     r"\s*scroll-margin-top:\s*72px;\s*}", UI_CSS)


def test_requested_acceptance_survives_live_refresh_only_for_requested_version(tmp_path):
    from dcp.core import TaskSpec
    from dcp.pipeline.patrol import board_health
    from test_patrol import _make_app

    app, spec = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "deliverable"), now=100)
    app.tasks.mark_awaiting_acceptance("demo", "A", now=101)
    initial, = board_health(app.db, spec)["findings"]
    action = initial["remediation"]
    assert not action["disabled"]
    assert app.dispatch("POST", action["endpoint"], raw_body=json.dumps(action["payload"]).encode()).status == 200
    requested, = board_health(app.db, spec)["findings"]
    assert requested["remediation"]["disabled"] is True
    assert requested["remediation"]["label"] == "已请求验收"

    live_path = "/ui/api/projects/demo/live-state"
    for html in (app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode(),
                 app.dispatch("GET", live_path).body["health_html"]):
        assert re.search(r'<button\b[^>]*\bdisabled\b[^>]*>已请求验收</button>', html)
    app.tasks.update_task_context("demo", "A", {"recent_commits": [{"commit_sha": "c" * 40}]}, now=102)
    refreshed = app.dispatch("GET", live_path).body["health_html"]
    button = re.search(r'<button\b[^>]*>触发验收</button>', refreshed)[0]
    assert "disabled" not in button


def test_acceptance_click_remains_disabled_across_an_inflight_poll():
    handler = UI_JS[UI_JS.index("  let healthActionRevision"):UI_JS.index("  function findTaskCard")]
    snapshot = UI_JS[UI_JS.index("  function applyLiveBoardSnapshot"):UI_JS.index("    const incomingById")]
    script = """
const assert = require("node:assert/strict");
const button = {dataset: {endpoint: "/request"}, disabled: false};
const strip = {innerHTML: "initial", querySelector: () => button.dataset.healthPending ? button : null};
const badge = {hidden:true, textContent:""};
const document = {getElementById: id => id === "sidebar-bottlenecks" ? badge : strip,
                  addEventListener: (_, cb) => {document.click = cb}};
let resolveRequest, requests = 0;
const postJson = () => {requests++; return new Promise(resolve => {resolveRequest = resolve})};
const showToast = () => {};
""" + handler + snapshot + """
}
(async () => {
  const oldRevision = healthActionRevision;
  const event = {target: {closest: () => button}};
  const click = document.click(event);
  applyLiveBoardSnapshot({health_html: "old", counts: {bottlenecks: 3}}, oldRevision);
  assert.equal(badge.hidden, true);
  assert.equal(strip.innerHTML, "initial");
  resolveRequest({requested: true});
  await click;
  assert.equal(button.textContent, "已请求验收");
  assert.equal(button.disabled, true);
  await document.click(event);
  assert.equal(requests, 1);
  applyLiveBoardSnapshot({health_html: "old", counts: {bottlenecks: 3}}, oldRevision);
  assert.equal(badge.hidden, true);
  assert.equal(strip.innerHTML, "initial");
  applyLiveBoardSnapshot({health_html: "requested", counts: {bottlenecks: 2}}, healthActionRevision);
  assert.equal(strip.innerHTML, "requested");
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, "瓶颈 2");
  applyLiveBoardSnapshot({health_html: "", counts: {bottlenecks: 0}}, healthActionRevision);
  assert.equal(badge.hidden, true);
  assert.equal(badge.textContent, "");
})().catch(err => {console.error(err); process.exitCode = 1});
"""
    subprocess.run(["node", "-"], input=script, text=True, check=True)

def test_advisory_bottlenecks_do_not_inflate_decision_counts():
    finding = dict(title="锁冲突", severity="high", affected_task_ids=[], blocker_task_id="P",
                   summary="等候释放", downstream_blocked_count=2, remediation={"label": "查看", "href": "#tasks"})
    state = {"findings": [finding]}
    html = board(state)
    assert 'id="inbox-nudge"' not in html
    assert 'id="sidebar-inbox-count">0<' in html
    assert 'id="sidebar-bottlenecks">瓶颈 1</span>' in html
    assert 'id="sidebar-bottlenecks" hidden>' in board(state, enabled=False)
    assert 'id="sidebar-bottlenecks" hidden>' in board({"findings": []})
    mixed = board(state, [task(state="escalated")])
    assert 'id="sidebar-inbox-count">1<' in mixed
    assert 'id="nudge-inbox-count">1<' in mixed
    assert 'id="sidebar-bottlenecks">瓶颈 1</span>' in mixed
