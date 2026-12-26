"""Failure, connection and follow-up contracts at the normal CLI entry point."""
import http.client
import io
import json
import shlex
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from dcp.cli import main
from dcp.cli.client import _resolve_remote_client
from dcp.cli.main import build_parser
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.tasks import TASK_STATES
from dcp.server import ControlPlaneApp, CoreHttpClient


def failure(capsys, argv, rc):
    assert main(argv) == rc
    captured = capsys.readouterr()
    assert not captured.out
    error = json.loads(captured.err)
    assert {"code", "message", "retryable", "http_status", "next_action"} <= error.keys()
    assert "error" not in error
    return error


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    instance = ControlPlaneApp(StateDB(tmp_path / "database with spaces"))
    instance.projects.register(ProjectSpec("demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1", {}))
    return instance


@pytest.mark.parametrize("action", ["expire-leases", "prune"])
@pytest.mark.parametrize("target", ["url", "config", "env", "default"])
def test_local_maintenance_refuses_remote_target(tmp_path, monkeypatch, capsys, action, target):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    config = tmp_path / (".config/dcp/client.toml" if target == "default" else "remote.toml")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('core_url = "http://example.test"')
    options = []
    if target == "env":
        monkeypatch.setenv("DCP_CONFIG", str(config))
    elif target == "config":
        options = ["--config", str(config)]
    elif target == "url":
        options = ["--core-url", "http://example.test"]
    error = failure(capsys, [*options, "recover", action], 2)
    assert error["code"] == "usage_error" and "--db" in error["message"]
    if action == "prune":
        assert "/v1/maintenance/prune" in error["message"]
    if target in ("default", "env"):
        path = tmp_path / "chosen.db"
        assert main(["--db", str(path), "recover", action]) == 0
        assert path.is_file()
    assert not (tmp_path / ".local/state/dcp/state.sqlite3").exists()


@pytest.mark.parametrize("command", ["serve", "worker"])
def test_local_services_require_explicit_db_with_remote_profile(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    config = tmp_path / ".config/dcp/client.toml"
    config.parent.mkdir(parents=True)
    config.write_text('origin = "http://core.test"')
    monkeypatch.setattr(StateDB, "__init__", lambda *_: pytest.fail("service opened a database"))
    assert failure(capsys, [command], 2)["code"] == "usage_error"
    assert not (tmp_path / ".local/state/dcp/state.sqlite3").exists()


def test_local_maintenance_ignores_empty_env_and_profile_without_target(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_CONFIG", "")
    config = tmp_path / ".config/dcp/client.toml"
    config.parent.mkdir(parents=True)
    config.write_text('token_env = "TOKEN"')
    assert main(["recover", "expire-leases"]) == 0
    assert "expired_ops" in json.loads(capsys.readouterr().out)
    assert (tmp_path / ".local/state/dcp/state.sqlite3").exists()


@pytest.mark.parametrize("argv", [
    ["mirror", "list"], ["project", "lint", "project.toml"],
    ["coord", "doctor"],
])
def test_local_tools_ignore_implicit_remote_target(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".config/dcp/client.toml"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "mirrors.json"))
    config.parent.mkdir(parents=True)
    config.write_text('core_url = "http://profile.test"')
    monkeypatch.setenv("DCP_CONFIG", str(config))
    (tmp_path / "project.toml").write_text('id = "demo"\nrepo = "org/demo"')
    assert main(argv) == 0
    assert not capsys.readouterr().err
    assert not (tmp_path / ".local/state/dcp/state.sqlite3").exists()
    assert failure(capsys, ["--config", str(config), *argv], 2)["code"] == "usage_error"


def test_worktree_gc_accepts_remote_target_without_creating_local_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".config/dcp/client.toml"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "mirrors.json"))
    config.parent.mkdir(parents=True)
    config.write_text('core_url = "http://profile.test"')
    assert main(["--config", str(config), "worktree", "gc", "--dry-run"]) == 0
    assert not capsys.readouterr().err
    assert not (tmp_path / ".local/state/dcp/state.sqlite3").exists()


@pytest.mark.parametrize("argv", [
    ["runner", "--once"], ["mirror", "sync"], ["hook", "status"],
    ["hook", "inspect"], ["hook", "task-watch"],
])
def test_remote_only_commands_reject_db(tmp_path, capsys, argv):
    db = tmp_path / "unused.db"
    error = failure(capsys, ["--db", str(db), *argv], 2)
    assert error["code"] == "usage_error" and "--db" in error["message"]
    assert not db.exists()


def test_doctor_reports_missing_database_without_creating_it(tmp_path, capsys):
    db = tmp_path / "unused.db"
    error = failure(capsys, ["--db", str(db), "doctor"], 1)
    assert error["ok"] is False and error["target"] == str(db)
    assert not db.exists()


@pytest.mark.parametrize("argv", [["--bogus-flag"], ["--config", "profile", "--core-url", "http://core.test"]])
def test_task_watch_fails_open_on_bad_arguments(capsys, argv):
    assert main(["hook", "task-watch", *argv]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_task_watch_help_exits_without_hook_receipt(capsys):
    assert main(["hook", "task-watch", "--help"]) == 0
    output = capsys.readouterr()
    assert "usage:" in output.out and "{}" not in output.out and not output.err


@pytest.mark.parametrize("other", [["--core-url", "http://example.test"], ["--config", "missing"]])
def test_conflicting_targets_never_construct_client(tmp_path, capsys, other):
    path = tmp_path / "must not exist"
    assert failure(capsys, ["--db", str(path), *other, "status"], 2)["code"] == "usage_error"
    assert not path.exists()


@pytest.mark.parametrize("argv", [["recover", "resolve", "--operation", "op", "--version", "1", "--outcome", "failed"],
                                  ["notify", "status"]])
@pytest.mark.parametrize("env", [True, False])
def test_remote_profile_selection(tmp_path, monkeypatch, argv, env):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    path = tmp_path / ".config/dcp/client.toml"
    path.parent.mkdir(parents=True)
    path.write_text('core_url = "http://profile.test"')
    if env:
        monkeypatch.setenv("DCP_CONFIG", str(path))
    parser = build_parser()
    assert _resolve_remote_client(parser.parse_args(argv)).base_url == "http://profile.test"
    assert _resolve_remote_client(parser.parse_args(["--db", "explicit", *argv])) is None


@pytest.mark.parametrize("status,rc", [(401, 3), (403, 3), (409, 4), (500, 1)])
def test_remote_error_preserves_details(monkeypatch, capsys, status, rc):
    def deny(*args, **kwargs):
        raw = json.dumps({"error": "domain_code", "message": "reason", "detail": {"head": "abc"}}).encode()
        raise HTTPError("http://core.test", status, "denied", {}, io.BytesIO(raw))

    monkeypatch.setattr("urllib.request.urlopen", deny)
    err = failure(capsys, ["--core-url", "http://core.test", "status"], rc)
    assert (err["http_status"], err["code"], err["detail"]) == (status, "domain_code", {"head": "abc"})


@pytest.mark.parametrize("exc", [TimeoutError(), URLError("connection refused"), http.client.RemoteDisconnected()])
def test_remote_inference_preserves_connection_errors(tmp_path, monkeypatch, capsys, exc):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    monkeypatch.setattr("dcp.cli.client._find_git_toplevel", lambda _: tmp_path)
    monkeypatch.setattr("dcp.cli.client._extract_git_remote_hints", lambda _: ({"org/remote"}, set(), set()))
    def disconnected(*args, **kwargs):
        raise exc
    monkeypatch.setattr("urllib.request.urlopen", disconnected)
    err = failure(capsys, ["--core-url", "http://example.test", "task", "list"], 5)
    assert err["retryable"] and "project is required" not in err["message"]


@pytest.mark.parametrize("status", [200, 502])
def test_non_json_responses(monkeypatch, capsys, status):
    def gateway(*args, **kwargs):
        body = io.BytesIO(b"<html>proxy unavailable</html>")
        if status == 502:
            raise HTTPError("http://example.test", status, "gateway", {}, body)
        return body
    monkeypatch.setattr("urllib.request.urlopen", gateway)
    err = failure(capsys, ["--core-url", "http://example.test", "status"], 1)
    assert err["code"] == ("invalid_response" if status == 200 else "http_502")


@pytest.mark.parametrize("exists", [True, False])
def test_invalid_evidence_file(app, tmp_path, capsys, exists):
    path = tmp_path / "evidence.json"
    if exists:
        path.write_text("invalid json")
    err = failure(capsys, ["--db", str(app.db.path), "acceptance", "award", "--project", "demo",
                           "--nodes", "N-1", "--evidence-file", str(path)], 1)
    assert "--evidence-file" in err["message"]


def test_empty_decision_and_invalid_state(app, capsys):
    app.tasks.add_task("demo", TaskSpec("T-1", "test"))
    base = ["--db", str(app.db.path), "task"]
    err = failure(capsys, [*base, "decision", "--project", "demo", "--id", "T-1"], 1)
    assert err["code"] == "validation_error"
    for body in ({}, {"answers": []}, {"answers": [{}]}):
        response = app.dispatch("POST", "/v1/projects/demo/tasks/T-1/decision", raw_body=json.dumps(body).encode())
        assert response.status == 400 and response.body["error"] == "validation_error"
    with pytest.raises(SystemExit) as exc:
        main([*base, "list", "--state", "rework"])
    assert exc.value.code == 2
    message = json.loads(capsys.readouterr().err)["message"]
    assert all(state in message for state in TASK_STATES) and "rework view" in message


@pytest.mark.parametrize("state,rc", [("failed", 1), ("cancelled", 1), ("uncertain", 6)])
@pytest.mark.parametrize("wait", [[], ["--wait"]])
def test_land_terminal_state_and_connection_specific_recovery(tmp_path, monkeypatch, capsys, state, rc, wait):
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    config = tmp_path / "client profile.toml"
    config.write_text('core_url = "http://example.test"')
    calls = []
    def receipt(client, method, path, payload=None, **kwargs):
        calls.append(method)
        return {"operation": {"operation_id": "op:1", "state": state, "version": 42}}
    monkeypatch.setattr(CoreHttpClient, "request", receipt)
    err = failure(capsys, ["--config", str(config), "land", "--project", "demo", "--commit", "a"*40, *wait], rc)
    assert err["code"] == state and not err["retryable"] and calls == ["POST"]
    follow = build_parser().parse_args(shlex.split(err["next_action"])[1:])
    assert (follow.config, follow.operation) == (config, "op:1")
    if state == "uncertain":
        cmd = shlex.split(err["resolve_command"].replace("<verified-outcome>", "failed"))[1:]
        resolve = build_parser().parse_args(cmd)
        assert (resolve.config, resolve.operation, resolve.version) == (config, "op:1", 42)


def test_rework_hint_uses_open_finding_and_quotes_target(app, capsys):
    app.tasks.add_task("demo", TaskSpec("T-1", "review"))
    app.tasks.update_task_context("demo", "T-1", {
        "review_reject_count": 1, "last_acceptance_review": {
            "verdict": "reject", "open_finding_ids": ["open finding"],
            "locked_finding_statuses": [{"finding_id": "open finding", "status": "insufficient_evidence"}],
            "findings": [{"finding_id": "closed"}, {"finding_id": "open finding"}]}})
    assert main(["--db", str(app.db.path), "task", "context", "--full", "--project", "demo", "--id", "T-1"]) == 0
    ctx = json.loads(capsys.readouterr().out)["context"]
    assert "next_action" not in ctx
    args = build_parser().parse_args(shlex.split(ctx["optional_rebuttal"])[1:])
    assert (args.db, args.action, args.finding_id) == (app.db.path, "rebuttal", "open finding")


@pytest.mark.parametrize("existing", [False, True])
def test_local_compound_preview_does_not_initialize_target(tmp_path, capsys, existing):
    root = tmp_path / "uninitialized"
    db_path = root / "state.db"
    if existing:
        # An empty legacy DB would normally be initialized in place on first open.
        root.mkdir()
        db_path.touch()
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    failure(capsys, ["--db", str(db_path), "compound", "distill", "--project", "demo", "--dry-run"], 1)
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after
    assert not (root / "cas").exists() and not (root / "workspaces").exists()


@pytest.mark.parametrize("status", [401, 403])
def test_git_project_inference_preserves_denial(tmp_path, monkeypatch, capsys, status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    monkeypatch.setattr("dcp.cli.client._find_git_toplevel", lambda _: tmp_path)
    monkeypatch.setattr("dcp.cli.client._extract_git_remote_hints", lambda _: ({"org/demo"}, set(), set()))
    def deny(req, **kwargs):
        assert req.full_url.endswith("/v1/projects")
        raise HTTPError(req.full_url, status, "denied", {}, io.BytesIO(b'{"message":"denied"}'))
    monkeypatch.setattr("urllib.request.urlopen", deny)
    err = failure(capsys, ["--core-url", "http://example.test", "task", "list"], 3)
    assert err["http_status"] == status and err["message"] == "denied"


@pytest.mark.parametrize("action,options", [
    ("coord-watch", ["--harness", "codex", "--project", "demo", "--db", "fixture", "--timeout", ".2"]),
    ("task-watch", ["--host", "codex", "--config", "config with spaces", "--token-env", "TOKEN",
                    "--timeout", ".03", "--cache-seconds", "10", "--remind-cooldown", "60"]),
])
def test_hook_parser_round_trip(action, options):
    from dcp.cli.watch_options import parse_watch, watch_argv
    args = build_parser().parse_args(["hook", action, *options])
    assert vars(parse_watch(action, watch_argv(args))) == vars(parse_watch(action, options))


def test_orphan_gate_error_separates_candidate_tracks_from_command(tmp_path, capsys):
    from test_orphaned_gate_guardrails import _make_app
    app = _make_app(tmp_path, bound_tasks=("T-ROOT",))
    app.tasks.add_task("demo", TaskSpec("T-ROOT", "Bound task"))
    base = ["--db", str(app.db.path), "task"]
    assert main([*base, "add", "--project", "demo", "--id", "T-GATE", "--title", "Gate", "--track", "gate"]) == 0
    assert json.loads(capsys.readouterr().out)["warnings"]
    err = failure(capsys, [*base, "claim", "--project", "demo", "--id", "T-GATE", "--harness", "human",
                           "--owner", "worker"], 4)
    args = build_parser().parse_args(shlex.split(err["next_action"])[1:])
    assert args.track in err["detail"]["candidate_tracks"]
    assert args.task_id == "T-GATE" and args.action == "update" and args.db == app.db.path


@pytest.mark.parametrize("active", [True, False])
def test_dry_run_sees_committed_data_and_leaves_no_sqlite_sidecars(tmp_path, capsys, active):
    from dcp.core.projects import ProjectRegistry
    db = StateDB(tmp_path / "state.sqlite3")
    try:
        ProjectRegistry(db).register(ProjectSpec("demo", "local", "localhost", "demo", "org/demo",
                                                 "main", "generic.v1", {}))
        if not active:
            db.close()
        before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        assert main(["--db", str(db.path), "compound", "distill", "--dry-run", "--project", "demo"]) == 0
        assert json.loads(capsys.readouterr().out)["reason"] == "compound_distill_disabled"
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    finally:
        db.close()


@pytest.mark.parametrize("flag", ["--answers", "--answer"])
def test_explicit_answer_settles_current_decision(app, capsys, flag):
    app.tasks.add_task("demo", TaskSpec("T-1", "test"))
    base = ["--db", str(app.db.path), "task"]
    target = ["--project", "demo", "--id", "T-1"]
    assert main([*base, "escalate", *target, "--reason", "choose", "--harness", "human", "--session", "operator",
                 "--question", "Continue?", "--option", "Proceed::approve_and_unblock::Approved"]) == 0
    ctx = json.loads(capsys.readouterr().out)["task"]["context"]
    question, = ctx["decision_questions"]
    answer = {"question_id": question["id"], "option_id": question["options"][0]["id"]}
    assert main([*base, "decision", *target, "--decision-id", ctx["decision_id"],
                 flag, json.dumps(answer if flag == "--answer" else [answer])]) == 0
    assert json.loads(capsys.readouterr().out)["task"]["state"] == "ready"


def test_preview_and_followup_use_home_relative_database_symlink(app, tmp_path, capsys):
    from dcp.cli.hints import connection_flags
    from dcp.core.db import INLINE_THRESHOLD_BYTES

    alias = tmp_path / "links" / "preview db"
    alias.parent.mkdir()
    alias.symlink_to(app.db.path)
    db = Path("~/links/preview db")
    gaps = ["evidence" * INLINE_THRESHOLD_BYTES]
    app.db.kv_cas_put("demo", "compound", "current", {"coverage_gaps": gaps})

    assert main(["--db", str(db), "compound", "distill", "--project", "demo", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["status"]["coverage_gaps"] == gaps
    assert not (alias.parent / "cas").exists()
    assert connection_flags(db=db) == ["--db", str(alias)]


def test_ui_decision_uses_only_the_action_supplied_or_selected(app, monkeypatch):
    from unittest.mock import Mock
    from dcp.server.routers import ui

    # Make an implicit requeue observable in the permission check.
    monkeypatch.setattr(ui, "OPERATOR_PRIVILEGED_DECISION_ACTIONS",
                        ui.OPERATOR_PRIVILEGED_DECISION_ACTIONS | {"requeue"})
    authorize = Mock(wraps=app._authorize_ui_browser)
    monkeypatch.setattr(app, "_authorize_ui_browser", authorize)
    app.tasks.add_task("demo", TaskSpec("T-1", "test"))
    response = app.dispatch("POST", "/ui/api/projects/demo/tasks/T-1/decision",
                            raw_body=b'{"answers":[{"action":"keep_current_plan"}]}')
    authorize.assert_called_once_with({}, "tasks:write", "demo")
    assert response.status == 200, response.body


@pytest.mark.parametrize("code, kind", [("merge_conflict", "resolve_merge_conflict"),
                                         ("requires_rebase", "refresh_candidate")])
def test_failed_land_offers_safe_bound_context_instead_of_replaying_the_commit(tmp_path, monkeypatch, capsys, code, kind):
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    profile = tmp_path / "core profile.toml"
    profile.write_text('core_url = "http://example.test"')
    calls = []
    def receipt(client, method, path, payload=None, **kw):
        calls.append(method)
        result = {"error_code": code, "delivered": False, "task_id": "T-1"}
        if code == "merge_conflict":
            result["recovery"] = {"kind": kind, "task_id": "T-1", "next_action": "Recheck both versions",
                                  "conflict_paths": ["$(touch unsafe)"], "commit_sha": "a"*40, "base_sha": "b"*40}
        return {"operation": {"kind": "deliver", "operation_id": "op", "state": "failed", "result": result}}
    monkeypatch.setattr(CoreHttpClient, "request", receipt)
    args = ["--config", str(profile), "land", "--project", "demo", "--commit", "a"*40, "--no-preflight"]
    failed = failure(capsys, args, 1)
    assert not failed["retryable"] and failed["recovery"]["kind"] == kind
    command = shlex.split(failed["next_action"])[1:]
    assert command == ["--config", str(profile), "task", "context", "--project", "demo", "--id", "T-1"]
    assert calls == ["POST"]
    assert "resolve_command" not in failed
