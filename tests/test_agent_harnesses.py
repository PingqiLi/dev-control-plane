"""Offline integration of declarative and built-in capabilities through their public callers."""
import io
import json
from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from dcp.cli import coord_relay, workspace_guard
from dcp.core import ProjectSpec, ValidationError
from dcp.executors.acceptance_reviewer import _run_reviewer_profile_impl, resolve_reviewer_profiles
from dcp.harnesses import HarnessRegistry
from dcp.harnesses.protocol import MessageWakeRef, format_fixed_wake_prompt
from dcp.harnesses import registry as catalog

REF = MessageWakeRef("demo", "m-1", "A", "custom", "thread-1")


def test_declaration_and_capability_registration(tmp_path, monkeypatch):
    config = tmp_path / "harnesses.toml"
    exe = tmp_path / "cli.py"
    exe.write_text("""import json, os, sys
from pathlib import Path
assert 'PRIVATE_SENTINEL' not in os.environ
if sys.argv[1] == 'wake':
    print(json.dumps(dict(message_id=sys.argv[2], turn_started=True)))
elif sys.argv[1] == 'write':
    print(sys.stdin.read())
else:
    assert json.loads(Path(sys.argv[1]).read_text())['required'] == ['answer']
    print(json.dumps({'result': json.dumps({'answer': sys.stdin.read()})}))
""")
    config.write_text(f"""[harnesses.custom]
session_env = "CUSTOM_SESSION"
aliases = ["my-agent"]
family = "local"
hook_format = "claude-code"
readonly_cmd = {json.dumps([sys.executable, str(exe), '{schema_path}'])}
write_cmd = {json.dumps([sys.executable, str(exe), 'write'])}
wake_cmd = {json.dumps([sys.executable, str(exe), 'wake', '{message_id}'])}
wake_mode = "observed_wake"
""")
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    monkeypatch.setenv("PRIVATE_SENTINEL", "private")
    monkeypatch.setenv("HOME", str(tmp_path))
    hosts = HarnessRegistry()
    custom = hosts.resolve("my-agent")
    assert custom is hosts.resolve("custom") and custom.family == "local"
    assert hosts.detect_identity({"CUSTOM_SESSION": "abc", "DCP_SESSION_LABEL": "worker"}) == ("custom", "abc", "worker")
    assert hosts.resolve("agy") is hosts.resolve("antigravity")
    assert hosts.resolve("claude") is hosts.resolve("claude-code")
    assert custom.wake.deliver_wake("thread-1", REF).outcome == "turn_started"
    for mode in ("readonly", "workspace_write"):
        result = custom.headless_run.run(mode=mode, prompt="two words", workdir=tmp_path,
                                         json_schema={"required": ["answer"]} if mode == "readonly" else None)
        assert result["ok"], result
        assert result["payload"] == ({"answer": "two words"} if mode == "readonly" else "two words\n")
    result = workspace_guard.install_hooks(hosts=["my-agent"], dcp_bin="dcp")
    assert result["results"][0]["host"] == "custom"
    assert "--host custom" in custom.hooks.path.read_text()
    assert workspace_guard.uninstall_hooks(hosts=["custom"])["results"][0]["removed"]
    registered = replace(custom, name="installed", aliases=())
    ep = SimpleNamespace(load=lambda: lambda: registered)
    monkeypatch.setattr(catalog, "entry_points", lambda *, group: [ep] if group == "dcp.harnesses" else [])
    assert HarnessRegistry().resolve("installed") is registered
    configured = HarnessRegistry({"harnesses": {"installed": {
        "aliases": ["installed-worker"], "model": "project-model", "family": "project-family",
    }}}).resolve("installed-worker")
    assert configured.family == "project-family" and configured.headless_run.model == "project-model"
    assert configured.wake is registered.wake and configured.headless_run.writer is registered.headless_run.writer
    assert not registered.headless_run.model


@pytest.mark.parametrize("bad", [
    {"unknown": True}, {"session_env": ["A"]}, {"wake_mode": "wake"}, {"wake_driver": "webhook"},
    {"readonly_cmd": ["x", "{prompt.__class__}"]}, {"readonly_cmd": []}, {"aliases": ["agy"]},
    {"timeout_sec": False}, {"hook_format": "unknown"}, {"env_allowlist": "TOKEN"},
    {"wire_format": "openai", "write_cmd": ["run"]}, {"wire_format": "other"},
])
def test_project_manifest_rejects_invalid_harness(bad):
    with pytest.raises(ValidationError):
        ProjectSpec.from_dict({"project": {"id": "demo"}, "harnesses": {"custom": bad}})


@pytest.mark.parametrize("wire", ["openai", "anthropic", "gemini"])
def test_project_http_reviewer_without_cli(tmp_path, monkeypatch, wire):
    from urllib import request

    verdict = {"results": [], "out_of_scope_proposals": []}
    local = tmp_path / "harnesses.toml"
    local.write_text(f"""[harnesses.remote-model.http_llm]
api_base = "https://mock.invalid/v1"
api_key_env = "MODEL_KEY"
wire_format = "{wire}"
timeout_sec = 30
""")
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    configs = {"harnesses": {"remote-model": {"timeout_sec": 4, "family": "remote"}},
        "review": {"post_land": {"reviewers": {"chosen": {"cli": "remote-model", "model": "test-model"}}}}}
    profile = resolve_reviewer_profiles(configs)["chosen"]
    assert profile.resolved_family() == "remote"
    from dcp.executors.acceptance_reviewer import infer_task_author_family, select_reviewers_for_author_family
    author, _ = infer_task_author_family({"context": {"last_owner_harness": "remote-model"}}, registry=profile.registry)
    assert author == "remote"
    assert profile not in select_reviewers_for_author_family(author, resolve_reviewer_profiles(configs))
    monkeypatch.setenv("MODEL_KEY", "test-key")
    seen = []
    def respond(req, *, timeout):
        seen.append(req)
        assert req.method == "POST" and timeout == 4
        data = json.loads(req.data)
        if wire == "openai":
            assert req.full_url.endswith("/chat/completions") and req.get_header("Authorization") == "Bearer test-key"
            assert data["response_format"]["json_schema"]["schema"]["required"]
            reply = {"choices": [{"message": {"content": json.dumps(verdict)}}]}
        elif wire == "anthropic":
            assert req.full_url.endswith("/messages") and req.get_header("X-api-key") == "test-key"
            assert data["tools"][0]["input_schema"]["required"]
            reply = {"content": [{"type": "tool_use", "name": "response", "input": verdict}]}
        else:
            assert req.full_url.endswith("/models/test-model:generateContent") and req.get_header("X-goog-api-key") == "test-key"
            assert data["generationConfig"]["responseJsonSchema"]["required"]
            reply = {"candidates": [{"content": {"parts": [{"text": json.dumps(verdict)}]}}]}
        return io.BytesIO(json.dumps(reply).encode())
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=respond))
    res = _run_reviewer_profile_impl(profile, prompt="review", workdir=tmp_path)
    assert res["ok"] and res["payload"] == verdict and len(seen) == 1
    writer = HarnessRegistry(configs).resolve("remote-model").headless_run
    assert not writer.run(mode="workspace_write", prompt="change", workdir=tmp_path)["ok"]
    assert len(seen) == 1


def test_webhook_and_tmux_wake(tmp_path, monkeypatch):
    from urllib import request
    seen = []
    def post(req, *, timeout):
        seen.append(json.loads(req.data))
        assert req.method == "POST" and req.full_url == "https://example.invalid/wake"
        return io.BytesIO(b"{}")
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=post))
    executable = tmp_path / "tmux"
    log = tmp_path / "args"
    executable.write_text(f"#!{sys.executable}\nimport json,sys\nopen({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    local = tmp_path / "harnesses.toml"
    local.write_text("""[harnesses.callback]
wake_driver = "webhook"
wake_url = "https://example.invalid/wake"
[harnesses.pane]
wake_driver = "tmux"
""")
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    hosts = HarnessRegistry()
    for name in ("callback", "pane"):
        assert hosts.resolve(name).wake.deliver_wake("worker:1.2", REF).outcome == "wake_enqueued"
    assert seen[0]["message_id"] == "m-1" and seen[0]["session_id"] == "worker:1.2"
    argv = json.loads(log.read_text())
    assert argv.count("worker:1.2") == 2 and seen[0]["prompt"] in argv


def test_codex_home_and_claude_coord_hooks(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    coord_relay.install_coord_hooks(hosts=("codex", "claude"))
    workspace_guard.install_hooks(hosts=["codex", "claude-code"])
    assert (tmp_path / "codex-home/hooks.json").is_file()
    assert not (tmp_path / ".codex/hooks.json").exists()
    hosts = HarnessRegistry()
    hooks = hosts.resolve("claude").hooks
    assert hooks.inspect(hooks.path, ("coord-watch",))["Stop"]["installed"]
    assert hooks.format_hook_output("Stop", "pending") == {"decision": "block", "reason": "pending"}
    assert hooks.format_hook_output("Stop", "pending", payload={"stop_hook_active": True}) == {}
    assert hosts.detect_identity({"CLAUDE_CODE_SESSION_ID": "session"}) == ("claude-code", "session", None)
    def inbox(args, payload, host, session):
        assert (host, session) == ("claude-code", "session")
        return "demo", [dict(project_id="demo", message_id="m-1", target_task_id="A", target_owner_gen=1,
                             target_harness=host, target_owner_thread=session, seq=1)]
    monkeypatch.setattr(coord_relay, "_fetch_inbox", inbox)
    payload = json.dumps({"session_id": "session", "hook_event_name": "PreToolUse"})
    assert coord_relay.run_coord_watch_cli(["--host", "claude"], stdin_text=payload) == 0
    notice = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert notice["additionalContext"] == format_fixed_wake_prompt(REF)



def test_observation_requires_exact_new_input_and_bounds_directory_reads(tmp_path, monkeypatch):
    from datetime import datetime
    import os
    import time
    from dcp.harnesses import builtins

    thread = "12345678-1234-4567-89ab-0123456789ab"
    now = time.time()
    day = datetime.fromtimestamp(now).strftime("%Y/%m/%d")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    root = tmp_path / "sessions" / day
    root.mkdir(parents=True)
    log = root / f"rollout-{thread}.jsonl"
    observation = HarnessRegistry().resolve("codex").wake
    def event(kind, ts, **kwargs):
        return json.dumps({"timestamp": ts, "type": "event_msg", "payload": dict(type=kind, **kwargs)}) + "\n"
    log.write_text(event("user_message", now - 10, message=format_fixed_wake_prompt(REF)) +
                   event("task_started", now + 1) + event("user_message", now + 2, message=format_fixed_wake_prompt(replace(REF, message_id="m-10"))) +
                   event("agent_message", now + 3))
    os.utime(log, (now + 3, now + 3))
    assert not observation.observe_turn_started(thread, after_ts=now, msg_id="m-1")
    with log.open("a") as out:
        out.write(event("user_message", now + 4, message=format_fixed_wake_prompt(REF)))
        out.write(event("agent_message", now + 5))
    assert not observation.observe_turn_started(thread, after_ts=now, msg_id="m-1")
    with log.open("a") as out:
        out.write(event("task_started", now + 6))
        out.write(event("user_message", now + 7, message=format_fixed_wake_prompt(REF)))
    assert observation.observe_turn_started(thread, after_ts=now, msg_id="m-1")

    visited = []
    class CrowdedDirectory:
        def __enter__(self):
            def entries():
                for i in range(builtins._SESSION_SCAN_LIMIT + 1):
                    assert i < builtins._SESSION_SCAN_LIMIT, "directory scan exceeded its file budget"
                    yield SimpleNamespace(name="unrelated.jsonl")
            return entries()
        def __exit__(self, *args):
            pass
    def scan(path):
        visited.append(path)
        assert path.parent.parent.parent == tmp_path / "sessions"
        return CrowdedDirectory()
    monkeypatch.setattr(builtins.os, "scandir", scan)
    assert not observation.observe_turn_started(thread, after_ts=now, msg_id="m-1")
    assert 0 < len(visited) <= 15


@pytest.mark.parametrize("field,value", [
    ("readonly_cmd", ["local-cli"]), ("write_cmd", ["local-cli"]), ("wake_cmd", ["local-cli"]),
    ("wake_url", "https://example.invalid"), ("api_base", "https://example.invalid"),
    ("api_key_env", "TEST_KEY"), ("env_allowlist", ["TEST_KEY"]), ("binary", "local-cli"),
    ("wake_driver", "tmux"), ("http_llm", {"api_base": "https://example.invalid"}),
])
def test_project_execution_fields_rejected_at_manifest_and_runtime(field, value):
    from dcp.cli.client import _LocalAppClient, project_harness_registry

    config = {"harnesses": {"codex": {field: value}}}
    with pytest.raises(ValidationError, match=field):
        ProjectSpec.from_dict({"project": {"id": "demo"}, **config})
    with pytest.raises(ValidationError, match=field):
        HarnessRegistry(config)
    with pytest.raises(ValidationError, match=field):
        resolve_reviewer_profiles(config)
    # A previously persisted config takes the same validation path as a fresh manifest.
    projects = SimpleNamespace(get=lambda _: SimpleNamespace(spec=SimpleNamespace(config=config)))
    with pytest.raises(ValidationError, match=field):
        project_harness_registry(_LocalAppClient(SimpleNamespace(projects=projects)), "demo")


@pytest.mark.parametrize("settings", [
    'api_base = "http://:secret@host"', 'api_base = "https://host/path?query"',
    'wake_driver = "webhook"\nwake_url = "file:///invalid"',
    'wake_driver = "webhook"\nwake_url = "https://host/path?query"',
    'wake_cmd = ["{thread}"]', 'readonly_cmd = ["{model}"]',
])
def test_machine_local_validation(tmp_path, monkeypatch, settings):
    config = tmp_path / "harnesses.toml"
    config.write_text("[harnesses.custom]\n" + settings)
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    with pytest.raises(ValidationError):
        HarnessRegistry()


def test_default_machine_local_definition_survives_project_overlay(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_HARNESSES_FILE", raising=False)
    config = tmp_path / ".config/dcp/harnesses.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[harnesses.custom]\nreadonly_cmd = ["fixture-cli", "{model}"]\nfamily = "old"\n')
    host = HarnessRegistry({"harnesses": {"custom": {
        "family": "new", "model": "project-model", "aliases": ["custom-alias"]}}}).resolve("custom-alias")
    assert host.family == "new" and host.headless_run.model == "project-model"
    assert host.headless_run.reviewer.template == ["fixture-cli", "{model}"]
    with pytest.raises(ValidationError, match="binary"):
        ProjectSpec.from_dict({"project": {"id": "demo"}, "review": {"post_land": {
            "reviewers": {"reader": {"cli": "custom", "model": "project-model", "binary": "ignored"}}}}})


@pytest.mark.parametrize("name,executable", [("codex", "codex-override"), ("antigravity", "agy"), ("claude-code", "claude")])
def test_builtin_workspace_writer_environment(tmp_path, monkeypatch, name, executable):
    required = ("CODEX_HOME", "OPENAI_API_KEY", "CLAUDE_CONFIG_DIR", "HTTPS_PROXY", "ANTHROPIC_API_KEY",
                "GEMINI_API_KEY", "GOOGLE_API_KEY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "XDG_STATE_HOME")
    for key in required:
        monkeypatch.setenv(key, f"test-{key}")
    monkeypatch.setenv("DCP_TOKEN", "control-secret")
    monkeypatch.setenv("PATH", str(tmp_path))
    binary = tmp_path / executable
    binary.write_text(f"#!{sys.executable}\nimport json,os\nprint(json.dumps(dict(os.environ)))\n")
    binary.chmod(0o700)
    monkeypatch.setenv("DCP_CODEX_BIN", str(tmp_path / "codex-override"))
    result = HarnessRegistry().resolve(name).headless_run.run(mode="workspace_write", prompt="test", workdir=tmp_path)
    assert result["ok"], result["error"]
    env = json.loads(result["stdout_text"])
    assert all(env.get(key) == f"test-{key}" for key in required)
    assert "DCP_TOKEN" not in env


@pytest.mark.parametrize("wire,response,detail", [
    ("openai", {"choices": [{"message": {"content": None}}]}, "no text"),
    ("gemini", {"candidates": [{"finishReason": "SAFETY"}]}, "SAFETY"),
    ("anthropic", {"content": [{"type": "thinking", "thinking": "…"}]}, "no text"),
])
def test_http_generation_response_errors(tmp_path, monkeypatch, wire, response, detail):
    from urllib import request

    path = tmp_path / "hosts.toml"
    path.write_text(f'[harnesses.http_llm]\nwire_format = "{wire}"\nmodel = "fixture"')
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(path))
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(
        open=lambda *_a, **_kw: io.BytesIO(json.dumps(response).encode())))
    runner = HarnessRegistry().resolve("http_llm").headless_run
    result = runner.run(mode="readonly", prompt="test", workdir=tmp_path)
    assert not result["ok"] and wire in result["error"] and detail in result["error"]
    assert not result.get("uncertain") and "cli launch" not in result["error"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_http_generation_timeout_is_uncertain(tmp_path, monkeypatch, wrapped):
    from urllib import request
    from urllib.error import URLError

    def fail(*args, **kwargs):
        raise URLError(TimeoutError()) if wrapped else TimeoutError()
    monkeypatch.setattr(request, "build_opener", lambda *_: SimpleNamespace(open=fail))
    host = HarnessRegistry({"harnesses": {"http_llm": {"model": "demo"}}}).resolve("http_llm")
    result = host.headless_run.run(mode="readonly", prompt="test", workdir=tmp_path, timeout_sec=6)
    assert not result["ok"] and result["uncertain"] and "timeout after 6s" in result["error"]


@pytest.mark.parametrize("cause,outcome,detail", [
    (403, "failed", "403"), (302, "failed", "302"),
    (ConnectionRefusedError(), "failed", "ConnectionRefusedError"),
    (TimeoutError(), "uncertain", "TimeoutError"),
    (ConnectionResetError(), "uncertain", "ConnectionResetError"),
])
def test_webhook_failures(monkeypatch, cause, outcome, detail):
    from urllib import request
    from urllib.error import HTTPError, URLError
    from dcp.harnesses.commands import ExternalWake

    def opener(handler):
        def fail(req, **kwargs):
            if isinstance(cause, int):
                assert handler.redirect_request(req, None, 302, "", {}, "https://other.invalid") is None
                raise HTTPError(req.full_url, cause, "test", {}, None)
            raise URLError(cause)
        return SimpleNamespace(open=fail)
    monkeypatch.setattr(request, "build_opener", opener)
    wake = ExternalWake("callback", {"wake_driver": "webhook", "wake_url": "https://example.invalid"})
    result = wake.deliver_wake("worker", REF)
    assert result.outcome == outcome and detail in result.detail


def test_command_wake_validates_address_before_launch(monkeypatch):
    from dcp.harnesses import commands

    monkeypatch.setattr(commands, "_invoke", lambda *_a, **_kw: pytest.fail("unexpected invocation"))
    wake = commands.ExternalWake("worker", {"wake_cmd": ["notify", "{session_id}"]})
    assert wake.deliver_wake("--invalid", REF).outcome == "failed"


def test_claude_resume_identity_and_diagnostics(tmp_path, monkeypatch):
    from dcp.harnesses import builtins
    from dcp.harnesses.protocol import WakeAttemptResult

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "settings"))
    binary = tmp_path / "claude"
    binary.touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    registry = HarnessRegistry()
    claude = registry.resolve("claude")
    session = "12345678-1234-4567-89ab-0123456789ab"
    calls = []
    def invoke(argv, timeout):
        calls.append(argv)
        return WakeAttemptResult("wake_enqueued", "accepted"), ""
    monkeypatch.setattr(builtins, "_invoke", invoke)
    assert claude.wake.deliver_wake(session, REF).outcome == "hook_only" and not calls
    assert claude.wake.deliver_wake(session, REF, allow_headless_resume=True).outcome == "wake_enqueued"
    assert len(calls) == 1 and calls[0][:3] == ["claude", "--resume", session]
    for field in ("agent_type", "agent_id"):
        assert claude.identity.resolve_session_from_hook({"session_id": session, field: "child"}) is None
    assert claude.hooks.path == tmp_path / "settings/settings.json"
    coord_relay.install_coord_hooks(hosts=("claude",), dcp_bin="dcp")
    report = claude.wake.diagnose()
    assert report["binary"] == str(binary) and report["hooks"]["PreToolUse"]["installed"]
    other = tmp_path / "other-settings.json"
    diagnosis = coord_relay.diagnose_local_coord(registry=registry, claude_hooks_path=other)
    assert diagnosis["hooks"]["claude-code"]["path"] == str(other)
    assert not diagnosis["hooks"]["claude-code"]["Stop"]["installed"]


def test_codex_observes_system_injection_and_same_second_marker(tmp_path, monkeypatch):
    from dcp.harnesses import builtins

    log = tmp_path / "rollout.jsonl"
    monkeypatch.setattr(builtins, "_session_files", lambda *_: [log])
    observer = builtins.CodexAdapter()
    def event(timestamp, kind, **fields):
        return json.dumps(dict(timestamp=timestamp, payload=dict(type=kind, **fields))) + "\n"
    marker = format_fixed_wake_prompt(REF)
    context = event(102, "message", role="user", content=[{"text": "<environment_context>fixture</environment_context>"}])
    log.write_text(event(101, "task_started") + context + event(103, "user_message", message=marker))
    assert observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)
    log.write_text(event(101, "task_started") + context + event(102.5, "agent_message") +
                   event(103, "user_message", message=marker))
    assert observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)
    for end in ("task_complete", "turn_aborted"):
        log.write_text(event(101, "task_started") + event(102, end) + event(103, "user_message", message=marker))
        assert not observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)
    log.write_text(event("1970-01-01T00:01:40Z", "user_message", message=marker) + event(101, "task_started"))
    assert observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)
    second = "1970-01-01T00:01:40Z"
    start = event(second, "task_started")
    notice = event(second, "user_message", message=marker)
    for events in (start + notice, notice + start):
        log.write_text(events)
        assert observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)
    log.write_text(start + event(second, "task_complete") + notice)
    assert not observer.observe_turn_started("thread", after_ts=100.85, msg_id=REF.message_id)


def test_author_model_and_harness_route_using_declared_families(tmp_path, monkeypatch):
    from dcp.executors.acceptance_reviewer import (
        infer_task_author_family, select_failover_candidates, select_reviewers_for_author_family,
    )
    local = tmp_path / "harnesses.toml"
    local.write_text("""[reviewers.claude_opus_high]
cli = "http_llm"
model = "opaque-one"
family = "new-family"
""")
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    with local.open("a") as output:
        output.write('[reviewers.local_only]\ncli = "http_llm"\nmodel = "opaque-four"\nfamily = "standby"\n')
    ProjectSpec.from_dict({"project": {"id": "demo"}, "review": {"post_land": {"default_reviewers": ["local_only"]}}})
    config = {"harnesses": {"writer": {"family": "new-family"}}, "review": {"post_land": {"reviewers": {
        "gemini_neon_high": {"cli": "claude-code", "model": "opaque-two", "family": "Anthropic"},
        "codex_astra_high": {"cli": "codex", "model": "opaque-three", "family": "OpenAI"}}}}}
    profiles = resolve_reviewer_profiles(config)
    author = profiles["claude_opus_high"]
    for task in ({"author_model": "opaque-one", "author_harness": "claude-code"}, {"author_harness": "writer"}):
        family, _ = infer_task_author_family(task, profiles=profiles, registry=author.registry)
        assert family == "new-family"
        assert [p.resolved_family() for p in select_reviewers_for_author_family(family, profiles)] == ["claude", "gpt"]
    standby = select_failover_candidates(["gemini_neon_high"], [], available_profiles=profiles,
                                         author_families=["new-family"], allow_same_family_failover=True)
    assert [c["family"] for c in standby] == ["gpt", "standby", "new-family"]
    assert standby[-1]["degraded_same_family"]


def test_author_only_harness_is_excluded_from_reviewer_profiles():
    config = {"harnesses": {"writer": {"family": "writer-family"}}, "review": {"post_land": {
        "reviewers": {"writer-profile": {"cli": "writer", "model": "writer-model"}},
    }}}
    registry = HarnessRegistry(config)
    assert registry.family_for("writer") == "writer-family"
    assert "writer-profile" not in resolve_reviewer_profiles(config, registry=registry)


def test_remote_pull_uses_project_and_execution_host_profiles(tmp_path, monkeypatch):
    from dcp.server.routers.acceptance import _worker_project_config, pre_land_config

    local = tmp_path / "hosts.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    local.write_text('[reviewers.core_only]\ncli="http_llm"\nmodel="core"\n'
                     '[reviewers.claude_opus_high]\ncli="http_llm"\nmodel="core-override"\n')
    declaration = {"cli": "http_llm", "model": "project-model"}
    spec = ProjectSpec.from_dict({"project_id": "demo", "review": {"pre_land": {
        "mode": "gated", "executor": "remote_pull", "reviewers": {"audit": declaration},
    }}})
    forwarded = _worker_project_config(spec, pre_land_config(spec))
    assert forwarded["review"]["post_land"]["reviewers"] == {"audit": declaration}
    local.write_text('[reviewers.claude_opus_high]\ncli="http_llm"\nmodel="worker-override"\n'
                     '[reviewers.audit]\ncli="http_llm"\nmodel="worker-audit"\n')
    profiles = resolve_reviewer_profiles(forwarded)
    assert "core_only" not in profiles
    assert profiles["claude_opus_high"].model == "worker-override"
    assert profiles["audit"].model == "project-model"
