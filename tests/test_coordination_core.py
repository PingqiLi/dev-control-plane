"""Mailbox persistence, public ownership generations and pull-delivery transitions."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.core import (
    CapacityError, ConflictError, CoordinationStore, NotFoundError, ProjectRegistry, ProjectSpec,
    StaleClaimError, StateDB, TaskBoard, TaskSpec, ValidationError, sanitize_public_task_context,
)
from dcp.core import coordination


@pytest.fixture
def mailbox(tmp_path):
    db = StateDB(tmp_path / "state.db")
    board = TaskBoard(db)
    for project in ("one", "two"):
        ProjectRegistry(db).register(ProjectSpec(project, "local", "localhost", project, f"org/{project}",
                                                "main", "generic.v1"))
        for task in ("sender", "target"):
            board.add_task(project, TaskSpec(task_id=task, title=task), now=90)
            board.claim_task(project, task, owner_thread=task, harness="local", now=95, lease_seconds=100)
    return CoordinationStore(db), board


def test_mailbox_round_trip_and_reverse_routing(mailbox):
    store, board = mailbox
    fields = dict(target_task_id="target", from_task_id="sender", body="first\n第二行", subject="Question",
                  kind="request", from_principal="agent", from_thread="sender", from_harness="local", message_id="m1")
    original = store.send_message("one", **fields, now=100)
    assert original["target_owner_thread"] == "target"
    assert original["target_owner_gen"] == original["from_owner_gen"] == 1
    assert original["target_harness"] == "local"
    assert board.get("one", "target").claim_token not in str(original)
    assert store.send_message("one", **fields, now=110) == dict(
        original, idempotent_replay=True, ttl_remaining_seconds=3590,
    )
    with pytest.raises(ConflictError):
        store.send_message("one", **dict(fields, from_principal="other"), now=110)
    with pytest.raises(ConflictError):
        store.send_message("two", **fields, now=110)
    store = CoordinationStore(StateDB(store.db.path))
    summary, = store.list_inbox("one", task_id="target", target_harness="local", target_owner_thread="target", now=120)
    assert summary["message_id"] == "m1" and summary["ttl_remaining_seconds"] == 3580
    assert "body" not in summary and "m1" in summary["read_cmd"] and "reply" in summary["reply_cmd"]
    assert store.list_inbox("one", target_harness="other", now=120) == []
    assert store.list_inbox("two", now=120) == []
    with pytest.raises(NotFoundError):
        store.read_message("two", "m1", now=120)
    reply = store.reply_message("one", "m1", body="answer", from_task_id="target", now=125)
    assert (reply["target_task_id"], reply["in_reply_to"], reply["kind"]) == ("sender", "m1", "reply")
    assert store.read_message("one", "m1", now=130)["body"] == fields["body"]
    assert store.ack_message("one", "m1", actor="operator", now=130)["state"] == "acked"
    assert not store.list_inbox("one", task_id="target", now=131)
    assert store.list_inbox("one", task_id="target", include_read=True, now=131)[0]["message_id"] == "m1"


def test_body_ttl_and_target_validation(mailbox):
    store, _ = mailbox
    send = dict(target_task_id="target", body="😀" * 4096, ttl_seconds=60)
    assert store.send_message("one", **send, now=0)["expires_at"] == 60
    for change in [dict(body=send["body"] + "x"), dict(subject="x" * 241), dict(ttl_seconds=59),
                   dict(ttl_seconds=7 * 86400 + 1), dict(ttl_seconds=float("nan")), dict(kind="invalid")]:
        with pytest.raises(ValidationError):
            store.send_message("one", **dict(send, **change), now=0)
    with pytest.raises(NotFoundError):
        store.send_message("one", **dict(send, target_task_id="missing"), now=0)
    note = store.send_message("one", **send, now=1)
    with pytest.raises(ValidationError):
        store.reply_message("one", note["message_id"], body="no return address", now=2)
    assert store.check_commitment_window("one", note["message_id"], now=2)["reason"] == "not_commitment"


@pytest.mark.parametrize("change", [
    {"scope": ""}, {"not_after": 90}, {"not_before": True}, {"not_after": float("inf")},
    {"not_before": "invalid"}, {"extra": "field"}, {"verify_cmd": ["cmd"]},
])
def test_commitments_are_strict(mailbox, change):
    store, _ = mailbox
    window = {"scope": "reserved time", "not_before": 90, "not_after": 1000, **change}
    with pytest.raises(ValidationError):
        store.send_message("one", target_task_id="target", body="promise", kind="commitment", commitment=window, now=100)
    del window["scope"]
    with pytest.raises(ValidationError):
        store.send_message("one", target_task_id="target", body="promise", kind="commitment", commitment=window, now=100)


def test_commitment_window_and_generation(mailbox):
    store, board = mailbox
    window = dict(scope="reserved time", not_before="1970-01-01T01:02:00+01:00", not_after=600,
                  timezone="UTC", verify_cmd="check")
    msg = store.send_message("one", target_task_id="target", from_task_id="sender", message_id="promise",
                             body="promise", kind="commitment", commitment=window, now=100)
    assert msg["commitment"]["not_before_ts"] == 120
    def check(now, minutes=1):
        return store.check_commitment_window("one", "promise", min_minutes=minutes, now=now)
    assert not check(105)["ok"] and check(105)["starts_in_minutes"] == .25
    assert check(120, 8)["ok"] and check(120)["remaining_minutes"] == 8
    assert not check(121, 8)["ok"]
    with pytest.raises(ValidationError):
        sanitize_public_task_context({"owner_gen": 9})
    board.expire_task_leases(project_id="one", now=195)
    claimed = board.claim_task("one", "sender", harness="local", owner_thread="sender", now=196)
    assert claimed.context["owner_gen"] == 3
    assert not check(196)["ok"] and not check(196)["owner_gen_valid"]
    assert check(3700)["reason"] == "expired"


def test_hard_message_bound_and_opportunistic_cleanup(mailbox, monkeypatch):
    store, _ = mailbox
    monkeypatch.setattr(coordination, "MAX_ACTIVE_MESSAGES_PER_PROJECT", 2)
    def send(mid, now=100):
        return store.send_message("one", target_task_id="target", body="content", message_id=mid,
                                  ttl_seconds=60, now=now)
    send("m1")
    send("m2")
    assert send("m1")["idempotent_replay"]
    with pytest.raises(CapacityError):
        send("m3")
    for i in range(10):
        mid = f"new-{i}"
        send(mid, 160)
        store.ack_message("one", mid, now=161)
    with store.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_messages").fetchone()[0] <= 4
    assert store.list_inbox("one", now=162) == []


@pytest.mark.parametrize(("outcome", "state"), [
    ("wake_enqueued", "pending"), ("turn_started", "delivered"), ("start_unconfirmed", "pending"),
    ("uncertain", "pending"), ("hook_only", "pending"), ("suppressed", "suppressed"),
])
def test_relay_receipts_are_fenced_and_never_acknowledge(mailbox, outcome, state):
    store, board = mailbox
    store.send_message("one", target_task_id="target", body="private", subject="private", message_id="m", now=100)
    assert not store.claim_deliveries(project_ids=["two"], now=100)
    assert not store.claim_deliveries(owner_threads=[], now=100)
    assert not store.claim_deliveries(harness="other", now=100)
    claim, = store.claim_deliveries(project_ids=["one"], harness="local", owner_threads=["target"], now=100)
    assert "private" not in str(claim)
    assert "claim_token" not in claim and board.get("one", "target").claim_token not in str(claim)
    assert not store.claim_deliveries(now=100)
    with pytest.raises(StaleClaimError):
        store.settle_delivery("one", "m", claim_token="wrong", outcome=outcome, now=101)
    result = store.settle_delivery("one", "m", claim_token=claim["delivery_claim_token"], outcome=outcome,
                                   external_ref="receipt", now=101)
    assert result["state"] == state and result["delivery_state"] == outcome
    assert result["external_ref"] == "receipt" and "delivery_claim_token" not in result
    assert "private" not in str(result)
    assert not store.claim_deliveries(now=500)
    with pytest.raises(StaleClaimError):
        store.settle_delivery("one", "m", claim_token=claim["delivery_claim_token"], outcome=outcome, now=102)


def test_generation_and_terminal_suppression(mailbox):
    store, board = mailbox
    for mid, project, task in [("changed", "one", "target"), ("done", "two", "sender"), ("cancel", "two", "target")]:
        store.send_message(project, target_task_id=task, body="notification", message_id=mid, now=100)
    board.complete_task("two", "sender", now=110)
    board.cancel_task("two", "target", expected_claim_token=board.get("two", "target").claim_token, now=120)
    board.expire_task_leases(project_id="one", now=195)
    board.claim_task("one", "target", owner_thread="target", harness="local", now=196)
    assert not store.claim_deliveries(now=197)
    for project, mid in [("one", "changed"), ("two", "done"), ("two", "cancel")]:
        assert store.read_message(project, mid, now=197)["state"] == "suppressed"


def test_relay_timeout_expiry_and_bounded_retry(mailbox):
    store, _ = mailbox
    def send(mid):
        store.send_message("one", target_task_id="target", body="note", message_id=mid, now=100, ttl_seconds=60)
    send("lost")
    send("retry")
    lost, retry = store.claim_deliveries(now=100, lease_seconds=2)
    for index, ts in enumerate((101, 107, 118)):
        result = store.settle_delivery("one", "retry", claim_token=retry["delivery_claim_token"], outcome="failed",
                                       detail="x" * 1000, now=ts)
        assert len(result["last_delivery_error"]) == 512
        assert not store.claim_deliveries(now=ts + 1)
        if index < 2:
            retry, = store.claim_deliveries(now=ts + 5 * 2**index)
    assert result["state"] == "pending"
    assert result["delivery_state"] == "failed"
    assert store.read_message("one", "lost", now=130)["delivery_state"] == "uncertain"
    with pytest.raises(StaleClaimError):
        store.settle_delivery("one", "lost", claim_token=lost["delivery_claim_token"], outcome="turn_started", now=130)
    assert store.read_message("one", "lost", now=160)["state"] == "expired"


def test_concurrent_idempotent_send_and_relay_claim(mailbox):
    store, _ = mailbox
    other = CoordinationStore(StateDB(store.db.path))
    def send(s):
        return s.send_message("one", target_task_id="target", message_id="m", body="once", now=100)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pair = list(pool.map(send, (store, other)))
        assert sum(bool(m.get("idempotent_replay")) for m in pair) == 1
        claims = list(pool.map(lambda s: s.claim_deliveries(now=101), (store, other)))
        assert sorted(map(len, claims)) == [0, 1]


def test_existing_schema_upgrades_idempotently_and_prunes(mailbox):
    store, board = mailbox
    with store.db.write() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for table in ("task_messages", "resource_leases", "resource_epochs"):
            conn.execute(f"DROP TABLE {table}")
    upgraded = CoordinationStore(StateDB(store.db.path))
    for mid, ttl in (("ack", 1000), ("expired", 60), ("keep", 1000)):
        upgraded.send_message("one", target_task_id="target", message_id=mid, body="saved", ttl_seconds=ttl, now=100)
    upgraded.ack_message("one", "ack", now=101)
    result = upgraded.db.prune_terminal(now=200, older_than_seconds=50, min_grace_seconds=10)
    assert result["pruned_task_messages"] == 2
    again = CoordinationStore(StateDB(store.db.path))
    assert again.read_message("one", "keep", now=201)["body"] == "saved"
    assert board.get("one", "target").context["owner_gen"] == 1
    with again.db.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version


def test_explicit_read_stops_delivery_and_ack_is_idempotent(mailbox):
    store, _ = mailbox
    store.send_message("one", target_task_id="target", message_id="read", body="read me", now=100)
    claim, = store.claim_deliveries(now=100)
    assert store.read_message("one", "read", mark_read=True, now=101)["state"] == "acked"
    assert store.settle_delivery("one", "read", claim_token=claim["delivery_claim_token"], outcome="turn_started", now=101)["state"] == "acked"
    store.send_message("one", target_task_id="target", message_id="ack", body="read me too", now=100)
    for ts in (101, 102):
        store.ack_message("one", "ack", actor="reader", now=ts)
    audit, = store.db.list_audit("one", entity_type="task_message", entity_id="ack")
    assert audit["actor"] == "reader" and audit["created_at"] == 101


def test_commitment_timezone_and_missing_issuer_fail_closed(mailbox):
    store, _ = mailbox
    msg = store.send_message(
        "one", target_task_id="target", from_task_id="missing", kind="commitment", body="reserved",
        commitment=dict(scope="time", timezone="America/Los_Angeles", not_before="1970-01-01T00:00:00",
                        not_after="1970-01-01T00:10:00"), now=28800,
    )
    assert msg["commitment"]["not_before_ts"] == 28800
    assert msg["commitment"]["not_before"] == "1970-01-01T08:00:00+00:00"
    status = store.check_commitment_window("one", msg["message_id"], now=28800)
    assert status["remaining_minutes"] == 10 and not status["ok"] and not status["owner_gen_valid"]


def test_target_reclaimed_while_relay_is_in_flight(mailbox):
    store, board = mailbox
    store.send_message("one", target_task_id="target", message_id="flight", body="notice", now=190)
    claim, = store.claim_deliveries(now=191)
    board.expire_task_leases(now=195)
    board.claim_task("one", "target", owner_thread="next", harness="local", now=196)
    receipt = store.settle_delivery("one", "flight", claim_token=claim["delivery_claim_token"],
                                    outcome="turn_started", now=197)
    assert receipt["state"] == receipt["delivery_state"] == "suppressed"


def test_one_way_notice_omits_reply_cmd_and_ack_preserves_delivery_state(mailbox):
    store, _ = mailbox
    # One-way notice without from_task_id has reply_cmd=None, whereas addressed messages keep reply_cmd.
    one_way = store.send_message("one", target_task_id="target", body="heads up", message_id="one-way", now=100)
    assert one_way["from_task_id"] is None and one_way["reply_cmd"] is None
    assert store.list_inbox("one", task_id="target", now=100)[0]["reply_cmd"] is None

    addressed = store.send_message(
        "one", target_task_id="target", from_task_id="sender", body="ping", message_id="addressed", now=100,
    )
    assert addressed["reply_cmd"] and "dcp msg reply" in addressed["reply_cmd"]

    # Explicit ack preserves delivery receipts and errors.
    for idx, outcome in enumerate(("wake_enqueued", "start_unconfirmed", "uncertain", "hook_only")):
        mid = f"conv-{idx}"
        store.send_message("one", target_task_id="target", body="notice", message_id=mid, now=100)
        claim, = [c for c in store.claim_deliveries(now=100) if c["message_id"] == mid]
        store.settle_delivery(
            "one", mid, claim_token=claim["delivery_claim_token"], outcome=outcome,
            detail="No new turn observed within deadline", now=101,
        )
        acked = store.ack_message("one", mid, actor="target", now=102)
        assert acked["state"] == "acked"
        assert acked["delivery_state"] == outcome
        assert acked["last_delivery_error"] == "No new turn observed within deadline"
        assert (acked["acknowledged_by"], acked["acknowledged_at"]) == ("target", 102)

    # Acknowledging an in-flight wake preserves the relay's fenced settlement.
    store.send_message("one", target_task_id="target", body="fast", message_id="fast-ack", now=100)
    fast_claim, = [c for c in store.claim_deliveries(now=100) if c["message_id"] == "fast-ack"]
    fast_acked = store.read_message("one", "fast-ack", mark_read=True, now=101)
    assert fast_acked["state"] == "acked"
    assert fast_acked["delivery_state"] == "delivering"
    assert fast_acked["last_delivery_error"] is None
    assert store.settle_delivery("one", "fast-ack", claim_token=fast_claim["delivery_claim_token"], outcome="turn_started", now=102)["state"] == "acked"

    # Unclaimed ack preserves delivery state, and expiry keeps start_unconfirmed fail-closed (never promoted to turn_started).
    store.send_message("one", target_task_id="target", body="direct", message_id="direct-ack", now=100)
    direct = store.ack_message("one", "direct-ack", now=101)
    assert (direct["state"], direct["delivery_state"]) == ("acked", "unclaimed")

    store.send_message("one", target_task_id="target", body="expire", message_id="exp-unconf", ttl_seconds=60, now=100)
    exp_claim, = [c for c in store.claim_deliveries(now=100) if c["message_id"] == "exp-unconf"]
    store.settle_delivery(
        "one", "exp-unconf", claim_token=exp_claim["delivery_claim_token"], outcome="start_unconfirmed",
        detail="No new turn observed within deadline", now=101,
    )
    expired = store.read_message("one", "exp-unconf", now=160)
    assert expired["state"] == "expired"
    assert expired["delivery_state"] == "start_unconfirmed"
    assert expired["last_delivery_error"] == "No new turn observed within deadline"


def test_direct_thread_messaging_harness_inference_fencing_and_bidirectional_reply(mailbox):
    store, board = mailbox
    agy_uuid = "1e82c41c-3a68-402e-a132-7965b701f186"
    codex_uuid = "019a2366-24c8-7990-8657-407821df4627"

    # Simulate an Antigravity session whose only task in project "one" is already done (owner_thread=None),
    # and a Codex session that owns a task in project "two" (must remain isolated from project "one").
    board.add_task("one", TaskSpec(task_id="done-agy", title="finished"), now=90)
    board.claim_task("one", "done-agy", owner_thread=agy_uuid, harness="antigravity", now=95, lease_seconds=100)
    board.complete_task("one", "done-agy", now=98)
    assert board.get("one", "done-agy").owner_thread is None

    board.add_task("two", TaskSpec(task_id="two-codex", title="isolated"), now=90)
    board.claim_task("two", "two-codex", owner_thread=codex_uuid, harness="codex", now=95, lease_seconds=100)

    # Mutual exclusion and validation guards.
    with pytest.raises(ValidationError):
        store.send_message("one", body="neither", now=100)
    with pytest.raises(ValidationError):
        store.send_message("one", target_task_id="target", target_thread=agy_uuid, body="both", now=100)
    with pytest.raises(ValidationError):
        store.send_message("one", target_task_id="target", target_harness="codex", body="mismatch", now=100)
    with pytest.raises(ValidationError):
        store.send_message("one", target_thread="not-a-uuid", target_harness="antigravity", body="bad uuid", now=100)
    with pytest.raises(ValidationError):
        store.send_message("one", target_thread="not-a-uuid", target_harness="codex", body="bad uuid", now=100)
    with pytest.raises(ValidationError):
        store.send_message("one", target_thread="bad\nthread", target_harness="custom", body="bad char", now=100)
    with pytest.raises(NotFoundError):
        store.send_message("missing", target_thread=agy_uuid, target_harness="antigravity", body="no proj", now=100)

    # Project isolation: project "one" must NOT infer codex_uuid from project "two".
    with pytest.raises(ValidationError, match="target_harness"):
        store.send_message("one", target_thread=codex_uuid, body="cross-project leak?", now=100)

    # Project "one" infers "antigravity" from the completed task's last_owner_thread, normalizing uppercase UUID.
    msg = store.send_message(
        "one",
        target_thread=agy_uuid.upper(),
        body="wake done agy session",
        from_harness="codex",
        from_thread=codex_uuid,
        message_id="dir-1",
        now=100,
    )
    assert msg["target_task_id"] is None
    assert msg["target_owner_thread"] == agy_uuid
    assert msg["target_harness"] == "antigravity"
    assert msg["target_owner_gen"] == 0
    assert msg["reply_cmd"] is not None and "dcp msg reply" in msg["reply_cmd"]

    # Idempotent replay matches both inferred and explicit identical harness; mismatched harness raises ConflictError.
    replay = store.send_message(
        "one", target_thread=agy_uuid, target_harness="antigravity", body="wake done agy session",
        from_harness="codex", from_thread=codex_uuid, message_id="dir-1", now=105,
    )
    assert replay["idempotent_replay"] is True
    with pytest.raises(ConflictError):
        store.send_message(
            "one", target_thread=agy_uuid, target_harness="codex", body="wake done agy session",
            from_harness="codex", from_thread=codex_uuid, message_id="dir-1", now=105,
        )
    with pytest.raises(ConflictError):
        store.send_message(
            "two", target_thread=agy_uuid, target_harness="antigravity", body="wake done agy session",
            from_harness="codex", from_thread=codex_uuid, message_id="dir-1", now=105,
        )

    # Meanwhile, task-addressed messages to the same done task are STILL suppressed on claim!
    store.send_message("one", target_task_id="done-agy", body="stale task notice", message_id="task-done", now=106)
    claimed = store.claim_deliveries(project_ids=["one"], now=107)
    assert [c["message_id"] for c in claimed] == ["dir-1"]
    assert store.read_message("one", "task-done", now=107)["delivery_state"] == "suppressed"

    # Direct session message settles cleanly without being suppressed for missing task ownership.
    settled = store.settle_delivery(
        "one", "dir-1", claim_token=claimed[0]["delivery_claim_token"], outcome="turn_started", now=108,
    )
    assert settled["state"] == "delivered" and settled["delivery_state"] == "turn_started"

    # Antigravity replies directly back to the Codex session (no from_task_id required).
    reply = store.reply_message(
        "one", "dir-1", body="back to codex", from_harness="antigravity", from_thread=agy_uuid,
        message_id="dir-reply-1", now=109,
    )
    assert reply["target_task_id"] is None
    assert reply["target_owner_thread"] == codex_uuid
    assert reply["target_harness"] == "codex"
    assert reply["in_reply_to"] == "dir-1"
    assert reply["reply_cmd"] is not None

    # Codex can now also send to codex_uuid without explicit harness because project "one" recorded it in task_messages.
    codex_claimed = store.claim_deliveries(project_ids=["one"], harness="codex", now=110)
    assert [c["message_id"] for c in codex_claimed] == ["dir-reply-1"]

    # Ambiguous harness history in the same project fails closed and requires explicit target_harness.
    ambig_uuid = "33333333-3333-3333-3333-333333333333"
    store.send_message("one", target_thread=ambig_uuid, target_harness="antigravity", body="a", message_id="amb-1", now=111)
    store.send_message("one", target_thread=ambig_uuid, target_harness="codex", body="b", message_id="amb-2", now=112)
    with pytest.raises(ValidationError, match="ambiguous target_harness"):
        store.send_message("one", target_thread=ambig_uuid, body="which?", now=113)

    # One-way session messages (missing or invalid return session) omit reply_cmd and reject reply_message.
    one_way = store.send_message("one", target_thread=codex_uuid, target_harness="codex", body="cron ping", message_id="ow-1", now=114)
    assert one_way["reply_cmd"] is None
    with pytest.raises(ValidationError, match="no return address"):
        store.reply_message("one", "ow-1", body="cannot reply", now=115)
    bad_sender = store.send_message(
        "one", target_thread=codex_uuid, target_harness="codex", body="forged sender",
        from_harness="codex", from_thread="not-a-uuid", message_id="ow-2", now=116,
    )
    assert bad_sender["reply_cmd"] is None
    with pytest.raises(ValidationError):
        store.reply_message("one", "ow-2", body="bad target uuid", now=117)

    # Direct session message with from_task_id routes replies back to the sender task.
    task_origin = store.send_message(
        "one", target_thread=agy_uuid, target_harness="antigravity", from_task_id="sender",
        from_harness="codex", from_thread=codex_uuid, body="from task", message_id="from-t", now=118,
    )
    assert task_origin["reply_cmd"] is not None
    task_reply = store.reply_message("one", "from-t", body="answer to task", message_id="to-t", now=119)
    assert task_reply["target_task_id"] == "sender"
