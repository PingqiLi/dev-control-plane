import pytest

from dcp.core import TaskSpec
from test_rework_arbitration_ui import _make_app


def test_complete_reworked_task_clears_active_rework_and_preserves_history(tmp_path):
    board = _make_app(tmp_path).tasks
    history = {
        "completion_summary": {"commit_sha": "head"},
        "recent_commits": [{"sha": "head"}],
        "last_acceptance_review": {"verdict": "reject"},
    }
    board.add_task("demo", TaskSpec("A", "Upstream", context={
        **history,
        "rework_priority": True,
        "locked_rework_findings": [{"path": "src/example.py"}],
        "rework_arbitration_meta": {"round": 1},
    }))
    board.claim_task("demo", "A", owner_thread="worker", harness="human")

    task, _ = board.complete_task("demo", "A")

    assert task.state == "done"
    assert task.context["rework_priority"] is False
    assert "locked_rework_findings" not in task.context
    assert "rework_arbitration_meta" not in task.context
    for key, value in history.items():
        assert task.context[key] == value


@pytest.mark.parametrize("state", [
    "done", "claimed", "awaiting_acceptance", "pending", "blocked",
    "ready", "verifying", "escalated", "cancelled",
])
def test_upstream_summary_is_visible_only_when_done(tmp_path, state):
    board = _make_app(tmp_path).tasks
    summary = {"commit_sha": "head"}
    board.add_task("demo", TaskSpec("A", "Upstream", context={
        "completion_summary": summary,
        "rework_priority": state == "claimed",
    }))
    board.add_task("demo", TaskSpec("B", "Downstream", depends_on=("A",)))
    # Hold the stored summary constant across states to isolate the downstream view.
    with board.db.write() as conn:
        conn.execute("UPDATE tasks SET state = ? WHERE project_id = ? AND task_id = ?", (state, "demo", "A"))

    upstream = board.build_task_context("demo", "B")["upstream_dependencies"]["A"]

    assert upstream["state"] == state
    if state == "done":
        assert upstream["summary"] == summary
    else:
        assert upstream["summary"] is None
