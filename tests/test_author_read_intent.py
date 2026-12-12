"""One author GET can preview a plan or charge the current claim's opening budget."""
from dataclasses import replace
import json
from pathlib import Path
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from dcp.cli import main
from dcp.cli.client import _LocalAppClient
from dcp.cli.workspace_guard import (bind_task_claim, read_local_claim_state, register_local_mirror,
                                     write_local_claim_state)
from dcp.core.tasks.author_packet import read_author_packet
from dcp.harnesses import HarnessRegistry
from dcp.server import CoreHttpClient, create_http_server
from dcp.server.routers.compound import present_candidate_compound
from test_compound_path_changes import ROUTE, SECOND, THIRD, candidate, example, receipt
from test_guide_worktree_ux import _git, _init_bare_and_mirror


@pytest.fixture
def reader(example, monkeypatch, capsys):
    app, _, task, repo = example
    monkeypatch.chdir(repo)
    for name in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID", "DCP_HARNESS",
                 "DCP_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    calls = []
    server = create_http_server(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    request = CoreHttpClient.request

    def counted(client, method, url, *args, **kwargs):
        response = request(client, method, url, *args, **kwargs)
        calls.append((method, url, response))
        return response

    monkeypatch.setattr(CoreHttpClient, "request", counted)

    def run(*flags):
        calls.clear()
        status = main(["--core-url", f"http://127.0.0.1:{server.server_port}", "task", "context",
                       "--project", "demo", "--id", task.task_id, *flags])
        captured = capsys.readouterr()
        assert status == 0, captured.err
        (method, url, response), = calls
        assert method == "GET" and urlsplit(url).path == ROUTE
        assert task.claim_token not in url + captured.err
        ctx = json.loads(captured.out)["context"]
        assert "author_read" not in ctx and "binding" not in ctx
        return ctx, parse_qs(urlsplit(url).query), response
    try:
        yield run
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_coordinator_and_other_task_never_capture_a_claim_or_mutate_its_budget(example, reader):
    app, _, task, repo = example
    _git(repo, "switch", "-c", "dcp/t-1")
    for _ in range(2):
        ctx, query, response = reader()
        assert query["read_intent"] == ["preview"] and "binding" not in query
        assert not response["author_read"]["matched"] and "path_observation" not in response
        assert ctx["compound_lessons"][0]["id"] == "demo" and not receipt(app.db)
        assert read_local_claim_state() is None
    assert write_local_claim_state("demo", "T-2", "another-claim", claimed_at=42, owner_thread="peer")
    other = read_local_claim_state()
    assert reader()[1]["read_intent"] == ["preview"]
    assert reader("--full")[1] == {"full": ["true"]}
    assert not receipt(app.db) and read_local_claim_state() == other
    assert main(["--db", str(app.db.path), "task", "context", "--project", "demo", "--id", task.task_id,
                 "--worktree", str(repo)]) != 0
    assert not receipt(app.db) and read_local_claim_state() == other
    assert bind_task_claim("demo", task.to_dict(), explicit=True)
    ctx, query, response = reader()
    assert query["read_intent"] == ["author"] and query["binding"][0].startswith("v1.")
    assert response["author_read"]["matched"]
    initial = receipt(app.db)
    assert set(initial["session"]["cards"]) == {"demo"}
    assert reader()[0] == ctx and receipt(app.db) == initial


@pytest.mark.parametrize("legacy", [False, True])
def test_current_author_gets_opening_and_remaining_delta_once(example, reader, legacy):
    app, project, task, _ = example
    if legacy:
        assert write_local_claim_state("demo", task.task_id, task.claim_token, owner_thread=task.owner_thread,
                                       claimed_at=task.context["claimed_at"])
    else:
        assert bind_task_claim("demo", task.to_dict(), explicit=True)
    assert reader("--full")[0]["compound_lessons"] and not receipt(app.db)
    ctx, query, response = reader()
    assert response["author_read"]["matched"] and query["binding"][0].startswith("v0." if legacy else "v1.")
    assert read_local_claim_state()["owner_gen"] == task.context["owner_gen"]
    assert read_local_claim_state()["owner_harness"] == "codex"
    first = receipt(app.db)
    assert reader()[1]["binding"][0].startswith("v1.") and receipt(app.db) == first
    assert present_candidate_compound(app.db, project, task, candidate(SECOND))["compound_lessons"][0]["id"] == "web"
    after = receipt(app.db)
    assert reader()[0]["compound_lessons"] == ctx["compound_lessons"]
    assert receipt(app.db)["session"] == after["session"] and receipt(app.db)["exposures"] == after["exposures"]
    assert not present_candidate_compound(app.db, project, task, candidate(THIRD))


def test_stale_generation_wrong_session_release_and_reclaim_are_previews(example, reader, monkeypatch):
    app, _, task, _ = example
    assert bind_task_claim("demo", task.to_dict(), explicit=True)
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_THREAD_ID", "89efadf1-ce4c-4d04-bba1-2bd6b965945a")
        assert reader()[1]["read_intent"] == ["preview"] and not receipt(app.db)
    assert write_local_claim_state("demo", task.task_id, task.claim_token, owner_thread=task.owner_thread,
                                   claimed_at=task.context["claimed_at"], owner_gen=task.context["owner_gen"] + 1)
    stale = read_local_claim_state()
    assert not reader()[2]["author_read"]["matched"] and not receipt(app.db)
    assert read_local_claim_state() == stale
    assert bind_task_claim("demo", task.to_dict(), explicit=True)
    original = read_local_claim_state()
    app.tasks.requeue_task("demo", task.task_id, expected_claim_token=task.claim_token)
    assert reader()[0]["state"] == "ready" and not receipt(app.db)
    replacement = app.tasks.claim_task("demo", task.task_id, owner_thread=task.owner_thread, harness="codex")
    for _ in range(2):
        ctx, query, response = reader()
        assert replacement.claim_token not in str(query) and not response["author_read"]["matched"]
        assert ctx["compound_mount"]["count"] and not receipt(app.db)
        assert read_local_claim_state() == original
    assert bind_task_claim("demo", replacement.to_dict(), explicit=True)
    assert reader()[2]["author_read"]["matched"]
    assert receipt(app.db)["session"]["owner_gen"] == replacement.context["owner_gen"]


def test_bad_intent_or_stale_digest_does_not_fall_back_to_legacy_presentation(example):
    app, _, task, _ = example
    client = _LocalAppClient(app)
    for suffix in ("&read_intent=author", "&read_intent=typo", "&binding=orphan", "&read_intent=author&binding=bad",
                   "&read_intent=preview&binding=bogus", "&read_intent=author&binding=%C3%A9"):
        res = client.request("GET", ROUTE + "?view=author&paths=lean" + suffix)
        assert not res["author_read"]["matched"] and res["context"]["compound_lessons"] and not receipt(app.db)
    for key, value in (("owner_thread", "different"), ("claimed_at", 123), ("claim_token", "other")):
        ctx = read_author_packet(client.request, "demo", task.task_id, binding={**task.to_dict(), key: value})
        assert ctx["compound_lessons"] and not receipt(app.db)
    # Old clients don't send either handshake field.
    raw = client.request("GET", ROUTE + "?view=author&paths=lean")
    assert "author_read" not in raw and receipt(app.db)["exposures"]


def test_holdout_and_history_are_read_only_across_previews(example, reader, monkeypatch, tmp_path):
    app, project, task, _ = example
    project.config["compound"]["holdout_pct"] = 50
    app.projects.update_config(project)
    assert "compound_lessons" not in reader()[0] and not receipt(app.db)
    assert bind_task_claim("demo", task.to_dict(), explicit=True)
    assert "compound_lessons" not in reader()[0]
    held = receipt(app.db)
    assert held["holdout"] and not held.get("exposures")
    project.config["compound"]["holdout_pct"] = 0
    app.projects.update_config(project)
    monkeypatch.chdir(tmp_path)
    for flags in ((), ("--full",)):
        assert "compound_lessons" not in reader(*flags)[0]
        assert receipt(app.db) == held


def test_successful_worktree_claim_and_headless_launch_are_real_presentations(example, tmp_path, monkeypatch, capsys):
    app, _, task, _ = example
    app.tasks.requeue_task("demo", task.task_id)
    _, mirror = _init_bare_and_mirror(tmp_path)
    monkeypatch.chdir(mirror)
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = tmp_path / "mirrors.json"
    register_local_mirror("demo", mirror, registry_path=registry)
    assert main(["--db", str(app.db.path), "task", "claim", "--project", "demo", "--id", task.task_id,
                 "--harness", "human", "--owner", "author", "--worktree", "--worktree-dir", str(tmp_path / "trees"),
                 "--mirrors-file", str(registry)]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["context"]["compound_lessons"][0]["id"] == "demo"
    assert read_local_claim_state(Path(response["worktree_path"]))["owner_gen"] == receipt(app.db)["session"]["owner_gen"]
    previous = receipt(app.db)
    app.tasks.requeue_task("demo", task.task_id)
    prompts = []

    class Runner:
        def run(self, *, prompt, **kwargs):
            prompts.append(json.loads(prompt))
            return {"ok": True, "session_id": "headless-worker"}

    registry = HarnessRegistry()
    registry.register(replace(registry.resolve("codex"), headless_run=Runner()))
    app.tasks.dispatch_ready("demo", registry=registry, request=_LocalAppClient(app).request, max_concurrent=1)
    packet, = prompts
    assert "author_read" not in packet and packet["compound_lessons"][0]["id"] == "demo"
    assert receipt(app.db)["session"]["owner_gen"] > previous["session"]["owner_gen"]
    assert receipt(app.db)["exposures"]["demo"] == previous["exposures"]["demo"]
    active = app.tasks.get("demo", task.task_id)
    assert active.owner_thread == "headless-worker" and active.claim_token not in json.dumps(receipt(app.db))
    project = app.projects.get("demo").spec
    assert present_candidate_compound(app.db, project, active, candidate(SECOND))
    assert not present_candidate_compound(app.db, project, active, candidate(THIRD))
    assert set(receipt(app.db)["session"]["cards"]) == {"demo", "web"}
    app.tasks.requeue_task("demo", task.task_id)
    next_claim = app.tasks.claim_task("demo", task.task_id, owner_thread="replacement", harness="codex")
    assert present_candidate_compound(app.db, project, next_claim, candidate(THIRD))
