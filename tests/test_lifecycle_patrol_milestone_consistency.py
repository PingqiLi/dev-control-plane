"""Regression coverage for acceptance stalls, their decision cards, and milestone counts."""

import pytest

from dcp.core import TaskSpec
from dcp.pipeline.milestone_views import compute_milestone_views
from test_milestone_views import _make_project_spec, _make_task_record
from test_patrol import _make_app


START = 10000
HOUR = 3600


def _await_acceptance(app, tid, **context):
    app.tasks.add_task("demo", TaskSpec(task_id=tid, title=tid, context=context), now=START)
    app.tasks.mark_awaiting_acceptance("demo", tid, now=START)


def test_patrol_excludes_parked_evidence_and_manual_acceptance(tmp_path):
    app, spec = _make_app(tmp_path, extra_cfg={"review": {"post_land": {"manual_acceptance_tasks": ["by-id"]}}})
    _await_acceptance(app, "by-id")
    _await_acceptance(app, "by-label", labels=["acceptance:manual"], evidence_wait={"earliest_check_at": START})
    _await_acceptance(app, "no-date", evidence_wait={"reason": "Observe runtime"})
    _await_acceptance(app, "null-date")
    app.tasks.set_evidence_wait("demo", "null-date", reason="Observe runtime", now=START)
    _await_acceptance(app, "empty-wait", evidence_wait={})
    _await_acceptance(app, "past-check", evidence_wait={"earliest_check_at": 0.0})
    _await_acceptance(app, "automated")
    app.tasks.add_task("demo", TaskSpec(task_id="claimed", title="Manual acceptance after delivery",
                                        context={"labels": ["acceptance:manual"]}), now=START)
    app.tasks.claim_task("demo", "claimed", owner_thread="worker", harness="codex", now=START)
    from dcp.pipeline.patrol import board_health
    findings = board_health(app.db, spec, now=START + 48 * HOUR)["findings"]
    stale = {tid for f in findings if f["kind"] == "stale_acceptance_queue" for tid in f["affected_task_ids"]}
    assert stale == {"automated", "empty-wait", "past-check"}


def test_milestone_counts_verifying_separately_from_claimed():
    states = ("done", "awaiting_acceptance", "claimed", "verifying", "ready", "pending", "blocked", "escalated")
    tasks = [_make_task_record(state, state=state) for state in states]
    spec = _make_project_spec(config={"milestone_views": [{"id": "release", "anchor_tasks": list(states)}]})
    view = compute_milestone_views(spec, tasks)["default_view"]
    counts = [view["in_progress" if state == "claimed" else state] for state in states]
    assert counts == [1] * len(states)
    assert sum(counts) == view["total"]
    assert set(view["ready_frontier_ids"]) == {"claimed", "ready"}
    assert view["completion_pct"] == 12.5
    assert view["landed_pct"] == 25
