"""Exercise the task timeline through its browser API and the real relay state machine."""
import json
import re

import pytest

from dcp.core import ProjectSpec, TaskSpec
from dcp.server.proxy_access import TrustedProxyConfig
from test_ui_settings_and_ia import app, call
from test_ui_trust import Page

BASE = "/ui/api/projects/demo"
DETAIL = BASE + "/tasks/target/detail"
RECONCILE = BASE + "/messages/incoming/reconcile"
PRIVATE = "private-value-from-the-worker"


@pytest.fixture
def inbox(app):
    for tid, harness in (("sender", "codex"), ("target", "claude-code")):
        app.tasks.add_task("demo", TaskSpec(tid, tid))
        app.tasks.claim_task("demo", tid, owner_thread=tid, harness=harness)
    return app.coordination


def send(inbox, mid="incoming", sender="sender", target="target"):
    return inbox.send_message("demo", target_task_id=target, from_task_id=sender, from_harness="codex",
                              from_model="author", target_model="reader", target_host_id="host<1>",
                              kind="review_request", body=PRIVATE, subject=PRIVATE, message_id=mid)


def timeline(response):
    assert response.status == 200, response.body
    return re.search(r'<details class="detail-a2a-card".*?</details>', response.body["html"], re.S)[0]


def test_empty_normal_and_recent_correspondence(app, inbox):
    board = call(app, "GET", "/ui/projects/demo", "operator")
    assert board.status == 200
    page = Page(board.raw_bytes.decode())
    drawer = page.root.find(".//article[@data-task-id='target']//details[@class='task-details']")
    assert drawer is not None and drawer.get("data-lazy-detail") == "1"
    assert any("settings.css" in link.get("href", "") for link in page.root.iter("link"))
    empty = timeline(call(app, "GET", DETAIL))
    assert "暂无 Agent 协作或唤醒记录" in empty and " open" not in empty
    for i in range(9):
        send(inbox, f"out-{i}", sender="target", target="sender")
    send(inbox)
    inbox.ack_message("demo", "incoming", actor="reader<1>")
    result = call(app, "GET", DETAIL)
    card = timeline(result)
    assert [m["message_id"] for m in result.body["a2a_messages"]] == ["incoming", *(f"out-{i}" for i in range(8, 1, -1))]
    assert [m["direction"] for m in result.body["a2a_messages"]] == ["inbound"] + ["outbound"] * 7
    for label in ("收到协作", "发出协作", "评审请求", "codex / author", "claude-code / reader", "目标主机：host&lt;1&gt;",
                  "待唤醒投递", "待签收", "已签收", "签收方：reader&lt;1&gt;", "尝试 0 次"):
        assert label in card
    assert " open" not in card and "review_request" not in card and "data-a2a-reconcile" not in card
    assert PRIVATE not in json.dumps(result.body)


@pytest.mark.parametrize("outcome,label", [("delivered", "已送达会话"), ("failed", "唤醒未送达（邮箱仍可读）")])
def test_reconcile_from_browser(app, inbox, outcome, label):
    send(inbox)
    delivery, = inbox.claim_deliveries(host_id="host<1>")
    token = delivery["delivery_claim_token"]
    inbox.settle_delivery("demo", "incoming", claim_token=token, outcome="uncertain",
                          detail="TimeoutError\n" + PRIVATE, external_ref=PRIVATE)
    result = call(app, "GET", DETAIL)
    card = timeline(result)
    assert " open" in card and "1 条投递异常" in card and "投递结果未明" in card and "超时" in card
    assert 'data-a2a-reconcile="delivered"' in card and 'data-a2a-reconcile="failed"' in card
    assert "尝试 1 次" in card
    for forbidden in (token, "claim_token", PRIVATE, "from_thread", "external_ref", "consumer_token"):
        assert forbidden not in json.dumps(result.body)

    data = {"outcome": outcome, "note": "Checked with recipient", "external_ref": PRIVATE}
    assert call(app, "POST", RECONCILE, data=data).status == 403
    assert app.dispatch("POST", RECONCILE, raw_body=b"{}").status == 401
    headers = {"Authorization": "Bearer test-actor-operator-credential", "Host": "localhost",
               "Origin": "https://other.test", "Content-Type": "application/json"}
    assert app.dispatch("POST", RECONCILE, headers=headers, raw_body=json.dumps(data).encode()).status == 403
    for invalid in ({"outcome": "retry"}, {"outcome": outcome, "note": {}}, {"outcome": outcome, "extra": 1}):
        assert call(app, "POST", RECONCILE, "operator", invalid).status == 400

    app.proxy_access = TrustedProxyConfig.from_dict({"enabled": True, "origin": "https://proxy.test", "allowed_users": ["reader"]})
    headers = {"Host": "proxy.test", "Origin": "https://proxy.test", "X-Forwarded-User": "reader",
               "Content-Type": "application/json"}
    app.projects.register(ProjectSpec.from_dict({"id": "other"}))

    def post(url):
        return app.dispatch("POST", url, headers=headers, raw_body=json.dumps(data).encode(), client_host="127.0.0.1")

    assert post(RECONCILE.replace("/demo/", "/other/")).status == 404
    settled = post(RECONCILE)
    assert settled.status == 200 and settled.body["message"]["delivery_state"] == outcome
    assert post(RECONCILE).status == 409
    for forbidden in (PRIVATE, "claim_token", token, "body", "external_ref", "context"):
        assert forbidden not in json.dumps(settled.body)
    detail = app.dispatch("GET", DETAIL, headers=headers, client_host="127.0.0.1")
    card = timeline(detail)
    assert label in card and "data-a2a-reconcile" not in card and (" open" in card) == (outcome == "failed")
    assert [m["message_id"] for m in inbox.list_inbox("demo", task_id="target")] == ["incoming"]


def test_acknowledgment_and_delivery_confirmation_are_independent(app, inbox):
    for mid, wake in (("queued", "wake_enqueued"), ("checked", "uncertain")):
        send(inbox, mid)
        delivery, = inbox.claim_deliveries(host_id="host<1>")
        inbox.settle_delivery("demo", mid, claim_token=delivery["delivery_claim_token"], outcome=wake)
        inbox.ack_message("demo", mid, actor="reviewer")
    settled = call(app, "POST", RECONCILE.replace("/incoming/", "/checked/"), "operator", {"outcome": "delivered"})
    assert settled.status == 200 and settled.body["message"]["delivery_state"] == "delivered"
    detail = call(app, "GET", DETAIL)
    checked, queued = detail.body["a2a_messages"]
    assert checked["state"] == queued["state"] == "acknowledged"
    assert checked["delivery_state"] == "delivered" and queued["delivery_state"] == "wake_enqueued"
    assert "已送达会话" in timeline(detail) and "唤醒请求已入队" in timeline(detail)


def test_lost_relay_settlement_is_visible_before_next_poll(app, inbox, monkeypatch):
    created_at = send(inbox)["created_at"]
    assert inbox.claim_deliveries(host_id="host<1>", now=created_at, lease_seconds=60)
    monkeypatch.setattr("dcp.core.coordination._clock", lambda now: created_at + 61)
    assert "投递结果未明（需人工核实）" in timeline(call(app, "GET", DETAIL))
    settled = call(app, "POST", RECONCILE, "operator", {"outcome": "failed"})
    assert settled.status == 200 and settled.body["message"]["delivery_attempts"] == 1

