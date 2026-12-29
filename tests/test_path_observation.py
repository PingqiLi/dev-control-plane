"""Exercise opt-in path coordination through actual Git, CLI, HTTP and Core."""
from contextlib import closing
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from dcp.cli import main
from dcp.cli import path_observation as observation
from dcp.cli.client import _LocalAppClient
from dcp.cli.workspace_guard import read_local_claim_state
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.core.tasks import path_scope
from dcp.pipeline.compound import load_task_receipts
from dcp.server import ControlPlaneApp
from test_compound_author_checks import write_card
from test_guide_worktree_ux import _git, _init_bare_and_mirror

PREFIX = "/v1/projects/demo/tasks/T-1"
OBS = PREFIX + "/path-observations"


@pytest.fixture
def checkout(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    bare, mirror = _init_bare_and_mirror(tmp_path)
    (mirror / "src").mkdir()
    (mirror / ".gitignore").write_text("hidden*\n")
    (mirror / ".dcp.toml").write_text('project = "demo"\n')
    (mirror / "src/service.py").write_text("def serve(): pass\n")
    (mirror / "src/old.py").write_text("old = 1\n")
    write_card(mirror, "api", path="src/service.py", guard=None)
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-m", "fixture")
    _git(mirror, "push", "origin", "main")
    work = tmp_path / "first"
    _git(mirror, "worktree", "add", "-b", "feature", str(work))
    monkeypatch.chdir(work)
    with closing(StateDB(tmp_path / "demo.db")) as db:
        app = ControlPlaneApp(db)
        app.projects.register(ProjectSpec.from_dict({"project": {"id": "demo"},
            "verify": {"repo_path": str(bare), "commands": [{"cmd": ["true"]}]},
            "tasks": {"path_mode": "adaptive"},
            "compound": {"enabled": True, "inject_author": True}}))
        app.tasks.add_task("demo", TaskSpec("T-1", "Change behavior"))
        argv = ["--db", str(db.path)]
        def cli(*args):
            assert main([*argv, *args]) == 0
            return json.loads(capsys.readouterr().out)
        result = cli("task", "claim", "--project", "demo", "--id", "T-1", "--harness", "human",
                     "--owner", "author", "--worktree", str(work))
        assert result["claim_bound"]
        task = app.tasks.get("demo", "T-1")
        token = read_local_claim_state(work)["claim_token"]
        assert token not in json.dumps(result)
        assert token == task.claim_token
        def context():
            return cli("task", "context", "--id", "T-1")["context"]
        def heartbeat():
            return cli("task", "heartbeat", "--id", "T-1", "--claim-token", token)
        def current():
            return app.tasks.path_observations("demo", "T-1")
        yield SimpleNamespace(app=app, task=task, work=work, mirror=mirror, cli=cli, context=context,
                              heartbeat=heartbeat, current=current, argv=argv, token=token)


def record_calls(monkeypatch):
    reports = []
    original = _LocalAppClient.request
    def inspect(client, method, url, payload=None):
        if url.endswith("/path-observations"):
            reports.append(payload)
        return original(client, method, url, payload)
    monkeypatch.setattr(_LocalAppClient, "request", inspect)
    return reports


def test_ten_new_files_rename_related_entry_and_withdraw_without_path_commands(checkout, monkeypatch):
    c = checkout
    reports = record_calls(monkeypatch)
    assert c.context()["paths"] == [] and not reports
    new = [f"src/module{i}.py" for i in range(10)]
    for name in new:
        (c.work / name).write_text("private contents must not appear")
    (c.work / "src/hidden-file").write_text("ignored")
    (c.work / "src/service.py").write_text("def serve(): return True\n")
    _git(c.work, "mv", "src/old.py", "src/new name.py")
    _git(c.work, "add", "src/module0.py")
    assert "path_advisory" not in c.heartbeat()
    snapshot = c.current()
    assert snapshot["revision"] == 1
    assert snapshot["paths"] == sorted([*new, "src/new name.py", "src/old.py", "src/service.py"])
    assert snapshot["added_paths"] == sorted([*new, "src/new name.py"])
    assert not load_task_receipts(c.app.db, "demo", ["T-1"]).get("T-1", {}).get("exposures")
    assert "path_advisory" not in c.heartbeat() and len(reports) == 1
    assert "private" not in json.dumps(reports) and "hidden" not in json.dumps(reports)
    assert set(reports[0]) == {"claim_token", "expected_revision", "expected_owner_gen", "paths",
                               "added_paths", "complete", "present"}
    result = c.context()
    assert result["paths"] == [] and "path_observation" not in result
    assert result["path_advisory"]["compound_lessons"][0]["id"] == "api"
    assert len(reports) == 2 and "paths" not in reports[1] and reports[1]["present"]
    assert "path_advisory" not in c.context() and len(reports) == 2
    assert c.current()["revision"] == 1
    _git(c.work, "restore", "--staged", "--worktree", "src")
    for name in new:
        (c.work / name).unlink(missing_ok=True)
    c.context()
    assert c.current() == {"revision": 2, "paths": [], "added_paths": []}
    assert reports[-1]["paths"] == [] and len(reports) == 3
    task = c.app.tasks.get("demo", "T-1")
    assert not task.owned_paths and task.context["spec_rev"] == c.task.context["spec_rev"]
    assert not c.app.tasks.active_leases("demo")


def test_wrong_worktree_and_stale_claim_never_report_or_rebind(checkout, tmp_path, monkeypatch):
    c = checkout
    (c.work / "off.py").touch()
    c.app.tasks.add_task("demo", TaskSpec("T-2", "Peer"))
    peer = tmp_path / "other"
    _git(c.mirror, "worktree", "add", "-b", "other", str(peer))
    c.cli("task", "claim", "--id", "T-2", "--harness", "human", "--owner", "other", "--worktree", str(peer))
    reports = record_calls(monkeypatch)
    monkeypatch.chdir(peer)
    (peer / "private.py").touch()
    c.heartbeat()
    c.context()
    assert not reports and not c.current()["paths"]
    assert read_local_claim_state()["task_id"] == "T-2"
    monkeypatch.chdir(c.work)
    c.app.tasks.requeue_task("demo", "T-1", expected_claim_token=c.token)
    next_claim = c.app.tasks.claim_task("demo", "T-1", owner_thread="replacement", harness="codex")
    c.context()
    assert not reports and not c.current()["paths"]
    assert read_local_claim_state()["claim_token"] == c.token != next_claim.claim_token


def test_explicit_conflict_surfaced_once_and_never_authorizes_edits(checkout):
    c = checkout
    c.app.tasks.add_task("demo", TaskSpec("OTHER", "Other", owned_paths=("src",)))
    peer = c.app.tasks.claim_task("demo", "OTHER", owner_thread="other", harness="codex")
    (c.work / "src/service.py").write_text("x = 2")
    alert = c.context()["path_advisory"]
    row, = alert["conflicts"]
    assert row["path"] == "src/service.py" and row["holder_task_id"] == "OTHER"
    assert peer.claim_token not in json.dumps(alert)
    assert "path_advisory" not in c.context()
    assert not c.current()["paths"]
    assert c.app.tasks.active_leases("demo")[0]["task_id"] == "OTHER"


def test_overflow_failure_and_legacy_server_keep_last_complete_report(checkout, monkeypatch):
    c = checkout
    (c.work / "before.py").touch()
    c.context()
    old = c.current()
    assert old["paths"] == ["before.py"]
    (c.work / "after.py").touch()
    with monkeypatch.context() as patch:
        patch.setattr(observation, "MAX_OBSERVED_PATHS", 1)
        assert not c.context().get("path_advisory")
        assert c.current() == old
    with monkeypatch.context() as patch:
        patch.setattr(observation, "_MAX_OUTPUT", 2)
        c.heartbeat()
        assert c.current() == old
    original = _LocalAppClient.request
    with monkeypatch.context() as patch:
        def offline(client, method, url, payload=None):
            if url == OBS:
                raise TimeoutError("network failure")
            return original(client, method, url, payload)
        patch.setattr(_LocalAppClient, "request", offline)
        c.heartbeat()
        assert c.current() == old
    with monkeypatch.context() as patch:
        def legacy(client, method, url, payload=None):
            assert url != OBS
            response = original(client, method, url, payload)
            response.pop("path_observation", None)
            return response
        patch.setattr(_LocalAppClient, "request", legacy)
        c.context()
        c.heartbeat()
        assert c.current() == old
    c.context()
    assert c.current()["paths"] == ["after.py", "before.py"]


def test_delivery_preflight_uses_only_committed_paths_and_displays_before_failure(checkout, capsys, monkeypatch):
    c = checkout
    (c.work / "src/service.py").write_text("def serve(): return True\n")
    _git(c.work, "commit", "-am", "edit")
    _git(c.work, "push", "origin", "HEAD:refs/heads/candidate")
    (c.work / "unpublished.py").touch()
    original = _LocalAppClient.request
    def fail_land(client, method, url, payload=None):
        if url.endswith("/land"):
            raise TimeoutError("cannot submit")
        return original(client, method, url, payload)
    monkeypatch.setattr(_LocalAppClient, "request", fail_land)
    # A preflight advisory must reach the user even if submission fails.
    assert main([*c.argv, "land", "--project", "demo", "--commit", "HEAD", "--no-wait"]) == 5
    captured = capsys.readouterr()
    report = json.loads(captured.err.splitlines()[0])
    assert report["path_advisory"]["compound_lessons"][0]["id"] == "api"
    assert c.current()["paths"] == ["src/service.py"]
    assert "unpublished" not in captured.err
    assert c.token not in json.dumps(report)


@pytest.mark.parametrize("mode", ["strict", "legacy", "read_only", "adaptive"])
def test_guide_and_negotiation_follow_live_policy(checkout, mode, monkeypatch):
    c = checkout
    project = c.app.projects.get("demo").spec
    c.app.projects.update_config(replace(project, config={**project.config, "tasks": {"path_mode": mode}}))
    for enabled in (False, True):
        monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", enabled)
        for compact in ("true", "false"):
            guide = c.app.dispatch("GET", "/v1/projects/demo/guide", query={"compact": compact}).body
            assert guide["path_capabilities"]["automatic_delivery"] is (enabled and mode == "adaptive")
            assert ("Adaptive path coordination is active" in guide["markdown"]) is (enabled and mode == "adaptive")
            if mode == "strict":
                assert "Strict path policy" in guide["markdown"]
            if mode == "read_only":
                assert "read-only" in guide["markdown"]
    (c.work / "note.py").touch()
    c.heartbeat()
    assert bool(c.current()["paths"]) is (mode == "adaptive")


def test_live_handler_guards_scope_generation_and_completeness(checkout):
    c = checkout
    payload = {"claim_token": c.token, "expected_owner_gen": 1, "expected_revision": 0, "complete": True,
               "paths": ["src/service.py"], "added_paths": []}
    def send(data, bearer=None):
        return c.app.dispatch("POST", OBS, headers={"authorization": "Bearer " + bearer} if bearer else {},
                              raw_body=json.dumps(data).encode())
    assert send({**payload, "claim_token": "other"}).status == 409
    assert send({**payload, "expected_owner_gen": 0}).status == 409
    for change in ({"complete": False}, {"complete": 1}, {"present": 1}, {"expected_revision": None},
                   {"paths": ["../bad"]}, {"contents": "secret"}, {"paths": ["x"] * 257}):
        assert send({**payload, **change}).status == 400
    assert not c.current()["paths"]
    assert send(payload).body["revision"] == 1
    assert send({**payload, "paths": ["different"]}).status == 409
    assert send({k: v for k, v in payload.items() if k not in ("paths", "added_paths", "complete")} |
                {"present": True}).status == 409
    assert not load_task_receipts(c.app.db, "demo", ["T-1"])
    c.app.auth = Authenticator.from_dict({"principals": [
        {"name": "r", "token_env": "READ_KEY", "projects": ["demo"], "scopes": ["tasks:read"]},
        {"name": "w", "token_env": "WRITE_KEY", "projects": ["demo"], "scopes": ["tasks:write"]},
    ]}, environ={"READ_KEY": "a"*32, "WRITE_KEY": "b"*32})
    assert send(payload).status == 401
    assert send(payload, "a"*32).status == 403
    assert send({**payload, "present": True}, "b"*32).status == 403
    with c.app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=1 WHERE task_id='T-1'")
    assert send(payload, "b"*32).status == 409


def test_denied_snapshot_rechecks_with_backoff_and_becomes_eligible_after_release(checkout, monkeypatch):
    c = checkout
    c.app.tasks.add_task("demo", TaskSpec("OTHER", "Other", owned_paths=("src",)))
    peer = c.app.tasks.claim_task("demo", "OTHER", owner_thread="other", harness="codex")
    (c.work / "src/service.py").write_text("def serve(): return True\n")
    reports = record_calls(monkeypatch)
    now = 1000
    monkeypatch.setattr(observation, "_retry_clock", lambda: now)
    denial = c.context()["path_advisory"]
    assert denial["conflicts"][0]["holder_task_id"] == "OTHER"
    assert not c.current()["paths"]
    for n, delay in enumerate((5, 10, 20, 40, 60, 60), start=1):
        now += delay - 1
        assert "path_advisory" not in c.heartbeat()
        assert len(reports) == n
        now += 1
        assert "path_advisory" not in c.heartbeat()  # No repeated warning for the same holder.
        assert len(reports) == n + 1 and reports[-1]["paths"] == ["src/service.py"]
    assert not c.current()["paths"]
    c.app.tasks.release_task_paths("demo", "OTHER", claim_token=peer.claim_token, paths=["src"])
    now += 60
    assert "path_advisory" not in c.heartbeat()
    assert c.current()["paths"] == ["src/service.py"]
    assert not load_task_receipts(c.app.db, "demo", ["T-1"])["T-1"]["exposures"]
    actual = c.context()["path_advisory"]["compound_lessons"]
    assert [r["id"] for r in actual] == ["api"]
    before = len(reports)
    now += 3600
    assert "path_advisory" not in c.context() and "path_advisory" not in c.heartbeat()
    assert len(reports) == before and not c.app.tasks.get("demo", "T-1").planned_paths


def test_changed_snapshot_or_land_can_bypass_a_previous_rejection_delay(checkout, monkeypatch):
    c = checkout
    c.app.tasks.add_task("demo", TaskSpec("OTHER", "Other", owned_paths=("src",)))
    peer = c.app.tasks.claim_task("demo", "OTHER", owner_thread="other", harness="codex")
    (c.work / "src/service.py").write_text("def serve(): return True\n")
    reports = record_calls(monkeypatch)
    monkeypatch.setattr(observation, "_retry_clock", lambda: 1000)
    assert c.heartbeat()["path_advisory"]["conflicts"]
    (c.work / "extra.py").touch()
    assert c.heartbeat()["path_advisory"]["conflicts"] and len(reports) == 2
    _git(c.work, "add", ".")
    _git(c.work, "commit", "-m", "edit")
    c.app.tasks.release_task_paths("demo", "OTHER", claim_token=peer.claim_token, paths=["src"])
    client = _LocalAppClient(c.app)
    offer = client.request("GET", PREFIX + "/spec-rev?path_observation=1")["path_observation"]
    fresh = observation.refresh(client, "demo", "T-1", c.token, offer, present=True,
                                commit=_git(c.work, "rev-parse", "HEAD"))
    assert fresh["compound_lessons"][0]["id"] == "api"
    assert len(reports) == 3 and c.current()["paths"] == ["extra.py", "src/service.py"]
