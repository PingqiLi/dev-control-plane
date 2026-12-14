"""Cross-feature consistency tests for ack closure, Stop convergence, Relay/Hook dedup, and sidecar shortcut."""

from __future__ import annotations

import fcntl
import io
import json
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from dcp.cli import main
from dcp.cli import coord_relay as relay
from dcp.cli.client import _LocalAppClient
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec
from dcp.harnesses import codex_coord, coord_state
from dcp.harnesses.builtins import (
    AntigravityAdapter,
    CodexAdapter,
    MessageWakeRef,
    format_fixed_wake_prompt,
)
from dcp.harnesses.registry import default_harness_registry
from dcp.server import ControlPlaneApp

AGY_THREAD = "1e82c41c-3a68-402e-a132-7965b701f186"
CODEX_THREAD = "019a2366-24c8-7990-8657-407821df4627"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    for key in (
        "DCP_CONFIG",
        "DCP_PROJECT",
        "DCP_AGENTAPI_BIN",
        "DCP_CODEX_BIN",
        "DCP_COORD_HOOK_NO_SHORTCUT",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CODEX_THREAD_ID",
        "DCP_THREAD_ID",
    ):
        monkeypatch.delenv(key, raising=False)


def _make_executable(path: Path, body: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def _inbox_row(
    *,
    seq: int = 1,
    message_id: str | None = None,
    project_id: str = "demo",
    target_harness: str = "antigravity",
    target_owner_thread: str = AGY_THREAD,
    target_task_id: str | None = "T-1",
    kind: str = "note",
    state: str = "pending",
    from_principal: str = "member",
) -> dict:
    return {
        "project_id": project_id,
        "message_id": message_id or f"msg-{seq}",
        "target_task_id": target_task_id,
        "target_harness": target_harness,
        "target_owner_thread": target_owner_thread,
        "target_owner_gen": 1,
        "from_task_id": "T-0",
        "from_harness": "codex",
        "from_principal": from_principal,
        "kind": kind,
        "subject": "hello",
        "state": state,
        "seq": seq,
    }


def _watch(capsys, *, host: str, event: str, thread: str, extra: tuple[str, ...] = (), **payload) -> dict:
    raw = (
        {"hook_event_name": event, "session_id": thread}
        if host == "codex"
        else {"hookEventName": event, "conversationId": thread}
    )
    assert relay.run_coord_watch_cli(["--host", host, *extra], stdin_text=json.dumps(raw | payload)) == 0
    return json.loads(capsys.readouterr().out)


def test_wake_prompt_includes_ack_and_codex_observes_legacy_and_new(tmp_path):
    ref = MessageWakeRef("demo", "m-42", "T-1", "codex", CODEX_THREAD, 1)
    prompt = format_fixed_wake_prompt(ref)
    assert prompt == (
        "DCP coordination notice for T-1. Read the message with:\n"
        "dcp msg read --project demo --id m-42 --ack"
    )
    assert "dcp msg read --project demo --id m-42" in prompt

    rollout = (
        tmp_path
        / ".codex/sessions"
        / datetime.now().strftime("%Y/%m/%d")
        / f"rollout-{CODEX_THREAD}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    # Keep after_ts safely behind filesystem coarse mtime on Linux/tmpfs.
    now = time.time() - 2.0
    legacy_prompt = (
        "DCP coordination notice for T-1. Read the message with:\n"
        "dcp msg read --project demo --id m-legacy"
    )
    records = [
        {"timestamp": now + 1, "payload": {"type": "task_started"}},
        {"timestamp": now + 2, "payload": {"type": "user_message", "message": legacy_prompt}},
        {"timestamp": now + 3, "payload": {"type": "task_complete"}},
        {"timestamp": now + 4, "payload": {"type": "task_started"}},
        {"timestamp": now + 5, "payload": {"type": "user_message", "message": prompt}},
    ]
    rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    codex = CodexAdapter()
    assert codex.observe_turn_started(CODEX_THREAD, after_ts=now, msg_id="m-legacy")
    assert codex.observe_turn_started(CODEX_THREAD, after_ts=now, msg_id="m-42")


def test_reply_auto_ack_core_router_and_cli_compat(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "state.sqlite3"
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "member", "projects": ["demo"], "scopes": ["tasks:read", "tasks:write"], "token_env": "TOK_MEMBER"},
                {"name": "reader", "projects": ["demo"], "scopes": ["tasks:read"], "token_env": "TOK_READER"},
            ]
        },
        environ={"TOK_MEMBER": "test-access-token-member", "TOK_READER": "test-access-token-reader"},
    )
    app = ControlPlaneApp(StateDB(db_path), auth=auth)
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    app.tasks.add_task("demo", TaskSpec(task_id="sender", title="sender"))
    app.tasks.add_task("demo", TaskSpec(task_id="holder", title="holder"))
    app.tasks.claim_task("demo", "sender", owner_thread=CODEX_THREAD, harness="codex")
    app.tasks.claim_task("demo", "holder", owner_thread=AGY_THREAD, harness="antigravity")

    def http(method, path, body=None, *, token="test-access-token-member", status=None):
        resp = app.dispatch(
            method,
            "/v1/" + path.lstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            raw_body=b"" if body is None else json.dumps(body).encode("utf-8"),
        )
        if status is not None:
            assert resp.status == status, resp.body
        return resp.body

    # 1. Core/HTTP default keeps original pending (backward-compatible API).
    http(
        "POST",
        "projects/demo/messages",
        {
            "target_task_id": "holder",
            "from_task_id": "sender",
            "from_harness": "codex",
            "from_thread": CODEX_THREAD,
            "kind": "request",
            "message_id": "orig-default",
            "body": "Need confirmation",
        },
        status=201,
    )
    resp_default = http(
        "POST",
        "projects/demo/messages/orig-default/reply",
        {"from_task_id": "holder", "from_harness": "antigravity", "from_thread": AGY_THREAD, "body": "Ack separately"},
        status=201,
    )
    assert "original_acked" not in resp_default
    assert app.coordination.read_message("demo", "orig-default")["state"] == "pending"

    # 2. Invalid non-boolean ack_original is rejected with 400 and leaves original pending.
    err = http(
        "POST",
        "projects/demo/messages/orig-default/reply",
        {"from_task_id": "holder", "body": "bad flag", "ack_original": "true"},
        status=400,
    )
    assert err["error"] == "validation_error"
    assert app.coordination.read_message("demo", "orig-default")["state"] == "pending"

    # 3. Sender mismatch (original sender replying to their own outgoing message) does NOT mis-ack holder's mail.
    mismatch = http(
        "POST",
        "projects/demo/messages/orig-default/reply",
        {
            "from_task_id": "sender",
            "from_harness": "codex",
            "from_thread": CODEX_THREAD,
            "body": "Clarification",
            "ack_original": True,
        },
        status=201,
    )
    assert mismatch["original_acked"] is False
    assert app.coordination.read_message("demo", "orig-default")["state"] == "pending"

    # 4. Failed reply validation rolls back transaction and never acks original.
    http(
        "POST",
        "projects/demo/messages/orig-default/reply",
        {
            "from_task_id": "holder",
            "from_harness": "antigravity",
            "from_thread": AGY_THREAD,
            "kind": "commitment",
            "body": "missing window",
            "ack_original": True,
        },
        status=400,
    )
    assert app.coordination.read_message("demo", "orig-default")["state"] == "pending"

    # 5. Matching recipient with ack_original=True atomically acks original and audits it.
    matched = http(
        "POST",
        "projects/demo/messages/orig-default/reply",
        {
            "from_task_id": "holder",
            "from_harness": "antigravity",
            "from_thread": AGY_THREAD,
            "body": "Confirmed",
            "ack_original": True,
        },
        status=201,
    )
    assert matched["original_acked"] is True
    assert app.coordination.read_message("demo", "orig-default")["state"] == "acked"
    audit = app.db.list_audit("demo", entity_type="task_message", entity_id="orig-default", action="message.acknowledged")
    assert len(audit) == 1 and audit[0]["actor"] == "member"

    # 6. CLI `dcp msg reply` auto-acks by default and honors `--no-ack`.
    local_db = tmp_path / "cli.sqlite3"
    local_app = ControlPlaneApp(StateDB(local_db))
    local_app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    local_app.tasks.add_task("demo", TaskSpec(task_id="sender", title="sender"))
    local_app.tasks.add_task("demo", TaskSpec(task_id="holder", title="holder"))
    local_app.tasks.claim_task("demo", "sender", owner_thread=CODEX_THREAD, harness="codex")
    local_app.tasks.claim_task("demo", "holder", owner_thread=AGY_THREAD, harness="antigravity")

    def cli(*argv):
        rc = main(["--db", str(local_db), *argv, "--project", "demo"])
        out = capsys.readouterr()
        assert rc == 0, (argv, out)
        return json.loads(out.out)

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_THREAD)
    local_app.coordination.send_message(
        "demo", target_task_id="holder", from_task_id="sender", from_harness="codex", from_thread=CODEX_THREAD,
        kind="request", message_id="cli-auto", body="auto ack me",
    )
    cli_reply = cli("msg", "reply", "--id", "cli-auto", "--from-task", "holder", "--body", "done")
    assert "original_acked" not in cli_reply
    assert local_app.coordination.read_message("demo", "cli-auto")["state"] == "acked"

    local_app.coordination.send_message(
        "demo", target_task_id="holder", from_task_id="sender", from_harness="codex", from_thread=CODEX_THREAD,
        kind="request", message_id="cli-no-ack", body="keep unread",
    )
    cli("msg", "reply", "--id", "cli-no-ack", "--from-task", "holder", "--no-ack", "--body", "later")
    assert local_app.coordination.read_message("demo", "cli-no-ack")["state"] == "pending"

    # 7. Legacy Core fallback: when server reply omits `original_acked`, CLI falls back to POST /ack best-effort.
    from dcp.cli.coord_cli import _messages
    import argparse

    calls = []

    class LegacyServerClient:
        def request(self, method, path, payload=None):
            calls.append((method, path, payload))
            if path.endswith("/reply"):
                return {
                    "message": {
                        "message_id": "legacy-reply",
                        "project_id": "demo",
                        "target_task_id": "sender",
                        "kind": "reply",
                        "state": "pending",
                        "body": "ok",
                        "read_cmd": "dcp msg read --project demo --id legacy-reply",
                    }
                }
            assert path.endswith("/ack")
            return {"message": {"message_id": "legacy-orig", "state": "acked"}}

    args = argparse.Namespace(
        action="reply",
        id="legacy-orig",
        no_ack=False,
        body="ok",
        body_file=None,
        kind="reply",
        claim_token=None,
        strict_sender=False,
        from_model=None,
        to_model=None,
        to_host=None,
        from_task="holder",
        harness="antigravity",
        ttl=3600,
        message_id=None,
        scope=None,
        not_before=None,
        not_after=None,
        timezone=None,
        verify_cmd=None,
        raw=False,
        project="demo",
        db=None,
        config=None,
        core_url=None,
        token_env=None,
    )
    _messages(args, LegacyServerClient(), "/v1/projects/demo/messages", default_harness_registry())
    assert [c[1] for c in calls] == [
        "/v1/projects/demo/messages/legacy-orig/reply",
        "/v1/projects/demo/messages/legacy-orig/ack",
    ]
    assert calls[0][2]["ack_original"] is True


@pytest.mark.parametrize("host,pre_event", [("antigravity", "PreInvocation"), ("codex", "PreToolUse")])
def test_stop_hook_suppresses_seen_ordinary_notes_only(monkeypatch, capsys, host, pre_event):
    thread = AGY_THREAD if host == "antigravity" else CODEX_THREAD

    # 1. Ordinary note already shown in Pre does NOT force an extra Stop turn.
    note = _inbox_row(seq=1, message_id="n-seen", target_harness=host, target_owner_thread=thread, kind="note")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [note]))
    pre_out = _watch(capsys, host=host, event=pre_event, thread=thread)
    assert "n-seen" in json.dumps(pre_out)
    assert _watch(capsys, host=host, event="Stop", thread=thread) == {}

    # 2. Ordinary note that arrived AFTER the last Pre (never seen in Pre/Relay) still surfaces on Stop.
    late_note = _inbox_row(seq=2, message_id="n-late", target_harness=host, target_owner_thread=thread, kind="note")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [note, late_note]))
    stop_out = _watch(capsys, host=host, event="Stop", thread=thread)
    assert "n-late" in json.dumps(stop_out) and "n-seen" not in json.dumps(stop_out)
    assert _watch(capsys, host=host, event="Stop", thread=thread) == {}

    # 3. Ordinary note already delivered by Relay is skipped by both Pre and Stop.
    relay_note = _inbox_row(seq=3, message_id="n-relay", target_harness=host, target_owner_thread=thread, kind="note")
    coord_state.record_relay_delivery("demo", host, thread, "n-relay")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [relay_note]))
    assert _watch(capsys, host=host, event=pre_event, thread=thread) == {}
    assert _watch(capsys, host=host, event="Stop", thread=thread) == {}

    # 4. System notes (dcp:merge_recovery / dcp:dependency) and action kinds (request) still surface on Stop if unacked.
    sys_note = _inbox_row(
        seq=4, message_id="n-sys", target_harness=host, target_owner_thread=thread,
        kind="note", from_principal="dcp:merge_recovery",
    )
    req = _inbox_row(seq=5, message_id="r-1", target_harness=host, target_owner_thread=thread, kind="request")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [sys_note, req]))
    assert "n-sys" in json.dumps(_watch(capsys, host=host, event=pre_event, thread=thread))
    assert "r-1" in json.dumps(_watch(capsys, host=host, event=pre_event, thread=thread))
    stop_sys = _watch(capsys, host=host, event="Stop", thread=thread)
    assert "n-sys" in json.dumps(stop_sys)
    if host == "antigravity":
        stop_req = _watch(capsys, host=host, event="Stop", thread=thread)
        assert "r-1" in json.dumps(stop_req)
    else:
        assert "r-1" in json.dumps(stop_sys)


def test_antigravity_and_codex_relay_hook_dedup_and_unconfirmed_rollback(tmp_path, monkeypatch, capsys):
    # Setup Antigravity fake agentapi and local brain dir.
    agy_bin = _make_executable(tmp_path / "bin/agentapi", 'echo "$@" >> "$HOME/agy.log"')
    monkeypatch.setenv("DCP_AGENTAPI_BIN", agy_bin)
    brain = tmp_path / ".gemini/antigravity/brain" / AGY_THREAD
    (brain / ".system_generated/logs").mkdir(parents=True)

    agy = AntigravityAdapter()

    # A. Hook before Relay: PreInvocation emits m-hook -> Relay returns hook_only with zero agentapi calls.
    row_hook = _inbox_row(seq=1, message_id="m-hook", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [row_hook]))
    assert "m-hook" in json.dumps(_watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD))
    ref_hook = MessageWakeRef("demo", "m-hook", "T-1", "antigravity", AGY_THREAD, 1)
    res_hook = agy.deliver_wake(AGY_THREAD, ref_hook)
    assert res_hook.outcome == "hook_only"
    assert not (tmp_path / "agy.log").exists()

    # B. Relay before Hook (out-of-order seq=3 delivered by Relay while seq=2 is pending):
    #    PreInvocation skips seq=3 (no double-inject) AND still delivers seq=2 (pre watermark NOT advanced by relay).
    ref_relay = MessageWakeRef("demo", "m-relay-3", "T-1", "antigravity", AGY_THREAD, 1)
    assert agy.deliver_wake(AGY_THREAD, ref_relay).outcome == "wake_enqueued"
    assert (tmp_path / "agy.log").read_text().count("m-relay-3") == 1

    row_2 = _inbox_row(seq=2, message_id="m-pre-2", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request")
    row_3 = _inbox_row(seq=3, message_id="m-relay-3", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request", state="delivered")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [row_2, row_3]))
    first_pre = _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD)
    assert "m-pre-2" in json.dumps(first_pre)
    # Next PreInvocation must NOT re-emit m-relay-3.
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD) == {}

    # C. Unconfirmed Relay wake rolls back `relay` marker and sets dirty so PreInvocation falls back cleanly.
    app = ControlPlaneApp(StateDB(tmp_path / "rollback.sqlite3"))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="task"))
    app.tasks.claim_task("demo", "T-1", owner_thread=AGY_THREAD, harness="antigravity")
    app.coordination.send_message("demo", target_task_id="T-1", kind="note", message_id="m-unconf", body="hello")

    class OriginLocalClient(_LocalAppClient):
        base_url = "https://core.rollback.test"

    runner = relay.CoordRelayRunner(OriginLocalClient(app), observe_wait_seconds=0)
    run_res = runner.run_once()
    assert run_res["results"][0]["outcome"] == "start_unconfirmed"
    # Because start_unconfirmed rolled back the tentative relay marker AND marked dirty,
    # PreInvocation catches m-unconf immediately instead of dropping it.
    dirty_ver, dirty_projs = coord_state.read_session_dirty("https://core.rollback.test", "antigravity", AGY_THREAD)
    assert dirty_ver >= 1 and dirty_projs == ("demo",)
    row_unconf = _inbox_row(seq=4, message_id="m-unconf", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="note")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [row_unconf]))
    fallback = _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD)
    assert "m-unconf" in json.dumps(fallback)

    # D. Codex idle queue wake records `relay` so PreToolUse does not double-inject after queue delivery.
    codex_bin = _make_executable(
        tmp_path / "bin/codex",
        'echo "Queued message q-9 for thread $3."',
    )
    monkeypatch.setenv("DCP_CODEX_BIN", codex_bin)
    codex = CodexAdapter()
    ref_codex = MessageWakeRef("demo", "m-codex-q", "T-1", "codex", CODEX_THREAD, 1)
    assert codex.deliver_wake(CODEX_THREAD, ref_codex).outcome == "wake_enqueued"
    row_codex = _inbox_row(seq=1, message_id="m-codex-q", target_harness="codex", target_owner_thread=CODEX_THREAD, kind="note")
    monkeypatch.setattr(relay, "_fetch_inbox", lambda *a: ("demo", [row_codex]))
    assert _watch(capsys, host="codex", event="PreToolUse", thread=CODEX_THREAD) == {}
    assert _watch(capsys, host="codex", event="Stop", thread=CODEX_THREAD) == {}


def test_sidecar_heartbeat_dirty_shortcut_and_cross_feature_invariants(tmp_path, monkeypatch, capsys):
    origin = "https://core.shortcut.test"
    other_origin = "https://core.other.test"
    config = tmp_path / "client.toml"
    config.write_text(f'core_url = "{origin}"\ntoken_env = "TEST_DCP_TOKEN"\n', encoding="utf-8")
    monkeypatch.setenv("DCP_CONFIG", str(config))
    monkeypatch.setenv("TEST_DCP_TOKEN", "secret")
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".dcp.toml").write_text('project = "demo"\n', encoding="utf-8")

    # Local app behind a fake HTTP client with base_url so CoordRelayRunner writes origin-scoped relay state.
    app = ControlPlaneApp(StateDB(tmp_path / "sidecar.sqlite3"))
    for pid in ("demo", "other"):
        app.projects.register(ProjectSpec.from_dict({"project_id": pid}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="agy task"))
    app.tasks.claim_task("demo", "T-1", owner_thread=AGY_THREAD, harness="antigravity")
    (tmp_path / ".gemini/antigravity/brain" / AGY_THREAD).mkdir(parents=True)

    # Codex active turn setup (locked + inProgress + trusted hooks) to verify 1h codex_coord hints do NOT break shortcut.
    codex_home = tmp_path / ".codex"
    (codex_home / "thread-writer-locks").mkdir(parents=True)
    codex_hooks = codex_home / "hooks.json"
    handler = {"type": "command", "command": "dcp hook coord-watch --host codex"}
    codex_hooks.write_text(json.dumps({"hooks": {k: [{"hooks": [handler]}] for k in ("PreToolUse", "Stop")}}))
    (codex_home / "config.toml").write_text(
        "".join(
            f'[hooks.state."{codex_hooks}:{ev}:0:0"]\ntrusted_hash = "ok"\n'
            for ev in ("pre_tool_use", "stop")
        )
    )
    rollout = codex_home / "sessions" / datetime.now().strftime("%Y/%m/%d") / f"rollout-{CODEX_THREAD}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(json.dumps({"timestamp": time.time(), "payload": {"type": "task_started"}}) + "\n")
    app.tasks.add_task("demo", TaskSpec(task_id="T-2", title="codex task"))
    app.tasks.claim_task("demo", "T-2", owner_thread=CODEX_THREAD, harness="codex")

    class FakeHttpClient(_LocalAppClient):
        base_url = origin

    http_hits: list[tuple[str, str]] = []
    mailboxes: dict[tuple[str, str, str], list[dict]] = {}
    on_http_read = None

    def fake_urlopen(req, timeout):
        url = urlsplit(req.full_url)
        query = parse_qs(url.query)
        host_q = query["harness"][0]
        thread_q = query["owner_thread"][0]
        proj_q = url.path.split("/")[3]
        http_hits.append((proj_q, host_q))
        if on_http_read is not None:
            on_http_read(proj_q, host_q, thread_q)
        return io.BytesIO(json.dumps({"messages": list(mailboxes.get((proj_q, host_q, thread_q), []))}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    runner = relay.CoordRelayRunner(FakeHttpClient(app), observe_wait_seconds=0)

    # 1. run_once MUST NOT write a heartbeat -> PreInvocation still hits HTTP.
    runner.run_once()
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)) == {}
    assert len(http_hits) == 1

    # 2. run_loop writes origin-scoped heartbeat -> PreInvocation shortcuts with ZERO HTTP calls.
    runner.run_loop(poll_seconds=0.0, max_iterations=1)
    http_hits.clear()
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)) == {}
    assert http_hits == []

    # 3. Escape hatch env var disables shortcut.
    monkeypatch.setenv("DCP_COORD_HOOK_NO_SHORTCUT", "1")
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)) == {}
    assert len(http_hits) == 1
    monkeypatch.delenv("DCP_COORD_HOOK_NO_SHORTCUT")

    # 4. Different Core origin is isolated and does NOT shortcut.
    http_hits.clear()
    assert _watch(
        capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD,
        extra=("--core-url", other_origin), cwd=str(repo_dir),
    ) == {}
    assert len(http_hits) == 1

    # 5. Stop hook NEVER shortcuts, catching mail that arrived between relay ticks.
    http_hits.clear()
    mailboxes[("demo", "antigravity", AGY_THREAD)] = [
        _inbox_row(seq=1, message_id="m-gap", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="note")
    ]
    stop_out = _watch(capsys, host="antigravity", event="Stop", thread=AGY_THREAD, cwd=str(repo_dir))
    assert "m-gap" in json.dumps(stop_out) and len(http_hits) == 1
    mailboxes[("demo", "antigravity", AGY_THREAD)] = []

    # 6. Burst messages + concurrent dirty version CAS:
    #    - 2 messages -> 1st Pre emits m1 and KEEPS dirty because m2 remains unseen;
    #    - 2nd Pre emits m2 while Relay concurrently bumps version for m3 -> clear rejected;
    #    - 3rd Pre emits m3 -> no remaining unseen pre notices -> dirty cleared;
    #    - 4th Pre returns to ZERO HTTP shortcut!
    v1 = coord_state.mark_session_dirty(origin, "antigravity", AGY_THREAD, "demo")
    assert v1 == 1
    m1 = _inbox_row(seq=10, message_id="b-1", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request")
    m2 = _inbox_row(seq=11, message_id="b-2", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request")
    m3 = _inbox_row(seq=12, message_id="b-3", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="request")
    mailboxes[("demo", "antigravity", AGY_THREAD)] = [m1, m2]

    http_hits.clear()
    assert "b-1" in json.dumps(_watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)))
    assert len(http_hits) == 1
    assert coord_state.read_session_dirty(origin, "antigravity", AGY_THREAD)[0] == 1  # kept because b-2 still unseen

    bumped = []

    def bump_during_second_fetch(proj_q, host_q, thread_q):
        if not bumped:
            bumped.append(True)
            coord_state.mark_session_dirty(origin, "antigravity", AGY_THREAD, "demo")

    on_http_read = bump_during_second_fetch
    assert "b-2" in json.dumps(_watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)))
    on_http_read = None
    assert coord_state.read_session_dirty(origin, "antigravity", AGY_THREAD)[0] == 2  # CAS prevented premature clear

    mailboxes[("demo", "antigravity", AGY_THREAD)] = [m1, m2, m3]
    assert "b-3" in json.dumps(_watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)))
    assert coord_state.read_session_dirty(origin, "antigravity", AGY_THREAD)[0] == 0  # drained -> cleared

    http_hits.clear()
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(repo_dir)) == {}
    assert http_hits == []

    # 7. Cross-project dirty hint lets an Antigravity session outside any repo find its mail.
    outside = tmp_path / "outside"
    outside.mkdir()
    coord_state.mark_session_dirty(origin, "antigravity", AGY_THREAD, "other")
    mailboxes[("other", "antigravity", AGY_THREAD)] = [
        _inbox_row(seq=1, message_id="m-cross", project_id="other", target_harness="antigravity", target_owner_thread=AGY_THREAD, kind="note")
    ]
    http_hits.clear()
    cross_out = _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(outside))
    assert "m-cross" in json.dumps(cross_out) and http_hits == [("other", "antigravity")]
    # Dirty cleared after draining -> next PreInvocation outside repo shortcuts with 0 HTTP.
    http_hits.clear()
    assert _watch(capsys, host="antigravity", event="PreInvocation", thread=AGY_THREAD, cwd=str(outside)) == {}
    assert http_hits == []

    # 8. Codex active turn via run_loop: hook_only sets dirty + 1h codex_coord hint; after draining, shortcut resumes!
    with (codex_home / "thread-writer-locks" / f"{CODEX_THREAD}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        app.coordination.send_message("demo", target_task_id="T-2", kind="note", message_id="c-live", body="ping codex")
        runner.run_loop(poll_seconds=0.0, max_iterations=1)
        assert codex_coord.hinted_projects(CODEX_THREAD) == ("demo",)
        assert coord_state.read_session_dirty(origin, "codex", CODEX_THREAD)[0] >= 1

        mailboxes[("demo", "codex", CODEX_THREAD)] = [
            _inbox_row(seq=1, message_id="c-live", target_harness="codex", target_owner_thread=CODEX_THREAD, kind="note")
        ]
        http_hits.clear()
        codex_out = _watch(capsys, host="codex", event="PreToolUse", thread=CODEX_THREAD, cwd=str(repo_dir))
        assert "c-live" in json.dumps(codex_out) and len(http_hits) == 1
        assert coord_state.read_session_dirty(origin, "codex", CODEX_THREAD)[0] == 0

        # Even though codex_coord still retains its 1-hour project hint, next PreToolUse shortcuts with 0 HTTP!
        assert codex_coord.hinted_projects(CODEX_THREAD) == ("demo",)
        http_hits.clear()
        assert _watch(capsys, host="codex", event="PreToolUse", thread=CODEX_THREAD, cwd=str(repo_dir)) == {}
        assert http_hits == []

        # And Stop suppresses already-seen ordinary note `c-live` (no extra forced turn!).
        assert _watch(capsys, host="codex", event="Stop", thread=CODEX_THREAD, cwd=str(repo_dir)) == {}

    # 9. Stale heartbeat or mismatched harness_filter/project_ids safely falls back to direct HTTP.
    future = time.time() + 120.0
    assert coord_state.inspect_hook_shortcut(origin, "antigravity", AGY_THREAD, "demo", now=future)[0] is False
    scoped_origin = "https://core.scoped.test"
    coord_state.touch_relay_heartbeat(
        scoped_origin, relay_id="r-codex-only", poll_seconds=3.0, harness_filter="codex", project_ids=["other"],
    )
    assert coord_state.inspect_hook_shortcut(scoped_origin, "antigravity", AGY_THREAD, "other")[0] is False
    assert coord_state.inspect_hook_shortcut(scoped_origin, "codex", CODEX_THREAD, "demo")[0] is False
    assert coord_state.inspect_hook_shortcut(scoped_origin, "codex", CODEX_THREAD, "other")[0] is True
