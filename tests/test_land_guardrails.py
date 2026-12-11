"""Fail-fast land submission through the HTTP router and CLI."""

import io
import json
import subprocess
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from dcp.cli.main import main
from dcp.core import StateDB, ValidationError
from dcp.server import ControlPlaneApp, CoreHttpClient
from test_land_fencing import _git, _init_bare_and_work, _make_project


@pytest.mark.parametrize("failure,status,marker", [
    ("missing", 400, "authoritative_diff_unavailable"),
    (ValidationError("unknown revision"), 400, "authoritative_diff_unavailable"),
    (subprocess.TimeoutExpired("git", 10), 503, "authoritative_diff_timeout"),
    (OSError("cannot read objects"), 503, "authoritative_diff_unavailable"),
])
@pytest.mark.parametrize("policy", ["frozen", "gated"])
def test_required_diff_fails_before_queueing(tmp_path, monkeypatch, failure, status, marker, policy):
    bare, _, base = _init_bare_and_work(tmp_path)
    spec = _make_project(bare)
    body = {}
    if policy == "frozen":
        spec.config["merge"]["frozen_migration_prefixes"] = ["frozen/"]
    else:
        spec.config.setdefault("review", {})["pre_land"] = {"mode": "gated"}
        body["task_id"] = "T-1"
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(spec)
    head = base
    if failure == "missing":
        head = "a" * 40
    else:
        monkeypatch.setattr(app.workspaces, "changed_files_between", Mock(side_effect=failure))

    body["commit_sha"] = head
    resp = app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps(body).encode())
    assert resp.status == status, resp.body
    if status == 400:
        assert marker in resp.body["message"]
        assert "canonical remote" in resp.body["message"]
    else:
        assert resp.body["error"] == marker
    assert app.ops.list(project_id="demo") == []
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM verification_runs").fetchone()[0] == 0


@pytest.fixture
def remote_http(monkeypatch):
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    urlopen = Mock(side_effect=lambda *args, **kwargs: io.BytesIO(b'{"operation":{"operation_id":"op","state":"queued"}}'))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return urlopen


REMOTE = ["--core-url", "http://core.test"]


@pytest.mark.parametrize("flags", [[], ["--no-preflight"]])
def test_task_and_governance_conflict_before_project_lookup(tmp_path, monkeypatch, remote_http, capsys, flags):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    assert main([*REMOTE, "land", "--commit", "HEAD", "--task", "T-1",
                 "--catalog-governance-reason", "update", *flags]) == 1
    assert "catalog governance land cannot carry --task" in json.loads(capsys.readouterr().err)["message"]
    remote_http.assert_not_called()


@pytest.mark.parametrize("staged", [False, True])
def test_dirty_head_and_preflight_bypass(tmp_path, monkeypatch, remote_http, capsys, staged):
    _, work, base = _init_bare_and_work(tmp_path)
    _git(work, "commit", "--allow-empty", "-m", "candidate")
    head = _git(work, "rev-parse", "HEAD")
    monkeypatch.chdir(work)
    (work / "init.txt").write_text("dirty\n")
    if staged:
        _git(work, "add", "init.txt")
    land = [*REMOTE, "land", "--project", "demo", "--commit"]
    assert main([*land, head[:12]]) == 1
    assert "stash tracked changes" in json.loads(capsys.readouterr().err)["message"]
    remote_http.assert_not_called()
    assert main([*land, "HEAD", "--no-preflight"]) == 0
    assert json.loads(remote_http.call_args.args[0].data)["commit_sha"] == head
    assert main([*land, base]) == 0
    assert json.loads(remote_http.call_args.args[0].data)["commit_sha"] == base


def test_unpushed_commit_and_staging_ref(tmp_path, monkeypatch, remote_http, capsys):
    _, work, _ = _init_bare_and_work(tmp_path)
    _git(work, "remote", "rename", "origin", "upstream")
    (work / ".dcp.toml").write_text('[workspace_guard]\ncanonical_remote = "upstream"\n')
    _git(work, "commit", "--allow-empty", "-m", "candidate")
    monkeypatch.chdir(work)
    land = [*REMOTE, "land", "--project", "demo", "--commit", "HEAD"]
    assert main(land) == 1
    assert "push your branch first" in json.loads(capsys.readouterr().err)["message"]
    remote_http.assert_not_called()
    _git(work, "push", "upstream", "HEAD:refs/staging/submission")
    assert main(land) == 0
    remote_http.assert_called_once()


def test_unreachable_remote_defers_to_core(tmp_path, monkeypatch, remote_http):
    _, work, _ = _init_bare_and_work(tmp_path)
    _git(work, "commit", "--allow-empty", "-m", "candidate")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "unavailable.git"))
    monkeypatch.chdir(work)
    assert main([*REMOTE, "land", "--project", "demo", "--commit", "HEAD"]) == 0
    remote_http.assert_called_once()


def test_local_transport_can_land_unpushed_commit(tmp_path, monkeypatch, capsys):
    _, work, _ = _init_bare_and_work(tmp_path)
    _git(work, "commit", "--allow-empty", "-m", "candidate")
    head = _git(work, "rev-parse", "HEAD")
    db = tmp_path / "state.sqlite3"
    app = ControlPlaneApp(StateDB(db))
    app.projects.register(_make_project(work))
    monkeypatch.chdir(work)
    assert main(["--db", str(db), "land", "--project", "demo", "--commit", "HEAD"]) == 0
    assert json.loads(capsys.readouterr().out)["operation"]["payload"]["commit_sha"] == head


@pytest.mark.parametrize("command,extra", [("land", []), ("deliver", ["--aggregate", "ci"]),
                                           ("verify", ["--aggregate", "ci"])])
def test_write_timeout_is_per_request(tmp_path, monkeypatch, remote_http, capsys, command, extra):
    monkeypatch.chdir(tmp_path)
    remote_http.side_effect = TimeoutError("read timed out")
    assert main([*REMOTE, command, "--project", "demo", "--commit", "a" * 40, *extra]) == 5
    request = remote_http.call_args
    assert request.args[0].method == "POST" and request.args[0].full_url.endswith("/" + command)
    assert request.kwargs["timeout"] == 90.0
    output = capsys.readouterr()
    error = json.loads(output.err)
    assert error["code"] == "request_timeout" and error["next_action"].endswith(" status --project demo")
    if command == "land":
        assert error["follow_up_command"] == error["next_action"]
    assert not output.out


def test_timeout_override_preserves_client_default(remote_http):
    client = CoreHttpClient("http://core.test", timeout=12)
    client.request("POST", "/write", {}, timeout=90.0)
    client.request("GET", "/health")
    assert [call.kwargs["timeout"] for call in remote_http.call_args_list] == [90.0, 12]


@pytest.mark.parametrize("reason,code", [(TimeoutError(), "request_timeout"),
                                         (ConnectionRefusedError(), "connection_error")])
def test_url_errors_are_json(remote_http, capsys, reason, code):
    remote_http.side_effect = urllib.error.URLError(reason)
    assert main([*REMOTE, "status"]) == 5
    assert json.loads(capsys.readouterr().err)["code"] == code


@pytest.mark.parametrize("bad_wait", ["0", "-1", "nan", "inf"])
def test_invalid_land_wait_fails_before_staging_and_submit(tmp_path, monkeypatch, remote_http, capsys, bad_wait):
    from dcp.cli import local_delivery
    from dcp.cli.main import build_parser

    assert build_parser().parse_args(["land", "--wait"]).wait == 300

    # 1. Remote mode without project clue fails at entry with exit 2 and zero staging/HTTP calls.
    stage_spy = Mock(wraps=local_delivery.stage_local)
    monkeypatch.setattr(local_delivery, "stage_local", stage_spy)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCP_PROJECT", raising=False)
    assert main([*REMOTE, "land", "--wait", bad_wait]) == 2
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "usage_error" and "positive finite timeout" in err["message"]
    stage_spy.assert_not_called()
    remote_http.assert_not_called()

    # 2. Local bound `dcp init` worktree fails with exit 2 before touching refs/staging/<task> or queueing an op.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USER", "developer")
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    monkeypatch.delenv("DCP_MIRRORS_FILE", raising=False)
    repo = tmp_path / f"local-{bad_wait}"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "config", "user.email", "dev@example.com")
    (repo / "README.md").write_text("hi\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    db = tmp_path / f"db-{bad_wait}/state.sqlite3"
    monkeypatch.chdir(repo)
    assert main(["--db", str(db), "init", "--no-verify"]) == 0
    init_res = json.loads(capsys.readouterr().out)
    assert main(["--db", str(db), "task", "add", "--title", "Edit", "--paths", "README.md"]) == 0
    tid = json.loads(capsys.readouterr().out)["task"]["task_id"]
    assert main(["--db", str(db), "task", "claim", "--id", tid, "--harness", "human", "--worktree",
                 "--worktree-dir", str(tmp_path / "wts")]) == 0
    from pathlib import Path
    wt = Path(json.loads(capsys.readouterr().out)["worktree_path"])
    (wt / "README.md").write_text("changed\n")
    _git(wt, "commit", "-am", "candidate")

    monkeypatch.chdir(wt)
    assert main(["--db", str(db), "land", "--wait", bad_wait]) == 2
    local_err = json.loads(capsys.readouterr().err)
    assert local_err["code"] == "usage_error" and "positive finite timeout" in local_err["message"]
    stage_spy.assert_not_called()
    ref_check = subprocess.run(
        ["git", "-C", init_res["repo_path"], "show-ref", "--verify", f"refs/staging/{tid}"],
        capture_output=True, text=True,
    )
    assert ref_check.returncode != 0
    assert ControlPlaneApp(StateDB(db)).ops.list(project_id=init_res["project_id"]) == []
