import io
import json
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dcp.cli import acceptance, workspace_guard
from dcp.cli.client import _LocalAppClient
from dcp.core import ConflictError, StateDB, TaskSpec
from dcp.pipeline.wake import WakeOutbox, build_rework_wake_event
from dcp.server.worker import WorkerPool
from test_acceptance_concurrency_resume import _add_task, _make_cli_args, _setup_app
from test_reviewer_token_efficiency import FINDING, install_reviewer, result


def test_overdue_rework_precedes_new_landings_and_oldest_ordinary_has_a_slot():
    def task(tid, since, **context):
        return {"task_id": tid, "context": {"awaiting_acceptance_since": since, **context}}

    old = task("returned", 30, review_reject_count=1, completion_summary={"landed_at": 990})
    ordinary = task("ordinary", 15)
    rework = task("again", 50, rework_priority=True)
    queue = [task("new", 995), rework, task("also-ordinary", 25), old, ordinary]
    select = acceptance.select_acceptance_batch_tasks
    assert select(queue, batch_size=1, now=1000, rework_wait_threshold_s=100) == [old]
    assert select(queue, batch_size=2, now=1000, rework_wait_threshold_s=100) == [old, ordinary]
    assert select(queue, batch_size=3, now=1000, rework_wait_threshold_s=100) == [old, rework, ordinary]


def test_remaining_slots_use_age_then_task_priority():
    normal = {"task_id": "first", "priority": 5, "context": {"recent_commits": [{"landed_at": 90}]}}
    lower = {"task_id": "second", "priority": 30, "context": {"completion_summary": {"landed_at": 90}}}
    fresh = {"task_id": "fresh", "priority": 1, "updated_at": 95, "review_reject_count": 1}
    assert acceptance.select_acceptance_batch_tasks(
        [fresh, lower, normal], batch_size=2, now=100, rework_wait_threshold_s=20,
    ) == [normal, lower]


@pytest.mark.parametrize("no_incremental,fail_wake", [(False, False), (True, False), (False, True), (True, True)])
def test_batch_selects_old_rework_and_notifies_only_after_committed_rejection(
    tmp_path, monkeypatch, no_incremental, fail_wake,
):
    app = _setup_app(tmp_path)
    project = app.projects.get("demo").spec
    project.config["wake"] = {"inbox_path": str(tmp_path / "inbox.jsonl")}
    app.projects.update_config(project)
    _add_task(app, "old", paths=("lib/a",))
    _add_task(app, "new")
    app.tasks.update_task_context("demo", "old", {
        "awaiting_acceptance_since": 1, "last_owner_thread": "original", "rework_priority": True,
    })
    install_reviewer(monkeypatch, lambda profile, tids, prompt: [result(tid, "reject", [FINDING]) for tid in tids])
    client = _LocalAppClient(app)
    request = client.request
    submitted = []

    def record(method, path, payload=None):
        if path.endswith("/events"):
            assert app.tasks.get("demo", "old").state == "ready"
            submitted.append(payload)
            if fail_wake:
                raise ConnectionError("wake unavailable")
        return request(method, path, payload)

    monkeypatch.setattr(client, "request", record)
    rc, response = acceptance._run_single_acceptance_batch(
        project_id="demo", args=_make_cli_args(tmp_path, max_tasks=1, no_incremental_settle=no_incremental),
        client=client,
    )
    assert rc == 0
    assert response["summary"]["settlements"]["old"]["action"] == "requeued_for_rework"
    assert app.tasks.get("demo", "new").state == "awaiting_acceptance"
    assert len(submitted) == 1
    if not fail_wake:
        # Replay the same successful settlement through event ingestion and the real worker.
        acceptance._notify_rework_settlements(client, "demo", response["summary"]["settlements"])
        assert submitted[0] == submitted[1]
        WorkerPool(app).run_once(run_maintenance=False)
        signal, = app.wakes.list_signals("demo", state="delivered")
        assert signal["delivery_id"] == submitted[0]["event_id"]
        assert signal["target"] == "original"
        assert signal["payload"]["summary"]["findings"][0]["summary"] == FINDING["detail"]
        assert signal["payload"]["summary"]["preferred_until"] is None
    assert app.tasks.claim_task("demo", "old", owner_thread="other", harness="human").owner_thread == "other"


def test_stale_dispatch_and_failed_delivery_leave_rework_claimable(tmp_path, monkeypatch):
    app = _setup_app(tmp_path)
    project = app.projects.get("demo").spec
    project.config["wake"] = {"inbox_path": str(tmp_path / "offline.jsonl")}
    app.projects.update_config(project)
    client = _LocalAppClient(app)
    app.tasks.add_task("demo", TaskSpec("returned", "Returned work"))
    app.tasks.add_task("demo", TaskSpec("active", "Other work in the same thread"))
    active = app.tasks.claim_task("demo", "active", owner_thread="author", harness="human")
    app.tasks.heartbeat_task("demo", "active", claim_token=active.claim_token)
    review = {"verdict": "reject", "commit_sha": "a" * 40, "review_fingerprint": "round-1"}
    app.tasks.update_task_context("demo", "returned", {
        "last_owner_thread": "author", "review_feedback": review, "review_reject_count": 1,
    })
    response = {"summary": {"settlements": {
        "returned": {"action": "requeued_for_converging_rework", "reject_count": 1},
    }}}
    acceptance._notify_rework_settlements(client, "demo", response["summary"]["settlements"])
    review["review_fingerprint"] = "round-2"
    app.tasks.update_task_context("demo", "returned", {"review_feedback": review, "review_reject_count": 2})
    worker = WorkerPool(app)
    worker.run_once(run_maintenance=False)
    assert app.wakes.list_signals("demo") == []

    def unavailable(*_):
        raise OSError("inbox offline")

    monkeypatch.setattr(app.plugins.get("generic.v1").wake, "deliver", unavailable)
    response["summary"]["settlements"]["returned"]["reject_count"] = 2
    acceptance._notify_rework_settlements(client, "demo", response["summary"]["settlements"])
    worker.run_once(run_maintenance=False)
    wake, = app.wakes.list_signals("demo", state="pending")
    assert wake["last_error"] == "inbox offline"
    assert time.time() < wake["payload"]["summary"]["preferred_until"] <= time.time() + 900
    assert app.tasks.claim_task("demo", "returned", owner_thread="other", harness="human").owner_thread == "other"


def test_wake_payload_and_outbox_identity(tmp_path):
    app = _setup_app(tmp_path)
    sha = "a" * 40
    review = {"commit_sha": sha, "findings": [
        {"finding_id": "closed", "status": "closed", "detail": "fixed"},
        {"finding_id": "F1", "detail": "fix\nthis"},
    ]}
    signal = build_rework_wake_event("demo", "T1", review, owner_thread="author", active_until=2000, now=100)
    assert signal.summary["preferred_until"] == 1000
    assert signal.summary["task_id"] == "T1"
    assert signal.summary["preferred_owner_thread"] == signal.target == "author"
    assert signal.summary["candidate_sha"] == signal.head_sha == sha
    assert signal.summary["findings"] == [{"finding_id": "F1", "summary": "fix this"}]
    assert signal.summary["context_command"] == "dcp task context --project demo --id T1"
    assert signal.summary["verify_command"] == f"dcp verify --project demo --aggregate task:T1 --commit {sha}"
    assert app.wakes.enqueue(signal)
    expired = build_rework_wake_event("demo", "T1", review, owner_thread="author", active_until=150, now=200)
    assert expired.summary["preferred_until"] is None
    assert not app.wakes.enqueue(expired)
    for pid, tid, fp in [("demo", "T1", "next"), ("demo", "T2", sha), ("other", "T1", sha)]:
        updated = build_rework_wake_event(pid, tid, {**review, "review_fingerprint": fp}, owner_thread="author")
        assert updated.delivery_id != signal.delivery_id


def test_task_watch_once_per_review_for_the_original_session(tmp_path, monkeypatch):
    author_session = "c2cdb67a-3a90-4514-b1f1-71c9ca499837"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    claim = workspace_guard.write_local_claim_state("demo", "T1", "token", owner_thread=author_session, claimed_at=50,
                                                   cwd=tmp_path)
    state = {"project_id": "demo", "task_id": "T1", "state": "ready", "updated_at": 60, "claim_token": None}
    feedback = {"review_fingerprint": "review-1", "verdict": "reject", "at": 60, "findings": [
        {"status": "resolved", "detail": "old"}, {"detail": "Handle\nempty input"}, {"detail": "Add a test"},
    ]}
    calls = []

    def fetch(request, timeout):
        endpoint = request.full_url.rsplit("/", 1)[-1]
        calls.append(endpoint)
        data = state if endpoint == "spec-rev" else {"context": {
            **state, "notes": {"last_owner_thread": author_session}, "review_feedback": feedback,
        }}
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fetch)

    def watch(session):
        return workspace_guard.evaluate_task_watch(
            {"cwd": str(tmp_path), "session_id": session}, core_url="http://unused.invalid", cache_seconds=0,
        )

    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    assert watch(None) == {}
    assert watch("other") == {}
    first = watch(author_session)["hookSpecificOutput"]["additionalContext"]
    assert first.splitlines() == [first]
    assert "2 项" in first and "Handle empty input" in first
    assert "dcp --core-url http://unused.invalid task context --project demo --id T1" in first
    assert json.loads(claim.read_text())["last_notified_review_fingerprint"] == "review-1"
    calls.clear()
    assert watch(author_session) == {}
    assert calls == ["spec-rev"]
    state["updated_at"] += 1
    feedback["review_fingerprint"] = "review-2"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(out) for out in pool.map(watch, [author_session, author_session])) == 1
    assert json.loads(claim.read_text())["last_notified_review_fingerprint"] == "review-2"
    state.update(state="claimed", claim_token="other-token")
    assert watch(author_session) == {}


@pytest.fixture
def queued_wake(tmp_path):
    app = _setup_app(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["wake"] = {"inbox_path": str(tmp_path / "inbox.jsonl")}
    signal = build_rework_wake_event("demo", "T", {"commit_sha": "a" * 40}, owner_thread=None)
    assert app.wakes.enqueue(signal, now=1)
    return app, spec, signal


@pytest.mark.parametrize("outcome", ["expired", "exception", "uncertain_flag", "uncertain_status", "wrong_id", "unknown_receipt"])
def test_ambiguous_external_wake_requires_confirmation(queued_wake, outcome):
    app, spec, signal = queued_wake
    calls = []

    def deliver(spec, event):
        calls.append(event.delivery_id)
        if outcome == "exception":
            raise TimeoutError("lost acknowledgement")
        return {
            "uncertain_flag": {"uncertain": True}, "uncertain_status": {"status": "uncertain"},
            "wrong_id": {"delivery_id": "another", "status": "delivered"}, "unknown_receipt": {"message": "timeout"},
        }[outcome]

    plugin = SimpleNamespace(wake=SimpleNamespace(deliver=deliver))
    if outcome == "expired":
        with app.db.write() as conn:
            conn.execute("UPDATE wake_outbox SET state='delivering', claim_token='old', lease_until=10")
        assert app.wakes.flush(spec, plugin, now=9)["uncertain"] == 0
    assert app.wakes.flush(spec, plugin, now=10)["uncertain"] == 1
    with app.db.read() as conn:
        row = conn.execute("SELECT * FROM wake_outbox").fetchone()
        assert (row["state"], row["claim_token"], row["lease_until"]) == ("uncertain", None, None)
        if outcome == "expired":
            assert row["last_error"] == "delivering_lease_expired_uncertain"

    app.wakes.flush(spec, plugin, now=1000)
    assert calls == ([] if outcome == "expired" else [signal.delivery_id])
    assert app.wakes.reconcile_uncertain(spec, plugin, signal.delivery_id) == "uncertain"
    app.wakes.resolve_uncertain("demo", signal.delivery_id, resolution="delivered")
    assert app.wakes.list_signals("demo", state="delivered")[0]["delivery_id"] == signal.delivery_id
    with pytest.raises(ConflictError):
        app.wakes.resolve_uncertain("demo", signal.delivery_id, resolution="failed")


@pytest.mark.parametrize("answer", [True, False, None, "error"])
@pytest.mark.parametrize("idempotent", [False, True])
def test_wake_recovery_requires_verified_absence_before_idempotent_retry(queued_wake, answer, idempotent):
    app, spec, signal = queued_wake
    with app.db.write() as conn:
        conn.execute("UPDATE wake_outbox SET state='delivering', claim_token='old', lease_until=10")
    lookups, sends = [], []

    def verify(spec, delivery_id):
        lookups.append(delivery_id)
        if answer == "error":
            raise OSError("receipt unavailable")
        return answer

    def deliver(spec, event):
        sends.append(event.delivery_id)
        return {"delivered_to": "target"}

    plugin = SimpleNamespace(wake=SimpleNamespace(
        verify_delivery=verify, idempotent_by_delivery_id=idempotent, deliver=deliver,
    ))
    stats = app.wakes.flush(spec, plugin, now=10)
    assert lookups == [signal.delivery_id]
    should_retry = answer is False and idempotent
    assert sends == ([signal.delivery_id] if should_retry else [])
    if answer is True or should_retry:
        assert stats["delivered"] == 1
    else:
        assert stats["uncertain"] == 1
        plugin.wake.verify_delivery = lambda spec, delivery_id: delivery_id == signal.delivery_id
        assert app.wakes.reconcile_uncertain(spec, plugin, signal.delivery_id) == "delivered"
    assert app.wakes.list_signals("demo")[0]["state"] == "delivered"


def test_file_wake_recovers_after_append_before_sqlite_ack(queued_wake, tmp_path, monkeypatch):
    app, spec, signal = queued_wake
    plugin = app.plugins.get(spec.adapter)
    deliver = plugin.wake.deliver

    def crash_after_append(spec, signal):
        assert deliver(spec, signal)["deduplicated"] is False
        raise SystemExit("worker died before SQLite ack")

    monkeypatch.setattr(plugin.wake, "deliver", crash_after_append)
    with pytest.raises(SystemExit):
        app.wakes.flush(spec, plugin, lease_seconds=10, now=1)
    recovered = WakeOutbox(StateDB(app.db.path))
    assert recovered.list_signals("demo")[0]["state"] == "delivering"
    monkeypatch.setattr(plugin.wake, "deliver", lambda *_: pytest.fail("already received"))
    assert recovered.flush(spec, plugin, now=11)["delivered"] == 1
    assert recovered.list_signals("demo")[0]["state"] == "delivered"
    entries = [json.loads(line) for line in (tmp_path / "inbox.jsonl").read_bytes().splitlines()]
    assert [entry["delivery_id"] for entry in entries] == [signal.delivery_id]


def test_concurrent_file_deliveries_share_an_idempotency_key(queued_wake, tmp_path):
    app, spec, signal = queued_wake
    notifier = app.plugins.get(spec.adapter).wake
    path = tmp_path / "inbox.jsonl"
    assert notifier.verify_delivery(spec, signal.delivery_id) is False
    path.write_bytes(b'\nnull\n{"truncated":"\xff')
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: notifier.deliver(spec, signal), range(24)))
    assert {r["delivery_id"] for r in receipts} == {signal.delivery_id}
    assert sum(not r["deduplicated"] for r in receipts) == 1
    assert notifier.verify_delivery(spec, signal.delivery_id) is True
    record, = path.read_bytes().splitlines()[3:]
    assert json.loads(record)["delivery_id"] == signal.delivery_id


def test_legacy_wake_check_migrates_without_losing_rows_or_sequence(queued_wake):
    app, spec, signal = queued_wake
    another = replace(signal, delivery_id="pruned")
    app.wakes.enqueue(another)
    with app.db.write() as conn:
        conn.execute("DELETE FROM wake_outbox WHERE delivery_id = 'pruned'")
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='wake_outbox'").fetchone()[0]
        conn.execute("ALTER TABLE wake_outbox RENAME TO original")
        conn.execute(ddl.replace(", 'uncertain'", ""))
        conn.execute("INSERT INTO wake_outbox SELECT * FROM original")
        conn.execute("DROP TABLE original")
        conn.execute("CREATE INDEX idx_wake_pending ON wake_outbox(state, created_at)")
        conn.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='wake_outbox'")
        before = dict(conn.execute("SELECT * FROM wake_outbox").fetchone())

    db = StateDB(app.db.path)
    with db.write() as conn:
        assert dict(conn.execute("SELECT * FROM wake_outbox").fetchone()) == before
        conn.execute("UPDATE wake_outbox SET state='uncertain'")
    db = StateDB(app.db.path)
    db.prune_terminal(older_than_seconds=0, failed_older_than_seconds=0, now=100)
    assert WakeOutbox(db).list_signals("demo", state="uncertain")[0]["payload"] == signal.to_dict()
    assert WakeOutbox(db).enqueue(another)
    with db.read() as conn:
        assert conn.execute("SELECT MAX(seq) FROM wake_outbox").fetchone()[0] == 100
        assert "idx_wake_pending" in {r["name"] for r in conn.execute("PRAGMA index_list(wake_outbox)")}
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_missing_inbox_defers_without_false_ack_and_can_be_configured_later(queued_wake, tmp_path):
    app, spec, signal = queued_wake
    plugin = app.plugins.get(spec.adapter)
    spec.config["wake"] = {"enabled": False}
    assert app.wakes.flush(spec, plugin)["disabled"] == 1
    assert app.wakes.list_signals("demo")[0]["attempts"] == 0
    spec.config.pop("wake")
    assert app.wakes.flush(spec, plugin)["pending"] == 1
    item, = app.wakes.list_signals("demo")
    assert item["state"] == "pending" and item["last_error"] == "wake_destination_unconfigured"
    assert not WakeOutbox._confirmed_receipt({"spool": "unconfigured"}, signal.delivery_id)
    assert not WakeOutbox._confirmed_receipt({"delivered_to": "noop"}, signal.delivery_id)
    dest = tmp_path / "later.jsonl"
    spec.config["wake"] = {"inbox_path": str(dest)}
    assert app.wakes.flush(spec, plugin)["delivered"] == 1
    assert app.wakes.flush(spec, plugin)["delivered"] == 0
    assert json.loads(dest.read_bytes())["delivery_id"] == signal.delivery_id
