"""Terminal tasks, prerequisite progress and both directions of board navigation."""

import re
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from dcp.core import TaskSpec
from dcp.server.ui.scorecard import _scorecard_node, _render_goal_scorecard
from test_rework_arbitration_ui import _make_app


def task(tid, state="ready", deps=(), **context):
    return dict(task_id=tid, state=state, depends_on=deps, title=f"任务 {tid}", context=context)


@pytest.mark.parametrize("group", [None, "group"])
def test_catalog_bindings_and_external_siblings(group):
    tasks = {t["task_id"]: t for t in [
        task("T-29"), task("gh-2151"), task("BUILD-3", issue_number=42),
    ]}
    tasks["BUILD-3"].update(state="awaiting_acceptance", title="#42 Roadmap: 验证 <交付>")
    node = dict(id="node", code="BUILD-02", tasks=["T-29", "gh-2151"], issues=[2151, 42, 9999])
    accepted = dict(node, accepted=True, id="accepted")
    catalog = dict(groups=[dict(id="group", nodes=[node, accepted])], post_gate_gaps=[node])
    html = _render_goal_scorecard(catalog, project="demo", repo="org/demo", signoff=set(),
                                  group_id=group, records="", tasks_by_id=tasks)
    # Scorecard fragments use HTML boolean attributes.
    root = ET.fromstring(html.replace(" open>", ' open="open">'))
    assert root.find('.//span[@class="badge score-role-badge"]').text == "验收目标"
    trees = root.findall('.//div[@class="score-task-tree"]')
    assert len(trees) == 2  # pending + accepted in group view, pending + post-gate in summary
    for tree in trees:
        anchors = tree.findall('.//a[@class="score-task-link js-jump-task"]')
        assert sorted(a.get("data-jump-task-id") for a in anchors) == sorted(tasks)
        for a in anchors:
            assert a.get("href") == "/ui/projects/demo?view=tasks&task=" + a.get("data-jump-task-id")
        semantic = tree.find('.//a[@data-jump-task-id="BUILD-3"]')
        assert semantic.find('span[@class="badge st-pending"]').text == "验收状态待确认"
        assert semantic.find("code").text == "BUILD-3"
        assert semantic.find('span[@class="score-task-title"]').text == "验证 <交付>"
        assert not tree.findall(".//a//a")
        external = tree.findall('.//a[@class="score-gh-ext"]')
        assert {a.get("href") for a in external} == {f"https://github.com/org/demo/issues/{n}" for n in (42, 2151, 9999)}
        for a in external:
            assert a.get("target") == "_blank" and a.get("rel") == "noopener"
            assert a.get("aria-label") == "在 GitHub 打开 " + a.text.split()[-1]
        for tid, num in [("gh-2151", 2151), ("BUILD-3", 42)]:
            row = tree.find(f'.//a[@data-jump-task-id="{tid}"]/..')
            assert row.find('a[@class="score-gh-ext"]').text == f"↗ #{num}"
    no_repo = _scorecard_node(node, project="demo", repo="", signoff=set(), tasks_by_id=tasks)
    assert "<span>#9999</span>" in no_repo and "score-gh-ext" not in no_repo


def test_cycle_diamond_sibling_cancelled_and_fold_boundaries():
    tasks = [task("T-29", deps=["RUN", "SIDE", "DONE", "CANCEL", "missing"]),
             task("SIDE"), task("RUN", "claimed", ["DONE", "T-29", "WAIT", "SIDE"]),
             task("DONE", "done"), task("CANCEL", "cancelled"), task("WAIT", deps=["RUN"])]
    for i in range(5):
        tasks[0]["depends_on"].append(f"P-{i}")
        tasks.append(task(f"P-{i}", "pending"))
    node = dict(id="goal", tasks=["T-29", "SIDE"])
    html = _scorecard_node(node, project="demo", repo="", signoff=set(),
                           tasks_by_id={t["task_id"]: t for t in tasks})
    root = ET.fromstring(html)
    box = root.find('.//div[@class="score-l2-box"]')
    assert box.find("div").text == "前置子任务 1/8 已完成 · 仅剩 7 项"
    direct = box.findall('./ul/li/a')
    assert len(direct) == 5 and direct[0].get("data-jump-task-id") == "RUN"
    done = box.find('details[@class="score-l2-done-fold"]')
    assert "open" not in done.attrib and done.find("summary").text == "查看 1 项已完成前置"
    assert done.find(".//a").get("data-jump-task-id") == "DONE"
    links = box.findall(".//a")
    assert sorted(a.get("data-jump-task-id") for a in links) == sorted(["RUN", "WAIT", "DONE", *(f"P-{i}" for i in range(5))])
    for a in links:
        assert a.get("class") == "score-l2-link js-jump-task"
        assert a.get("href") == "/ui/projects/demo?view=tasks&task=" + a.get("data-jump-task-id")


def test_reverse_paths_ssr_and_lazy_endpoint(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    for tid, deps in [("PRE-1", ()), ("MID-2", ("PRE-1",)), ("BUILD-29", ("MID-2",))]:
        app.tasks.add_task("demo", TaskSpec(tid, f"任务 {tid}", depends_on=deps))
    node = dict(id="gate/A", code="BUILD-02", tasks=["BUILD-29"])
    alignments = {
        "PRE-1": dict(track="goal", blocks_goal_tasks=["MID-2"]),
        "MID-2": dict(track="goal", blocks_goal_tasks=["BUILD-29"]),
        "BUILD-29": dict(track="goal", unaccepted_items=[node]),
    }
    progress = app._progress_with_overall

    def with_catalog(*args):
        return dict(progress(*args), goal_catalog=dict(groups=[dict(id="g 1", nodes=[node])]),
                    _task_alignment=alignments)
    monkeypatch.setattr(app, "_progress_with_overall", with_catalog)
    board = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert 'data-goal-tip="目标 BUILD-02 ← 阻塞 BUILD-29"' in board
    goal = 'class="detail-goal-link" href="/ui/projects/demo?view=scorecard&amp;group=g%201#score-node-gate%2FA"'
    anchor = 'href="/ui/projects/demo?view=tasks&amp;task=BUILD-29" data-jump-task-id="BUILD-29"'
    for tid in ("PRE-1", "BUILD-29"):
        card = board.split(f'<article class="task-card" tabindex="0" data-task-id="{tid}"', 1)[1].split("</article>", 1)[0]
        response = app.dispatch("GET", f"/ui/api/projects/demo/tasks/{tid}/detail")
        assert response.status == 200
        for details in (card, response.body["html"]):
            assert goal in details
            if tid == "PRE-1":
                assert "所属验收路径（前置子任务 · L2）" in details and anchor in details


def test_shared_prerequisite_links_to_each_distinct_anchor_and_goal():
    from dcp.server.ui.details import render_task_details_html
    from dcp.server.ui.task_tree import GoalNavigation

    tasks = {t["task_id"]: t for t in [
        task("PRE"), task("A", deps=["PRE"]), task("B", deps=["PRE"], issue_number=23),
    ]}
    catalog = dict(groups=[
        dict(id="first", nodes=[dict(id="one", tasks=["A"])]),
        dict(nodes=[dict(id="two", issues=[23])]),
    ])
    nav = GoalNavigation(catalog, tasks)
    html = render_task_details_html(tasks["PRE"], active_pid="demo", task_state_map={}, navigation=nav)
    assert 'href="/ui/projects/demo?view=scorecard&amp;group=first#score-node-one"' in html
    assert 'href="/ui/projects/demo?view=scorecard#score-node-two"' in html
    for tid in ("A", "B"):
        assert html.count(f'data-jump-task-id="{tid}"') == 1
    assert nav.tooltip("PRE") == "目标 one ← 阻塞 A；目标 two ← 阻塞 B"


@pytest.mark.parametrize("group_by", ["status", "domain", "milestone"])
def test_all_ready_and_cancelled_deep_link(tmp_path, group_by):
    tasks = {"A": task("A", deps=["B", "C"]), "B": task("B", "done"), "C": task("C", "cancelled")}
    tree = _scorecard_node(dict(id="goal", tasks=["A"]), project="demo", repo="", signoff=set(), tasks_by_id=tasks)
    assert "前置子任务 1/1 已完成 · 全部就绪" in tree and 'data-jump-task-id="C"' not in tree
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("C", "Cancelled anchor"))
    app.tasks.cancel_task("demo", "C")
    card = '<article class="task-card" tabindex="0" data-task-id="C"'
    assert card not in app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    page = app.dispatch("GET", "/ui/projects/demo", query={"view": "tasks", "task": "C", "group_by": group_by})
    assert page.raw_bytes.decode().count(card) == 1


def test_jump_handler_navigates_missing_card_and_group_page():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    path = Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/app.js"
    subprocess.run([node, "--check", path], check=True)
    js = path.read_text()
    handler = js[js.index('    const jumpTaskBtn ='):].split('\n  });', 1)[0]
    subprocess.run([node, "-e", '''
const assert = require("node:assert/strict");
function exercise(card, group, href) {
  const calls = [];
  const window = {location: {assign: url => calls.push(url)}};
  const findTaskCard = () => card;
  const button = {dataset: {jumpTaskId: "a/b"}, closest: () => group, getAttribute: () => href};
  const e = {target: {closest: () => button}, preventDefault() {}, stopPropagation() {}};
  (() => {
''' + handler + '''
  })();
  return calls;
}
assert.deepEqual(exercise(null, false, "/task"), ["/task"]);
assert.deepEqual(exercise(null, false, null), ["?view=tasks&task=a%2Fb"]);
assert.deepEqual(exercise({}, true, "/task"), ["/task"]);

'''], check=True)


@pytest.mark.parametrize("desktop", [True, False])
def test_reveal_unfilters_expands_and_opens_task(desktop):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    js = (Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/app.js").read_text()
    reveal = js[js.index("  function revealTask(card)"):].split("\n  }\n", 1)[0] + "\n  }"
    subprocess.run([node, "-e", reveal + '''
const assert = require("node:assert/strict");
const desktop = process.argv[1] === "desktop";
const isDesktopShell = () => desktop;
const effectiveLayoutMode = () => desktop ? "board" : "list";
const CSS = {escape: x => x};
const statusSelect = {value: "ready"}, scopeSelect = {value: "goal"}, searchInput = {value: "old"};
const applyFilters = () => assert.deepEqual(
  [statusSelect.value, scopeSelect.value, searchInput.value], ["all", "all", ""]
);
const group = {tagName: "DETAILS", open: false};
const fold = {tagName: "DETAILS", open: false};
const details = {open: false};
let scrolled, flashed, inspected;
const card = {
  dataset: {taskId: "PRE", state: "ready"}, classList: {contains: () => true},
  parentElement: group, querySelector: () => details, scrollIntoView() { scrolled = this; }
};
const kanban = {parentElement: fold, scrollIntoView() { scrolled = this; }};
const kanbanBoardEl = {querySelector: () => kanban};
const flashFocusElement = target => { flashed = target; };
const openInspectorForCard = (source, visible) => { inspected = [source, visible]; };
revealTask(card);
assert.equal(scrolled, desktop ? kanban : card);
assert.equal(flashed, scrolled);
assert.equal((desktop ? fold : group).open, true);
if (desktop) assert.deepEqual(inspected, [card, kanban]);
else assert.equal(details.open, true);
''', "desktop" if desktop else "mobile"], check=True)


def test_alignment_and_references_match_l1_count():
    node = dict(id="goal", code="G", issues=[42, 99], tasks=["A", "C"])
    alignment = {"unaccepted_items": [node]}
    tasks = {t["task_id"]: t for t in [
        task("A", "done", issue_number=42, goal_alignment=alignment),
        task("T-ALIGN", goal_alignment=alignment), task("C", "cancelled"),
    ]}
    html = _render_goal_scorecard(dict(groups=[dict(id="g", nodes=[node])]), project="demo",
                                  repo="org/demo", signoff=set(), group_id="g", records="", tasks_by_id=tasks)
    root = ET.fromstring(html.replace(" open>", ' open="open">'))
    assert "关联任务 1/2" in html
    assert [a.get("data-jump-task-id") for a in root.findall(
        './/div[@class="score-l1-row"]/a[@data-jump-task-id]'
    )] == ["A", "T-ALIGN"]
    refs = root.findall('.//div[@class="score-reference muted"]/a')
    assert {a.get("href") for a in refs} == {
        "/ui/projects/demo?view=tasks&task=C", "https://github.com/org/demo/issues/99",
    }


def test_reverse_paths_through_siblings_and_across_nodes():
    from dcp.server.ui.details import render_task_details_html
    from dcp.server.ui.task_tree import GoalNavigation

    first = dict(id="N1", tasks=["A", "B"])
    second = dict(id="N2", tasks=["A"])
    tasks = {t["task_id"]: t for t in [
        task("A", deps=["B"]), task("B", deps=["P", "C"]), task("P"), task("C", "cancelled"),
    ]}
    nav = GoalNavigation(dict(groups=[dict(id="g", nodes=[first, second])]), tasks)
    tree = _scorecard_node(first, project="demo", repo="", signoff=set(), tasks_by_id=tasks)
    boxes = ET.fromstring(tree).findall('.//div[@class="score-l2-box"]')
    assert [[a.get("data-jump-task-id") for a in box.findall(".//a")] for box in boxes] == [["P"], ["P"]]
    assert set(nav.anchors["P"]) == {"A", "B"}
    assert "C" not in nav.anchors
    html = render_task_details_html(tasks["B"], active_pid="demo", task_state_map={}, navigation=nav)
    direct, indirect = html.split("所属验收路径（前置子任务 · L2）")
    assert "#score-node-N1" in direct
    assert "#score-node-N2" in indirect and "#score-node-N1" not in indirect
    assert 'data-jump-task-id="A"' in indirect
    assert nav.tooltip("B") == "目标 N2 ← 阻塞 A"


@pytest.mark.parametrize("catalog", [None, {"groups": [{"id": "g", "nodes": [{"id": "other"}]}]}])
def test_retired_goal_reference_is_plain_text(catalog):
    from dcp.server.ui.details import render_task_details_html
    from dcp.server.ui.task_tree import GoalNavigation

    tasks = {"A": task("A", deps=["P"], goal_alignment={"unaccepted_items": [{"id": "old", "code": "H"}]}),
             "P": task("P")}
    nav = GoalNavigation(catalog, tasks)
    for t in tasks.values():
        html = render_task_details_html(t, active_pid="demo", task_state_map={}, navigation=nav)
        assert '<code class="tid">H</code>' in html and "detail-goal-link" not in html


def test_mobile_external_link_touch_target():
    css = (Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/app.css").read_text()
    rules = re.findall(r"@media\s*\(max-width: 640px\)\s*\{((?:[^{}]|\{[^{}]*\})*)\}", css)
    properties = re.findall(r"\.score-gh-ext\s*\{([^}]+)\}", "\n".join(rules))
    assert {"min-width: 44px", "min-height: 44px", "display: inline-flex",
            "align-items: center", "justify-content: center"} <= {
                entry.strip() for rule in properties for entry in rule.split(";")}


@pytest.mark.parametrize("origin", ["scorecard", "inbox"])
def test_jump_history_restores_origin_prior_task_and_refresh(origin):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    js = (Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/app.js").read_text()
    handler = js[js.index("    const jumpTaskBtn ="):].split("\n  });", 1)[0]
    routing = js[js.index("  let inlineUrlDetails"):js.index("  // Overview shortcut")]
    subprocess.run([node, "-e", '''
const assert = require("node:assert/strict");
const origin = process.argv[1];
const start = "https://example.org/ui/projects/demo?view=" + origin + "#goal-scorecard";
const entries = [start];
let index = 0, pop, selectedTaskId = null;
const document = {body: {dataset: {}}, getElementById: () => null};
const window = {
  get location() { return new URL(entries[index]); },
  history: {
    replaceState(_, __, url) { entries[index] = url.href; },
    pushState(_, __, url) { entries.splice(++index, Infinity, url.href); },
  },
  addEventListener(name, cb) { assert.equal(name, "popstate"); pop = cb; }
};
const savedView = "", isDesktopShell = () => true;
const mobileDetail = null, statusSelect = null, scopeSelect = null, searchInput = null;
const writeBoardUrl = () => {};
const closeInspector = opts => { assert.ok(opts.preserveUrl); selectedTaskId = null; };
const setActiveView = (view, opts) => { assert.ok(opts.skipPersistView); document.body.dataset.view = view; };
const findTaskCard = tid => ({dataset: {taskId: tid}});
const revealTask = card => { selectedTaskId = card.dataset.taskId; };
function jump(destination) {
  const btn = {dataset: {jumpTaskId: destination}, closest: () => null};
  const e = {target: {closest: () => btn}, preventDefault() {}, stopPropagation() {}};
''' + handler + '''
}
''' + routing + '''
function check(view, task) {
  assert.equal(document.body.dataset.view, view);
  assert.equal(selectedTaskId, task);
  assert.equal(window.location.searchParams.get("view"), view);
  assert.equal(window.location.searchParams.get("task"), task);
}
jump("A");
jump("B / 2");
jump("B / 2");
assert.equal(entries.length, 3);
assert.equal(window.location.hash, "");
check("tasks", "B / 2");
selectedTaskId = null;
restoreUrlSelection();
check("tasks", "B / 2");
index--; pop(); check("tasks", "A");
index--; pop(); check(origin, null);
assert.equal(window.location.href, start);
index++; pop(); check("tasks", "A");
''', origin], check=True)
