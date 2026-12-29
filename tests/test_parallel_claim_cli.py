"""Opt-in exclusive leases must be confirmed before an author relies on them."""

import json
from pathlib import Path

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import build_parser, main
from dcp.cli.workspace_guard import register_local_mirror
from test_guide_worktree_ux import _init_bare_and_mirror
from test_shared_non_exclusive_paths_and_lean_context import add, make_app, post


PARALLEL = {"tasks": {"path_mode": "adaptive", "parallel_paths": True,
                      "exclusive_path_prefixes": ["src", "docs"]}}
CLAIM = ["task", "claim", "--project", "demo", "--id", "T-1", "--harness", "human", "--owner", "worker"]


def test_claim_negotiates_only_for_explicit_exclusion(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    app = make_app(tmp_path, PARALLEL)
    for tid in ("T-1", "T-2"):
        add(app.tasks, tid, "src/common.py")
    cli = ["--db", str(app.db.path)]
    calls = []
    original = _LocalAppClient.request

    def trace(client, method, url, payload=None):
        calls.append((method, url, payload))
        return original(client, method, url, payload)

    monkeypatch.setattr(_LocalAppClient, "request", trace)
    options = ["--exclusive-paths", "src/common.py", "docs/a file", "--lease-seconds", "300",
               "--exclusive-paths", "./src/common.py,docs/b"]
    assert main([*cli, *CLAIM, *options]) == 0
    receipt = json.loads(capsys.readouterr().out)
    expected = ["src/common.py", "docs/a file", "docs/b"]
    assert receipt["exclusive_paths"] == receipt["task"]["reserved_paths"] == expected
    assert receipt["task"]["context"]["claim_exclusive_paths"] == expected
    assert [c[1] for c in calls] == ["/v1/projects/demo/guide?compact=true", "/v1/projects/demo/tasks/T-1/claim"]
    assert calls[-1][2]["exclusive_paths"] == expected and calls[-1][2]["lease_seconds"] == 300
    calls.clear()
    # A plain plan overlapping a real lock is still eligible to start.
    assert main([*cli, *CLAIM, "--id", "T-2", "--owner", "worker-2"]) == 0
    other = json.loads(capsys.readouterr().out)
    assert "exclusive_paths" not in other and other["task"]["reserved_paths"] == []
    assert len(calls) == 1 and "exclusive_paths" not in calls[0][2]
    assert main([*cli, "task", "release-paths", "--project", "demo", "--id", "T-1",
                 "--paths", "src/common.py", "--claim-token", app.tasks.get("demo", "T-1").claim_token]) == 0
    released = json.loads(capsys.readouterr().out)
    assert released["released_paths"] == ["src/common.py"]
    assert released["task"]["reserved_paths"] == expected[1:]
    assert app.tasks.get("demo", "T-1").planned_paths == ("src/common.py",)


def test_worktree_claim_confirms_lock_without_expanding_author_plan(tmp_path, monkeypatch, capsys):
    _, mirror = _init_bare_and_mirror(tmp_path)
    monkeypatch.chdir(mirror)
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = tmp_path / "mirrors.json"
    register_local_mirror("demo", mirror, registry_path=registry)
    app = make_app(tmp_path, PARALLEL)
    add(app.tasks, "T-1", "README.md")
    assert main(["--db", str(app.db.path), *CLAIM, "--exclusive-paths", "src/generated",
                 "--worktree", "--worktree-dir", str(tmp_path / "trees"), "--mirrors-file", str(registry)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["claim_bound"] and Path(receipt["worktree_path"]).is_dir()
    assert receipt["exclusive_paths"] == ["src/generated"]
    assert receipt["context"]["exclusive_paths"] == ["src/generated"]
    assert receipt["context"]["paths"] == []
    assert app.tasks.get("demo", "T-1").planned_paths == ("README.md",)


@pytest.mark.parametrize("caps", [None, {}, {"parallel_paths": False}, {"parallel_paths": "true"},
                                  {"parallel_paths": True}, {"parallel_paths": True, "exclusive_requests": "true"}])
def test_old_or_disabled_server_gets_no_claim_post(tmp_path, monkeypatch, capsys, caps):
    app = make_app(tmp_path)
    add(app.tasks, "T-1", "src/a")
    calls = []

    def old_server(self, method, url, payload=None):
        calls.append((method, url))
        assert method == "GET"
        return {} if caps is None else {"path_capabilities": caps}

    monkeypatch.setattr(_LocalAppClient, "request", old_server)
    assert main(["--db", str(app.db.path), *CLAIM, "--exclusive-paths", "src/a"]) == 2
    msg = json.loads(capsys.readouterr().err)["message"]
    assert "No claim was submitted" in msg
    assert ("exclusive requests" if caps and caps.get("parallel_paths") is True else "parallel_paths") in msg
    assert calls == [("GET", "/v1/projects/demo/guide?compact=true")]
    assert app.tasks.get("demo", "T-1").state == "ready"


@pytest.mark.parametrize("missing", ["context", "reserved_paths"])
def test_unconfirmed_claim_receipt_never_implies_an_exclusive_lease(tmp_path, monkeypatch, capsys, missing):
    app = make_app(tmp_path, PARALLEL)
    add(app.tasks, "T-1", "src/a")
    original = _LocalAppClient.request

    def inconsistent_server(client, method, url, payload=None):
        resp = original(client, method, url, payload)
        if method == "POST":
            del resp["task"][missing]
        return resp

    monkeypatch.setattr(_LocalAppClient, "request", inconsistent_server)
    assert main(["--db", str(app.db.path), *CLAIM, "--exclusive-paths", "src/a", "--worktree"]) == 1
    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert error["code"] == "exclusive_paths_unconfirmed" and error["claim_active"]
    assert "task show" in error["next_action"] and not captured.out
    assert app.tasks.get("demo", "T-1").claim_token not in captured.err


@pytest.mark.parametrize("bad", ["src/a", None, [".", "src/a"], ["../other"], ["src/*"]])
def test_api_rejects_bad_exclusive_paths_without_claiming(tmp_path, bad):
    app = make_app(tmp_path, PARALLEL)
    add(app.tasks, "T-1", "src/a")
    res = post(app, "/v1/projects/demo/tasks/T-1/claim",
               {"harness": "human", "owner_thread": "worker", "exclusive_paths": bad})
    assert res.status == 400
    assert app.tasks.get("demo", "T-1").state == "ready"


@pytest.mark.parametrize("enabled", [False, True])
def test_guide_describes_only_enabled_claim_capabilities(tmp_path, enabled):
    app = make_app(tmp_path, PARALLEL if enabled else {"tasks": {"path_mode": "adaptive"}})
    for query in ({}, {"compact": "true"}):
        guide = app.dispatch("GET", "/v1/projects/demo/guide", query=query).body
        assert "--exclusive-paths" not in guide["markdown"]
        assert guide["path_capabilities"].get("exclusive_requests", False) is enabled
        assert guide["path_capabilities"].get("parallel_paths", False) is enabled
        assert "--exclusive-paths" not in guide["commands"]["claim_worktree"]
    if not enabled:
        add(app.tasks, "T-1", "src/a")
        response = post(app, "/v1/projects/demo/tasks/T-1/claim",
                        {"harness": "human", "owner_thread": "worker", "exclusive_paths": ["src/one"]})
        assert response.status == 400 and app.tasks.get("demo", "T-1").state == "ready"


def test_exclusive_paths_option_does_not_consume_claim_flags():
    args = build_parser().parse_args([*CLAIM, "--exclusive-paths", "a", "b", "--worktree", "--author-model", "m"])
    assert args.exclusive_paths == ["a", "b"] and args.worktree is True and args.author_model == "m"
