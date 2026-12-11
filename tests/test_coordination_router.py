"""Exercise the coordination HTTP contract through the production dispatcher and SQLite stores."""

import json
import shlex
import time

import pytest

from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec
from dcp.server.app import ControlPlaneApp


@pytest.fixture
def app(tmp_path):
    roles = [
        ("member", ["one"], ["tasks:read", "tasks:write"]),
        ("reader", ["one"], ["tasks:read"]),
        ("writer", ["one"], ["tasks:write"]),
        ("relay", ["one"], ["notify:relay"]),
        ("admin", ["*"], ["tasks:read", "tasks:write", "projects:write"]),
    ]
    auth = Authenticator.from_dict({"principals": [
        dict(name=name, projects=projects, scopes=scopes, token_env=name.upper())
        for name, projects, scopes in roles
    ]}, environ={name.upper(): f"test-access-token-{name}" for name, _, _ in roles})
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"), auth=auth)
    config = {"resources": {"slot": {
        "physical_id": "shared-device", "guarantee": "fenced",
        "default_mode": "exclusive", "default_ttl_seconds": 120,
    }}}
    for pid in ("one", "two"):
        spec = ProjectSpec(pid, "local", "localhost", pid, f"org/{pid}", "main", "generic.v1", config)
        app.projects.register(spec)
        for tid in ("sender", "target"):
            app.tasks.add_task(pid, TaskSpec(task_id=tid, title=tid))
            app.tasks.claim_task(pid, tid, owner_thread=f"worker-{tid}", harness="local")
    return app


@pytest.fixture
def api(app):
    def call(method, path, body=None, *, role="member", query=None, status=200):
        response = app.dispatch(
            method, f"/v1/{path}", raw_body=b"" if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer test-access-token-{role}"} if role else {}, query=query,
        )
        assert response.status == status, response.body
        return response.body

    return call


MESSAGES = "projects/one/messages"
DELIVERIES = "coordination/deliveries"
RESOURCES = "projects/one/resources"
NOTE = {
    "target_task_id": "target", "body": "Please confirm",
    "from_task_id": "sender", "message_id": "original",
}


def test_messages_and_replays(api, app):
    payload = dict(NOTE, kind="request", subject="Ready?", ttl_seconds=600, from_harness="local",
                   from_thread="worker-sender", from_principal="forged")
    msg = api("POST", MESSAGES, payload, status=201)["message"]
    assert msg["from_principal"] == "member"
    assert msg["expires_at"] - msg["created_at"] == 600
    for key in ("subject", "kind", "body", "from_thread", "from_harness", "from_task_id", "message_id"):
        assert msg[key] == payload[key]
    assert api("POST", MESSAGES, payload)["message"]["idempotent_replay"]
    path = MESSAGES + "/original"
    assert api("GET", path, role="reader")["message"]["state"] == "pending"

    answer = {"body": "Available", "message_id": "answer", "from_task_id": "target", "from_principal": "forged"}
    reply = api("POST", path + "/reply", answer, status=201)["message"]
    assert (reply["in_reply_to"], reply["target_task_id"], reply["kind"]) == ("original", "sender", "reply")
    assert reply["from_principal"] == "member"
    assert api("POST", path + "/reply", answer)["message"]["idempotent_replay"]
    followup = dict(NOTE, in_reply_to="answer", message_id="followup")
    assert api("POST", MESSAGES, followup, status=201)["message"]["in_reply_to"] == "answer"

    filters = {"task_id": "target", "harness": "local", "owner_thread": "worker-target", "limit": "1"}
    items = api("GET", MESSAGES, query=filters, role="reader")["messages"]
    assert [m["message_id"] for m in items] == ["original"]
    for key in ("task_id", "harness", "owner_thread"):
        assert api("GET", MESSAGES, query={key: "missing"}) == {"messages": []}
    for key in ("harness", "owner_thread"):
        alias = f"target_{key}"
        assert api("GET", MESSAGES, query={alias: "missing"}) == {"messages": []}
        assert api("GET", MESSAGES, query={**filters, alias: filters[key]})["messages"] == items
        assert api("GET", MESSAGES, query={**filters, alias: "other"}, status=400)["error"] == "validation_error"
    legacy = {"target_harness": "local", "target_owner_thread": "worker-target"}
    assert [m["message_id"] for m in api("GET", MESSAGES, query=legacy)["messages"]] == ["original", "followup"]
    assert api("GET", path, query={"mark_read": "false"})["message"]["state"] == "pending"
    assert api("GET", path, query={"mark_read": "true"})["message"]["state"] == "acked"
    assert api("GET", MESSAGES, query=filters)["messages"][0]["message_id"] == "followup"
    items = api("GET", MESSAGES, query=dict(filters, include_read="true"))["messages"]
    assert items[0]["message_id"] == "original"

    ack = api("POST", MESSAGES + "/answer/ack", {"actor": "forged"}, role="writer")
    assert ack["message"]["state"] == "acked"
    audit, = app.db.list_audit(
        "one", entity_type="task_message", entity_id="answer", action="message.acknowledged",
    )
    assert audit["actor"] == "writer"


def test_commitment_window(api):
    now = time.time()
    window = {"scope": "reserved", "not_before": now - 60, "not_after": now + 300}
    api("POST", MESSAGES, dict(NOTE, kind="commitment", commitment=window), status=201)
    path = MESSAGES + "/original/check-window"
    result = api("POST", path, role="reader")
    assert result["ok"] and result["commitment"]["scope"] == "reserved"
    result = api("POST", path, {"min_minutes": 10}, role="reader")
    assert not result["ok"] and result["reason"] == "insufficient_remaining_time"

    short = dict(NOTE, kind="commitment", commitment=dict(window, not_after=now + 30), message_id="short")
    api("POST", MESSAGES, short, status=201)
    assert api("POST", MESSAGES + "/short/check-window")["reason"] == "insufficient_remaining_time"


def test_relay_filters_claim_and_settle(api):
    api("POST", MESSAGES, NOTE, status=201)
    other = "projects/two/messages"
    api("POST", other, dict(NOTE, message_id="other"), role="admin", status=201)
    claim, settle = DELIVERIES + "/claim", DELIVERIES + "/settle"
    assert api("POST", claim, {"project_ids": ["two"]}, role="relay", status=403)["error"] == "forbidden"
    for filters in ({"project_ids": []}, {"harness": "other"},
                    {"owner_threads": ["worker-sender"]}, {"limit": 0}):
        assert api("POST", claim, filters, role="relay") == {"deliveries": []}
    filters = {"project_ids": ["one", "two"], "harness": "local", "owner_threads": ["worker-target"],
               "limit": 2, "lease_seconds": 120}
    delivery, = api("POST", claim, filters, role="relay")["deliveries"]
    assert (delivery["project_id"], delivery["message_id"]) == ("one", "original")
    assert "body" not in delivery
    msg = api("GET", MESSAGES + "/original")["message"]
    assert msg["delivery_claimed_by"] == "relay" and "delivery_claim_token" not in msg
    assert api("POST", claim, role="writer") == {"deliveries": []}

    foreign, = api("POST", claim, {"relay_id": "second-relay"}, role="admin")["deliveries"]
    assert api("GET", other + "/other", role="admin")["message"]["delivery_claimed_by"] == "second-relay"
    receipt = {
        "project_id": "two", "message_id": foreign["message_id"],
        "claim_token": foreign["delivery_claim_token"], "outcome": "turn_started",
    }
    assert api("POST", settle, receipt, role="relay", status=403)["error"] == "forbidden"
    assert api("POST", settle, receipt, role="admin")["delivery"]["state"] == "delivered"

    receipt.update(project_id="one", message_id="original", claim_token=delivery["delivery_claim_token"],
                   detail="started", external_ref="ref-1")
    stale = api("POST", settle, dict(receipt, claim_token="stale"), role="relay", status=409)
    assert stale["error"] == "stale_claim"
    row = api("POST", settle, receipt, role="relay")["delivery"]
    assert row["delivery_state"] == "turn_started"
    assert (row["last_delivery_error"], row["external_ref"]) == ("started", "ref-1")
    assert api("POST", settle, receipt, role="relay", status=409)["error"] == "stale_claim"


def test_notification_relay_project_scope_and_write_boundaries(api):
    path = "operator-notifications"
    for route in ("projects/one/tasks", "projects/one/tasks/target/claim", MESSAGES,
                  RESOURCES + "/slot/acquire", path + "/test"):
        assert api("POST", route, {"project_id": "one"}, role="relay", status=403)["error"] == "forbidden"

    def enqueue(project):
        response = api("POST", path + "/test", {"project_id": project}, role="admin", status=201)
        return response["notification"]["notification_id"]

    own, foreign = enqueue("one"), enqueue("two")
    assert api("POST", path + "/claim", {"project_ids": ["two"]}, role="relay", status=403)["error"] == "forbidden"
    row, = api("POST", path + "/claim", role="relay")["notifications"]
    assert row["notification_id"] == own
    for action in ("settle", "reconcile"):
        assert api("POST", f"{path}/{foreign}/{action}", role="relay", status=403)["error"] == "forbidden"
    receipt = {"claim_token": row["claim_token"], "outcome": "uncertain", "external_id": "mail-1"}
    assert api("POST", f"{path}/{own}/settle", receipt, role="relay")["notification"]["state"] == "uncertain"
    verified = {"outcome": "submitted", "external_id": "mail-1", "provider_id": "delivery-1"}
    assert api("POST", f"{path}/{own}/reconcile", verified, role="relay")["notification"]["state"] == "submitted"


def test_resource_conflict_renew_release_and_fence(api):
    slot = RESOURCES + "/slot"
    holder = {"task_id": "target"}
    options = dict(holder, mode="shared", ttl_seconds=180, reason="in use")
    lease = api("POST", slot + "/acquire", options)["lease"]
    epoch = lease["fence_epoch"]
    assert epoch > 0 and lease["mode"] == "shared"
    listed, = api("GET", RESOURCES, role="reader")["resources"]
    assert listed["fence_epoch"] == epoch and listed["resource_key"] == "slot"
    conflicts = api("POST", slot + "/acquire", {"task_id": "sender"}, status=409)
    assert conflicts["error"] == "resource_conflict" and "shared-device" in conflicts["message"]
    assert conflicts["conflicts"] == listed["holders"]
    for public in (conflicts, listed):
        assert "grant_token" not in json.dumps(public) and lease["grant_token"] not in json.dumps(public)
    assert conflicts["conflicts"][0]["task_id"] == "target"
    cmd = shlex.split(conflicts["suggested_msg_cmd"])
    assert cmd[:3] == ["dcp", "msg", "send"] and cmd[cmd.index("--to-task") + 1] == "target"

    authorized = dict(holder, grant_token=lease["grant_token"])
    renewed = api("POST", slot + "/renew", dict(authorized, ttl_seconds=360))["lease"]
    assert renewed["expires_at"] > lease["expires_at"] and renewed["fence_epoch"] == epoch
    verify = slot + "/verify-fence"
    result = api("POST", verify, {"epoch": epoch}, role="reader")
    assert result == {"valid": True, "reason": "ok", "fence_epoch": epoch}
    assert api("POST", verify, dict(holder, epoch=epoch), role="reader")["valid"]
    assert not api("POST", verify, {"task_id": "sender", "epoch": epoch})["valid"]
    assert api("POST", verify, {"epoch": epoch + 1})["reason"] == "epoch_mismatch"
    assert api("POST", slot + "/release", authorized)["release"] == dict(holder, released=True, resource_key="slot")
    assert api("POST", verify, {"epoch": epoch})["reason"] == "no_active_lease"


def test_force_release_requires_admin(api):
    slot = RESOURCES + "/slot"
    holder = {"task_id": "target"}
    api("POST", slot + "/acquire", holder)
    for value in ("true", 1, None):
        assert api("POST", slot + "/release", dict(holder, force=value), status=400)["error"] == "validation_error"
    forced = dict(holder, force=True)
    assert api("POST", slot + "/release", forced, role="writer", status=403)["error"] == "forbidden"
    assert api("POST", slot + "/release", forced, role="admin")["release"] == dict(
        holder, released=True, resource_key="slot", forced=True,
    )


def test_scopes_and_project_isolation(api):
    project_routes = [
        ("POST", MESSAGES), ("GET", MESSAGES), ("GET", MESSAGES + "/original"),
        ("POST", MESSAGES + "/original/reply"), ("POST", MESSAGES + "/original/ack"),
        ("POST", MESSAGES + "/original/check-window"), ("GET", RESOURCES),
        ("POST", RESOURCES + "/slot/acquire"), ("POST", RESOURCES + "/slot/renew"),
        ("POST", RESOURCES + "/slot/release"), ("POST", RESOURCES + "/slot/verify-fence"),
    ]
    for method, path in project_routes:
        read = method == "GET" or path.endswith(("/check-window", "/verify-fence"))
        assert api(method, path, role="writer" if read else "reader", status=403)["error"] == "forbidden"
        assert api(method, path.replace("/one/", "/two/"), status=403)["error"] == "forbidden"
    for action in ("claim", "settle"):
        path = DELIVERIES + "/" + action
        assert api("POST", path, role=None, status=401)["error"] == "unauthenticated"
        assert api("POST", path, role="reader", status=403)["error"] == "forbidden"

    api("POST", MESSAGES, NOTE, status=201)
    for role in ("writer", "reader"):
        denied = api("GET", MESSAGES + "/original", role=role, query={"mark_read": "true"}, status=403)
        assert denied["error"] == "forbidden"
    assert api("GET", MESSAGES + "/original")["message"]["state"] == "pending"
    assert api("GET", "projects/two/messages/original", role="admin", status=404)["error"] == "not_found"


def test_error_mapping(api, monkeypatch):
    monkeypatch.setattr("dcp.core.coordination.MAX_ACTIVE_MESSAGES_PER_PROJECT", 1)
    assert api("POST", MESSAGES, dict(NOTE, ttl_seconds=0), status=400)["error"] == "validation_error"
    assert api("GET", MESSAGES, query={"limit": "bad"}, status=400)["error"] == "validation_error"
    assert api("POST", MESSAGES, dict(NOTE, target_task_id="missing"), status=404)["error"] == "not_found"
    api("POST", MESSAGES, NOTE, status=201)
    assert api("POST", MESSAGES, dict(NOTE, body="changed"), status=409)["error"] == "conflict"
    assert api("POST", MESSAGES, dict(NOTE, message_id="overflow"), status=429)["error"] == "capacity_exceeded"
    for body in ({"project_ids": "one"}, {"owner_threads": [None]}, {"limit": 0.5}):
        assert api("POST", DELIVERIES + "/claim", body, status=400)["error"] == "validation_error"

    monkeypatch.setattr("dcp.core.resources.MAX_ACTIVE_LEASES_PER_PROJECT", 0)
    full = api("POST", RESOURCES + "/slot/acquire", {"task_id": "target"}, status=429)
    assert full["error"] == "capacity_exceeded"


def test_local_relay_identity(app, api):
    app.auth = None
    msg = api("POST", MESSAGES, NOTE, role=None, status=201)["message"]
    assert msg["from_principal"] == "local"
    delivery, = api("POST", DELIVERIES + "/claim", role=None)["deliveries"]
    assert delivery["message_id"] == "original"
    assert api("GET", MESSAGES + "/original", role=None)["message"]["delivery_claimed_by"] == "local"


def test_direct_thread_http_round_trip_and_isolation(app, api):
    agy_uuid = "1e82c41c-3a68-402e-a132-7965b701f186"
    codex_uuid = "019a2366-24c8-7990-8657-407821df4627"
    app.tasks.add_task("two", TaskSpec(task_id="secret", title="secret"))
    app.tasks.claim_task("two", "secret", owner_thread=codex_uuid, harness="codex")

    # Member on project "one" cannot infer project "two"'s thread harness or send invalid combinations.
    assert api("POST", MESSAGES, {"target_thread": codex_uuid, "body": "probe"}, status=400)["error"] == "validation_error"
    assert api(
        "POST", MESSAGES, {"target_task_id": "target", "target_thread": agy_uuid, "body": "both"}, status=400,
    )["error"] == "validation_error"
    assert api(
        "POST", MESSAGES,
        {"target_thread": agy_uuid, "target_owner_thread": codex_uuid, "target_harness": "antigravity", "body": "clash"},
        status=400,
    )["error"] == "validation_error"

    # Send to Antigravity thread from a Codex session over HTTP (supporting target_owner_thread alias too).
    sent = api(
        "POST", MESSAGES,
        {
            "target_thread": agy_uuid,
            "target_harness": "antigravity",
            "body": "hello agy",
            "from_harness": "codex",
            "from_thread": codex_uuid,
            "message_id": "http-dir-1",
        },
        status=201,
    )["message"]
    assert sent["target_task_id"] is None
    assert sent["target_owner_thread"] == agy_uuid
    assert sent["target_harness"] == "antigravity"
    assert sent["reply_cmd"] is not None

    # Claim and settle via notify:relay principal.
    delivery, = api("POST", DELIVERIES + "/claim", {"harness": "antigravity"}, role="relay")["deliveries"]
    assert delivery["message_id"] == "http-dir-1" and delivery["target_task_id"] is None
    settled = api(
        "POST", DELIVERIES + "/settle",
        {
            "project_id": "one",
            "message_id": "http-dir-1",
            "claim_token": delivery["delivery_claim_token"],
            "outcome": "turn_started",
        },
        role="relay",
    )["delivery"]
    assert settled["state"] == "delivered" and settled["delivery_state"] == "turn_started"

    # Antigravity replies back to Codex over HTTP without from_task_id.
    reply = api(
        "POST", MESSAGES + "/http-dir-1/reply",
        {"body": "hello codex", "from_harness": "antigravity", "from_thread": agy_uuid, "message_id": "http-dir-2"},
        status=201,
    )["message"]
    assert reply["target_task_id"] is None
    assert reply["target_owner_thread"] == codex_uuid
    assert reply["target_harness"] == "codex"

    # Inbox lookup by thread + harness finds the reply, and alias target_owner_thread works on POST too.
    inbox = api("GET", MESSAGES, query={"harness": "codex", "owner_thread": codex_uuid}, role="reader")["messages"]
    assert [m["message_id"] for m in inbox] == ["http-dir-2"]
    alias_msg = api(
        "POST", MESSAGES,
        {"target_owner_thread": agy_uuid, "body": "via alias", "message_id": "http-dir-3"},
        status=201,
    )["message"]
    assert alias_msg["target_harness"] == "antigravity" and alias_msg["target_owner_thread"] == agy_uuid
