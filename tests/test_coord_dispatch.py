"""Offline dispatch integration through the production CLI, router, registry and CAS."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.coord_dispatch import CoordDispatchWorker
from dcp.cli.main import main
from dcp.core import Authenticator, ProjectSpec, StateDB, ValidationError
from dcp.core.dispatch_queue import DispatchQueueStore, EXCERPT_CHARS, RETENTION_SECONDS
from dcp.core.errors import NotFoundError, StaleClaimError
from dcp.harnesses import HarnessRegistry
from dcp.server import ControlPlaneApp, CoreHttpClient


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_HARNESS", "generic")
    monkeypatch.setenv("DCP_THREAD_ID", "sender")
    monkeypatch.delenv("DCP_HARNESSES_FILE", raising=False)
    service = ControlPlaneApp(StateDB(tmp_path / "queue.db"))
    for pid in ("one", "two"):
        service.projects.register(ProjectSpec.from_dict({"project_id": pid}))
    return service


@pytest.fixture
def remote_calls(app, monkeypatch):
    client = _LocalAppClient(app)
    calls = []

    def request(self, method, path, payload=None, **kwargs):
        calls.append(path)
        return client.request(method, path, payload)

    monkeypatch.setattr(CoreHttpClient, "request", request)
    return calls


@pytest.fixture
def cli(app, capsys):
    def run(*args, code=0, remote=False):
        target = ["--core-url", "http://example.test"] if remote else ["--db", str(app.db.path)]
        status = main([*target, "coord", *args, "--project", "one"])
        out, err = capsys.readouterr()
        assert status == code, (out, err)
        return json.loads(out or err)
    return run


def enqueue(app, workdir, **options):
    params = dict(workdir=str(workdir), target_harness="codex", prompt="review")
    return app.dispatch_queue.enqueue_dispatch("one", **{**params, **options})


def claim(store, **options):
    params = dict(host_id="host", worker_id="worker", harnesses=["codex"], limit=4)
    return store.claim_dispatches(["one"], **{**params, **options})


def worker(app, root, **options):
    return CoordDispatchWorker(_LocalAppClient(app), "one", allowed_roots=[root], **options)


@pytest.mark.parametrize("remote", [False, True])
def test_cli_fanout_wait_and_idempotency(app, cli, tmp_path, monkeypatch, remote, remote_calls):
    registry = HarnessRegistry()
    both_running = threading.Barrier(2, timeout=5)
    seen = []

    def run(**opts):
        seen.append(opts)
        both_running.wait()
        return dict(ok=True, raw_output=opts["prompt"] * 3000, session_id="session", elapsed_s=1.25, returncode=0)

    for name in ("codex", "claude-code"):
        monkeypatch.setattr(registry.resolve(name).headless_run, "run", run)
    host = worker(app, tmp_path, registry=registry, host_id="local", max_concurrent=2)
    common = ["dispatch", "--workdir", str(tmp_path), "--to-host", "local", "--from-task", "T-1"]
    first = [*common, "--to-harness", "codex", "--id", "a", "--prompt", "first"]
    assert cli(*first, remote=remote)["dispatch"]["state"] == "queued"
    assert cli(*first, remote=remote)["dispatch"]["idempotent_replay"]
    assert not claim(app.dispatch_queue, host_id="other")
    assert not claim(app.dispatch_queue, host_id="local", harnesses=["generic"])
    source = tmp_path / "prompt.txt"
    source.write_text("second\n")

    def consume():
        deadline = time.monotonic() + 5
        while len(app.dispatch_queue.list_dispatches("one")) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return host.run_once()

    with ThreadPoolExecutor(1) as pool:
        batch = pool.submit(consume)
        waited = cli(*common, "--to-harness", "claude", "--to-model", "m", "--id", "b", "--timeout", "42",
                     "--prompt-file", str(source), "--wait", "8", remote=remote)
        assert batch.result()["claimed"] == 2
    assert waited["wait_status"] == "matched"
    second = waited["dispatch"]
    assert second["output"] == "second\n" * 3000
    assert second["target_harness"] == "claude-code" and second["from_task_id"] == "T-1"
    assert (second["exit_code"], second["elapsed_s"], second["session_id"]) == (0, 1.25, "session")
    assert any(r["model"] == "m" and r["timeout_sec"] == 42 for r in seen)
    assert len(seen) == 2 and all(r["workdir"] == tmp_path.resolve() for r in seen)
    assert cli(*first, "--wait", remote=remote)["dispatch"]["output"] == "first" * 3000
    assert cli("dispatch-status", "--id", "b", remote=remote)["dispatch"] == second
    assert bool(remote_calls) == remote
    assert host.run_once()["claimed"] == 0


@pytest.mark.parametrize("remote", [False, True])
def test_worker_cli_uses_local_settings(app, cli, tmp_path, monkeypatch, remote, remote_calls):
    config = tmp_path / "harnesses.toml"
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    cmd = [sys.executable, "-c", "import sys; print(sys.stdin.read(), sys.argv[1])", "{model}"]
    config.write_text('[harnesses.offline]\nmax_permission="readonly"\nreadonly_cmd=' + json.dumps(cmd))
    for did in ("denied", "allowed"):
        enqueue(app, tmp_path, dispatch_id=did, target_harness="offline", target_model="test-model",
                requested_permission="workspace_dev", clamp_permission=did == "allowed")
    args = ["dispatch-worker", "--allowed-root", str(tmp_path), "--harness", "offline", "--max-concurrent", "2"]
    assert cli(*args, "--once", remote=remote)["claimed"] == 2
    assert bool(remote_calls) == remote
    assert app.dispatch_queue.get_dispatch("one", "denied")["error"].startswith("permission_exceeded:")
    item = app.dispatch_queue.get_dispatch("one", "allowed")
    assert item["effective_permission"] == "readonly" and item["output"].strip() == "review test-model"
    assert cli(*args, "--max-iterations", "2", "--poll-seconds", "0.01", remote=remote) == {
        "claimed": 0, "iterations": 2}


def test_wait_timeout_does_not_cancel(app, cli, tmp_path):
    result = cli("dispatch", "--to-harness", "codex", "--workdir", str(tmp_path), "--prompt", "x",
                 "--id", "pending", "--wait", "0", code=5)
    assert result["code"] == "wait_timeout" and "dispatch-status" in result["next_action"]
    assert claim(app.dispatch_queue)[0]["dispatch_id"] == "pending"


def test_worker_requires_real_roots(app, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["coord", "dispatch-worker", "--project", "one", "--once"])
    assert exc.value.code == 2 and "--allowed-root" in capsys.readouterr().err
    for roots in ([], [""], [tmp_path, tmp_path / "missing"], [app.db.path]):
        with pytest.raises(ValidationError, match="allowed-root"):
            CoordDispatchWorker(_LocalAppClient(app), "one", allowed_roots=roots)


def test_rejects_workdir_escapes_without_launch(app, tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    (root / "file").touch()
    paths = [tmp_path, tmp_path / "work-other", root / ".." / "work", root / "missing", root / "file",
             root / "escape", Path("work"), root / "escape" / "work-other"]
    (tmp_path / "work-other").mkdir()
    for i, path in enumerate(paths):
        enqueue(app, path, dispatch_id=str(i))
    launch = Mock(side_effect=AssertionError("unexpected process"))
    monkeypatch.setattr(subprocess, "Popen", launch)
    summary = worker(app, root, max_concurrent=10).run_once()
    assert summary["claimed"] == len(paths)
    assert all(item["state"] == "failed" and item["error"] == "workdir_outside_allowed_roots"
               for item in summary["results"])
    launch.assert_not_called()


def test_ceiling_clamp_and_canonical_workdir(app, tmp_path, monkeypatch):
    registry = HarnessRegistry()
    runner = registry.resolve("codex").headless_run
    run = Mock(return_value={"ok": True, "output": "done"})
    monkeypatch.setattr(runner, "run", run)
    inside = tmp_path / "inner"
    inside.mkdir()
    link = tmp_path / "link"
    link.symlink_to(inside)
    host = worker(app, tmp_path, registry=registry)
    enqueue(app, link, requested_permission="workspace_full")
    denied, = host.run_once()["results"]
    run.assert_not_called()
    assert denied["state"] == "failed" and denied["error"].startswith("permission_exceeded:")
    enqueue(app, link, requested_permission="workspace_full", clamp_permission=True)
    allowed, = host.run_once()["results"]
    assert allowed["state"] == "succeeded" and allowed["effective_permission"] == "workspace_dev"
    assert run.call_args.kwargs["permission"] == "workspace_dev"
    assert run.call_args.kwargs["clamp_permission"] is True
    assert run.call_args.kwargs["workdir"] == inside.resolve()
    assert enqueue(app, tmp_path, requested_permission="workspace_write")["requested_permission"] == "workspace_dev"


@pytest.mark.parametrize("response,expected", [
    ({"ok": False, "error": "timeout after 1s"}, "uncertain"),
    ({"ok": False, "uncertain": True, "error": "connection lost"}, "uncertain"),
    ({"ok": False, "returncode": 3, "error": "exit 3"}, "failed"),
    (subprocess.TimeoutExpired(["agent"], 1), "uncertain"),
])
def test_runner_outcomes(app, tmp_path, monkeypatch, response, expected):
    registry = HarnessRegistry()
    runner = registry.resolve("codex").headless_run
    run = Mock(side_effect=[response])
    monkeypatch.setattr(runner, "run", run)
    enqueue(app, tmp_path)
    host = worker(app, tmp_path, registry=registry)
    assert host.run_once()["results"][0]["state"] == expected
    assert not host.run_once()["claimed"]
    run.assert_called_once()


def test_acp_ceiling_and_legacy_command_mode(app, tmp_path, monkeypatch):
    from dcp.harnesses.acp import ACPHeadlessRunner

    config = tmp_path / "harnesses.toml"
    config.write_text('[harnesses.peer]\nacp_cmd=["offline", "{mode}"]\nmax_permission="readonly"')
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    modes = []

    def launch(self, client, *args, **kwargs):
        modes.append(client.mode)
        client.session = "acp-session"
        client.chunks.append("answer")
        return {"stopReason": "end_turn"}

    monkeypatch.setattr(ACPHeadlessRunner, "_launch", launch)
    for clamp in (False, True):
        enqueue(app, tmp_path, target_harness="peer", requested_permission="workspace_full", clamp_permission=clamp)
    denied, allowed = worker(app, tmp_path).run_once()["results"]
    assert denied["state"] == "failed" and allowed["effective_permission"] == "readonly"
    assert modes == ["readonly"]
    result = app.dispatch_queue.get_dispatch("one", allowed["dispatch_id"])
    assert result["session_id"] == "acp-session" and result["output"] == "answer"


def test_atomic_claim_expired_lease_and_token_fence(app, tmp_path):
    store = app.dispatch_queue
    enqueue(app, tmp_path, now=1, dispatch_id="job")
    with ThreadPoolExecutor(2) as pool:
        batches = list(pool.map(lambda s: claim(s, now=2, lease_seconds=10),
                                [store, DispatchQueueStore(StateDB(app.db.path))]))
    assert sorted(map(len, batches)) == [0, 1]
    job, = batches[0] + batches[1]
    assert job["prompt"] == "review" and job["lease_until"] == 12
    assert "claim_token" not in store.get_dispatch("one", "job", now=3)
    with pytest.raises(StaleClaimError):
        store.complete_dispatch("one", "job", claim_token="wrong", state="succeeded", output="spoof", now=3)
    assert store.get_dispatch("one", "job", now=4)["state"] == "running"
    assert not claim(store, now=12)
    lost = store.get_dispatch("one", "job", now=12)
    assert lost["state"] == "uncertain" and "lease_expired" in lost["error"]
    with pytest.raises(StaleClaimError):
        store.complete_dispatch("one", "job", claim_token=job["claim_token"], state="succeeded", now=13)
    assert not claim(store, now=14)


def test_late_completion_expires_even_without_new_claim(app, tmp_path):
    store = app.dispatch_queue
    enqueue(app, tmp_path, now=1, dispatch_id="job")
    item, = claim(store, now=2, lease_seconds=1)
    with pytest.raises(StaleClaimError):
        store.complete_dispatch("one", "job", claim_token=item["claim_token"], state="failed", now=3)
    assert store.list_dispatches("one", now=4, state="uncertain")[0]["dispatch_id"] == "job"


def test_cold_payload_pins_and_retention(app, tmp_path, monkeypatch):
    db = app.db
    store = app.dispatch_queue
    original = type(db.cas).put_bytes
    staged = []

    def check_stage(self, data, **kwargs):
        assert not db._write_lock.locked()
        staged.append(data)
        return original(self, data, **kwargs)

    monkeypatch.setattr(type(db.cas), "put_bytes", check_stage)
    prompt, output = "ask\n" * 20000, "reply\n" * 20000
    enqueue(app, tmp_path, now=1, dispatch_id="cold", prompt=prompt)
    job, = claim(store, now=2)
    assert job["prompt"] == prompt
    item = store.complete_dispatch("one", "cold", claim_token=job["claim_token"], state="succeeded",
                                   output=output, now=3)
    assert staged == [prompt.encode(), output.encode()]
    assert len(item["prompt_excerpt"]) == len(item["output"]) == EXCERPT_CHARS
    assert store.get_dispatch("one", "cold", include_output=True, now=5)["output"] == output
    digests = {item["prompt_cas_sha256"], item["output_cas_sha256"]}
    assert digests <= db.active_cas_digests()
    enqueue(app, tmp_path, dispatch_id="keep", now=item["expires_at"] - 1)
    assert db.prune_terminal(now=item["expires_at"], sweep_cas=False)["pruned_subagent_dispatches"] == 1
    assert not digests.intersection(db.active_cas_digests())
    with pytest.raises(NotFoundError):
        store.get_dispatch("one", "cold")
    assert store.get_dispatch("one", "keep", now=item["expires_at"])["state"] == "queued"


def test_stale_queue_is_cancelled(app, tmp_path):
    enqueue(app, tmp_path, now=1, dispatch_id="old")
    assert not claim(app.dispatch_queue, now=1 + RETENTION_SECONDS)
    assert app.dispatch_queue.get_dispatch("one", "old")["state"] == "cancelled"


def test_http_scopes_replay_and_fencing(app, tmp_path):
    roles = {"reader": ["tasks:read"], "writer": ["tasks:write"], "relay": ["notify:relay"]}
    app.auth = Authenticator.from_dict({"principals": [
        dict(name=role, projects=["one"], scopes=scopes, token_env=role.upper()) for role, scopes in roles.items()
    ]}, environ={role.upper(): f"test-dispatch-token-{role}" for role in roles})

    def call(role, method, path, payload=None, status=200, query=None):
        response = app.dispatch(method, "/v1/" + path, raw_body=json.dumps(payload or {}).encode(), query=query,
                                headers={"Authorization": f"Bearer test-dispatch-token-{role}"})
        assert response.status == status, response.body
        return response.body

    one, two = "projects/one/dispatches", "projects/two/dispatches"
    body = dict(idempotency_key="same", target_harness="codex", from_task_id="T", workdir=str(tmp_path), prompt="a")
    other = app.dispatch_queue.enqueue_dispatch("two", **body)
    assert other["dispatch_id"] == "same"
    call("writer", "POST", two, body, 403)
    call("reader", "GET", two, status=403)
    call("reader", "GET", two + "/same", status=403)
    call("relay", "POST", two + "/same/complete", {}, 403)
    call("reader", "POST", one, body, 403)
    call("writer", "GET", one, status=403)
    call("writer", "POST", one, body, 201)
    assert call("writer", "POST", one, body)["dispatch"]["idempotent_replay"]
    call("writer", "POST", one, dict(body, prompt="other"), 409)
    route = "coordination/dispatches/claim"
    opts = dict(host_id="host", harnesses=["codex"], worker_id="worker", limit=2)
    call("reader", "POST", route, opts, 403)
    for projects in (["two"], ["one", "two"]):
        call("relay", "POST", route, dict(opts, project_ids=projects), 403)
    job, = call("relay", "POST", route, opts)["dispatches"]
    assert job["project_id"] == "one" and job["prompt"] == "a"
    assert app.dispatch_queue.get_dispatch("two", "same")["state"] == "queued"
    query = dict(state="running", from_task_id="T", limit="1")
    visible, = call("reader", "GET", one, query=query)["dispatches"]
    assert "claim_token" not in visible and "prompt" not in visible
    assert not call("reader", "GET", one, query=dict(query, from_task_id="other"))["dispatches"]
    complete = one + "/same/complete"
    result = dict(claim_token=job["claim_token"], state="succeeded", ok=True, output="text" * 5000,
                  permission_decisions=[{"outcome": "allowed"}], effective_permission="readonly")
    call("reader", "POST", complete, result, 403)
    call("relay", "POST", complete, dict(result, claim_token="other"), 409)
    call("relay", "POST", complete, result)
    call("relay", "POST", complete, result, 409)
    assert "output" not in call("writer", "POST", one, body)["dispatch"]
    record = call("reader", "GET", one + "/same", query={"include_output": "true"})["dispatch"]
    assert record["output"] == result["output"] and record["permission_decisions"] == result["permission_decisions"]
    assert len(call("reader", "GET", one + "/same")["dispatch"]["output"]) == EXCERPT_CHARS


def test_polling_fills_idle_slots_while_another_turn_runs(app, tmp_path, monkeypatch):
    registry = HarnessRegistry()
    barrier = threading.Barrier(2, timeout=4)
    first_started = threading.Event()

    def run(**opts):
        first_started.set()
        barrier.wait()
        return {"ok": True, "output": opts["prompt"]}

    monkeypatch.setattr(registry.resolve("codex").headless_run, "run", run)
    host = worker(app, tmp_path, registry=registry, max_concurrent=2)
    enqueue(app, tmp_path, prompt="first")
    original = host._claim
    limits = []

    def next_batch(limit):
        limits.append(limit)
        if len(limits) == 2:
            assert first_started.wait(2)
            enqueue(app, tmp_path, prompt="second")
        return original(limit)

    monkeypatch.setattr(host, "_claim", next_batch)
    assert host.run_loop(0.01, max_iterations=2) == {"iterations": 2, "claimed": 2}
    assert limits == [2, 1]
    assert {d["output"] for d in app.dispatch_queue.list_dispatches("one", state="succeeded")} == {"first", "second"}


def test_lost_settlement_receipt_never_replays(app, tmp_path, monkeypatch):
    registry = HarnessRegistry()
    run = Mock(return_value={"ok": True})
    monkeypatch.setattr(registry.resolve("codex").headless_run, "run", run)
    host = worker(app, tmp_path, registry=registry)
    request = host.client.request

    def drop_receipt(method, path, payload):
        result = request(method, path, payload)
        if path.endswith("/complete"):
            raise TimeoutError
        return result

    monkeypatch.setattr(host.client, "request", drop_receipt)
    enqueue(app, tmp_path, dispatch_id="lost")
    assert host.run_once()["results"][0]["state"] == "uncertain"
    assert app.dispatch_queue.get_dispatch("one", "lost")["state"] == "succeeded"
    assert not host.run_once()["claimed"]
    run.assert_called_once()


@pytest.mark.parametrize("bad", [
    {"requested_permission": "admin"}, {"clamp_permission": "true"}, {"timeout_sec": 0},
    {"target_model": "--unsafe-option"}, {"dispatch_id": "../id"}, {"prompt": "   "},
])
def test_bad_requests_never_enter_queue(app, tmp_path, bad):
    with pytest.raises(ValidationError):
        enqueue(app, tmp_path, **bad)
    assert not app.dispatch_queue.list_dispatches("one")


@pytest.mark.parametrize("native_runner", [True, False])
def test_installed_plugin_obeys_operator_ceiling(app, tmp_path, monkeypatch, native_runner):
    from dataclasses import replace
    from types import SimpleNamespace
    from dcp.harnesses import registry as catalog

    base = HarnessRegistry().resolve("generic")
    run = Mock(return_value={"ok": True, "output": "done"})
    runner = base.headless_run if native_runner else SimpleNamespace()
    runner.run = run
    installed = replace(base, name="installed", headless_run=runner)
    entry = SimpleNamespace(load=lambda: lambda: installed)
    monkeypatch.setattr(catalog, "entry_points", lambda *, group: [entry])
    settings = tmp_path / "harnesses.toml"
    settings.write_text('[harnesses.installed]\nmax_permission="readonly"')
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(settings))
    for clamp in (False, True):
        enqueue(app, tmp_path, target_harness="installed", requested_permission="workspace_dev", clamp_permission=clamp)
    denied, allowed = worker(app, tmp_path, harnesses=["installed"]).run_once()["results"]
    assert denied["error"].startswith("permission_exceeded:")
    assert allowed["effective_permission"] == "readonly"
    run.assert_called_once()
    assert run.call_args.kwargs["permission"] == "readonly"
