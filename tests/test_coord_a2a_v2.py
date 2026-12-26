"""Coordination v2 contracts through the CLI, HTTP router, relay and persisted mailbox."""

import io
import json
import plistlib
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from urllib import request

import pytest

from dcp.cli.client import _LocalAppClient, _LocalAppError, project_harness_registry
from dcp.cli.coord_consumer import HeadlessMessageConsumer
from dcp.cli.coord_relay import CoordRelayRunner
from dcp.cli.coord_service import relay_argv
from dcp.cli.main import main
from dcp.core import CoordinationStore, ProjectSpec, StateDB, TaskSpec
from dcp.core.errors import ConflictError
from dcp.core.coordination_schema import TASK_MESSAGES_SCHEMA
from dcp.harnesses.builtins import GenericHarnessAdapter
from dcp.harnesses.identity import AgentIdentity
from dcp.harnesses.protocol import WakeAttemptResult
from dcp.harnesses.registry import HarnessRegistry
from dcp.server.app import ControlPlaneApp


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DCP_PROJECT", "demo")
    for key in ("DCP_HARNESS", "DCP_MODEL", "DCP_AUTHOR_MODEL", "DCP_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    service = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    service.projects.register(ProjectSpec.from_dict({"project_id": "demo", "config": {"harnesses": {
        "peer": {"aliases": ["worker-cli"], "model": "m1", "family": "family", "session_env": "PEER_SESSION",
                 "hook_format": "generic", "json_schema": {"description": "private instructions"}, "timeout_sec": 60}
    }}}))
    service.tasks.add_task("demo", TaskSpec(task_id="target", title="target", owned_paths=("src/a",)))
    service.tasks.claim_task("demo", "target", owner_thread="task-owner", harness="peer", author_model="m1")
    return service


@pytest.fixture
def cli(app, capsys):
    def run(*args, code=0):
        rc = main(["--db", str(app.db.path), *args])
        out, err = capsys.readouterr()
        assert rc == code, (args, out, err)
        return json.loads(out or err)
    return run


def test_legacy_v12_upgrade_preserves_rows_indexes_and_sequence(app):
    db = app.db
    with db.write() as conn:
        conn.execute("DROP TABLE task_messages")
        old = TASK_MESSAGES_SCHEMA.replace("'acked',", "").replace("'review_request',", "")
        conn.execute(f"CREATE TABLE task_messages {old}")
        conn.execute("CREATE INDEX legacy_inbox ON task_messages(project_id, state)")
        conn.execute("INSERT INTO task_messages(seq,project_id,message_id,target_task_id,from_principal,kind,"
                     "body,payload_sha256,state,delivery_state,expires_at,created_at,updated_at)"
                     " VALUES (21,'demo','old','target','local','note','old','digest','acknowledged','hook_only',999,1,2)")
        conn.execute("UPDATE sqlite_sequence SET seq=53 WHERE name='task_messages'")
    for _ in range(2):
        store = CoordinationStore(db)
        legacy = store.read_message("demo", "old", now=3)
        assert (legacy["state"], legacy["seq"], legacy["acknowledged_at"]) == ("acked", 21, 2)
    fresh = store.send_message("demo", target_task_id="target", body="new", kind="review_request", now=4)
    assert fresh["seq"] == 54
    with db.read() as conn:
        assert "legacy_inbox" in [r["name"] for r in conn.execute("PRAGMA index_list(task_messages)")]


def test_failed_wakes_stay_readable_and_ack_preserves_receipt(app):
    store = app.coordination
    msg = store.send_message("demo", target_task_id="target", body="review", now=100)
    mid = msg["message_id"]
    for ts in [100, 105, 115]:
        claim, = store.claim_deliveries(now=ts)
        store.settle_delivery("demo", mid, claim_token=claim["delivery_claim_token"], outcome="failed",
                              detail="could not wake", external_ref="external", now=ts)
    assert not store.claim_deliveries(now=300)
    unread, = store.list_inbox("demo", task_id="target", now=300)
    assert (unread["state"], unread["delivery_state"]) == ("pending", "failed")
    ack = store.ack_message("demo", mid, actor="reader", now=300)
    assert (ack["state"], ack["acknowledged_by"], ack["acknowledged_at"]) == ("acked", "reader", 300)
    assert (ack["delivery_state"], ack["last_delivery_error"], ack["external_ref"]) == ("failed", "could not wake", "external")


def test_dual_host_filters_and_endpoint_expiry(app, monkeypatch):
    client = _LocalAppClient(app)
    eps = "/v1/coordination/endpoints"
    ep = dict(project_id="demo", host_id="a", harness="peer", session_id="shared", model="m1",
              capabilities=["headless_consume"], ttl_seconds=60)
    registered = client.request("POST", eps+"/register", ep)["endpoint"]
    assert client.request("GET", eps+"?host_id=a")["endpoints"] == [registered]
    store = app.coordination
    for mid, session, host in (("pinned", "local", "a"), ("registered", "shared", None), ("unknown", "other", None)):
        store.send_message("demo", target_thread=session, target_harness="peer", target_host_id=host, body="hi", message_id=mid)
    route = "/v1/coordination/deliveries/claim"
    common = dict(project_ids=["demo"], harness="peer", owner_threads=["local", "shared"])
    assert client.request("POST", route, dict(common, host_id="b"))["deliveries"] == []
    assert client.request("POST", route, dict(common, host_id="a", harness="generic"))["deliveries"] == []
    assert client.request("POST", route, dict(common, host_id="b", owner_threads=["other"]))["deliveries"] == []
    rows = client.request("POST", route, dict(common, host_id="a"))["deliveries"]
    assert {r["message_id"] for r in rows} == {"registered", "pinned"}
    expires = registered["expires_at"]
    with monkeypatch.context() as patch:
        patch.setattr(app.db, "write", lambda: pytest.fail("listing endpoints needs only a read transaction"))
        assert store.list_endpoints(["demo"], now=expires) == []
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM coord_endpoints").fetchone()[0] == 1
    assert app.db.prune_terminal(now=expires, sweep_cas=False)["pruned_coord_endpoints"] == 1


def test_parallel_relay_only_wakes_local_sessions(app):
    registry = HarnessRegistry()
    barrier = threading.Barrier(3)
    class Wake(GenericHarnessAdapter):
        def owns_local_session(self, thread):
            return thread.startswith("local")
        def deliver_wake(self, thread, ref, **options):
            barrier.wait(timeout=3)
            return WakeAttemptResult("wake_enqueued", "queued")
    registry.register(replace(registry.resolve("generic"), wake=Wake()))
    for thread in ("foreign", "local1", "local2", "local3"):
        app.coordination.send_message("demo", target_thread=thread, target_harness="generic", body=thread, message_id=thread)
    relay = CoordRelayRunner(_LocalAppClient(app), host_id="b", max_workers=3, registry=registry)
    batch = relay.run_once()
    assert {r["message_id"] for r in batch["results"] if r["outcome"] == "wake_enqueued"} == {"local1", "local2", "local3"}
    assert app.coordination.read_message("demo", "foreign")["delivery_state"] == "unclaimed"


@pytest.mark.parametrize("outcome", ["uncertain", "failed"])
def test_bounded_loop_propagates_unsettled_ids(app, capsys, monkeypatch, outcome):
    monkeypatch.setattr(CoordRelayRunner, "_deliver", lambda *args: WakeAttemptResult(outcome, "inspect"))
    app.coordination.send_message("demo", target_task_id="target", target_host_id="a", body="retry?", message_id="m")
    rc = main(["--db", str(app.db.path), "coord", "relay", "--host-id", "a", "--max-iterations", "2", "--poll-seconds", "0"])
    out, err = capsys.readouterr()
    assert rc == 6
    summary = json.loads(out or err)
    assert summary["iterations"] == 2 and summary["unsettled_message_ids"] == ["m"] and summary["outcome"] == "uncertain"


def test_sender_attestation_routing_and_kind_wait(app, cli, monkeypatch):
    token = app.tasks.get("demo", "target").claim_token
    def send(*options):
        return cli("msg", "send", "--to-task", "target", "--from-task", "target", "--body", "hi", *options)["message"]
    assert not send()["sender_attested"]
    operator = send("--strict-sender", "--claim-token", token)
    assert operator["sender_attested"] and operator["from_model"] == "m1" and token not in json.dumps(operator)
    monkeypatch.setenv("PEER_SESSION", "task-owner")
    assert send("--harness", "worker-cli", "--strict-sender")["sender_attested"]
    cli("msg", "send", "--to-task", "target", "--from-task", "target", "--harness", "peer", "--claim-token", "bad", "--body", "hi", code=1)
    monkeypatch.setenv("PEER_SESSION", "guest")
    cli("msg", "send", "--to-task", "target", "--from-task", "target", "--strict-sender", "--body", "hi", code=1)
    monkeypatch.setenv("DCP_MODEL", "guest-model")
    note = cli("msg", "send", "--to-task", "target", "--to-model", "m1", "--to-host", "a", "--body", "hi")["message"]
    assert note["reply_cmd"] and note["from_model"] == "guest-model"
    summary, = [row for row in cli("msg", "inbox")["messages"] if row["message_id"] == note["message_id"]]
    assert (summary["target_model"], summary["target_host_id"]) == ("m1", "a")
    reply = cli("msg", "reply", "--id", note["message_id"], "--body", "hello", "--from-model", "m1")["message"]
    assert (reply["target_owner_thread"], reply["target_harness"], reply["target_model"]) == ("guest", "peer", "guest-model")
    request = cli("msg", "request-release", "--to-task", "target", "--paths", "src/a")["message"]
    cli("msg", "reply", "--id", request["message_id"], "--body", "give me 2 mins")
    wait = ("msg", "wait", "--reply-to", request["message_id"], "--timeout", "0")
    assert cli(*wait)["reply"]["kind"] == "reply"
    cli(*wait, "--kind", "paths_released", code=5)
    app.tasks.release_task_paths("demo", "target", claim_token=token, paths=["src/a"])
    assert cli(*wait, "--kind", "paths_released")["reply"]["kind"] == "paths_released"


def test_remote_harness_metadata_allowlist_and_fallback(app):
    local = _LocalAppClient(app)
    class Remote:
        request = staticmethod(local.request)
    remote = Remote()
    metadata, = remote.request("GET", "/v1/projects/demo/harnesses")["harnesses"]
    assert set(metadata) == {"name", "family", "aliases", "model", "session_env", "hook_format"}
    assert project_harness_registry(remote, "demo").resolve("worker-cli").name == "peer"
    class Legacy:
        def request(self, *args):
            raise OSError("unsupported")
    assert project_harness_registry(Legacy(), "demo").has("codex")


@pytest.mark.parametrize("backend", ["launchd", "systemd", "antigravity-sidecar"])
def test_service_install_dry_run_and_uninstall(cli, tmp_path, monkeypatch, backend):
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = []
    def manager(*argv, **options):
        calls.append(argv)
        return 1 if "print" in argv else 0
    monkeypatch.setattr("dcp.cli.coord_service._manager", manager)
    args = ("coord", "install-service", "--backend", backend, "--host-id", "host-a", "--allow-headless-resume", "--harness", "generic")
    plan = cli(*args, "--dry-run")
    path = Path(plan["path"])
    assert not path.exists() and not calls
    cli(*args)
    assert path.is_file()
    if backend == "launchd":
        assert plistlib.loads(path.read_bytes())["ProgramArguments"] == plan["program_arguments"]
        assert any("bootstrap" in c for c in calls)
    elif backend == "systemd":
        assert "Restart=always" in path.read_text() and '"host-a"' in path.read_text()
        assert any("enable" in c for c in calls)
    else:
        assert "--host-id" in json.loads(path.read_text())["args"]
    assert "--allow-headless-resume" in plan["program_arguments"]
    cli(*args, "--uninstall")
    assert not path.exists()


def test_consumer_model_subscription_idempotency_and_hop_cap(app, monkeypatch, cli):
    registry = project_harness_registry(_LocalAppClient(app), "demo")
    calls = []
    class Runner:
        def run(self, **options):
            calls.append(options)
            return {"ok": True, "payload": {"answer": "reviewed"}}
    registry.register(replace(registry.resolve("peer"), headless_run=Runner()))
    monkeypatch.setattr("dcp.cli.coord_consumer.project_harness_registry", lambda *_: registry)
    store = app.coordination
    def enqueue(mid, target_model, kind="review_request", **kwargs):
        return store.send_message("demo", target_harness="peer", target_thread="u", from_thread="v", from_harness="peer",
                                  target_model=target_model, message_id=mid, body="question", kind=kind, **kwargs)
    question = "a" * 8192 + "important ending"
    store.send_message("demo", target_harness="peer", target_thread="u", from_thread="v", from_harness="peer",
                       target_model="m1", message_id="match", body=question, subject="Complete review", kind="review_request")
    enqueue("wrong-model", "m2")
    enqueue("wrong-kind", "m1", kind="note")
    enqueue("wrong-host", "m1", target_host_id="away")
    opts = ("coord", "consume", "--project", "demo", "--harness", "worker-cli", "--model", "m1", "--kinds", "review_request",
            "--once", "--max-hops", "1", "--host-id", "here")
    receipt = cli(*opts)
    assert receipt["message_id"] == "match"
    assert calls[0]["mode"] == "readonly" and calls[0]["timeout_sec"] == 60 and calls[0]["model"] == "m1"
    assert json.loads(calls[0]["prompt"].splitlines()[1]) == {
        "kind": "review_request", "subject": "Complete review", "body": question,
    }
    assert store.read_message("demo", "match")["state"] == "acked"
    reply = store.read_message("demo", receipt["reply_id"])
    assert json.loads(reply["body"]) == {"answer": "reviewed"}
    assert (reply["in_reply_to"], reply["from_model"], reply["from_harness"]) == ("match", "m1", "peer")
    enqueue("too-deep", "m1", in_reply_to="match")
    assert cli(*opts) == {"consumed": 0} and len(calls) == 1
    enqueue("race", "m1")
    client = _LocalAppClient(app)
    def consume(_):
        return HeadlessMessageConsumer(client, "demo", "peer", model="m1", kinds=["review_request"],
                                       host_id="here", max_hops=1, registry=registry).run_once()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(r["consumed"] for r in pool.map(consume, range(2))) == 1
    assert len(calls) == 2
    ident = AgentIdentity("peer")
    with pytest.raises(FrozenInstanceError):
        ident.model = "changed"


@pytest.mark.parametrize("outcome,state", [("retry", "unclaimed"), ("failed", "failed"), ("delivered", "wake_enqueued")])
def test_single_message_reconciliation_and_audit(app, cli, outcome, state):
    store = app.coordination
    for mid in ("a", "b"):
        store.send_message("demo", target_task_id="target", message_id=mid, body="notice")
    for claim in store.claim_deliveries():
        store.settle_delivery("demo", claim["message_id"], claim_token=claim["delivery_claim_token"],
                              outcome="uncertain", detail="lost receipt", external_ref="ref")
    result = cli("msg", "reconcile", "--id", "a", "--outcome", outcome, "--detail", "operator checked")["message"]
    assert result["delivery_state"] == state and store.read_message("demo", "b")["delivery_state"] == "uncertain"
    logs = store.db.list_audit("demo", entity_type="task_message", entity_id="a", action="message.reconciled")
    assert len(logs) == 1 and logs[0]["actor"] == "local" and logs[0]["reason"] == "operator checked"
    with pytest.raises(_LocalAppError) as exc:
        _LocalAppClient(app).request("POST", "/v1/projects/demo/messages/a/reconcile", {"outcome": "retry", "detail": "again"})
    assert exc.value.status == 409


def test_http_llm_and_lost_reply_receipt(app, monkeypatch):
    store = app.coordination
    store.send_message("demo", target_thread="worker", target_harness="http_llm", target_model="model-x",
                       body="hi", kind="request", message_id="question", from_thread="caller", from_harness="peer")
    calls = []
    def respond(req, *, timeout):
        payload = json.loads(req.data)
        assert payload["model"] == "model-x" and timeout <= 60
        assert "hi" in payload["messages"][0]["content"]
        calls.append(req)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": '{"answer":"done"}'}}]}).encode())
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=respond))

    class LostResponse(_LocalAppClient):
        def request(self, method, path, payload=None):
            response = super().request(method, path, payload)
            if path.endswith("/reply"):
                self.receipt = (path, payload, response["message"]["message_id"])
                raise TimeoutError("reply committed before connection closed")
            return response
    client = LostResponse(app)
    consumer = HeadlessMessageConsumer(client, "demo", "http_llm", model="model-x")
    with pytest.raises(TimeoutError):
        consumer.run_once()
    assert consumer.run_once() == {"consumed": 0}
    path, payload, reply_id = client.receipt
    replay = _LocalAppClient(app).request("POST", path, payload)["message"]
    assert replay["idempotent_replay"] and replay["message_id"] == reply_id
    assert len(calls) == 1


def test_registered_endpoint_alias_and_relay_scopes(app, monkeypatch):
    from dcp.core import Authenticator
    from dcp.server.runner import CoreHttpClient
    from urllib.parse import urlsplit

    app.auth = Authenticator.from_dict({"principals": [
        {"name": "relay", "projects": ["demo"], "scopes": ["notify:relay"], "token_env": "TEST_RELAY"}
    ]}, environ={"TEST_RELAY": "test-only-relay-token"})
    app.projects.register(ProjectSpec.from_dict({"project_id": "other"}))
    paths = []
    def dispatch(req, *, timeout):
        url = urlsplit(req.full_url)
        resp = app.dispatch(req.method, url.path, raw_body=req.data or b"", headers=dict(req.header_items()))
        if resp.status >= 400:
            from urllib.error import HTTPError
            raise HTTPError(req.full_url, resp.status, "denied", {}, None)
        paths.append(url.path)
        return io.BytesIO(json.dumps(resp.body).encode())
    monkeypatch.setattr(request, "urlopen", dispatch)
    client = CoreHttpClient("http://core.invalid", token="test-only-relay-token")
    registry = project_harness_registry(client, "demo")
    assert registry.resolve("worker-cli").name == "peer"
    endpoint = dict(project_id="demo", host_id="registered", harness="peer", session_id="task-owner")
    client.request("POST", "/v1/coordination/endpoints/register", endpoint)
    app.coordination.send_message("demo", target_task_id="target", body="msg", message_id="registered-msg")
    runner = CoordRelayRunner(client, host_id="registered", harness_filter="worker-cli")
    result = runner.run_once()
    assert [r["outcome"] for r in result["results"]] == ["hook_only"]
    assert "/v1/projects/demo/harnesses" in paths
    from urllib.error import HTTPError
    with pytest.raises(HTTPError) as denied:
        client.request("POST", "/v1/coordination/endpoints/register", dict(endpoint, project_id="other"))
    assert denied.value.code == 403
    with pytest.raises(HTTPError) as denied:
        client.request("GET", "/v1/projects/other/harnesses")
    assert denied.value.code == 403


def test_hooks_follow_registered_harnesses(cli, tmp_path, monkeypatch):
    from dcp.cli import coord_relay
    registry = SimpleNamespace(hook_harnesses=lambda: [SimpleNamespace(name="custom", hooks=SimpleNamespace(
        path=tmp_path / "hooks.json", configure=lambda path, commands, remove: {"removed": remove}
    ))])
    monkeypatch.setattr(coord_relay, "default_harness_registry", lambda: registry)
    assert cli("coord", "install-hooks") == {"custom": {"removed": False}}
    assert cli("coord", "uninstall-hooks") == {"custom": {"removed": True}}


def test_continuous_relay_error_is_json(capsys, monkeypatch):
    relay = CoordRelayRunner(None)
    batch = {"claimed": 1, "outcome": "uncertain", "unsettled_message_ids": ["lost"]}
    monkeypatch.setattr(relay, "_claim", lambda limit: batch)
    def stop(_):
        raise KeyboardInterrupt
    monkeypatch.setattr("dcp.cli.coord_relay.time.sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        relay.run_loop()
    assert json.loads(capsys.readouterr().err) == {**batch, "event": "coord.relay.error", "iteration": 1}


def test_later_recipient_runs_while_first_wake_is_observed(app, monkeypatch):
    store = app.coordination
    def send(mid):
        store.send_message("demo", target_task_id="target", target_host_id="a", message_id=mid, body=mid)
    send("first")
    second_started = threading.Event()
    def deliver(row):
        if row["message_id"] == "first":
            send("second")
            if not second_started.wait(2):
                return WakeAttemptResult("failed", "second recipient stalled")
        else:
            second_started.set()
        return WakeAttemptResult("turn_started", "observed")
    relay = CoordRelayRunner(_LocalAppClient(app), host_id="a", max_workers=2)
    monkeypatch.setattr(relay, "_deliver", deliver)
    assert relay.run_loop(poll_seconds=0.05, max_iterations=4) == {"claimed": 2, "iterations": 4}
    assert second_started.is_set()


@pytest.mark.parametrize("failure", [
    {"ok": False, "error": "timeout"}, ValueError("invalid JSON"), RuntimeError("adapter failed"),
    {"ok": True, "payload": "invalid"}, {"ok": True, "payload": {"answer": "x" * 17000}},
], ids=["timeout", "value-error", "adapter-error", "invalid-payload", "oversize"])
def test_consumer_recovers_from_headless_failure(app, monkeypatch, capsys, failure):
    client = _LocalAppClient(app)
    registry = project_harness_registry(client, "demo")
    peer = registry.resolve("peer")
    calls = []

    def run(**options):
        calls.append(options)
        if len(calls) != 2:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return {"ok": True, "payload": {"answer": "done"}}

    registry.register(replace(peer, headless_run=SimpleNamespace(run=run)))
    monkeypatch.setattr("dcp.cli.coord_consumer.project_harness_registry", lambda *_: registry)
    store = app.coordination
    for mid in ("first", "second", "once"):
        store.send_message("demo", target_thread="u", target_harness="peer", kind="request",
                           from_thread="v", from_harness="peer", message_id=mid, body=mid)
    consumer = HeadlessMessageConsumer(client, "demo", "peer")
    consumer.run_loop(0.01, max_iterations=2)
    event = json.loads(capsys.readouterr().err)
    assert event["event"] == "coord.consumer.error" and "first" in event["error"]
    assert store.read_message("demo", "first")["state"] == "pending"
    assert store.read_message("demo", "second")["state"] == "acked"
    rc = main(["--db", str(app.db.path), "coord", "consume", "--harness", "peer", "--once"])
    assert rc != 0 and "once" in capsys.readouterr().err
    assert consumer.run_once() == {"consumed": 0} and len(calls) == 3


def test_consumer_core_auth_failure_stops_polling(app, monkeypatch):
    client = _LocalAppClient(app)
    consumer = HeadlessMessageConsumer(client, "demo", "peer")

    def denied(*args):
        raise _LocalAppError(403, "denied")

    monkeypatch.setattr(client, "request", denied)
    with pytest.raises(_LocalAppError, match="denied"):
        consumer.run_loop(0.01, max_iterations=2)


def test_claude_relay_discovers_only_local_rollouts(app, tmp_path, monkeypatch):
    local = "ab111111-1111-1111-1111-111111111111"
    foreign = "ab222222-2222-2222-2222-222222222222"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    registry = HarnessRegistry()
    adapter = registry.resolve("claude-code").wake
    assert not adapter.owns_local_session(local)
    project = tmp_path / "projects" / "checkout"
    project.mkdir(parents=True)
    (project / f"{local}.jsonl").touch()
    assert adapter.owns_local_session(local) and not adapter.owns_local_session(foreign)
    assert not adapter.owns_local_session("../checkout/" + local)
    for thread in (local, foreign):
        app.coordination.send_message("demo", target_thread=thread, target_harness="claude-code",
                                      message_id=thread, body="notice")
    calls = []

    def invoke(argv, timeout):
        calls.append(argv)
        return WakeAttemptResult("wake_enqueued", "accepted"), ""

    monkeypatch.setattr("dcp.harnesses.builtins._invoke", invoke)
    runner = CoordRelayRunner(_LocalAppClient(app), registry=registry, host_id="here", allow_headless_resume=True)
    result, = runner.run_once()["results"]
    assert (result["message_id"], result["outcome"]) == (local, "wake_enqueued")
    assert len(calls) == 1 and calls[0][:4] == ["claude", "--resume", local, "--print"]
    assert app.coordination.read_message("demo", foreign)["delivery_state"] == "unclaimed"


@pytest.mark.parametrize("driver", ["command", "checked-command", "tmux", "webhook"])
def test_local_external_wake_respects_host_routing(app, tmp_path, monkeypatch, driver):
    config = tmp_path / "harnesses.toml"
    settings = {
        "command": 'wake_cmd = ["notify", "{thread}"]',
        "checked-command": 'wake_cmd = ["notify", "{thread}"]\nsession_check_cmd = ["probe", "{session_id}"]',
        "tmux": 'wake_driver = "tmux"',
        "webhook": 'wake_driver = "webhook"\nwake_url = "https://wake.invalid/notify"',
    }
    config.write_text("[harnesses.peer]\n" + settings[driver])
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    wakes = []

    def probe(argv, *, timeout, **kwargs):
        if driver == "tmux":
            assert argv[:4] == ["tmux", "display-message", "-p", "-t"] and argv[5:] == ["#{pane_id}"]
            target = argv[4]
        else:
            command, target = argv
            assert command == "probe"
        assert timeout == 2
        return subprocess.CompletedProcess(argv, int(target == "missing"), b"%1" if target == "local" else b"")

    def invoke(argv, timeout, **kwargs):
        if driver == "tmux":
            assert argv[:5] == ["tmux", "send-keys", "-t", "local", "-l"]
        else:
            assert argv == ["notify", "local"]
        wakes.append("local")
        return WakeAttemptResult("wake_enqueued", "accepted"), ""

    def post(req, *, timeout):
        assert req.full_url == "https://wake.invalid/notify"
        wakes.append(json.loads(req.data)["thread"])
        return io.BytesIO()

    monkeypatch.setattr("dcp.harnesses.commands.subprocess.run", probe)
    monkeypatch.setattr("dcp.harnesses.commands._invoke", invoke)
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=post))
    client = _LocalAppClient(app)
    adapter = project_harness_registry(client, "demo").resolve("peer").wake
    assert not adapter.owns_local_session("-invalid")
    store = app.coordination
    store.register_endpoint("demo", harness="peer", session_id="registered", host_id="away")
    targets = ["local", "pinned", "registered"]
    if driver in ("tmux", "checked-command"):
        targets.append("missing")
        monkeypatch.setenv("PEER_SESSION", "missing")
    if driver == "tmux":
        targets.append("empty-pane")
    for thread in targets:
        store.send_message("demo", message_id=thread, target_harness="peer", target_thread=thread, body=thread,
                           target_host_id="away" if thread == "pinned" else None)
    runner = CoordRelayRunner(client, host_id="here")
    result, = runner.run_once()["results"]
    assert (result["message_id"], result["outcome"]) == ("local", "wake_enqueued")
    assert wakes == ["local"]
    for thread in targets[1:]:
        assert store.read_message("demo", thread)["delivery_state"] == "unclaimed"


@pytest.mark.parametrize("outcome,new_state", [("delivered", "wake_enqueued"), ("failed", "failed"), ("retry", "unclaimed")])
def test_reconcile_crashed_relay_at_lease_boundary(app, outcome, new_state):
    store = app.coordination
    store.send_message("demo", target_task_id="target", message_id="lease", body="hi", now=100)
    store.claim_deliveries(lease_seconds=5, now=100)
    args = dict(outcome=outcome, actor="operator", detail="checked")
    with pytest.raises(ConflictError, match="not uncertain"):
        store.reconcile("demo", "lease", now=104, **args)
    result = store.reconcile("demo", "lease", now=105, **args)
    assert result["delivery_state"] == new_state and result["delivery_attempts"] == 1
    assert result["delivery_claimed_by"] is None and result["delivery_lease_until"] is None


@pytest.mark.parametrize("outcome,new_state", [("delivered", "wake_enqueued"), ("failed", "failed")])
def test_reconcile_expired_message_preserves_expiry(app, outcome, new_state):
    store = app.coordination
    store.send_message("demo", target_task_id="target", message_id="old", body="hi", now=100, ttl_seconds=60)
    store.claim_deliveries(now=100)
    args = dict(actor="operator", detail="checked", now=160)
    with pytest.raises(ConflictError, match="no longer eligible"):
        store.reconcile("demo", "old", outcome="retry", **args)
    result = store.reconcile("demo", "old", outcome=outcome, **args)
    assert (result["state"], result["delivery_state"]) == ("expired", new_state)
    with app.db.read() as conn:
        row = conn.execute("SELECT state,delivery_claim_token FROM task_messages WHERE message_id='old'").fetchone()
        assert tuple(row) == ("expired", None)


@pytest.mark.parametrize("target", ["--db", "--config", "--core-url"])
def test_setup_sidecar_forwards_client_arguments(target, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    flags = [target, str(tmp_path / "client")]
    if target == "--core-url":
        flags = [target, "http://core.invalid", "--token-env", "TEST_TOKEN"]
    assert main([*flags, "coord", "setup-sidecar"]) == 0
    setup = json.loads(capsys.readouterr().out)
    manifest = json.loads(Path(setup["sidecar_path"]).read_text())
    argv = [manifest["command"], *manifest["args"]]
    assert main([*flags, "coord", "install-service", "--backend", "antigravity-sidecar", "--dry-run"]) == 0
    assert argv == json.loads(capsys.readouterr().out)["program_arguments"]
    assert argv[argv.index(target):argv.index("coord")] == flags


def test_service_relay_strips_and_rejects_blank_identifiers():
    for key in ("harness", "host_id"):
        with pytest.raises(ValueError, match=key):
            relay_argv(**{key: "  "})
    argv = relay_argv(harness=" claude ", host_id=" host-a ")
    assert argv[argv.index("--harness") + 1] == "claude-code"
    assert argv[argv.index("--host-id") + 1] == "host-a"
