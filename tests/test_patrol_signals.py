"""Compound consumes historical evidence without mutating the board."""
from dcp.pipeline.patrol import board_health, extract_historical_patterns
from test_patrol import _insert_op, _insert_vrun, _make_app


def test_historical_patterns_count_distinct_commits_tasks_and_runs(tmp_path):
    app, spec = _make_app(tmp_path)
    for i, (tid, sha, verified) in enumerate([("a", "1", True), ("a", "1", True), ("a", "2", True),
                                              ("b", "3", True), ("c", "4", False)]):
        _insert_op(app.db, project_id="demo", operation_id=str(i), aggregate_key=f"task:{tid}", kind="deliver",
                   payload=dict(commit_sha=sha, changed_files_verified=verified, changed_files=["x", "y", "y"]),
                   state="succeeded", created_at=i, updated_at=i)
    for i in range(3):
        _insert_vrun(app.db, project_id="demo", run_id=f"r{i}", aggregate_key=f"task:{i}", commit_sha=str(i),
                     status="failed", summary={"wiring_check_failed": i < 2}, created_at=i, updated_at=i)
    with app.db.read() as conn:
        changes = conn.total_changes
    data = extract_historical_patterns(app.db, "demo")
    assert data["high_churn_files"] == [{"path": "x", "commit_count": 3}, {"path": "y", "commit_count": 3}]
    assert data["coupled_files"] == [{"files": ["x", "y"], "task_count": 2}]
    assert data["recurring_wiring_failures"] == [{"pattern": "wiring_check_failed", "aggregate_keys": ["task:0", "task:1"], "run_ids": ["r0", "r1"], "count": 2}]
    assert board_health(app.db, spec)["findings"] == []
    with app.db.read() as conn:
        assert conn.total_changes == changes


def test_same_wiring_rule_in_acceptance_and_delivery(tmp_path):
    from dcp.core import TaskSpec

    app, _ = _make_app(tmp_path)
    guard = {"rule": "route_registration", "ok": False}
    app.tasks.add_task("demo", TaskSpec("a", "a"))
    app.tasks.update_task_context("demo", "a", {"last_acceptance_review": {"wiring_guard": guard}})
    _insert_op(app.db, project_id="demo", operation_id="gate", aggregate_key="task:b", kind="deliver",
               payload={}, state="failed", result={"wiring_guard": guard}, created_at=1, updated_at=1)
    pattern, = extract_historical_patterns(app.db, "demo")["recurring_wiring_failures"]
    assert pattern["pattern"] == "route_registration"
    assert pattern["count"] == 2
    assert pattern["aggregate_keys"] == ["task:a", "task:b"]
