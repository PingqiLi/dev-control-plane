"""Negotiation, release notifications, generation fencing and indexed waits on a real database."""
import json
import shlex

import pytest

from dcp.cli import main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    db = tmp_path / "db"
    app = ControlPlaneApp(StateDB(db))
    spec = ProjectSpec.from_dict({"project": {"id": "demo"}, "resources": {"host": {
        "physical_id": "machine", "guarantee": "fenced", "default_mode": "exclusive", "default_ttl_seconds": 60}}})
    app.projects.register(spec)
    for name in ("holder", "requester"):
        app.tasks.add_task("demo", TaskSpec(name, name, owned_paths=("src/a", "src/b")))
    claim = app.tasks.claim_task("demo", "holder", owner_thread="owner", harness="generic", lease_seconds=600)
    monkeypatch.setenv("DCP_HARNESS", "generic")
    monkeypatch.setenv("DCP_THREAD_ID", "new-worker")
    def run(*args, status=0):
        rc = main(["--db", str(db), *args])
        output = capsys.readouterr()
        output = json.loads(output.err if rc else output.out)
        assert rc == status, output
        return output
    return app, claim, run


@pytest.mark.parametrize("release", ["manual", "complete", "awaiting_acceptance"])
def test_negotiation_closes_once_and_wakes_requester(project, release):
    app, holder, run = project
    conflict = run("task", "claim", "--id", "requester", "--project", "demo", status=4)
    detail = conflict["detail"]
    assert (detail["holder_owner"], detail["holder_task_id"], detail["holder_harness"]) == ("owner", "holder", "generic")
    assert detail["paths"] == ["src/a", "src/b"]
    command = detail["suggested_msg_cmd"]
    assert command in conflict["message"]
    msg = run(*shlex.split(command)[1:])["message"]
    assert msg["kind"] == "path_release_request"
    assert msg["metadata"] == dict(kind="path_release_request", requested_paths=detail["paths"],
                                   requester_owner="new-worker", requester_task_id="requester", requester_harness="generic")
    wait = ("msg", "wait", "--reply-to", msg["message_id"], "--project", "demo", "--poll-interval", "0.01")
    assert run(*wait, "--timeout", "0.02", status=5)["wait_status"] == "timeout"
    if release == "manual":
        for path in detail["paths"]:
            app.tasks.release_task_paths("demo", "holder", claim_token=holder.claim_token, paths=[path])
            if path == "src/a":
                assert run(*wait, "--timeout", "0", status=5)["wait_status"] == "timeout"
    elif release == "complete":
        app.tasks.complete_task("demo", "holder")
    else:
        app.tasks.mark_awaiting_acceptance("demo", "holder")
    reply = run(*wait, "--timeout", "0")["reply"]
    assert reply["kind"] == "paths_released" and reply["target_owner_thread"] == "new-worker"
    assert reply["target_task_id"] == "requester"
    available = app.coordination.claim_deliveries(owner_threads=["new-worker"])
    assert [d["message_id"] for d in available] == [reply["message_id"]]
    assert len(app.coordination.list_inbox("demo", task_id="requester")) == 1


def test_request_after_release_and_session_only_waiter(project):
    app, holder, run = project
    app.tasks.release_task_paths("demo", "holder", claim_token=holder.claim_token, paths=["src/a"])
    msg = run("msg", "request-release", "--project", "demo", "--to-task", "holder", "--paths", "src/a")["message"]
    reply = run("msg", "wait", "--project", "demo", "--reply-to", msg["message_id"], "--timeout", "0")["reply"]
    assert reply["target_task_id"] is None and reply["target_owner_thread"] == "new-worker"
    assert reply["target_harness"] == "generic"


def test_task_wait_requeue_and_generation(project):
    app, owner, run = project
    wait = ("task", "wait", "--project", "demo", "--id", "holder", "--timeout", "0", "--poll-interval", "0.01")
    assert run(*wait, status=5)["wait_status"] == "timeout"
    assert run(*wait, "--states", "claimed,verifying")["task"]["state"] == "claimed"
    app.coordination.send_message("demo", target_task_id="holder", body="old delivery", message_id="old")
    ready = app.tasks.requeue_task("demo", "holder")
    assert ready.context["owner_gen"] == owner.context["owner_gen"] + 1
    assert run(*wait)["task"]["state"] == "ready"
    assert app.coordination.list_inbox("demo", target_owner_thread="owner") == []
    assert app.coordination.claim_deliveries() == []
    assert app.coordination.read_message("demo", "old")["delivery_state"] == "suppressed"


def test_rekey_preserves_delivery_claim_replies_and_resource_epoch(project):
    app, holder, run = project
    store = app.coordination
    spec = app.projects.get("demo").spec
    lease = app.resources.acquire(spec, "host", task_id="holder")
    store.send_message("demo", target_task_id="holder", from_task_id="requester", body="ask", message_id="question")
    store.send_message("demo", target_task_id="requester", from_task_id="holder", body="other", message_id="other")
    claimed, = store.claim_deliveries(owner_threads=["owner"])
    app.tasks.rekey_local_task("demo", "holder", "renamed")
    assert store.read_message("demo", "question")["target_task_id"] == "renamed"
    for address in ("renamed", "holder"):
        replay = store.send_message("demo", target_task_id=address, from_task_id="requester",
                                    body="ask", message_id="question")
        assert replay["idempotent_replay"] and replay["target_task_id"] == "renamed"
    assert store.read_message("demo", "other")["from_task_id"] == "renamed"
    store.settle_delivery("demo", "question", claim_token=claimed["delivery_claim_token"], outcome="wake_enqueued")
    reply = store.reply_message("demo", "other", body="ack")
    assert reply["target_task_id"] == "renamed"
    assert app.resources.verify_fence(spec, "host", task_id="renamed", epoch=lease["fence_epoch"])["valid"]
    assert app.resources.renew(spec, "host", task_id="renamed", grant_token=lease["grant_token"])["holder_task_id"] == "renamed"


@pytest.mark.parametrize("command,key,matched,flag", [
    ("task", "task", {"state": "done"}, "--id"), ("msg", "reply", {"message_id": "response"}, "--reply-to"),
])
def test_wait_over_http_transport(command, key, matched, flag, monkeypatch, capsys):
    import io
    from urllib import request

    calls = []
    def response(req, *, timeout):
        calls.append(req.full_url)
        assert req.method == "GET"
        assert (0 < timeout <= 1) if len(calls) <= 2 else timeout >= 5
        item = matched if len(calls) == 2 else ({"state": "claimed"} if command == "task" else None)
        return io.BytesIO(json.dumps({key: item}).encode())
    monkeypatch.setattr(request, "urlopen", response)
    args = ["--core-url", "http://fixture.invalid", command, "wait", "--project", "demo", flag, "id"]
    assert main([*args, "--timeout", "1", "--poll-interval", "0.001"]) == 0
    assert json.loads(capsys.readouterr().out)[key] == matched
    assert len(calls) == 2
    assert main([*args, "--timeout", "0"]) != 0
    assert json.loads(capsys.readouterr().err)["wait_status"] == "timeout"
    assert len(calls) == 3


def test_project_declared_identity_and_uncertain_dispatch(project, monkeypatch):
    from dataclasses import replace
    from dcp.cli.client import _LocalAppClient
    from dcp.harnesses import HarnessRegistry

    app, _, run = project
    spec = app.projects.get("demo").spec
    config = {**spec.config, "harnesses": {"worker": {"session_env": "WORKER_SESSION", "aliases": ["crew"]}}}
    app.projects.update_config(replace(spec, config=config))
    app.tasks.add_task("demo", TaskSpec("independent", "Independent task"))
    monkeypatch.setenv("WORKER_SESSION", "worker-id")
    run("task", "claim", "--project", "demo", "--id", "independent", "--harness", "crew")
    claim = app.tasks.get("demo", "independent")
    assert (claim.owner_thread, claim.context["last_owner_harness"]) == ("worker-id", "worker")
    run("task", "escalate", "--project", "demo", "--id", "independent", "--harness", "crew",
        "--reason", "Need a decision")
    source = app.tasks.get("demo", "independent").context["escalation_meta"]
    assert (source["harness"], source["session_id"]) == ("worker", "worker-id")

    registry = HarnessRegistry(config)
    class DelayedWorker:
        def run(self, **options):
            raise TimeoutError
    registry.register(replace(registry.resolve("worker"), headless_run=DelayedWorker()))
    app.tasks.add_task("demo", TaskSpec("launch", "Wait for launch confirmation"))
    result, = app.tasks.dispatch_ready("demo", registry=registry, harness="crew",
                                      request=_LocalAppClient(app).request)
    assert result["outcome"] == "uncertain"
    assert app.tasks.get("demo", "launch").claim_token == result["claim_token"]


def test_scope_shrink_wakes_only_fully_released_waiters(project):
    app, _, run = project
    for path in ("src/a", "src/b"):
        app.coordination.request_release("demo", target_task_id="holder", from_task_id="requester",
                                         requested_paths=[path])
    run("task", "update", "--project", "demo", "--id", "holder", "--paths", "src/b", "--reason", "scope narrowed")
    assert app.coordination.claim_deliveries(owner_threads=["new-worker"]) == []
    notices = app.coordination.list_inbox("demo", task_id="requester")
    assert [n["kind"] for n in notices] == ["paths_released"]
    assert app.coordination.read_message("demo", notices[0]["message_id"])["metadata"]["requested_paths"] == ["src/a"]
    # A relay pass leaves the task-only notification pending and readable in the CLI.
    claims = app.coordination.claim_deliveries()
    assert [c["target_task_id"] for c in claims] == ["holder"]
    inbox = run("msg", "inbox", "--project", "demo", "--task", "requester", "--raw")
    assert inbox["messages"][0]["delivery_state"] == "unclaimed"
    app.tasks.update_task("demo", "requester", owned_paths=["src/a"], reason="released scope")
    app.tasks.claim_task("demo", "requester", owner_thread="worker", harness="generic")
    assert not app.coordination.claim_deliveries(owner_threads=["worker"])
    assert app.coordination.list_inbox("demo", task_id="requester")[0]["state"] == "pending"


def test_raced_release_does_not_wake_holder(project):
    app, owner, _ = project
    app.tasks.release_task_paths("demo", "holder", claim_token=owner.claim_token, paths=["src/a"])
    req = app.coordination.request_release("demo", target_task_id="holder", requested_paths=["src/a"],
                                           from_thread="worker", from_harness="generic")
    assert req["state"] == req["delivery_state"] == "suppressed"
    assert not app.coordination.list_inbox("demo", target_owner_thread="owner")
    claim, = app.coordination.claim_deliveries()
    assert (claim["kind"], claim["target_owner_thread"]) == ("paths_released", "worker")


@pytest.mark.parametrize("addr", [
    {"from_harness": "agy", "from_thread": "invalid"},
    {"from_harness": "generic", "from_thread": "-invalid"},
    {"from_harness": "generic"}, {"from_thread": "worker"},
])
def test_unclaimed_requester_return_address_validated(project, addr):
    from dcp.core import ValidationError
    app, _, _ = project
    with pytest.raises(ValidationError):
        app.coordination.request_release("demo", target_task_id="holder", from_task_id="requester",
                                         requested_paths=["src/a"], **addr)
    assert not app.coordination.list_inbox("demo", task_id="holder")


@pytest.mark.parametrize("alias,canonical", [("agy", "antigravity"), ("claude", "claude-code")])
def test_aliases_across_inbox_claim_and_sidecar(project, tmp_path, alias, canonical):
    from dcp.cli.coord_relay import setup_antigravity_sidecar
    app, _, run = project
    session = "12345678-1234-4567-89ab-0123456789ab"
    store = app.coordination
    store.send_message("demo", target_thread=session, target_harness=canonical, message_id="alias-test", body="hello")
    inbox = run("msg", "inbox", "--project", "demo", "--harness", alias)
    assert [m["message_id"] for m in inbox["messages"]] == ["alias-test"]
    assert store.list_inbox("demo", target_harness=alias)[0]["target_harness"] == canonical
    claim, = store.claim_deliveries(harness=alias)
    assert claim["target_harness"] == canonical
    result = setup_antigravity_sidecar(harness=alias, dcp_bin="dcp", sidecars_dir=tmp_path,
                                       config_path=tmp_path / "config.json")
    assert result["scope"] == canonical


@pytest.mark.parametrize("transition", ["block", "escalate", "expire_escalated", "expire_pending", "expire_ready", "requeue"])
def test_all_owner_loss_transitions_fence_old_messages(project, transition):
    app, owner, _ = project
    store = app.coordination
    store.send_message("demo", target_task_id="holder", message_id="old-owner", body="before release")
    if transition == "block":
        app.tasks.block_task("demo", "holder", reason="wait", expected_claim_token=owner.claim_token)
        state = "blocked"
    elif transition == "escalate":
        app.tasks.escalate_task("demo", "holder", reason="wait", preserve_claim=False)
        state = "escalated"
    elif transition == "requeue":
        app.tasks.requeue_task("demo", "holder")
        state = "ready"
    else:
        state = transition.removeprefix("expire_")
        if state == "escalated":
            app.tasks.escalate_task("demo", "holder", reason="wait", preserve_claim=True)
            assert app.tasks.get("demo", "holder").context["owner_gen"] == owner.context["owner_gen"]
        elif state == "pending":
            # A previously satisfied prerequisite is reopened while a dependent holds a claim.
            with app.tasks.db.write() as conn:
                conn.execute("UPDATE tasks SET depends_on_json = ? WHERE project_id = ? AND task_id = ?",
                             (json.dumps(["requester"]), "demo", "holder"))
        app.tasks.expire_task_leases(project_id="demo", now=owner.claim_lease_until + 1)
    released = app.tasks.get("demo", "holder")
    assert (released.owner_thread, released.state) == (None, state)
    assert released.context["owner_gen"] == owner.context["owner_gen"] + 1
    assert not store.list_inbox("demo", task_id="holder")
    assert not store.list_inbox("demo", target_owner_thread=owner.owner_thread)
    assert not store.claim_deliveries()
    assert store.read_message("demo", "old-owner")["delivery_state"] == "suppressed"


def test_rekey_removes_expired_target_resource_lease(project):
    app, _, _ = project
    spec = app.projects.get("demo").spec
    grant = app.resources.acquire(spec, "host", task_id="holder")
    with app.tasks.db.write() as conn:
        conn.execute("INSERT INTO resource_leases(physical_resource_id, project_id, resource_key, holder_task_id, "
                     "mode, guarantee, expires_at, created_at, updated_at) "
                     "SELECT physical_resource_id, project_id, resource_key, 'renamed', mode, guarantee, 1, 0, 0 "
                     "FROM resource_leases WHERE holder_task_id = 'holder'")
    app.tasks.rekey_local_task("demo", "holder", "renamed")
    assert app.resources.verify_fence(spec, "host", task_id="renamed", epoch=grant["fence_epoch"])["valid"]


@pytest.mark.parametrize("transition", ["complete", "awaiting_acceptance", "cancel", "cancel_decision"])
def test_retired_tasks_clear_human_guidance(project, transition):
    app, _, _ = project
    board = app.tasks
    with board.db.write() as conn:
        conn.execute("UPDATE tasks SET context_json = json_set(context_json, '$.patrol_guidance', json(?)) "
                     "WHERE project_id = ? AND task_id = ?",
                     (json.dumps([dict(kind="human_decision_guidance", directive="Run the checks")]), "demo", "holder"))
    if transition == "complete":
        board.complete_task("demo", "holder")
    elif transition == "awaiting_acceptance":
        board.mark_awaiting_acceptance("demo", "holder")
    elif transition == "cancel":
        board.cancel_task("demo", "holder")
    else:
        decision = board.escalate_task("demo", "holder", reason="review")
        board.submit_decision("demo", "holder", action="cancel_task", expected_decision_id=decision.context["decision_id"])
    assert "patrol_guidance" not in board.get("demo", "holder").context


def test_existing_v7_database_installs_owner_loss_fence(project):
    from dcp.core.db import SCHEMA_VERSION
    app, owner, _ = project
    db = app.tasks.db
    with db.write() as conn:
        conn.execute("DROP TRIGGER task_owner_generation")
        conn.execute("DROP TRIGGER task_generation_floor")
        conn.execute("CREATE TRIGGER task_ready_generation AFTER UPDATE OF state ON tasks "
                     "WHEN NEW.state = 'ready' BEGIN SELECT 1; END")
        conn.execute("PRAGMA user_version = 7")
    upgraded = ControlPlaneApp(StateDB(db.path))
    with upgraded.tasks.db.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'task_ready_generation'").fetchone() is None
    blocked = upgraded.tasks.block_task("demo", "holder", reason="wait")
    assert blocked.context["owner_gen"] == owner.context["owner_gen"] + 1
