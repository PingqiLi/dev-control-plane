"""Host observations, endpoint upgrades and safe delivery through the real coordination API."""

import io
import json
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from dcp.cli import coord_relay
from dcp.cli.client import _LocalAppClient, _LocalAppError
from dcp.core import CoordinationStore, ProjectSpec, StateDB, TaskSpec
from dcp.harnesses import HarnessRegistry, runtime
from dcp.harnesses.builtins import GenericHarnessAdapter
from dcp.harnesses.protocol import WakeAttemptResult
from dcp.server import ControlPlaneApp
from dcp.server.ui.a2a import render_timeline


SESSION = "12345678-1234-4567-89ab-0123456789ab"
ENDPOINT = dict(project_id="demo", host_id="local", harness="claude-code", session_id=SESSION)
URL = "/v1/coordination/endpoints"
SECRET = "private-prompt-and-tool-secret"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_HOST_ID", "local")
    for key in ("DCP_HARNESSES_FILE", "DCP_PROJECT", "DCP_CONFIG", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def app(tmp_path):
    service = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    service.projects.register(ProjectSpec.from_dict({"id": "demo"}))
    service.tasks.add_task("demo", TaskSpec("target", "Target"))
    service.tasks.claim_task("demo", "target", owner_thread=SESSION, harness="claude-code")
    yield service
    service.db.close()


def hook(capsys, event, *, args=(), host="claude", **payload):
    raw = dict(session_id=SESSION, hook_event_name=event, prompt=SECRET,
               tool_input={"password": SECRET}, message=SECRET) | payload
    rc = coord_relay.run_coord_watch_cli(["--host", host, *args], stdin_text=json.dumps(raw))
    captured = capsys.readouterr()
    assert rc == 0 and SECRET not in captured.out + captured.err
    return json.loads(captured.out)


def test_install_inspect_upgrade_and_uninstall(tmp_path):
    path = tmp_path / ".claude/settings.json"
    path.parent.mkdir()
    original = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "custom"}]}]}}
    path.write_text(json.dumps(original))
    options = dict(hosts=["claude"], dcp_bin="dcp")
    report = coord_relay.install_coord_hooks(**options)["claude-code"]
    assert report["changed"]
    events = {"SessionStart", "UserPromptSubmit", "SubagentStart", "SubagentStop", "Notification", "PreToolUse", "Stop"}
    assert set(json.loads(path.read_text())["hooks"]) == events
    assert all(report[event]["installed"] for event in events)
    assert not coord_relay.install_coord_hooks(**options)["claude-code"]["changed"]
    assert coord_relay.install_coord_hooks(**options, remove=True)["claude-code"]["removed"]
    assert json.loads(path.read_text()) == original
    registry = HarnessRegistry()
    assert set(registry.resolve("generic").hooks.coord_events) == events
    assert registry.resolve("codex").hooks.coord_events == ("PreToolUse", "Stop")


def test_transitions_sanitized_locally_and_over_http(tmp_path, capsys, monkeypatch):
    posted = []
    class Client:
        def request(self, method, path, payload=None):
            if method == "GET":
                return {"messages": []}
            assert path == URL + "/register"
            posted.append(payload)

    monkeypatch.setattr(coord_relay, "_watch_client", lambda args: Client())
    monkeypatch.setenv("DCP_PROJECT", "demo")
    for event, expected, count, extra in [
        ("SessionStart", "idle", 0, {}),
        ("UserPromptSubmit", "working", 0, {}),
        ("SubagentStart", "subagent_active", 1, {"agent_id": SECRET, "agent_type": SECRET}),
        ("SubagentStart", "subagent_active", 2, {"session_id": "child", "parent_session_id": SESSION}),
        ("PreToolUse", "subagent_active", 2, {}),
        ("Notification", "waiting_permission", 2, {"notification_type": "permission_prompt"}),
        ("SubagentStop", "waiting_permission", 1, {"agent_id": SECRET}),
        ("PreToolUse", "subagent_active", 1, {}),
        ("SubagentStop", "working", 0, {}),
        ("SubagentStop", "working", 0, {}),
        ("SubagentStart", "subagent_active", 1, {}),
        ("Stop", "idle", 0, {}),
        ("SubagentStart", "subagent_active", 1, {}),
        ("SessionStart", "idle", 0, {}),
    ]:
        assert hook(capsys, event, **extra) == {}
        path, = (tmp_path / ".local/state/dcp/coord-runtime").iterdir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert SESSION not in path.name and SECRET not in path.read_text()
        state = json.loads(path.read_text())
        assert type(state["state_updated_at"]) is float
        assert state == dict(runtime_state=expected, active_subagents=count, state_updated_at=state["state_updated_at"],
                             waiting_reason="permission_prompt" if expected == "waiting_permission" else None)
        assert posted.pop() == {**ENDPOINT, **state}
    assert hook(capsys, "Notification", notification_type=SECRET) == {}
    assert hook(capsys, "PreToolUse", agent_id=SECRET) == {}
    assert not posted
    # Permission mode observation is isolated in coord-permission without altering coord-runtime or HTTP payloads.
    assert hook(capsys, "PreToolUse", permission_mode="bypassPermissions") == {}
    cached_perm = runtime.read_observed_permission("claude-code", SESSION, home=tmp_path)
    assert cached_perm and cached_perm["permission_mode"] == "bypassPermissions"
    assert hook(capsys, "PreToolUse", permission_mode=SECRET) == {}
    assert runtime.read_observed_permission("claude-code", SESSION, home=tmp_path)["permission_mode"] == "bypassPermissions"
    perm_file, = (tmp_path / ".local/state/dcp/coord-permission").iterdir()
    assert stat.S_IMODE(perm_file.stat().st_mode) == 0o600
    assert SESSION not in perm_file.name and SECRET not in perm_file.read_text()


def test_remote_notification_uses_only_sanitized_fields(tmp_path, capsys, monkeypatch):
    (tmp_path / ".dcp.toml").write_text('[project]\nid = "demo"\n')
    monkeypatch.setenv("HOOK_TOKEN", SECRET)
    requests = []

    def send(request, timeout):
        requests.append(request)
        return io.BytesIO(b'{"endpoint":{}}')

    monkeypatch.setattr("urllib.request.urlopen", send)
    args = ("--core-url", "https://core.invalid", "--token-env", "HOOK_TOKEN")
    assert hook(capsys, "Notification", cwd=str(tmp_path), args=args, notification_type="permission_prompt") == {}
    request, = requests
    assert request.full_url == "https://core.invalid" + URL + "/register"
    assert request.get_header("Authorization") == "Bearer " + SECRET
    data = json.loads(request.data)
    assert SECRET.encode() not in request.data
    assert data.pop("state_updated_at") > 0
    assert data == dict(ENDPOINT, runtime_state="waiting_permission", active_subagents=0,
                        waiting_reason="permission_prompt")


def test_generic_events_and_session_isolation(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(coord_relay, "_fetch_inbox", lambda *_: pytest.fail("runtime event consulted inbox"))
    for event, session in [("subagent_start", "a"), ("subagent_start", "a"), ("subagent_stop", "b")]:
        assert hook(capsys, None, host="generic", hookEventName=event, session_id=session) == {}
    states = [json.loads(p.read_text()) for p in (tmp_path / ".local/state/dcp/coord-runtime").iterdir()]
    assert sorted(s["active_subagents"] for s in states) == [0, 2]


def test_parallel_observations_do_not_lose_increments():
    with ThreadPoolExecutor(4) as pool:
        states = list(pool.map(lambda _: runtime.observe("claude-code", SESSION, "SubagentStart", {}), range(8)))
    assert sorted(s["active_subagents"] for s in states) == list(range(1, 9))


def test_fail_open_and_read_even_when_reporting_is_unavailable(capsys, monkeypatch, app):
    for raw in ("{", "null", "[]", '{"hook_event_name":"SubagentStart","session_id":"../bad"}'):
        assert coord_relay.run_coord_watch_cli(["--host", "claude"], stdin_text=raw) == 0
        assert json.loads(capsys.readouterr().out) == {}
    def broken(*args, **kwargs):
        raise OSError(SECRET)
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_write_json", broken)
        assert hook(capsys, "SubagentStart") == {}
    # A read-only hook credential can still retrieve the reference on a tool call.
    monkeypatch.setenv("DCP_PROJECT", "demo")
    client = _LocalAppClient(app)
    class ReadOnly:
        def request(self, method, path, payload=None):
            if method == "POST":
                raise PermissionError(SECRET)
            return client.request(method, path, payload)
    monkeypatch.setattr(coord_relay, "_watch_client", lambda _: ReadOnly())
    app.coordination.send_message("demo", target_task_id="target", body=SECRET, message_id="mail")
    assert "--id mail" in hook(capsys, "PreToolUse")["hookSpecificOutput"]["additionalContext"]


def test_cold_hook_does_not_load_core_or_server(tmp_path):
    code = """
import sys
from dcp.cli import main
assert main(["hook", "coord-watch", "--host", "claude-code"]) == 0
assert not {"dcp.cli.main", "dcp.core", "dcp.server", "dcp.pipeline", "dcp.harnesses.headless",
            "dcp.harnesses.registry", "urllib.request", "ssl"} & set(sys.modules)
"""
    proc = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=True,
                          input=json.dumps(dict(cwd=str(tmp_path), session_id=SESSION, hook_event_name="SubagentStart")))
    assert json.loads(proc.stdout) == {} and not proc.stderr


def test_v2_upgrade_retains_live_legacy_endpoint(app):
    store = app.coordination
    old = store.register_endpoint(**ENDPOINT, model="v1", capabilities=["hook_only"])
    with app.db.write() as conn:
        for key in ("runtime_state", "active_subagents", "state_updated_at", "waiting_reason"):
            conn.execute(f"ALTER TABLE coord_endpoints DROP COLUMN {key}")
    for _ in range(2):
        upgraded = CoordinationStore(app.db)
        assert upgraded.list_endpoints(["demo"]) == [old]
    assert old["runtime_state"] == "unknown" and old["active_subagents"] == 0
    assert old["waiting_reason"] is None and old["state_updated_at"] is None


def test_endpoint_registration_renewal_and_reordered_updates(app):
    client = _LocalAppClient(app)
    def register(**changes):
        return client.request("POST", URL + "/register", {**ENDPOINT, **changes})["endpoint"]
    old = register(model="m1", family="test", capabilities=["hook_only"])
    assert old["runtime_state"] == "unknown" and old["waiting_reason"] is None
    active = register(runtime_state="subagent_active", active_subagents=2)
    assert active["model"] == "m1" and active["capabilities"] == ["hook_only"]
    assert active["state_updated_at"] == active["updated_at"]
    late = register(runtime_state="idle", state_updated_at=active["updated_at"] - 10)
    assert late["runtime_state"] == "subagent_active" and late["active_subagents"] == 2
    assert register()["state_updated_at"] == active["state_updated_at"]
    waiting = register(runtime_state="waiting_permission", waiting_reason="permission_prompt")
    assert client.request("GET", URL + "?project_id=demo")["endpoints"] == [waiting]
    assert register(runtime_state="idle")["waiting_reason"] is None
    with pytest.raises(_LocalAppError) as conflict:
        register(host_id="other")
    assert conflict.value.status == 409


@pytest.mark.parametrize("fields", [
    {"runtime_state": SECRET}, {"runtime_state": []}, {"active_subagents": True},
    {"active_subagents": -1}, {"active_subagents": 1.5}, {"active_subagents": 2**63},
    {"state_updated_at": -1}, {"state_updated_at": "123"}, {"state_updated_at": True},
    {"runtime_state": "waiting_permission", "waiting_reason": SECRET},
    {"runtime_state": "working", "waiting_reason": "permission_prompt"},
])
def test_reject_invalid_observations(app, fields):
    with pytest.raises(_LocalAppError) as rejected:
        _LocalAppClient(app).request("POST", URL + "/register", {**ENDPOINT, **fields})
    assert rejected.value.status == 400 and SECRET not in str(rejected.value)
    assert not app.coordination.list_endpoints(["demo"])


@pytest.mark.parametrize("state,count,age,allow", [
    ("subagent_active", 0, 0, False), ("waiting_permission", 2, 0, False),
    ("unknown", 1, 0, False), ("subagent_active", 2, 121, True), ("idle", 0, 0, True),
])
def test_claim_routes_fresh_activity_without_hiding_mail(app, state, count, age, allow):
    store = app.coordination
    store.register_endpoint(**ENDPOINT, runtime_state=state, active_subagents=count, state_updated_at=time.time()-age)
    store.send_message("demo", target_task_id="target", body=SECRET, message_id="pending")
    choices = []
    class Wake(GenericHarnessAdapter):
        def deliver_wake(self, target_thread, ref, *, allow_headless_resume):
            choices.append(allow_headless_resume)
            if allow_headless_resume:
                return WakeAttemptResult("failed", "test")
            return WakeAttemptResult("suppressed" if state == "unknown" else "hook_only", "test")
    registry = HarnessRegistry()
    registry.register(replace(registry.resolve("claude"), wake=Wake()))
    runner = coord_relay.CoordRelayRunner(_LocalAppClient(app), registry=registry, allow_headless_resume=True)
    result, = runner.run_once()["results"]
    assert choices == [allow]
    assert result["outcome"] == ("failed" if allow else "hook_only")
    message, = store.list_inbox("demo", task_id="target")
    assert message["state"] == "pending" and store.read_message("demo", "pending")["body"] == SECRET


def test_expired_or_unrelated_endpoint_does_not_block_resume(app):
    store = app.coordination
    store.register_endpoint(**ENDPOINT, now=100, ttl_seconds=5, runtime_state="subagent_active")
    store.register_endpoint(**dict(ENDPOINT, session_id="other"), now=100, runtime_state="subagent_active")
    store.send_message("demo", target_task_id="target", body="hello", target_host_id="local", now=100)
    delivery, = store.claim_deliveries(host_id="local", now=105)
    assert "endpoint" not in delivery
    assert store.owner_runtime("demo", "claude-code", SESSION, now=105) is None
    assert not coord_relay._subagents_active(None, 105)
    assert coord_relay._subagents_active({"active_subagents": 1, "updated_at": 100}, 105)


def test_hook_to_owner_badge_and_claude_hook_only_wake(app, capsys, monkeypatch):
    args = ("--db", str(app.db.path), "--project", "demo")
    store = app.coordination
    store.send_message("demo", target_task_id="target", message_id="notice", body=SECRET)
    assert hook(capsys, "SubagentStart", args=args, agent_id=SECRET) == {}
    runner = coord_relay.CoordRelayRunner(_LocalAppClient(app), allow_headless_resume=True)
    monkeypatch.setattr("dcp.harnesses.builtins._invoke", lambda *_: pytest.fail("unexpected concurrent writer"))
    assert runner.run_once()["results"][0]["outcome"] == "hook_only"
    assert hook(capsys, "Notification", args=args, notification_type="permission_prompt") == {}
    response = app.dispatch("GET", "/ui/api/projects/demo/tasks/target/detail")
    assert response.status == 200
    html = response.body["html"]
    assert "等待人工授权" in html and "子代理运行中 × 1" in html and SECRET not in html
    assert "--id notice" in hook(capsys, "PreToolUse", args=args)["hookSpecificOutput"]["additionalContext"]
    assert store.list_inbox("demo", task_id="target")[0]["message_id"] == "notice"


def test_owner_badge_without_messages_escapes_and_expires():
    malicious = '"><img src=x onerror=alert(1)>'
    endpoint = dict(runtime_state="waiting_permission", waiting_reason=malicious,
                    active_subagents=2, state_updated_at=100, expires_at=130)
    html = render_timeline([], malicious, malicious, 101, endpoint)
    assert "badge-warning" in html and "等待人工授权" in html and "子代理运行中 × 2" in html
    assert "<img" not in html and "&lt;img" in html
    assert "等待人工授权" not in render_timeline([], "demo", "task", 130, endpoint)
    unsafe = dict(endpoint, runtime_state=malicious, active_subagents=malicious)
    assert "<img" not in render_timeline([], "demo", "task", 101, unsafe)
