import pytest

from dcp.core import TaskSpec
from dcp.server.ui import render_attention_section, render_task_details_html
from test_rework_arbitration_ui import _make_app


def assert_waiver_visibility(html, visible):
    assert ('<summary>预审豁免</summary>' in html) == visible
    assert ('<form class="js-pre-land-waiver"' in html) == visible


@pytest.mark.parametrize(("config", "visible"), [
    ({}, False),
    ({"review": {"pre_land": {}}}, False),
    ({"review": {"pre_land": {"mode": "off"}}}, False),
    ({"review": {"pre_land": {"mode": "gated"}}}, True),
    ({"review": {"pre_land": {"mode": "shadow"}}}, True),
])
def test_project_mode_controls_board_and_lazy_waiver(tmp_path, config, visible):
    app = _make_app(tmp_path, config=config)
    app.tasks.add_task("demo", TaskSpec("T-1", "待开发任务"))

    board = app.dispatch("GET", "/ui/projects/demo")
    detail = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert board.status == detail.status == 200
    assert_waiver_visibility(board.raw_bytes.decode(), visible)
    assert_waiver_visibility(detail.body["html"], visible)


@pytest.mark.parametrize(("state", "context", "visible"), [
    ("ready", {}, True),
    ("claimed", {}, True),
    ("escalated", {}, True),
    ("escalated", {"human_signoff_pending": {}}, False),
    ("pending", {}, False),
    ("verifying", {}, False),
    ("awaiting_acceptance", {}, False),
    ("blocked", {}, False),
    ("done", {}, False),
    ("cancelled", {}, False),
])
def test_waiver_requires_eligible_task(state, context, visible):
    task = {"task_id": "T-1", "state": state, "context": context}
    html = render_task_details_html(task, active_pid="demo", task_state_map={}, pre_land_review_enabled=True)
    assert_waiver_visibility(html, visible)
