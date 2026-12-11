"""Regression tests for scoped operator actions, first-run guidance, and task labels."""
import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path
from unittest.mock import Mock
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec, UnavailableError
from dcp.providers.github import GitHubIssue
from dcp.server import ControlPlaneApp
from dcp.server.ui import UI_JS, render_board_page, render_task_details_html
from dcp.server.ui.cards import render_attention_section
from dcp.server.ui.common import _safe_http_url
from dcp.server.ui.compound import _queue_banner
from dcp.server.ui.task_tree import task_link


class Page(HTMLParser):
    """Query the shipped HTML (including HTML5 boolean attributes) as a tree."""

    def __init__(self, markup):
        super().__init__()
        self.root = ET.Element("page")
        self.stack = [self.root]
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        node = ET.SubElement(self.stack[-1], tag, {k: v or "" for k, v in attrs})
        if tag not in {"br", "hr", "img", "input", "link", "meta", "path", "circle", "wbr"}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        node = self.stack[-1]
        if len(node):
            node[-1].tail = (node[-1].tail or "") + data
        else:
            node.text = (node.text or "") + data

    def by_id(self, key):
        return next((node for node in self.root.iter() if node.get("id") == key), None)


def board(tasks=(), provider="local", operations=()):
    project = {"project_id": "demo", "provider": provider}
    return Page(render_board_page(projects=[project], active_project=project, tasks=list(tasks), operations=list(operations),
                                  progress=None, ready_next_ids=set(), health={}))


@pytest.mark.parametrize("provider", ["local", "github"])
def test_first_task_and_progressive_form(provider, tmp_path):
    page = board(provider=provider)
    empty = page.by_id("project-empty")
    assert empty.find('.//button[@class="btn btn-primary btn-sm js-trigger-new-task"]').text == "新建首个任务"
    assert ("同步 GitHub Issues" in "".join(empty.itertext())) == (provider == "github")
    for layout in ("list-board", "kanban-board", "list-empty-state"):
        assert empty not in list(page.by_id(layout).iter())
    assert page.by_id("list-empty-state").find('.//button[@id="btn-empty-clear"]') is not None
    form = page.by_id("form-new-task")
    advanced = form.find("details")
    assert advanced.find("summary").text == "高级设置" and "open" not in advanced.attrib
    assert all(advanced.find(f'.//*[@name="{f}"]') is not None for f in
               ("task_id", "depends_on", "owned_paths", "max_auto_retries", "defer_hours"))
    for field in ("title", "description", "acceptance"):
        assert form.find(f'./label/*[@name="{field}"]') is not None
    assert advanced.find(".//*[@required]") is None
    app = ControlPlaneApp(StateDB(tmp_path / "first.db"))
    app.projects.register(ProjectSpec(project_id="demo", provider=provider, host="github.com", repository_id="42",
                                      repository_slug="org/demo", default_branch="main", adapter="generic.v1"))
    result = app.dispatch("POST", "/ui/api/projects/demo/tasks", raw_body=b'{"title":"First","priority":60}')
    assert result.status in (200, 201), result.body
    tid = result.body["task"]["task_id"]
    populated = Page(app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode())
    assert "hidden" in populated.by_id("project-empty").get("class").split()
    assert populated.by_id("list-board").find(f'.//article[@data-task-id="{tid}"]') is not None


@pytest.fixture
def calibration_app(tmp_path):
    catalog = {"groups": [{"id": "G", "nodes": [
        {"id": "open", "weight": 1, "tasks": ["A", "C"]},
        {"id": "accepted", "weight": 1, "earned": 1, "tasks": ["B"], "evidence": "passed"},
    ]}]}
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec(project_id="demo", provider="github", host="github.com", repository_id="42",
                                      repository_slug="org/demo", default_branch="main", adapter="generic.v1",
                                      config={"goal_catalog": {"inline": catalog},
                                              "github_sync": {"enabled": True, "auto_close_on_complete": True}}))
    for tid in ("A", "C"):
        app.tasks.add_task("demo", TaskSpec(tid, tid))
        app.tasks.complete_task("demo", tid)
    app.tasks.add_task("demo", TaskSpec("D", "Dependent", depends_on=("A",)))
    app.tasks.add_task("demo", TaskSpec("B", "Eligible", context={"issue_number": 42}))
    app.tasks.mark_awaiting_acceptance("demo", "B")
    return app


def test_scorecard_calibrates_only_confirmed_versions(calibration_app):
    app = calibration_app
    preview = Page(app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode())
    rows = preview.root.findall('.//li[@class="acceptance-row"]')
    versions = {r.get("data-task-id"): float(r.get("data-version")) for r in rows}
    assert set(versions) == {"A", "C"}
    app.tasks.mark_awaiting_acceptance("demo", "C")
    untouched = {t: app.tasks.get("demo", t) for t in ("B", "C", "D")}
    route = "/ui/api/projects/demo/goal-catalog/reconcile"
    payload = dict(task_ids=list(versions), expected_versions=versions,
                   auto_calibrate_premature_done=True, promote_accepted=False)
    for invalid in ({}, {**payload, "task_ids": []}, {**payload, "promote_accepted": True},
                    {k: v for k, v in payload.items() if k != "expected_versions"},
                    *({**payload, "expected_versions": bad} for bad in (
                        {}, {"A": versions["A"]}, {**versions, "B": 1}, {**versions, "C": None},
                        {**versions, "C": True}, {**versions, "C": str(versions["C"])},
                    ))):
        assert app.dispatch("POST", route, raw_body=json.dumps(invalid).encode()).status == 400
    reply = app.dispatch("POST", route, raw_body=json.dumps(payload).encode())
    assert reply.status == 200, reply.body
    result = reply.body["reconciled"]
    assert result["calibrated_to_awaiting_acceptance"] == ["A"] and result["promoted_to_done"] == []
    assert result["skipped"] == [{"task_id": "C", "reason": "当前状态为 awaiting_acceptance"}]
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"
    assert {t: app.tasks.get("demo", t) for t in untouched} == untouched
    app.tasks.complete_task("demo", "C")
    result = app.dispatch("POST", route, raw_body=json.dumps(payload).encode()).body["reconciled"]
    assert not result["calibrated_to_awaiting_acceptance"]
    assert {"task_id": "C", "reason": "任务版本已变化"} in result["skipped"]
    # Positive control: the legacy non-UI reconcile really would promote and queue the issue.
    app.dispatch("POST", "/v1/projects/demo/goal-catalog/reconcile", raw_body=b"{}")
    eligible = app.tasks.get("demo", "B")
    assert eligible.state == "done" and eligible.context["github_pending_close"]


def test_scoped_subset_leaves_other_eligible_tasks_untouched(calibration_app):
    app = calibration_app
    before = {task.task_id: task for task in app.tasks.list_tasks("demo")}
    response = app.dispatch("POST", "/ui/api/projects/demo/goal-catalog/reconcile", raw_body=json.dumps({
        "task_ids": ["A"], "expected_versions": {"A": before["A"].updated_at},
        "auto_calibrate_premature_done": True, "promote_accepted": False,
    }).encode())
    assert response.status == 200
    assert response.body["reconciled"] == {
        "calibrated_to_awaiting_acceptance": ["A"], "skipped": [], "promoted_to_done": [],
    }
    for tid in ("B", "C", "D"):
        assert app.tasks.get("demo", tid) == before[tid]


@pytest.mark.parametrize("prefix", ["/ui/api", "/v1"])
def test_full_project_preview_and_confirm(calibration_app, prefix, monkeypatch):
    app = calibration_app
    route = prefix + "/projects/demo/goal-catalog/reconcile"
    def submit(body):
        return app.dispatch("POST", route + "/full", raw_body=json.dumps(body).encode())

    app.tasks.update_task_context("demo", "C", {"pending_split_settlement": {"operation_id": "op"}})
    with monkeypatch.context() as guards:
        guards.setattr(app.tasks.db, "write", Mock(side_effect=AssertionError("preview attempted a write")))
        for method in ("get_issue", "close_issue", "comment_issue"):
            guards.setattr(app.github, method, Mock(side_effect=AssertionError("preview contacted GitHub")))
        reply = app.dispatch("GET", route + "/preview")
    assert reply.status == 200, reply.body
    plan = reply.body
    assert [r["task_id"] for r in plan["demote_to_awaiting_acceptance"]] == ["A"]
    assert [r["task_id"] for r in plan["promote_to_done"]] == ["B"]
    for row in [*plan["demote_to_awaiting_acceptance"], *plan["promote_to_done"]]:
        task = app.tasks.get("demo", row["task_id"])
        assert (row["title"], row["updated_at"]) == (task.title, task.updated_at) and row["reason"]
    assert plan["github_close_candidates"] == [{**plan["promote_to_done"][0], "issue_number": 42}]
    assert not app.tasks.get("demo", "B").context.get("github_pending_close")
    payload = {"mode": "full_project", "confirmed": True, "snapshot": plan["snapshot"],
               "expected_versions": plan["expected_versions"]}
    for key in payload:
        assert submit({k: v for k, v in payload.items() if k != key}).status == 400
    for field, val in (("confirmed", "true"), ("confirmed", False), ("mode", "scoped")):
        assert submit({**payload, field: val}).status == 400
    assert submit({**payload, "expected_versions": {"B": plan["expected_versions"]["B"]}}).status == 409
    response = submit(payload)
    assert response.status == 200, response.body
    for direction in ("demote_to_awaiting_acceptance", "promote_to_done"):
        assert response.body["reconciled"][direction] == {"changed": plan[direction], "skipped": plan["skipped"][direction]}
    assert plan["skipped"]["demote_to_awaiting_acceptance"][0]["task_id"] == "C"
    assert response.body["github_close_candidates"] == plan["github_close_candidates"]
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"
    assert app.tasks.get("demo", "D").state == "pending"
    promoted = app.tasks.get("demo", "B")
    assert promoted.state == "done" and promoted.context["github_pending_close"]["issue_number"] == 42
    assert submit(payload).status == 409


def test_full_calibration_rejects_changed_close_list_and_versions(calibration_app):
    app = calibration_app
    route = "/ui/api/projects/demo/goal-catalog/reconcile"
    before = app.dispatch("GET", route + "/preview").body
    # Keep the task version fixed: an Issue change must still invalidate the confirmation.
    app.tasks.update_task_context("demo", "B", {"issue_number": 43}, now=before["expected_versions"]["B"])
    def confirm(plan):
        body = {k: plan[k] for k in ("expected_versions", "snapshot")}
        return app.dispatch("POST", route + "/full", raw_body=json.dumps(
            {**body, "mode": "full_project", "confirmed": True}).encode())
    assert confirm(before).status == 409
    after = app.dispatch("GET", route + "/preview").body
    assert after["expected_versions"] == before["expected_versions"]
    assert after["github_close_candidates"][0]["issue_number"] == 43
    app.tasks.update_task_context("demo", "B", {"sync_github_on_complete": False})
    assert confirm(after).status == 409
    after = app.dispatch("GET", route + "/preview").body
    assert not after["github_close_candidates"]
    assert app.tasks.get("demo", "A").state == "done" and app.tasks.get("demo", "B").state == "awaiting_acceptance"
    app.tasks.update_task_context("demo", "B", {"evidence_wait": {"reason": "hold"}})
    held = app.dispatch("GET", route + "/preview").body
    assert held["promote_to_done"] == []
    assert held["skipped"]["promote_to_done"][0]["reason"] == "evidence_wait"


def test_full_preview_includes_consolidated_issue_and_applies_atomically(calibration_app, monkeypatch):
    app = calibration_app
    route = "/ui/api/projects/demo/goal-catalog/reconcile"
    app.tasks.add_task("demo", TaskSpec("gh-51", "Child"))
    app.tasks.block_task("demo", "gh-51", reason="归拢")
    app.tasks.update_task_context("demo", "gh-51", {"consolidated_into": "B"})
    app.tasks.update_task_context("demo", "B", {"consolidated_children": [{"task_id": "gh-51"}]})
    plan = app.dispatch("GET", route + "/preview").body
    assert [r["issue_number"] for r in plan["github_close_candidates"]] == [42, 51]
    assert plan["promote_to_done"][1]["completed_via"] == "B"
    body = json.dumps({"mode": "full_project", "confirmed": True, "snapshot": plan["snapshot"],
                       "expected_versions": plan["expected_versions"]}).encode()
    original = app.tasks.list_tasks("demo")
    with monkeypatch.context() as patch:
        # Simulate failure after the demotions and before queuing the GitHub writebacks.
        patch.setattr(app.tasks, "complete_task", Mock(side_effect=UnavailableError("storage unavailable")))
        assert app.dispatch("POST", route + "/full", raw_body=body).status != 200
    assert app.tasks.list_tasks("demo") == original
    reply = app.dispatch("POST", route + "/full", raw_body=body)
    assert reply.status == 200 and reply.body["github_close_candidates"] == plan["github_close_candidates"]
    child = app.tasks.get("demo", "gh-51")
    assert child.state == "done" and child.context["github_pending_close"]["issue_number"] == 51


def test_full_button_available_when_only_promotions_remain(calibration_app):
    app = calibration_app
    for tid in ("A", "C"):
        app.tasks.mark_awaiting_acceptance("demo", tid)
    page = Page(app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode())
    assert page.by_id("preview-calibration").text == "全项目双向校准…"
    assert page.by_id("dlg-calibration").find('.//button[@id="confirm-calibration"]') is not None
    assert page.root.find('.//button[@class="btn btn-primary btn-sm js-reconcile-goal"]') is None


@pytest.mark.parametrize("action", ["cancel", "cancel_task", "release_lock", "release_paths", "block_and_release_lease",
                                    "waive", "waive_pre_land", "skip_review", "allow_land_direct"])
def test_dangerous_recommendation_requires_selection(action):
    def question(key, opt):
        return {"id": key, "question": key, "options": [{"label": "处理", "action": opt, "recommended": True}]}
    task = {"task_id": "A", "state": "escalated", "context": {"decision_id": "v1", "decision_questions":
            [question("risk", action), question("safe", "keep_current_plan")]}, "updated_at": 123}
    page = Page(render_attention_section(active_pid="demo", escalated_tasks=[task], uncertain_ops=[],
                                         label_prefix_rules=[], catalog_prefixes=set(), node_code_by_id={}, ts_now=123))
    form = page.root.find(".//form")
    risk = form.find('.//fieldset[@data-qid="risk"]')
    assert risk.find('.//span[@class="opt-rec"]').text == "推荐"
    choice = risk.find(".//input")
    assert "checked" not in choice.attrib and choice.get("data-consequence")
    assert "checked" in form.find('.//fieldset[@data-qid="safe"]//input').attrib
    assert page.root.find('.//span[@class="meta-pill js-q-progress"]').text == "已答 1/2 问"
    assert (form.get("data-decision-id"), form.get("data-expected-updated-at")) == ("v1", "123")


@pytest.mark.parametrize("state,context,caption", [
    ("blocked", {"block_kind": "parked"}, "远期搁置"), ("blocked", {"consolidated_into": "T"}, "已归拢"),
    ("blocked", {}, "等待外部条件"), ("escalated", {}, "需你决策"),
    ("awaiting_acceptance", {"evidence_wait": {"reason": "pending"}}, "等待运行期证据"),
])
def test_task_labels_across_views(state, context, caption):
    task = {"task_id": "A", "state": state, "context": context, "title": "同一任务"}
    page = board([task])
    assert page.by_id("list-board").find('.//article[@data-task-id="A"]').get("data-bucket-label") == caption
    assert f">{caption}</span>" in task_link("demo", task, "score-task-link")
    assert f">{caption}</span>" in _queue_banner({"project_id": "demo", "open_governance_items": [task]})
    assert "状态：" + caption in render_task_details_html(task, active_pid="demo", task_state_map={})


def test_uncertain_operation_links_are_exact_and_escaped():
    oid = 'lock&<"2">'
    ops = [{"operation_id": key, "state": "uncertain", "kind": "deliver", "lock_key": "resource:" + key,
            "aggregate_key": "branch"} for key in (oid, "other")]
    page = board(operations=ops)
    for source, view, label in (("operation-", "infra", "查看持锁资源"), ("delivery-operation-", "inbox", "查看核实依据")):
        card = page.by_id(source + oid)
        link = next(a for a in card.iter("a") if a.text == label)
        assert parse_qs(urlsplit(link.get("href")).query) == {"view": [view], "operation_id": [oid]}
    assert "dcp recover resolve" in "".join(page.by_id("operation-" + oid).itertext())


@pytest.mark.parametrize("url", ["https://[oops", "https://[::1]:abc/x", "http://host:65536", "javascript:alert(1)"])
def test_malformed_link_renders_task_as_text(url):
    assert _safe_http_url(url) is None
    card = board([{"task_id": "A", "title": "<name>", "state": "ready", "context": {"issue_url": url}}])
    row = card.by_id("list-board").find('.//article[@data-task-id="A"]')
    assert row.get("data-issue-url") == "" and row.get("data-title") == "<name>"
    assert row.find(".//name") is None and all(a.get("href") != url for a in row.iter("a"))


def test_manifest_and_home_screen_use_brand_icon(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "brand.db"))
    manifest = json.loads(app.dispatch("GET", "/app.webmanifest").raw_bytes)
    page = board()
    favicon = page.root.find('.//link[@rel="icon"]')
    touch = page.root.find('.//link[@rel="apple-touch-icon"]')
    assert manifest["icons"] == [{"src": touch.get("href"), "sizes": "180x180", "type": "image/png"}]
    for link, size in ((favicon, 128), (touch, 180)):
        url = urlsplit(link.get("href"))
        icon = app.dispatch("GET", url.path, query={"v": parse_qs(url.query)["v"][0]})
        assert icon.content_type == "image/png"
        assert icon.raw_bytes[16:24] == size.to_bytes(4, "big") * 2


def test_home_screen_bitmap_matches_resized_favicon(tmp_path):
    if not shutil.which("sips"):
        pytest.skip("macOS sips is used to export the home-screen bitmap")
    assets = files("dcp.server.ui.assets")
    bitmaps = []
    for name in ("favicon", "apple-touch-icon"):
        dest = tmp_path / f"{name}.bmp"
        subprocess.run(["sips", "-z", "180", "180", "-s", "format", "bmp", str(assets / f"{name}.png"),
                        "--out", str(dest)], check=True, capture_output=True)
        bmp = dest.read_bytes()
        bitmaps.append(bmp[int.from_bytes(bmp[10:14], "little"):])
    assert bitmaps[0] == bitmaps[1]


def test_browser_actions_and_refresh_feedback():
    subprocess.run(["node", str(Path(__file__).with_name("ui_trust_actions.cjs"))], input=UI_JS,
                   text=True, check=True, timeout=15)


def test_failed_writeback_refresh_reads_saved_task_before_remote_only_retry(tmp_path, monkeypatch):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec(project_id="demo", provider="github", host="github.com", repository_id="42",
                                      repository_slug="org/demo", default_branch="main", adapter="generic.v1"))
    app.tasks.add_task("demo", TaskSpec("gh-42", "Old", context={"issue_number": 42}))
    issue = GitHubIssue(42, "Old", "open", "", "https://github.com/org/demo/issues/42", (), ())
    monkeypatch.setattr(app.github, "get_issue", Mock(side_effect=[UnavailableError("HTTP 503"), issue]))
    remote_update = Mock(return_value={"number": 42, "updated": True})
    monkeypatch.setattr(app.github, "update_issue", remote_update)
    monkeypatch.setattr(app.github, "comment_issue", Mock(return_value={"id": 10}))
    route = "/ui/api/projects/demo/tasks/gh-42"
    edit = app.dispatch("PATCH", route, raw_body=b'{"title":"New","sync_github":true}')
    assert edit.status == 200 and edit.body["changed"] and edit.body["github_sync"]["error"] == "HTTP 503"
    markup = Page(app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode())
    banner = markup.by_id("github-writeback")
    assert banner.find('.//button[@id="github-retry"]').text == "仅重试 GitHub 回写"
    assert banner.find('.//button[@id="github-dismiss"]').text == "忽略"
    assert markup.by_id("list-board").find('.//article[@data-task-id="gh-42"]').get("data-title") == "New"
    assert app.dispatch("GET", route + "/detail").body["task"]["title"] == "New"
    retry = app.dispatch("PATCH", route, raw_body=b'{"sync_github":true}')
    assert retry.status == 200 and retry.body["github_sync"]["synced"]
    assert not retry.body["changed"] and retry.body["diff"] == {} and retry.body["audit_id"] is None
    assert remote_update.call_count == 1 and remote_update.call_args.kwargs["title"] == "New"
