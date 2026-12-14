"""Tests for OperatorNotificationOutbox, Pull Relay RBAC, and pruning."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import (
    Authenticator,
    ControlPlaneError,
    ProjectSpec,
    StateDB,
    TaskSpec,
    ValidationError,
)
from dcp.core.projects import validate_operator_notify_config
from dcp.executors import WorkspaceManager
from dcp.pipeline.operator_notify import (
    format_operator_notification_email,
)
from dcp.server import ControlPlaneApp


def _make_spec(pid: str = "demo", notify_cfg: dict[str, Any] | None = None) -> ProjectSpec:
    cfg: dict[str, Any] = {"delivery_mode": "local_main"}
    if notify_cfg is not None:
        cfg["operator_notify"] = notify_cfg
    return ProjectSpec(
        project_id=pid,
        provider="github",
        host="github.com",
        repository_id=pid,
        repository_slug=f"owner/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def _post(app: ControlPlaneApp, path: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    return app.dispatch("POST", path, raw_body=json.dumps(body or {}).encode("utf-8"), headers=hdrs)


def _get(app: ControlPlaneApp, path: str, query: dict[str, str] | None = None, headers: dict[str, str] | None = None):
    return app.dispatch("GET", path, query=query or {}, headers=headers or {})


def test_operator_notify_config_validation_rejects_plaintext_secrets_and_invalid_values() -> None:
    with pytest.raises(ValidationError, match="plaintext"):
        validate_operator_notify_config({"enabled": True, "token": "secret-val"})
    with pytest.raises(ValidationError, match="pull_relay"):
        validate_operator_notify_config({"enabled": True, "obsolete_provider": {}})
    with pytest.raises(ValidationError, match="max_per_24h"):
        validate_operator_notify_config({"enabled": True, "max_per_24h": 95})
    with pytest.raises(ValidationError, match="transport"):
        validate_operator_notify_config({"enabled": True, "transport": "smtp_open"})
    with pytest.raises(ValidationError, match="credentials"):
        validate_operator_notify_config({"enabled": True, "taskboard_base_url": "https://u:p@example.com"})

    valid = validate_operator_notify_config(
        {
            "enabled": True,
            "transport": "pull_relay",
            "events": ["task_escalated", "goal_critical_path_blocked"],
            "cooldown_seconds": 900,
            "max_per_24h": 15,
            "quiet_hours": [23, 8],
            "timezone_offset_hours": 8,
            "taskboard_base_url": "https://host.example.test:8448/",
        }
    )
    assert valid["taskboard_base_url"] == "https://host.example.test:8448"


def test_outbox_enqueue_dedup_quota_quiet_hours_suppression_and_pruning(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(
        _make_spec(
            "demo",
            {
                "enabled": True,
                "transport": "pull_relay",
                "cooldown_seconds": 1800,
                "max_per_24h": 2,
                "quiet_hours": [23, 7],
                "timezone_offset_hours": 0,
                "taskboard_base_url": "https://board.example.test:8448",
            },
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Need operator approval"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-2", title="Second decision"))
    app.tasks.add_task("demo", TaskSpec(task_id="T-3", title="Third decision over quota"))

    # 1. Escalate T-1 via HTTP automatically enqueues a formatted operator notification notification
    r_esc = _post(
        app,
        "/v1/projects/demo/tasks/T-1/escalate",
        {
            "reason": "Need isolated clone authorization",
            "questions": [
                {
                    "id": "q1",
                    "question": "Approve isolated clone run?",
                    "options": [
                        {"id": "o1", "label": "Approve", "action": "approve_and_unblock", "recommended": True}
                    ],
                }
            ],
        },
    )
    assert r_esc.status == 200
    did = r_esc.body["task"]["context"]["decision_id"]

    notifs = app.notifications.list_notifications(project_id="demo")
    assert len(notifs) == 1
    n1 = notifs[0]
    assert n1["state"] == "pending"
    assert n1["task_id"] == "T-1"
    assert "[DCP · 需你决策][demo]" in n1["subject"]
    assert "https://board.example.test:8448/ui/projects/demo?task=T-1" in n1["payload"]["email_text"]
    assert "Approve [推荐]" in n1["payload"]["email_text"]

    # 2. Same dedupe_key while pending is deduplicated cleanly
    proj = app.projects.get("demo")
    dup = app.notifications.enqueue(
        proj.spec,
        event_kind="task_escalated",
        dedupe_key=n1["dedupe_key"],
        headline="dup",
        payload={"task_id": "T-1"},
        task_id="T-1",
    )
    assert dup["queued"] is False and dup["reason"] == "deduplicated"

    # 3. Settling decision BEFORE mail is sent suppresses the unsent pending notification!
    r_dec = _post(app, "/v1/projects/demo/tasks/T-1/decision", {"decision_id": did, "action": "approve_and_unblock"})
    assert r_dec.status == 200
    assert app.notifications.get(n1["notification_id"])["state"] == "suppressed"

    # 4. Quiet hours (UTC 01:00 -> deferred to UTC 07:00) and 24h quota cap (max_per_24h=2)
    t_quiet = 1_700_010_000.0  # 2023-11-15 01:00:00 UTC -> inside [23, 7)
    # Compute exact 01:00 UTC
    from datetime import datetime, timezone
    t_0100 = datetime(2026, 12, 2, 1, 30, 0, tzinfo=timezone.utc).timestamp()
    t_0700 = datetime(2026, 12, 2, 7, 0, 0, tzinfo=timezone.utc).timestamp()
    q1 = app.notifications.enqueue(
        proj.spec, event_kind="task_escalated", dedupe_key="k1", headline="H1", payload={"task_id": "T-1"}, task_id="T-1", now=t_0100
    )
    assert q1["queued"] is True
    assert q1["notification"]["available_at"] == pytest.approx(t_0700)
    # Not claimable during quiet hours
    assert app.notifications.claim_batch(claimed_by="relay", project_ids={"demo"}, now=t_0100 + 60) == []
    # Claimable once quiet hours end
    claimed_after = app.notifications.claim_batch(claimed_by="relay", project_ids={"demo"}, now=t_0700 + 1)
    assert len(claimed_after) == 1

    q2 = app.notifications.enqueue(
        proj.spec, event_kind="task_escalated", dedupe_key="k2", headline="H2", payload={"task_id": "T-2"}, task_id="T-2", now=t_0700 + 5
    )
    assert q2["queued"] is True
    q3 = app.notifications.enqueue(
        proj.spec, event_kind="task_escalated", dedupe_key="k3", headline="H3", payload={"task_id": "T-3"}, task_id="T-3", now=t_0700 + 10
    )
    assert q3["queued"] is False and q3["reason"] == "quota_24h_exceeded"

    # 5. Expired lease recovery: without external_id -> pending; with external_id -> uncertain (never blind replay)
    app.notifications.recover_expired_leases(project_id="demo", now=t_0700 + 1000)
    assert app.notifications.get(claimed_after[0]["notification_id"])["state"] == "pending"

    c_again = app.notifications.claim_batch(claimed_by="relay", project_ids={"demo"}, limit=1, lease_seconds=30, now=t_0700 + 1005)
    nid_ext = c_again[0]["notification_id"]
    with db.write() as conn:
        conn.execute(
            "UPDATE operator_notifications SET external_id = 'tm-msg-99' WHERE notification_id = ?",
            (nid_ext,),
        )
    recov = app.notifications.recover_expired_leases(project_id="demo", now=t_0700 + 2000)
    assert recov["moved_uncertain"] == 1
    assert app.notifications.get(nid_ext)["state"] == "uncertain"

    # 6. prune_terminal prunes aged suppressed/submitted rows while preserving uncertain/pending
    suppressed_at = app.notifications.get(n1["notification_id"])["updated_at"]
    prune_res = db.prune_terminal(older_than_seconds=60.0, now=max(t_0700, suppressed_at) + 1_000_000)
    assert prune_res["pruned_operator_notifications"] >= 1
    # Uncertain row MUST survive pruning
    assert app.notifications.get(nid_ext)["state"] == "uncertain"


def test_pull_relay_endpoints_rbac_isolation_and_fake_receipt_rejection(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "relay-a", "token_env": "TOK_RA", "projects": ["proj-a"], "scopes": ["wake:ack", "tasks:read"]},
                {"name": "admin", "token_env": "TOK_AD", "projects": ["*"], "scopes": ["projects:write", "tasks:read", "tasks:write", "wake:ack"]},
            ]
        },
        environ={
            "TOK_RA": "relay-a-secret-token-0001",
            "TOK_AD": "admin-secret-token-000002",
        },
    )
    app = ControlPlaneApp(db, workspaces=WorkspaceManager(tmp_path / "ws"), auth=auth)
    app.projects.register(_make_spec("proj-a", {"enabled": True, "transport": "pull_relay"}))
    app.projects.register(_make_spec("proj-b", {"enabled": True, "transport": "pull_relay"}))

    hdr_a = {"Authorization": "Bearer relay-a-secret-token-0001"}
    hdr_ad = {"Authorization": "Bearer admin-secret-token-000002"}

    # Dry-run test preview works without enqueueing
    r_dry = _post(app, "/v1/operator-notifications/test", {"project_id": "proj-a", "dry_run": True}, headers=hdr_ad)
    assert r_dry.status == 200 and r_dry.body["dry_run"] is True
    assert app.notifications.list_notifications(project_id="proj-a") == []

    # Enqueue one in proj-a and one in proj-b
    assert _post(app, "/v1/operator-notifications/test", {"project_id": "proj-a"}, headers=hdr_ad).status == 201
    assert _post(app, "/v1/operator-notifications/test", {"project_id": "proj-b"}, headers=hdr_ad).status == 201

    # Relay A can ONLY claim proj-a (never proj-b) and records relay heartbeat
    r_claim = _post(
        app,
        "/v1/operator-notifications/claim",
        {"relay_id": "relay-a", "relay_ok": True, "sending_enabled": True},
        headers=hdr_a,
    )
    assert r_claim.status == 200
    assert len(r_claim.body["notifications"]) == 1
    item_a = r_claim.body["notifications"][0]
    assert item_a["project_id"] == "proj-a"
    assert item_a["claim_token"]

    # Health for proj-a is now 'ok' (relay active); proj-b cannot be read by relay-a
    r_hlth_a = _get(app, "/v1/operator-notifications/health", query={"project_id": "proj-a"}, headers=hdr_a)
    assert r_hlth_a.status == 200
    assert r_hlth_a.body["projects"]["proj-a"]["status"] == "ok"
    assert r_hlth_a.body["projects"]["proj-a"]["relay_stale"] is False

    r_hlth_b = _get(app, "/v1/operator-notifications/health", query={"project_id": "proj-b"}, headers=hdr_a)
    assert r_hlth_b.status == 403

    # Settling submitted WITHOUT provider_id is strictly rejected (400)
    r_fake = _post(
        app,
        f"/v1/operator-notifications/{item_a['notification_id']}/settle",
        {"claim_token": item_a["claim_token"], "outcome": "submitted"},
        headers=hdr_a,
    )
    assert r_fake.status == 400

    # Stale claim_token returns 409
    r_stale = _post(
        app,
        f"/v1/operator-notifications/{item_a['notification_id']}/settle",
        {"claim_token": "wrong-token", "outcome": "submitted", "provider_id": "re_1"},
        headers=hdr_a,
    )
    assert r_stale.status == 409

    # Valid settle with real provider_id succeeds
    r_ok = _post(
        app,
        f"/v1/operator-notifications/{item_a['notification_id']}/settle",
        {"claim_token": item_a["claim_token"], "outcome": "submitted", "external_id": "tm-1", "provider_id": "re_real_1"},
        headers=hdr_a,
    )
    assert r_ok.status == 200
    assert r_ok.body["notification"]["state"] == "submitted"

    # Relay A cannot settle proj-b's notification
    nb_id = app.notifications.list_notifications(project_id="proj-b")[0]["notification_id"]
    r_cross = _post(
        app,
        f"/v1/operator-notifications/{nb_id}/settle",
        {"outcome": "failed", "error": "x"},
        headers=hdr_a,
    )
    assert r_cross.status == 403

    # Email formatter formats blocked_heads cleanly
    subj, txt = format_operator_notification_email(
        project_id="demo",
        event_kind="goal_critical_path_blocked",
        headline="3 条主线阻塞链卡住 8 项任务",
        payload={
            "reason": "目标范围内 0 项可执行任务",
            "blocked_heads": [
                {
                    "task_id": "T-10",
                    "title": "Isolate clone",
                    "blocked_reason": "Need owner authorization",
                    "downstream_count": 3,
                    "affected_goal_task_ids": ["T-99"],
                }
            ],
        },
        taskboard_base_url="https://board.example.test:8448",
    )
    assert "[DCP · 主线受阻][demo]" in subj
    assert "T-10 — Isolate clone [影响下游 3 项（含 T-99）]" in txt


@pytest.fixture
def notify_app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(_make_spec())
    return app


def _enqueue(app, key):
    return app.notifications.enqueue(
        app.projects.get("demo").spec, event_kind="test", dedupe_key=key, headline=key, payload={}, force=True,
    )["notification"]["notification_id"]


@pytest.fixture(params=["outbox", "router"])
def report(request, notify_app):
    """Apply the same state matrix to both entry points and verify rejected writes are atomic."""
    def call(nid, action, status=200, message="", **body):
        outbox = notify_app.notifications
        before = outbox.get(nid)
        if request.param == "router":
            resp = _post(notify_app, f"/v1/operator-notifications/{nid}/{action}", body)
            assert resp.status == status, resp.body
            if status == 200:
                return resp.body["notification"]
            assert message in resp.body["message"]
        else:
            operation = getattr(outbox, action)
            if status == 200:
                return operation(nid, **body)
            with pytest.raises(ControlPlaneError, match=message) as exc:
                operation(nid, **body)
            assert exc.value.http_status == status
        assert outbox.get(nid) == before
    return call


def test_settle_requires_live_matching_lease(notify_app, report, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100.0)
    nid = _enqueue(notify_app, "lease")
    report(nid, "settle", 409, "pending", outcome="failed", claim_token="old")
    item, = notify_app.notifications.claim_batch(claimed_by="relay", lease_seconds=10)
    token = item["claim_token"]
    report(nid, "settle", 400, "claim_token", outcome="failed")
    for empty in ("", " "):
        report(nid, "settle", 400, "claim_token", outcome="failed", claim_token=empty)
    for wrong in ("wrong", token + " "):
        report(nid, "settle", 409, "stale claim_token", outcome="failed", claim_token=wrong)
    report(nid, "settle", 409, "cannot retry", outcome="retry", claim_token=token, external_id="accepted")
    monkeypatch.setattr(time, "time", lambda: 110.0)
    report(nid, "settle", 409, "lease expired", outcome="failed", claim_token=token)
    renewed, = notify_app.notifications.claim_batch(claimed_by="next")
    report(nid, "settle", 409, "stale claim_token", outcome="failed", claim_token=token)
    report(nid, "settle", outcome="failed", claim_token=renewed["claim_token"])
    report(nid, "settle", 409, "failed", outcome="failed", claim_token=renewed["claim_token"])


@pytest.mark.parametrize("terminal", ["submitted", "failed"])
def test_reconcile_requires_uncertain_and_exact_receipt(notify_app, report, terminal):
    nid = _enqueue(notify_app, "boundaries")
    report(nid, "reconcile", 409, "pending", outcome="failed", external_id="msg")
    item, = notify_app.notifications.claim_batch(claimed_by="relay")
    report(nid, "reconcile", 409, "delivering", outcome="failed", external_id="msg")
    report(nid, "settle", outcome="uncertain", claim_token=item["claim_token"], external_id="msg")
    report(nid, "settle", 409, "uncertain", outcome="retry", claim_token=item["claim_token"])
    report(nid, "reconcile", 400, "external_id", outcome="failed")
    report(nid, "reconcile", 400, "external_id", outcome="failed", external_id=" ")
    for wrong in ("another", "msg "):
        report(nid, "reconcile", 409, "external_id mismatch", outcome="failed", external_id=wrong)
    report(nid, "reconcile", 400, "retry", outcome="retry", external_id="msg")
    report(nid, "reconcile", 400, "provider_id", outcome="submitted", external_id="msg")
    for attempt, delay in enumerate((60, 180, 600, 1800, 3600, 3600), 1):
        row = report(nid, "reconcile", outcome="uncertain", external_id="msg", error="still_queued")
        assert row["state"] == "uncertain" and row["reconcile_attempts"] == attempt
        assert row["next_reconcile_at"] == row["updated_at"] + delay
        assert notify_app.notifications.list_uncertain_with_external_id(now=row["next_reconcile_at"] - 1) == []
        assert notify_app.notifications.list_uncertain_with_external_id(now=row["next_reconcile_at"]) == [row]

    receipt = {"provider_id": "prov"} if terminal == "submitted" else {}
    row = report(nid, "reconcile", outcome=terminal, external_id="msg", **receipt)
    assert row["state"] == terminal and row["next_reconcile_at"] is None
    report(nid, "reconcile", 409, terminal, outcome="failed", external_id="msg")

    missing = _enqueue(notify_app, "no-external-id")
    claimed, = notify_app.notifications.claim_batch(claimed_by="relay")
    report(missing, "settle", outcome="uncertain", claim_token=claimed["claim_token"])
    report(missing, "reconcile", 409, "external_id mismatch", outcome="failed", external_id="msg")
    assert notify_app.notifications.list_uncertain_with_external_id() == []

    suppressed = notify_app.notifications.enqueue(
        notify_app.projects.get("demo").spec, event_kind="test", dedupe_key="resolved",
        headline="resolved", payload={}, task_id="resolved", force=True,
    )["notification"]["notification_id"]
    assert notify_app.notifications.suppress_pending_for_task("demo", "resolved") == 1
    report(suppressed, "reconcile", 409, "suppressed", outcome="failed", external_id="msg")


def test_legacy_outbox_upgrade_preserves_accepted_rows_and_backoff(notify_app):
    nid = _enqueue(notify_app, "legacy")
    with notify_app.db.write() as conn:
        conn.execute("DROP INDEX idx_op_notify_reconcile_due")
        conn.execute("ALTER TABLE operator_notifications DROP COLUMN next_reconcile_at")
        conn.execute("ALTER TABLE operator_notifications DROP COLUMN reconcile_attempts")
        # A previous reconcile retry could leave an accepted notification pending.
        conn.execute("UPDATE operator_notifications SET external_id = 'accepted' WHERE notification_id = ?", (nid,))
    upgraded = ControlPlaneApp(StateDB(notify_app.db.path)).notifications
    assert upgraded.claim_batch(claimed_by="relay") == []
    item, = upgraded.list_uncertain_with_external_id()
    assert item["notification_id"] == nid and item["next_reconcile_at"] is None
    upgraded.reconcile(nid, external_id="accepted", outcome="uncertain", now=100)
    reopened = ControlPlaneApp(StateDB(notify_app.db.path)).notifications
    assert reopened.list_uncertain_with_external_id(now=159) == []
    row, = reopened.list_uncertain_with_external_id(now=160)
    assert row["external_id"] == "accepted" and row["reconcile_attempts"] == 1


def test_due_receipts_sort_by_deadline_before_sequence(notify_app):
    outbox = notify_app.notifications
    nids = [_enqueue(notify_app, key) for key in ("first", "second", "third")]
    for item in outbox.claim_batch(claimed_by="relay"):
        outbox.settle(item["notification_id"], claim_token=item["claim_token"],
                      outcome="uncertain", external_id=item["dedupe_key"])
    outbox.reconcile(nids[1], outcome="uncertain", external_id="second", now=100)
    outbox.reconcile(nids[0], outcome="uncertain", external_id="first", now=101)
    due = outbox.list_uncertain_with_external_id(project_ids={"demo"}, now=161)
    assert [row["notification_id"] for row in due] == [nids[2], nids[1], nids[0]]


@pytest.mark.parametrize("surface", ["v1", "ui/api"])
@pytest.mark.parametrize("failure", ["enqueue", "commit"])
def test_escalation_rolls_back_claim_audit_and_mail(tmp_path, monkeypatch, surface, failure):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(_make_spec(notify_cfg={"enabled": True}))
    app.tasks.add_task("demo", TaskSpec("T", "Escalate", owned_paths=("src/example",)))
    original = app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    path = f"/{surface}/projects/demo/tasks/T/escalate"
    enqueue = app.notifications.enqueue_in_tx
    attempted = []

    def interrupt(conn, *args, **kwargs):
        assert app.tasks.get("demo", "T", conn=conn).state == "escalated"
        assert enqueue(conn, *args, **kwargs)["queued"]
        attempted.append(True)
        if failure == "enqueue":
            raise RuntimeError("interrupted after insert")
        # This insert succeeds. SQLite raises only when the outer transaction commits.
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute("UPDATE operator_notifications SET project_id = 'missing'")

    with monkeypatch.context() as patch:
        patch.setattr(app.notifications, "enqueue_in_tx", interrupt)
        assert _post(app, path, {"reason": "need decision"}).status == 500
    assert attempted == [True]
    assert app.tasks.get("demo", "T") == original
    assert app.notifications.list_notifications(project_id="demo") == []
    with app.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM path_leases WHERE task_id='T'").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM audit_log WHERE action='task.escalate'").fetchone()

    response = _post(app, path, {"reason": "need decision"})
    assert response.status == 200
    if surface == "ui/api":
        assert "context" not in response.body["task"]
        decision_id = app.tasks.get("demo", "T").context["decision_id"]
    else:
        decision_id = response.body["task"]["context"]["decision_id"]
    mail, = app.notifications.list_notifications(project_id="demo")
    assert mail["dedupe_key"] == f"task_escalated:T:{decision_id}"


def test_settle_heartbeat_preserves_relay_ok_on_null_or_paused_sending(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"), workspaces=WorkspaceManager(tmp_path / "ws"))
    app.projects.register(_make_spec("demo", {"enabled": True, "transport": "pull_relay"}))

    def _enqueue_and_claim(key: str) -> dict[str, Any]:
        enq = app.notifications.enqueue(
            app.projects.get("demo").spec,
            event_kind="task_escalated",
            dedupe_key=key,
            headline=key,
            payload={"task_id": "T-1"},
            task_id="T-1",
        )
        assert enq["queued"] is True
        res = _post(
            app,
            "/v1/operator-notifications/claim",
            {"relay_id": "r1", "project_ids": ["demo"], "relay_ok": True, "sending_enabled": True},
        )
        assert res.status == 200
        return res.body["notifications"][0]

    # 1. sending_enabled=None on settle MUST NOT degrade relay_ok to False
    item1 = _enqueue_and_claim("k-null")
    r1 = _post(
        app,
        f"/v1/operator-notifications/{item1['notification_id']}/settle",
        {
            "outcome": "submitted",
            "claim_token": item1["claim_token"],
            "external_id": "ext-1",
            "provider_id": "prov-1",
            "relay_id": "r1",
            "sending_enabled": None,
        },
    )
    assert r1.status == 200
    st1 = _get(app, "/v1/operator-notifications/health", {"project_id": "demo"}).body["projects"]["demo"]
    assert st1["status"] == "ok"
    assert st1["relay_ok"] is True

    # 2. sending_enabled=False (e.g. HTTP 423 paused) MUST report paused with relay_ok=True (not degraded)
    item2 = _enqueue_and_claim("k-paused")
    r2 = _post(
        app,
        f"/v1/operator-notifications/{item2['notification_id']}/settle",
        {
            "outcome": "retry",
            "claim_token": item2["claim_token"],
            "http_status": 423,
            "error": "relay_sending_disabled",
            "relay_id": "r1",
            "sending_enabled": False,
        },
    )
    assert r2.status == 200
    st2 = _get(app, "/v1/operator-notifications/health", {"project_id": "demo"}).body["projects"]["demo"]
    assert st2["status"] == "paused"
    assert st2["relay_ok"] is True
    assert st2["sending_enabled"] is False

