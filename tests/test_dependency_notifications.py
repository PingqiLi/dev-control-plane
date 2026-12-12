"""Readiness notifications are hints, never grants of ownership."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.cli.main import main
from dcp.core import ConflictError, TaskSpec
from dcp.core import coordination
from test_batch2_p1_reliability import request
from test_self_converging_acceptance import _make_app, _prep_awaiting, _settle


@pytest.fixture
def app(tmp_path):
    app = _make_app(tmp_path)
    for tid in ("one", "two", "work", "rival"):
        paths = ("src/shared.py",) if tid in ("work", "rival") else (f"src/{tid}.py",)
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=paths))
    return app


def handoff(app, *, notify=True, linked=True, owner="coordinator"):
    task = app.tasks.claim_task("demo", "work", owner_thread=owner, harness="generic")
    wait = {"task_ids": ["one", "two"], "claim_token": task.claim_token, "expected_spec_rev": 1,
            "resume_step": "verify", "notify_on_ready": notify}
    if linked:
        msg = app.coordination.send_message("demo", target_task_id="one", from_task_id="work",
                                           claim_token=task.claim_token, kind="request", body="need schema")
        wait["message_id"] = msg["message_id"]
    r = request(app, "PATCH", "tasks/work", {"dependency_wait": wait})
    assert r.status == 200, r.body
    return wait.get("message_id")


def notices(app):
    return app.coordination.list_inbox("demo", task_id="work", target_owner_thread="coordinator")


@pytest.mark.parametrize("acceptance", [False, True])
def test_last_dependency_is_the_only_wake_and_replay_is_safe(app, acceptance):
    mid = handoff(app)
    app.tasks.complete_task("demo", "one")
    assert not notices(app)
    if acceptance:
        _prep_awaiting(app, "two", "b" * 40)
        assert not notices(app)
        status, result = _settle(app, "two", verdict="pass", findings=[])
        assert status == 200, result
    else:
        app.tasks.complete_task("demo", "two")
    app.tasks.sync_dependency_states("demo")
    msg, = notices(app)
    assert msg["in_reply_to"] == mid
    assert msg["target_harness"] == "generic"
    assert app.tasks.get("demo", "work").state == "ready"
    notice = app.coordination.read_message("demo", msg["message_id"])
    assert "dcp task context" in notice["body"]
    assert notice["metadata"]["status"] == "recheck"
    assert "claim_token" not in str(notice)
    assert app.coordination.claim_deliveries(owner_threads=["other"]) == []
    wake, = app.coordination.claim_deliveries(owner_threads=["coordinator"])
    assert wake["message_id"] == msg["message_id"]
    assert app.coordination.claim_deliveries(owner_threads=["coordinator"]) == []


def test_no_implicit_return_address(app):
    handoff(app, notify=False)
    app.tasks.complete_task("demo", "one")
    app.tasks.complete_task("demo", "two")
    assert app.tasks.get("demo", "work").state == "ready"
    assert not notices(app)
    assert not app.coordination.claim_deliveries(owner_threads=["coordinator"])


def test_rollback_never_publishes_to_relay(app):
    handoff(app, linked=False)
    app.tasks.complete_task("demo", "one")
    with pytest.raises(RuntimeError, match="rollback"):
        with app.db.write() as conn:
            app.tasks.complete_task("demo", "two", conn=conn)
            assert conn.execute("SELECT COUNT(*) FROM task_messages").fetchone()[0] == 1
            with ThreadPoolExecutor(1) as pool:
                assert pool.submit(notices, app).result(timeout=5) == []
            raise RuntimeError("rollback")
    assert app.tasks.get("demo", "work").state == "pending"
    assert not notices(app)
    app.tasks.complete_task("demo", "two")
    assert len(notices(app)) == 1


def test_mailbox_failure_preserves_completion_and_records_fallback(app, monkeypatch):
    handoff(app, linked=False)
    app.tasks.complete_task("demo", "one")
    monkeypatch.setattr(coordination, "MAX_ACTIVE_MESSAGES_PER_PROJECT", 0)
    completed, ready = app.tasks.complete_task("demo", "two")
    assert completed.state == "done" and ready == ["work"]
    assert app.tasks.get("demo", "work").state == "ready"
    assert not notices(app)
    audit, = app.db.list_audit("demo", action="task.dependency_wake_failed")
    assert audit["entity_id"] == "work" and audit["diff"]["error"] == "CapacityError"
    assert app.tasks.sync_dependency_states("demo")["promoted_to_ready"] == []


def test_transfer_and_expiry_only_invalidate_wake(app):
    handoff(app)
    app.tasks.complete_task("demo", "one")
    app.tasks.complete_task("demo", "two")
    msg, = notices(app)
    expired = app.coordination.read_message("demo", msg["message_id"], now=msg["expires_at"] + 1)
    assert expired["metadata"]["status"] == "expired"
    other = app.tasks.claim_task("demo", "work", owner_thread="replacement", harness="generic")
    assert not notices(app)
    assert not app.coordination.claim_deliveries(owner_threads=["coordinator", "replacement"])
    old = app.coordination.read_message("demo", msg["message_id"])
    assert old["metadata"]["status"] == "stale"
    assert app.tasks.get("demo", "work").claim_token == other.claim_token


def test_metadata_rechecks_contract_and_paths_after_ack(app, capsys):
    handoff(app)
    app.tasks.update_task("demo", "one", exploratory_acceptance=["Check a changed interface"])
    app.tasks.complete_task("demo", "one")
    app.tasks.complete_task("demo", "two")
    msg, = notices(app)
    app.tasks.claim_task("demo", "rival", owner_thread="other", harness="generic")
    rc = main(["--db", str(app.db.path), "msg", "read", "--id", msg["message_id"], "--ack", "--project", "demo"])
    output = capsys.readouterr()
    assert rc == 0, output.err
    packet = json.loads(output.out)
    assert packet["message"]["metadata"]["changed_contract_ids"] == ["one"]
    assert packet["message"]["metadata"]["status"] == "contract_changed"
    assert "task context" in packet["next_action"]
    assert app.tasks.get("demo", "work").state == "ready"
    with pytest.raises(ConflictError, match="path lease conflict"):
        app.tasks.claim_task("demo", "work", owner_thread="coordinator", harness="generic")


def test_messages_and_timeout_are_not_release_decisions(app, capsys):
    mid = handoff(app)
    assert main(["--db", str(app.db.path), "msg", "wait", "--project", "demo", "--reply-to", mid,
                 "--timeout", "0"]) != 0
    assert "msg read" in json.loads(capsys.readouterr().err)["next_action"]
    app.coordination.ack_message("demo", mid)
    app.coordination.reply_message("demo", mid, body="will do")
    claim = app.tasks.claim_task("demo", "one", owner_thread="other", harness="generic")
    app.tasks.release_task_paths("demo", "one", paths=["src/one.py"], claim_token=claim.claim_token)
    assert app.tasks.get("demo", "work").state == "pending"
    assert not notices(app)


def test_requeue_while_pending_does_not_inherit_previous_wake_registration(app):
    handoff(app, linked=False)
    old = app.tasks.get("demo", "work")
    # Simulate a replaced registration by advancing the generation through a new owner.
    app.tasks.update_task("demo", "work", depends_on=())
    claim = app.tasks.claim_task("demo", "work", owner_thread="successor", harness="generic")
    app.tasks.update_task("demo", "work", depends_on=("one", "two"))
    released = app.tasks.requeue_task("demo", "work", expected_claim_token=claim.claim_token)
    assert released.context["owner_gen"] > old.context["owner_gen"]
    app.tasks.complete_task("demo", "one")
    app.tasks.complete_task("demo", "two")
    assert app.tasks.get("demo", "work").state == "ready"
    assert not app.coordination.claim_deliveries(owner_threads=["coordinator", "successor"])


def test_notification_insert_error_rolls_back_only_the_notice(app, monkeypatch):
    handoff(app, linked=False)
    app.tasks.complete_task("demo", "one")
    send = coordination.CoordinationStore._send_in_tx
    def fail_after_insert(*args, **kwargs):
        send(*args, **kwargs)
        raise RuntimeError("simulated mailbox failure")
    monkeypatch.setattr(coordination.CoordinationStore, "_send_in_tx", staticmethod(fail_after_insert))
    app.tasks.complete_task("demo", "two")
    assert app.tasks.get("demo", "work").state == "ready"
    assert not notices(app)
    with app.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_messages").fetchone()[0] == 0


@pytest.mark.parametrize("value", [42, ["verify"], {"step": "verify"}, False])
@pytest.mark.parametrize("field", ["resume_step", "reason"])
def test_invalid_handoff_field_never_creates_a_wake(app, field, value):
    task = app.tasks.claim_task("demo", "work", owner_thread="coordinator", harness="generic")
    wait = {"task_ids": ["one"], "claim_token": task.claim_token, "expected_spec_rev": 1,
            "resume_step": "test", "notify_on_ready": True}
    body = {"dependency_wait": wait}
    (body if field == "reason" else wait)[field] = value
    assert request(app, "PATCH", "tasks/work", body).status == 400
    app.tasks.complete_task("demo", "one")
    assert not notices(app)
    assert app.tasks.get("demo", "work").claim_token == task.claim_token


def test_interface_label_change_without_spec_bump_invalidates_checkpoint(app):
    app.tasks.update_task("demo", "one", add_labels=["provides:bus@1"])
    mid = handoff(app)
    before = app.tasks.get("demo", "one").context.get("spec_rev", 1)
    app.tasks.update_task("demo", "one", remove_labels=["provides:bus@1"], add_labels=["provides:bus@2"])
    assert app.tasks.get("demo", "one").context.get("spec_rev", 1) == before
    app.tasks.complete_task("demo", "one")
    app.tasks.complete_task("demo", "two")
    response = request(app, "GET", f"messages/{mid}/reply")
    notice = response.body["reply"]
    assert notice["metadata"]["status"] == "contract_changed"
    assert notice["metadata"]["changed_contract_ids"] == ["one"]
    assert "Recheck the affected interfaces" in notice["body"]
