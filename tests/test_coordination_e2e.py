"""Exercise the public coordination CLI against a local DB and a scoped HTTP server."""

import io
import json
import shlex
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from dcp.cli import main
from dcp.cli.client import _LocalAppClient, _LocalAppError
from dcp.cli.coord_relay import CoordRelayRunner, _fetch_inbox
from dataclasses import replace
from dcp.harnesses.registry import HarnessRegistry
from dcp.harnesses.builtins import (
    CAP_OBSERVED_WAKE, GenericHarnessAdapter, WakeAttemptResult,
)
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp, CoreHttpClient, create_http_server


CODEX_THREAD = "a028cd6a-16cb-4d90-b0d1-520af7eaf561"
AGY_THREAD = "503f3243-b115-41bf-88eb-a775080ca57e"
MANIFEST = """\
[project]
id = "demo"

[resources.device]
physical_id = "test-device"
guarantee = "fenced"
default_mode = "exclusive"
default_ttl_seconds = 120

[resources.desk]
physical_id = "test-desk"
guarantee = "advisory"
default_mode = "shared"
default_ttl_seconds = 180
"""


@pytest.fixture
def cli(capsys, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DCP_PROJECT", "demo")
    monkeypatch.delenv("DCP_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    def run(prefix, *argv, status=0):
        rc = main([*prefix, *argv])
        output = capsys.readouterr()
        assert rc == status, (argv, output)
        return json.loads(output.out or output.err)

    return run


@pytest.fixture
def local(cli, tmp_path, monkeypatch):
    def unexpected_http(*args, **kwargs):
        pytest.fail("--db invoked HTTP")

    monkeypatch.setattr(CoreHttpClient, "request", unexpected_http)
    monkeypatch.setenv("DCP_CONFIG", str(tmp_path / "absent.toml"))
    db_path = tmp_path / "state.sqlite"
    prefix = ["--db", str(db_path)]

    def run(*argv, status=0):
        return cli(prefix, *argv, status=status)

    manifest = tmp_path / "project.toml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    project = run("project", "register", str(manifest))
    assert set(project["config"]["resources"]) == {"device", "desk"}
    app = ControlPlaneApp(StateDB(db_path))
    for task, harness, thread in (("asker", "codex", CODEX_THREAD), ("holder", "antigravity", AGY_THREAD)):
        app.tasks.add_task("demo", TaskSpec(task_id=task, title=task))
        app.tasks.claim_task("demo", task, owner_thread=thread, harness=harness)
    return run, app


@pytest.fixture
def adapters():
    calls = []

    class RecordingAdapter(GenericHarnessAdapter):
        capability = CAP_OBSERVED_WAKE

        def owns_local_session(self, target_thread):
            return True

        def deliver_wake(self, target_thread, ref, *, allow_headless_resume=False):
            calls.append((self.name, target_thread, ref.message_id))
            return WakeAttemptResult("wake_enqueued", "queued", capability=self.capability)

        def observe_turn_started(self, target_thread, *, after_ts, msg_id):
            return (self.name, target_thread, msg_id) in calls

    registry = HarnessRegistry()
    for name in ("antigravity", "codex"):
        registry.register(replace(registry.resolve(name), wake=RecordingAdapter(name)))
    return registry, calls


def test_local_coordination_lifecycle(local, adapters, tmp_path, monkeypatch):
    run, app = local
    registry, deliveries = adapters
    client = _LocalAppClient(app)
    resources = run("res", "list")["resources"]
    assert {r["resource_key"]: r["guarantee"] for r in resources} == {"desk": "advisory", "device": "fenced"}
    for task in ("holder", "asker"):
        assert run("res", "acquire", "--resource", "desk", "--task", task)["lease"]["mode"] == "shared"
    holder = ("--resource", "device", "--task", "holder")
    grant = run("res", "acquire", *holder, "--reason", "running checks")
    epoch = grant["lease"]["fence_epoch"]
    assert run(*shlex.split(grant["next_action"])[1:])["valid"]
    assert run("res", "renew", *holder, "--grant-token", grant["lease"]["grant_token"],
               "--ttl", "300")["lease"]["fence_epoch"] == epoch
    with pytest.raises(_LocalAppError) as conflict:
        client.request("POST", "/v1/projects/demo/resources/device/acquire", {"task_id": "asker"})
    assert conflict.value.status == 409
    error = run("res", "acquire", "--resource", "device", "--task", "asker", status=4)
    assert error["conflicts"] == conflict.value.body["conflicts"]
    assert error["code"] == "resource_conflict" and error["conflicts"][0]["task_id"] == "holder"

    request_cmd = shlex.split(error["suggested_msg_cmd"])[1:] + ["--from-task", "asker", "--id", "question"]
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_THREAD)
    sent = run(*request_cmd)["message"]
    assert (sent["kind"], sent["from_harness"], sent["from_thread"]) == ("request", "codex", CODEX_THREAD)
    assert "body" not in sent and "delivery_state" not in sent
    relay = CoordRelayRunner(client, registry=registry, observe_wait_seconds=0)
    assert relay.run_once()["results"][0]["outcome"] == "turn_started"
    inbox = ("msg", "inbox", "--task", "holder", "--harness", "antigravity", "--thread", AGY_THREAD)
    ref, = run(*inbox)["messages"]
    read = run(*shlex.split(ref["read_cmd"])[1:], "--ack")["message"]
    assert read["body"] == app.coordination.read_message("demo", "question")["body"] and read["state"] == "acked"
    assert run(*inbox)["messages"] == []
    assert run(*inbox, "--include-read")["messages"][0]["message_id"] == "question"
    assert run("msg", "inbox", "--thread", CODEX_THREAD)["messages"] == []

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_THREAD)
    body = tmp_path / "promise.txt"
    body.write_text("It's available.\n请在窗口内使用。\n", encoding="utf-8")
    now = datetime.now(timezone.utc)
    reply = run("msg", "reply", "--id", "question", "--reply-id", "promise", "--kind", "commitment",
                "--from-task", "holder", "--harness", "antigravity", "--body-file", str(body),
                "--scope", "device", "--not-before", (now - timedelta(minutes=1)).isoformat(),
                "--not-after", (now + timedelta(minutes=10)).isoformat(), "--timezone", "UTC",
                "--verify-cmd", "check-device")["message"]
    assert "body" not in reply and reply["in_reply_to"] == "question"
    assert reply["from_thread"] == AGY_THREAD and reply["commitment"]["verify_cmd"] == "check-device"
    assert app.coordination.read_message("demo", "promise")["body"] == body.read_text()
    assert relay.run_once()["results"][0]["outcome"] == "turn_started"
    assert deliveries == [("antigravity", AGY_THREAD, "question"), ("codex", CODEX_THREAD, "promise")]
    check = ("msg", "check-window", "--id", "promise", "--min-minutes", "5")
    assert run(*check)["ok"]
    with monkeypatch.context() as clock:
        clock.setattr("dcp.core.coordination._clock", lambda _: now.timestamp() + 6 * 60)
        assert run(*check, status=1)["reason"] == "insufficient_remaining_time"

    assert run("msg", "ack", "--id", "promise")["message"]["state"] == "acked"
    waited = run(*request_cmd, "--harness", "codex", "--wait", "1")
    assert waited["message"]["idempotent_replay"] and waited["wait_status"] == "replied"
    assert waited["reply"]["body"] == body.read_text()

    run("msg", "send", "--to-task", "holder", "--body", "old notice", "--id", "old", "--harness", "codex")
    token = app.tasks.get("demo", "holder").claim_token
    run("task", "requeue", "--id", "holder", "--claim-token", token)
    app.tasks.claim_task("demo", "holder", owner_thread="successor", harness="codex")
    assert relay.run_once()["claimed"] == 0 and len(deliveries) == 2
    assert "delivery_state" not in run("msg", "read", "--id", "old")["message"]
    assert run("msg", "read", "--id", "old", "--raw")["message"]["delivery_state"] == "suppressed"
    assert run(*check, status=1)["reason"] == "sender_owner_changed"
    fence = ("res", "verify-fence", *holder, "--epoch")
    assert not run(*fence, str(epoch), status=1)["valid"]
    fresh_grant = run("res", "acquire", *holder)["lease"]
    fresh = fresh_grant["fence_epoch"]
    assert fresh > epoch and run(*fence, str(fresh))["valid"]
    assert run(*fence, str(epoch), status=1)["reason"] == "epoch_mismatch"
    assert run("res", "release", *holder, "--grant-token", fresh_grant["grant_token"])["release"]["released"]

    run("msg", "send", "--to-task", "holder", "--body", "keep", "--harness", "codex", "--id", "live")
    pruned = app.db.prune_terminal(older_than_seconds=60, now=time.time() + 240)
    assert pruned["pruned_task_messages"] == 3 and pruned["pruned_resource_leases"] == 2
    assert [m["message_id"] for m in run("msg", "inbox", "--include-read")["messages"]] == ["live"]


@pytest.mark.parametrize("resource", ["device", "desk"])
def test_old_grant_cannot_modify_successor_lease(local, resource):
    run, app = local
    client = _LocalAppClient(app)
    holder = ("--resource", resource, "--task", "holder")
    old = run("res", "acquire", *holder)["lease"]
    app.tasks.requeue_task("demo", "holder")
    app.tasks.claim_task("demo", "holder", owner_thread="successor", harness="codex")
    path = f"/v1/projects/demo/resources/{resource}"

    def rejected(action, status, error, **fields):
        with pytest.raises(_LocalAppError) as exc:
            client.request("POST", f"{path}/{action}", {"task_id": "holder", **fields})
        assert (exc.value.status, exc.value.body["error"]) == (status, error)

    rejected("release", 409, "stale_claim", grant_token=old["grant_token"])
    fresh = run("res", "acquire", *holder, "--ttl", "600")["lease"]
    assert fresh["grant_token"] != old["grant_token"] and fresh["owner_gen"] > old["owner_gen"]
    for action in ("renew", "release"):
        rejected(action, 409, "stale_claim", grant_token=old["grant_token"])
        rejected(action, 400, "validation_error")
        for invalid in (None, "", 1):
            rejected(action, 400, "validation_error", grant_token=invalid)

    listed = run("res", "list")["resources"]
    current, = next(item["holders"] for item in listed if item["resource_key"] == resource)
    assert current["owner_thread"] == "successor"
    assert current["expires_at"] == fresh["expires_at"] and current["owner_gen"] == fresh["owner_gen"]
    fenced = fresh["guarantee"] == "fenced"
    verification = run("res", "verify-fence", *holder, "--epoch", str(fresh["fence_epoch"]), status=0 if fenced else 1)
    assert verification["valid"] == fenced
    assert run("res", "release", *holder, "--force")["release"] == {
        "released": True, "forced": True, "resource_key": resource, "task_id": "holder",
    }


@pytest.mark.parametrize("action,flags", [
    ("renew", []), ("release", []), ("release", ["--force", "--grant-token", "token"]),
])
def test_resource_cli_requires_one_authorization(action, flags, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["res", action, "--resource", "device", "--task", "holder", *flags])
    assert exc.value.code == 2 and "--grant-token" in capsys.readouterr().err


def test_coord_watch_fetches_only_target_session(local):
    _, app = local
    for task, harness, thread in (("other-host", "antigravity", CODEX_THREAD), ("other-thread", "codex", AGY_THREAD)):
        app.tasks.add_task("demo", TaskSpec(task_id=task, title=task))
        app.tasks.claim_task("demo", task, owner_thread=thread, harness=harness)
    for task in ("holder", "other-host", "other-thread", "asker"):
        app.coordination.send_message("demo", target_task_id=task, body="message", message_id=f"for-{task}")
    args = SimpleNamespace(db=app.db.path, project="demo")
    project, rows = _fetch_inbox(args, {}, "codex", CODEX_THREAD)
    assert project == "demo" and [m["message_id"] for m in rows] == ["for-asker"]


@pytest.mark.parametrize("failure", ["adapter", "settle", None])
def test_relay_once_exit_status_and_no_replay(local, adapters, monkeypatch, failure):
    run, app = local
    registry, deliveries = adapters
    monkeypatch.setattr("dcp.cli.client.project_harness_registry", lambda *_: registry)
    app.coordination.send_message("demo", target_task_id="holder", body="notice", message_id="notice")
    if failure == "adapter":
        def timeout(thread, ref, **kwargs):
            deliveries.append(("antigravity", thread, ref.message_id))
            raise TimeoutError("delivery unconfirmed")

        monkeypatch.setattr(registry.resolve("antigravity").wake, "deliver_wake", timeout)

    settlements = []
    request = _LocalAppClient.request

    def record_request(client, method, path, payload=None):
        if path.endswith("/settle"):
            settlements.append(payload["outcome"])
            if failure == "settle":
                raise TimeoutError("settlement unconfirmed")
        return request(client, method, path, payload)

    monkeypatch.setattr(_LocalAppClient, "request", record_request)
    command = ("coord", "relay", "--once", "--observe-wait", "0")
    result = run(*command, status=6 if failure else 0)
    row, = result["results"]
    assert result["claimed"] == 1 and row["message_id"] == "notice"
    if failure:
        assert result["outcome"] == row["outcome"] == "uncertain"
    else:
        assert row["outcome"] == "turn_started"
    if failure == "adapter":
        assert app.coordination.read_message("demo", "notice")["delivery_state"] == "uncertain"
    assert run(*command) == {"claimed": 0, "results": []}
    assert deliveries == [("antigravity", AGY_THREAD, "notice")]
    assert settlements == ["uncertain" if failure == "adapter" else "turn_started"]


def test_relay_once_checks_individual_receipts(local, monkeypatch):
    run, _ = local
    summary = {"claimed": 2, "results": [{"outcome": "turn_started"}, {"outcome": "uncertain"}]}
    monkeypatch.setattr(CoordRelayRunner, "run_once", lambda self: summary)
    result = run("coord", "relay", "--once", status=6)
    assert result["code"] == "uncertain" and result["results"] == summary["results"]


def test_sender_identity_stdin_and_wait_timeout(local, monkeypatch):
    run, _ = local
    send = ("msg", "send", "--to-task", "holder", "--from-task", "asker", "--id", "request")
    for value in ("-1", "61", "nan"):
        assert "--wait" in run(*send, "--body", "text", "--wait", value, status=1)["message"]
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_THREAD)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_THREAD)
    assert "--harness" in run(*send, "--body", "text", status=1)["message"]
    assert not run("msg", "inbox")["messages"]
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    run("msg", "send", "--to-task", "asker", "--body", "unrelated")
    # One-way messages without --from-task omit reply_cmd, direct next_action to ack, and reject --wait > 0.
    one_way_send = run("msg", "send", "--to-task", "holder", "--body", "fyi", "--id", "fyi-1")
    assert "reply_cmd" not in one_way_send["message"] and "body" not in one_way_send["message"]
    assert run("msg", "send", "--to-task", "holder", "--body", "fyi", "--id", "fyi-1", "--raw")["message"]["reply_cmd"] is None
    one_way_read = run("msg", "read", "--id", "fyi-1")
    assert "reply_cmd" not in one_way_read["message"]
    assert one_way_read["next_action"].find(" msg ack ") > 0
    assert run("msg", "read", "--id", "fyi-1", "--raw")["message"]["reply_cmd"] is None
    assert "--from-task" in run("msg", "send", "--to-task", "holder", "--body", "wait?", "--wait", "1", status=1)["message"]
    body = "多行\n'$text'\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    pending = run(*send, "--body", "-", "--wait", "0.01")
    assert pending["wait_status"] == "pending" and pending["reply"] is None
    msg = run("msg", "read", "--id", "request")["message"]
    assert msg["body"] == body and msg["state"] == "pending"
    assert "from_thread" not in msg and "from_harness" not in msg
    raw_msg = run("msg", "read", "--id", "request", "--raw")["message"]
    assert raw_msg["from_thread"] is None and raw_msg["from_harness"] is None
    assert "--scope" in run("msg", "reply", "--id", "request", "--body", "yes",
                            "--kind", "commitment", status=1)["message"]


def test_wait_picks_up_a_later_reply_in_a_full_inbox(local, monkeypatch):
    run, app = local
    monkeypatch.setattr("dcp.core.coordination.MAX_ACTIVE_MESSAGES_PER_PROJECT", 2)
    store = app.coordination
    for mid in ("older-1", "older-2"):
        store.send_message("demo", target_task_id="asker", body="old receipt", message_id=mid)
        store.ack_message("demo", mid)

    def send_reply(_interval):
        store.reply_message("demo", "question", body="now available", message_id="later")
        assert [m["message_id"] for m in store.list_inbox("demo", task_id="asker", include_read=True)] == [
            "older-1", "older-2",
        ]

    monkeypatch.setattr("dcp.cli.coord_cli.time", SimpleNamespace(monotonic=time.monotonic, sleep=send_reply))
    result = run("msg", "send", "--to-task", "holder", "--from-task", "asker", "--body", "available?",
                 "--id", "question", "--wait", "1")
    assert result["wait_status"] == "replied"
    assert result["reply"]["message_id"] == "later" and result["reply"]["in_reply_to"] == "question"


def test_resource_manifest_validation(cli, tmp_path):
    prefix = ["--db", str(tmp_path / "db")]
    path = tmp_path / "project.json"
    path.write_text(json.dumps({"project_id": "demo", "config": {"resources": []}}))
    assert cli(prefix, "project", "register", str(path), status=1)["code"] == "validation_error"
    assert cli(prefix, "project", "list") == []
    path.write_text(json.dumps({"project_id": "demo", "config": {}}))
    cli(prefix, "project", "register", str(path))
    assert cli(prefix, "res", "list") == {"resources": []}


def test_scoped_http_cli_and_relay(cli, adapters, monkeypatch, tmp_path):
    registry, deliveries = adapters
    monkeypatch.setattr("dcp.cli.client.project_harness_registry", lambda *_: registry)
    token = "coordination-test-member"
    auth = Authenticator.from_dict({"principals": [{
        "name": "member", "token_env": "MEMBER", "projects": ["demo"], "scopes": ["tasks:read", "tasks:write"],
    }]}, environ={"MEMBER": token})
    app = ControlPlaneApp(StateDB(tmp_path / "server.db"), auth=auth)
    manifest = tmp_path / "project.toml"
    manifest.write_text(MANIFEST)
    app.projects.register(ProjectSpec.from_file(manifest))
    app.projects.register(ProjectSpec.from_dict({"project_id": "other"}))
    for project in ("demo", "other"):
        for task in ("sender", "target"):
            app.tasks.add_task(project, TaskSpec(task_id=task, title=task))
            app.tasks.claim_task(project, task, owner_thread=CODEX_THREAD, harness="codex")
    app.coordination.send_message("other", target_task_id="target", body="private", message_id="foreign")
    server = create_http_server(app, host="127.0.0.1", port=0)
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        def run(*args, status=0):
            return cli([], *args, status=status)

        profile = tmp_path / "client.toml"
        profile.write_text(f'core_url = "{origin}"\ntoken_env = "MEMBER"\n')
        monkeypatch.setenv("DCP_CONFIG", str(profile))
        monkeypatch.setenv("MEMBER", token)
        http = CoreHttpClient(origin, token=token)
        lease = run("res", "acquire", "--resource", "device", "--task", "target")["lease"]
        assert lease["fence_epoch"] > 0
        path = "/v1/projects/demo/resources/device/acquire"
        with pytest.raises(HTTPError) as conflict:
            http.request("POST", path, {"task_id": "sender"})
        assert conflict.value.code == 409
        result = run("res", "acquire", "--resource", "device", "--task", "sender", status=4)
        assert result["conflicts"][0]["task_id"] == "target" and result["suggested_msg_cmd"]
        send = [*shlex.split(result["suggested_msg_cmd"])[1:], "--from-task", "sender", "--id", "request"]
        msg = run(*send, "--raw")["message"]
        assert msg["from_principal"] == "member"
        receipt = run("coord", "relay", "--harness", "codex", "--once", "--observe-wait", "0", "--relay-id", "worker")
        assert receipt["results"][0]["outcome"] == "turn_started"
        assert deliveries == [("codex", CODEX_THREAD, msg["message_id"])]
        read = cli(["--config", str(profile)], *shlex.split(msg["read_cmd"])[1:])["message"]
        assert read["body"] == msg["body"] and "delivery_state" not in read
        raw_read = cli(["--config", str(profile)], *shlex.split(msg["read_cmd"])[1:], "--raw")["message"]
        assert raw_read["delivery_state"] == "turn_started"
        reply = run("msg", "reply", "--id", msg["message_id"], "--body", "ready")["message"]
        assert reply["in_reply_to"] == msg["message_id"]
        receipt_path = f"/v1/projects/demo/messages/{msg['message_id']}/reply"
        waited = run(*send, "--wait", "1")
        assert waited["wait_status"] == "replied" and waited["reply"]["body"] == "ready"
        with pytest.raises(HTTPError) as denied:
            http.request("GET", receipt_path.replace("/demo/", "/other/"))
        assert denied.value.code == 403
        run("coord", "relay", "--max-iterations", "1", "--poll-seconds", "0", "--observe-wait", "0")
        assert len(deliveries) == 2 and deliveries[-1][-1] == reply["message_id"]
        assert run("coord", "relay", "--once")["claimed"] == 0
        assert app.coordination.read_message("other", "foreign")["delivery_state"] == "unclaimed"
        for args in (("msg", "inbox"), ("res", "list")):
            assert run(*args, "--project", "other", status=3)["code"] == "forbidden"
        monkeypatch.delenv("MEMBER")
        assert run("msg", "inbox", status=3)["code"] == "unauthenticated"
        assert run("coord", "relay", "--once", status=3)["code"] == "unauthenticated"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_local_host_setup_and_doctor(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    prefix = ["--db", str(tmp_path / "db")]
    sidecar = cli(prefix, "coord", "setup-sidecar", "--no-enable", "--poll-seconds", "5")
    assert sidecar["changed"] and not sidecar["enabled"]
    assert set(cli(prefix, "coord", "install-hooks", "--host", "codex")) == {"codex"}
    hooks = cli(prefix, "coord", "install-hooks")
    assert hooks["antigravity"]["changed"] and not hooks["codex"]["changed"]
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_THREAD)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_THREAD)
    doctor = cli(prefix, "coord", "doctor")
    assert doctor["sidecar"]["installed"] and not doctor["sidecar"]["enabled"]
    assert doctor["sidecar"]["scope"] == "all"
    assert doctor["hooks"]["codex"]["PreToolUse"]["installed"]
    assert any("--harness" in warning for warning in doctor["warnings"])


def test_polling_uses_read_snapshots_and_indexed_message_queries(local, monkeypatch):
    _, app = local
    db = app.db
    spec = app.projects.get("demo").spec
    now = time.time()
    msg = app.coordination.send_message("demo", target_task_id="holder", body="hello", ttl_seconds=60, now=now)
    grant = app.resources.acquire(spec, "device", task_id="holder", ttl_seconds=60, now=now)
    token = app.coordination.claim_deliveries(now=now)[0]
    assert token["message_id"] == msg["message_id"]

    # Capture the production SQL, including bound values, rather than explaining a test-only approximation.
    statements = []
    connect = db._connect

    def trace_connect():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "_connect", trace_connect)
    app.coordination.claim_deliveries(now=now)
    monkeypatch.setattr(db, "write", lambda: pytest.fail("polling acquired the SQLite writer"))
    assert app.coordination.list_inbox("demo", now=now)
    assert app.coordination.list_inbox("demo", task_id="holder", now=now)
    assert app.coordination.read_message("demo", msg["message_id"], now=now)["state"] == "pending"
    assert app.resources.verify_fence(spec, "device", epoch=grant["fence_epoch"], now=now)["valid"]
    assert app.coordination.list_inbox("demo", now=now + 60) == []
    for ack in (False, True):
        expired = app.coordination.read_message("demo", msg["message_id"], mark_read=ack, now=now + 60)
        assert (expired["state"], expired["delivery_state"], expired["ttl_remaining_seconds"]) == ("expired", "uncertain", 0)
        assert expired["delivery_claimed_by"] is None and expired["delivery_lease_until"] is None
    assert not any(r["holders"] for r in app.resources.list_resources(spec, now=now + 60))
    assert not app.resources.verify_fence(spec, "device", epoch=grant["fence_epoch"], now=now + 60)["valid"]

    queries = {sql for sql in statements if "FROM task_messages" in sql and
               (sql.startswith("SELECT") or sql.startswith("UPDATE task_messages SET state = 'expired'"))}
    assert any("WHERE seq IN (SELECT" in q for q in queries)
    assert any("target_task_id =" in q and q.startswith("SELECT") for q in queries)
    with db.read() as conn:
        for query in queries:
            plan = [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + query)]
            assert any("SEARCH task_messages USING" in step for step in plan), (query, plan)
            assert not any("SCAN task_messages" in step for step in plan), (query, plan)
        assert conn.execute("SELECT state FROM task_messages").fetchone()[0] == "pending"
        assert conn.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0] == 1


def test_msg_read_inbox_ack_compact_by_default_and_raw_opt_in(local, monkeypatch):
    run, app = local
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_THREAD)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    run("msg", "send", "--to-task", "holder", "--id", "note-bare", "--body", "hello bare")
    run(
        "msg", "send", "--to-task", "holder", "--from-task", "asker", "--id", "req-subj",
        "--kind", "request", "--subject", "Need slot", "--body", "Can I deploy?",
    )
    now = datetime.now(timezone.utc)
    run(
        "msg", "reply", "--id", "req-subj", "--reply-id", "commit-1", "--kind", "commitment",
        "--from-task", "holder", "--body", "Window granted",
        "--scope", "deploy", "--not-before", (now - timedelta(minutes=1)).isoformat(),
        "--not-after", (now + timedelta(minutes=10)).isoformat(), "--timezone", "UTC",
        "--verify-cmd", "true",
    )

    internal_keys = {
        "seq", "payload_sha256", "delivery_attempts", "delivery_claimed_by",
        "delivery_lease_until", "delivery_state", "last_delivery_error",
        "created_at", "updated_at", "expires_at", "ttl_remaining_seconds",
        "from_owner_gen", "from_principal", "from_thread",
        "target_owner_gen", "target_owner_thread", "target_harness",
        "external_ref",
    }

    # 1) Compact read omits internal/null fields and empty subject, keeps next_action.
    bare = run("msg", "read", "--id", "note-bare")
    assert set(bare["message"]) == {
        "message_id", "project_id", "target_task_id", "kind", "state", "body", "from_harness", "reply_cmd",
    }
    assert bare["message"]["body"] == "hello bare"
    assert bare["next_action"].find(" msg reply ") > 0
    assert not (set(bare["message"]) & internal_keys)
    assert "read_cmd" not in bare["message"]

    req = run("msg", "read", "--id", "req-subj")
    assert set(req["message"]) == {
        "message_id", "project_id", "target_task_id", "kind", "state", "body",
        "subject", "from_task_id", "from_harness", "reply_cmd",
    }
    assert req["message"]["subject"] == "Need slot"
    assert shlex.split(req["next_action"])[3:] == shlex.split(req["message"]["reply_cmd"])[1:]

    commit = run("msg", "read", "--id", "commit-1")
    assert "commitment" in commit["message"] and commit["message"]["commitment"]["scope"] == "deploy"
    assert commit["message"]["in_reply_to"] == "req-subj"
    assert not (set(commit["message"]) & internal_keys)

    # 2) --raw on read preserves full unmodified server payload.
    raw_bare = run("msg", "read", "--id", "note-bare", "--raw")
    assert internal_keys.issubset(set(raw_bare["message"]))
    assert raw_bare["message"]["commitment"] is None
    assert raw_bare["message"]["read_cmd"].startswith("dcp msg read ")
    # HTTP/core API remains completely unchanged.
    assert internal_keys.issubset(set(app.coordination.read_message("demo", "note-bare")))

    # 3) Compact inbox vs --raw inbox.
    inbox_rows = run("msg", "inbox", "--task", "holder")["messages"]
    assert [m["message_id"] for m in inbox_rows] == ["note-bare", "req-subj"]
    for row in inbox_rows:
        assert not (set(row) & internal_keys)
        assert row["read_cmd"].startswith("dcp msg read ")
        assert all(v is not None and v != "" for v in row.values())
    assert "subject" not in inbox_rows[0]
    assert inbox_rows[1]["subject"] == "Need slot" and inbox_rows[1]["from_task_id"] == "asker"

    raw_inbox = run("msg", "inbox", "--task", "holder", "--raw")["messages"]
    assert "delivery_state" in raw_inbox[0] and "seq" in raw_inbox[0] and "expires_at" in raw_inbox[0]

    # 4) Compact ack omits duplicate body & internal metadata; --raw ack preserves full payload.
    acked = run("msg", "ack", "--id", "note-bare")
    assert acked == {
        "message": {
            "message_id": "note-bare",
            "project_id": "demo",
            "target_task_id": "holder",
            "state": "acked",
        }
    }
    raw_acked = run("msg", "ack", "--id", "req-subj", "--raw")["message"]
    assert raw_acked["state"] == "acked"
    assert raw_acked["body"] == "Can I deploy?"
    assert "delivery_state" in raw_acked and "payload_sha256" in raw_acked


    # 5) Compact send & reply omit echoed body & internal metadata; --raw preserves full payload.
    send_internal = internal_keys - {"from_thread"}
    compact_send = run("msg", "send", "--to-task", "holder", "--from-task", "asker", "--id", "cmp-s", "--body", "echo check")
    assert "body" not in compact_send["message"] and not (set(compact_send["message"]) & send_internal)
    assert compact_send["message"]["message_id"] == "cmp-s" and compact_send["next_action"]
    raw_send = run("msg", "send", "--to-task", "holder", "--from-task", "asker", "--id", "cmp-s", "--body", "echo check", "--raw")
    assert raw_send["message"]["body"] == "echo check" and "delivery_state" in raw_send["message"]
    compact_reply = run("msg", "reply", "--id", "cmp-s", "--reply-id", "cmp-r", "--body", "reply body")
    assert "body" not in compact_reply["message"] and not (set(compact_reply["message"]) & send_internal)
    assert compact_reply["message"]["in_reply_to"] == "cmp-s"
    raw_reply = run("msg", "reply", "--id", "cmp-s", "--reply-id", "cmp-r", "--body", "reply body", "--raw")
    assert raw_reply["message"]["body"] == "reply body" and "delivery_state" in raw_reply["message"]


def test_direct_thread_cli_dual_harness_bidirectional_and_indexed_queries(local, adapters, tmp_path, monkeypatch, capsys):
    run, app = local
    registry, deliveries = adapters
    client = _LocalAppClient(app)
    monkeypatch.setenv("HOME", str(tmp_path))
    codex_home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    agy_idle = "1e82c41c-3a68-402e-a132-7965b701f186"
    codex_idle = "019a2366-24c8-7990-8657-407821df4627"
    agy_done_only = "44444444-4444-4444-4444-444444444444"

    # Provision local disk fingerprints for agy_idle and codex_idle (neither owns any active task).
    (tmp_path / ".gemini/antigravity/brain" / agy_idle).mkdir(parents=True)
    rollout = codex_home / "sessions" / datetime.now().strftime("%Y/%m/%d") / f"rollout-{codex_idle}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("{}\n", encoding="utf-8")

    # Provision a completed task for agy_done_only (no local brain dir) to exercise server-side inference.
    app.tasks.add_task("demo", TaskSpec(task_id="done-only", title="done"))
    app.tasks.claim_task("demo", "done-only", owner_thread=agy_done_only, harness="antigravity")
    app.tasks.complete_task("demo", "done-only")

    # CLI target validation: mutually exclusive --to-task / --to-thread and --to-harness guard.
    with pytest.raises(SystemExit) as missing_target:
        main(["msg", "send", "--body", "hi"])
    assert missing_target.value.code == 2 and "--to-task" in capsys.readouterr().err
    with pytest.raises(SystemExit) as both_targets:
        main(["msg", "send", "--to-task", "holder", "--to-thread", agy_idle, "--body", "hi"])
    assert both_targets.value.code == 2 and "--to-thread" in capsys.readouterr().err
    assert "--to-harness" in run(
        "msg", "send", "--to-task", "holder", "--to-harness", "codex", "--body", "bad", status=1,
    )["message"]

    # Outside a session, --to-thread --wait without --from-task fails fast.
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    assert "--from-task" in run(
        "msg", "send", "--to-thread", agy_idle, "--body", "wait?", "--wait", "1", status=1,
    )["message"]

    # 1) Codex session sends directly to an idle Antigravity thread (auto-detected locally as antigravity).
    monkeypatch.setenv("CODEX_THREAD_ID", codex_idle)
    sent = run("msg", "send", "--to-thread", agy_idle, "--id", "c2a-1", "--subject", "Sync", "--body", "Ping AGY")["message"]
    assert "target_task_id" not in sent and "body" not in sent
    assert (sent["target_owner_thread"], sent["target_harness"]) == (agy_idle, "antigravity")
    assert (sent["from_thread"], sent["from_harness"]) == (codex_idle, "codex")
    assert sent["reply_cmd"] is not None
    assert run("msg", "send", "--to-thread", agy_idle, "--id", "c2a-1", "--subject", "Sync", "--body", "Ping AGY", "--raw")["message"]["target_task_id"] is None

    relay = CoordRelayRunner(client, registry=registry, observe_wait_seconds=0)
    assert relay.run_once()["results"][0]["outcome"] == "turn_started"
    assert deliveries == [("antigravity", agy_idle, "c2a-1")]

    # Compact inbox & read surface session addressing and reply_cmd; --raw preserves full metadata.
    inbox = run("msg", "inbox", "--harness", "antigravity", "--thread", agy_idle)["messages"]
    assert len(inbox) == 1
    assert set(inbox[0]) == {
        "message_id", "project_id", "target_owner_thread", "target_harness",
        "kind", "state", "read_cmd", "subject", "from_harness", "from_thread",
    }
    read_out = run(*shlex.split(inbox[0]["read_cmd"])[1:])
    assert shlex.split(read_out["next_action"])[3:] == shlex.split(read_out["message"]["reply_cmd"])[1:]
    assert read_out["message"]["target_owner_thread"] == agy_idle
    assert read_out["message"]["target_harness"] == "antigravity"
    assert read_out["message"]["from_thread"] == codex_idle
    assert "target_task_id" not in read_out["message"]
    assert run("msg", "read", "--id", "c2a-1", "--raw")["message"]["target_task_id"] is None

    # 2) Antigravity replies back to Codex without --from-task; relay delivers to Codex.
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", agy_idle)
    reply = run("msg", "reply", "--id", "c2a-1", "--reply-id", "a2c-1", "--body", "Pong Codex")["message"]
    assert "target_task_id" not in reply and "body" not in reply
    assert (reply["target_owner_thread"], reply["target_harness"]) == (codex_idle, "codex")
    assert run("msg", "reply", "--id", "c2a-1", "--reply-id", "a2c-1", "--body", "Pong Codex", "--raw")["message"]["target_task_id"] is None
    assert relay.run_once()["results"][0]["outcome"] == "turn_started"
    assert deliveries[-1] == ("codex", codex_idle, "a2c-1")

    ack_out = run("msg", "ack", "--id", "a2c-1")
    assert ack_out == {
        "message": {
            "message_id": "a2c-1",
            "project_id": "demo",
            "target_owner_thread": codex_idle,
            "target_harness": "codex",
            "state": "acked",
        }
    }

    # 3) Antigravity sends to Codex with --wait (no --from-task needed in session) and receives reply.
    def codex_replies(_interval):
        app.coordination.reply_message(
            "demo", "a2c-wait", body="Immediate Codex reply", from_harness="codex", from_thread=codex_idle,
            message_id="c2a-wait-reply",
        )

    monkeypatch.setattr("dcp.cli.coord_cli.time", SimpleNamespace(monotonic=time.monotonic, sleep=codex_replies))
    waited = run("msg", "send", "--to-thread", codex_idle, "--id", "a2c-wait", "--body", "Ready?", "--wait", "1")
    assert waited["wait_status"] == "replied"
    assert waited["message"]["target_harness"] == "codex"
    assert waited["reply"]["message_id"] == "c2a-wait-reply"
    assert waited["reply"]["target_owner_thread"] == agy_idle

    # 4) Server-side inference from a completed task works even without local disk state.
    inferred = run("msg", "send", "--to-thread", agy_done_only, "--id", "done-wake", "--body", "Follow-up")["message"]
    assert inferred["target_harness"] == "antigravity"
    # Drain the 3 pending session-addressed deliveries (a2c-wait, c2a-wait-reply, done-wake).
    batch = relay.run_once()
    assert [r["outcome"] for r in batch["results"]] == ["turn_started"] * 3
    assert set(deliveries[-3:]) == {
        ("codex", codex_idle, "a2c-wait"),
        ("antigravity", agy_idle, "c2a-wait-reply"),
        ("antigravity", agy_done_only, "done-wake"),
    }

    # 5) Thread inbox query uses idx_message_thread_seq (no full table scan).
    statements = []
    connect = app.db._connect

    def trace_connect():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(app.db, "_connect", trace_connect)
    assert app.coordination.list_inbox("demo", target_harness="antigravity", target_owner_thread=agy_done_only)
    thread_queries = [s for s in statements if s.startswith("SELECT") and "target_owner_thread =" in s]
    assert thread_queries
    with app.db.read() as conn:
        for query in thread_queries:
            plan = [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + query)]
            assert any("SEARCH task_messages USING" in step for step in plan), (query, plan)
            assert not any("SCAN task_messages" in step for step in plan), (query, plan)
