"""A discovered hard prerequisite must atomically replace a live claim with DAG waiting."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Thread

import pytest

from dcp.cli.main import main
from dcp.core import Authenticator, TaskSpec
from dcp.core.coordination import CoordinationStore
from dcp.server import create_http_server
from test_batch2_p1_reliability import request
from test_rework_arbitration_ui import _make_app


@pytest.fixture
def app(tmp_path):
    app = _make_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("old", "Pre-existing prerequisite"))
    board.complete_task("demo", "old")
    board.add_task("demo", TaskSpec("B", "Work", depends_on=("old",), owned_paths=("src/b",),
                                    context={"review_reject_count": 1, "worklog": [{"text": "saved"}]}))
    board.add_task("demo", TaskSpec("A", "Goal", depends_on=("B",)))
    for tid in ("C", "D"):
        board.add_task("demo", TaskSpec(tid, tid))
    board.claim_task("demo", "B", owner_thread="current", harness="human")
    return app


def payload(app, **updates):
    claim = app.tasks.get("demo", "B")
    wait = {"task_ids": ["C"], "claim_token": claim.claim_token, "expected_spec_rev": 1,
            "resume_step": "verify", "commit_sha": "a" * 40, **updates}
    return {"dependency_wait": wait, "reason": "Wait for shared schema"}


def patch(app, body):
    return request(app, "PATCH", "tasks/B", body)


def test_atomic_handoff_resume_and_stale_replay(app):
    original = payload(app, task_ids=["C", "C"], notify_on_ready=True)
    r = patch(app, original)
    assert r.status == 200, r.body
    task = app.tasks.get("demo", "B")
    assert task.depends_on == ("old", "C") and task.state == "pending"
    assert not task.claim_token and not task.owner_thread
    assert task.context["worklog"] == [{"text": "saved"}]
    assert task.context["review_reject_count"] == 1
    point = task.context["dependency_resume"]
    assert point["resume_step"] == "verify" and point["commit_sha"] == "a" * 40
    assert point["notify"] == {"harness": "human", "thread": "current"}
    assert task.context["spec_rev"] == 2
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM path_leases WHERE task_id='B'").fetchone()
    events = app.db.list_audit("demo", entity_id="B")
    assert {e["action"] for e in events} >= {"task.update", "task.requeue", "task.dependency_discovered"}
    assert next(e for e in events if e["action"] == "task.requeue")["actor"] == "dependency_discovered"
    assert original["dependency_wait"]["claim_token"] not in json.dumps([events, task.to_dict()])
    assert patch(app, original).status == 409
    response = app.dispatch("GET", "/v1/projects/demo/tasks/next", query={"anchor": "A"})
    assert [r["task_id"] for r in response.body["tasks"]] == ["C"]
    app.tasks.complete_task("demo", "C")
    assert app.tasks.get("demo", "B").state == "ready"
    new = app.tasks.claim_task("demo", "B", owner_thread="next", harness="human")
    assert patch(app, original).status == 409
    assert app.tasks.get("demo", "B").claim_token == new.claim_token
    ctx = app.dispatch("GET", "/v1/projects/demo/tasks/B/context", query={"view": "author"}).body["context"]
    assert ctx["dependency_resume"] == point


@pytest.mark.parametrize("kind", [
    "cycle", "self", "foreign", "unknown", "expired", "token", "spec", "active_fence", "cancelled",
    "malformed", "mix", "bad_message", "private", "unacknowledged",
])
def test_rejected_handoff_has_no_partial_effects(app, kind):
    body = payload(app)
    w = body["dependency_wait"]
    if kind in ("cycle", "self", "foreign", "unknown", "cancelled"):
        if kind == "foreign":
            app.projects.register(replace(app.projects.get("demo").spec, project_id="other", repository_id="other"))
            app.tasks.add_task("other", TaskSpec("X", "foreign"))
        if kind == "cancelled":
            app.tasks.cancel_task("demo", "D")
        w["task_ids"] = ["C", {"cycle": "A", "self": "B", "foreign": "X", "unknown": "missing",
                              "cancelled": "D"}[kind]]
    elif kind == "expired":
        app.tasks.heartbeat_task("demo", "B", claim_token=w["claim_token"], lease_seconds=1, now=1)
    elif kind == "active_fence":
        app.tasks.update_task_context("demo", "B", {"delivery_fence": {"operation_id": "op", "expires_at": 9e10}})
    elif kind == "token":
        w["claim_token"] = "wrong"
    elif kind == "spec":
        w["expected_spec_rev"] = 42
    elif kind == "unacknowledged":
        app.tasks.update_task("demo", "B", title="Revised")
        w["expected_spec_rev"] = 2
    elif kind == "malformed":
        w["expected_spec_rev"] = True
    elif kind == "mix":
        body["depends_on"] = []
    elif kind == "bad_message":
        w["message_id"] = "missing"
    elif kind == "private":
        body["reason"] = w["claim_token"]
    before = app.tasks.get("demo", "B")
    audit = app.db.list_audit("demo", entity_id="B")
    r = patch(app, body)
    assert r.status in (400, 404, 409), r.body
    assert app.tasks.get("demo", "B") == before
    assert app.db.list_audit("demo", entity_id="B") == audit


def test_existing_and_inflight_dependencies_and_message_ack(app):
    msg = CoordinationStore(app.db).send_message("demo", target_task_id="B", kind="request", body="Ready?")
    r = patch(app, payload(app, task_ids=["C", "D"], message_id=msg["message_id"]))
    assert r.status == 200, r.body
    assert r.body["task"]["context"]["dependency_resume"]["message_id"] == msg["message_id"]
    CoordinationStore(app.db).ack_message("demo", msg["message_id"])
    app.tasks.complete_task("demo", "C")
    app.tasks.mark_awaiting_acceptance("demo", "D")
    app.tasks.unblock_due_tasks(project_id="demo", now=9e10)
    assert app.tasks.get("demo", "B").state == "pending"
    app.tasks.cancel_task("demo", "D")
    assert app.tasks.get("demo", "B").state == "pending"


def test_completed_dependency_returns_to_ready_and_concurrent_replay_cannot_requeue_twice(app):
    app.tasks.complete_task("demo", "C")
    body = payload(app)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: patch(app, body).status, range(2))) == [200, 409]
    assert app.tasks.get("demo", "B").state == "ready"
    assert len(app.db.list_audit("demo", entity_id="B", action="task.dependency_discovered")) == 1


def test_write_failure_rolls_back_update_and_release(app, monkeypatch):
    before = app.tasks.get("demo", "B")
    append = app.db.append_audit
    def fail(**kw):
        if kw["action"] == "task.dependency_discovered":
            raise RuntimeError("last statement failed")
        return append(**kw)
    monkeypatch.setattr(app.db, "append_audit", fail)
    from dcp.server.services.task_dependencies import discover_dependencies
    with pytest.raises(RuntimeError, match="last statement"):
        discover_dependencies(app, "demo", "B", payload(app), actor="worker")
    assert app.tasks.get("demo", "B") == before
    with app.db.read() as conn:
        assert conn.execute("SELECT 1 FROM path_leases WHERE task_id='B'").fetchone()


def test_permissions_and_unforgeable_resume_point(app):
    assert request(app, "POST", "tasks", {"title": "bad", "context": {"dependency_resume": {}}}).status == 400
    app.auth = Authenticator.from_dict({"principals": [
        {"name": "reader", "token_env": "AUTH", "scopes": ["tasks:read"], "projects": ["demo"]},
    ]}, environ={"AUTH": "read-only-test-token"})
    denied = app.dispatch("PATCH", "/v1/projects/demo/tasks/B", raw_body=json.dumps(payload(app)).encode(),
                          headers={"authorization": "Bearer read-only-test-token", "content-type": "application/json"})
    assert denied.status == 403
    assert app.tasks.get("demo", "B").state == "claimed"


@pytest.mark.parametrize("remote", [False, True])
def test_wait_for_through_cli(app, capsys, remote):
    body = payload(app)["dependency_wait"]
    server = create_http_server(app, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        target = ["--core-url", f"http://127.0.0.1:{server.server_port}"] if remote else ["--db", str(app.db.path)]
        rc = main([*target, "task", "update", "--project", "demo", "--id", "B", "--wait-for", "C,D",
                   "--claim-token", body["claim_token"], "--expected-spec-rev", "1", "--resume-step", "verify",
                   "--resume-commit", body["commit_sha"], "--notify-on-ready", "--reason", "needs the producer"])
        out = capsys.readouterr()
        assert rc == 0, out.err
        t = json.loads(out.out)["task"]
        assert t["state"] == "pending" and t["depends_on"] == ["old", "C", "D"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_linked_issue_preserves_unsynced_fields_and_failure_budget(tmp_path):
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp
    from test_task_update_and_catalog_governance import _make_project_spec

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    spec = _make_project_spec(tmp_path)
    app.projects.register(replace(spec, config={}))
    app.tasks.add_task("demo", TaskSpec("C", "Prerequisite"))
    app.tasks.add_task("demo", TaskSpec("B", "Work", context={"issue_number": 101}))
    app.tasks.update_task("demo", "B", title="Revised", track_github_drift_fields=frozenset({"title"}))
    app.tasks.claim_task("demo", "B", owner_thread="current", harness="human")
    app.tasks.record_failure("demo", "B", reason="previous build failure")
    r = patch(app, payload(app, expected_spec_rev=2))
    assert r.status == 200, r.body
    task = app.tasks.get("demo", "B")
    assert task.failure_count == 1
    assert task.context["local_edit_drift"]["field_revisions"] == {"title": 1, "depends_on": 2}
    assert "notify" not in task.context["dependency_resume"]
