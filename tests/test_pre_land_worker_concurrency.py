"""Concurrent pull workers share a claim budget and git metadata, with a checkout per review."""

import importlib
import json
import threading
from unittest.mock import Mock

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import _dispatch_command, build_parser
from dcp.core import ValidationError
from test_land_fencing import _git
from test_pre_land_remote_pull import pass_review, seed_job
from test_pre_land_shadow_review import candidate


cli = importlib.import_module("dcp.cli.main")


@pytest.fixture
def queued_candidates(candidate, tmp_path):
    app, _, bare, author, base, head = candidate
    clone = tmp_path / "worker"
    _git(tmp_path, "clone", "--no-local", "--single-branch", str(bare), str(clone))
    tree = _git(author, "rev-parse", "HEAD^{tree}")
    for index in range(5):
        fp = str(index) * 64
        ref = f"refs/dcp/pre-land/{fp[:16]}"
        _git(bare, "update-ref", ref, head)
        seed_job(app, fp, task_id=f"T-{index}", task_packet={"task_id": f"T-{index}", "index": index}, created_at=index,
                 authoritative_base_sha=base, commit_sha=head, candidate_tree_oid=tree, git_ref=ref)
    return _LocalAppClient(app), clone


def worker_args(workdir, *flags):
    return build_parser().parse_args(["acceptance", "pre-land-worker", "--project", "demo",
                                      "--workdir", str(workdir), "--worker-id", "desk", *flags])


def test_drain_reviews_in_parallel_with_shared_budget(queued_candidates, monkeypatch, capsys):
    client, clone = queued_candidates
    original_tree_list = _git(clone, "worktree", "list", "--porcelain")
    barrier = threading.Barrier(3, timeout=5)
    checkouts = {}
    heartbeats = [threading.Event() for _ in range(5)]
    request = client.request

    def trace(method, path, payload=None):
        response = request(method, path, payload)
        if path.endswith("/heartbeat"):
            index = int(path.split("/")[-2][0])
            heartbeats[index].set()  # The server accepted this slot's lease and token.
        return response

    def review(workdir, task_packet, candidate_tree_oid, **kwargs):
        index = task_packet["index"]
        checkouts[index] = workdir
        assert _git(workdir, "rev-parse", "HEAD^{tree}") == candidate_tree_oid
        assert (workdir / "last.txt").read_text() == "last hunk\n"
        assert not workdir.stat().st_mode & 0o222
        if index < 3:
            barrier.wait()
        assert heartbeats[index].wait(5)
        return pass_review(task_id=task_packet["task_id"])

    monkeypatch.setattr(client, "request", trace)
    monkeypatch.setattr(cli, "run_pre_land_candidate_review", review)
    args = worker_args(clone, "--drain", "--max-jobs", "4", "--concurrency", "3", "--heartbeat-seconds", "0.05")
    assert _dispatch_command(args, client) == 0
    summary = json.loads(capsys.readouterr().out)
    assert all("report" in result for result in summary["results"]), summary
    reports = [result["report"] for result in summary["results"]]
    assert summary == {"project_id": "demo", "worker_id": "desk", "processed": 4, "results": summary["results"]}
    assert len(reports) == 4
    assert {r["worker_id"] for r in reports} == {"desk-s1", "desk-s2", "desk-s3"}
    assert all(r["verdict"] == "pass" for r in reports)
    assert set(checkouts) == {0, 1, 2, 3}
    assert len(set(checkouts.values())) == 4
    assert all(not tree.parent.exists() for tree in checkouts.values())
    assert _git(clone, "worktree", "list", "--porcelain") == original_tree_list
    status = client.request("GET", "/v1/projects/demo/pre-land-reviews")
    assert status["queue_counts"] == {"completed": 4, "pending": 1, "failed": 0, "claimed": 0}


@pytest.mark.parametrize("flags", [[], ["--once"]])
def test_single_job_keeps_worker_id(queued_candidates, monkeypatch, capsys, flags):
    client, clone = queued_candidates
    monkeypatch.setattr(cli, "run_pre_land_candidate_review", lambda **kw: pass_review(task_id=kw["task_packet"]["task_id"]))
    assert _dispatch_command(worker_args(clone, "--concurrency", "3", *flags), client) == 0
    summary = json.loads(capsys.readouterr().out)
    result, = summary["results"]
    assert summary["processed"] == 1
    assert result["report"]["worker_id"] == summary["worker_id"] == "desk"
    assert result["report"]["verdict"] == "pass"


@pytest.mark.parametrize("value", [0, -1, 9, True, 1.5])
def test_invalid_concurrency(tmp_path, value):
    args = worker_args(tmp_path)
    args.concurrency = value
    client = Mock()
    with pytest.raises(ValidationError, match="--concurrency"):
        _dispatch_command(args, client)
    client.request.assert_not_called()


@pytest.mark.parametrize("failed_call", ["claim", "report"])
def test_drain_isolates_slot_errors(queued_candidates, monkeypatch, capsys, failed_call):
    client, clone = queued_candidates
    original_tree_list = _git(clone, "worktree", "list", "--porcelain")
    request = client.request
    checkouts = []

    def review(workdir, task_packet, **kwargs):
        checkouts.append(workdir)
        return pass_review(task_id=task_packet["task_id"])

    def fail_one_slot(method, path, payload=None):
        response = request(method, path, payload)
        if payload["worker_id"] == "desk-s1" and path.endswith("/" + failed_call):
            raise OSError(f"lost {failed_call} response")
        return response

    monkeypatch.setattr(client, "request", fail_one_slot)
    monkeypatch.setattr(cli, "run_pre_land_candidate_review", review)
    args = worker_args(clone, "--drain", "--concurrency", "2", "--max-jobs", "3")
    assert _dispatch_command(args, client) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["processed"] == len(summary["results"]) == 3
    errors = [result for result in summary["results"] if "error" in result]
    assert errors == [{"worker_id": "desk-s1", "error": f"OSError: lost {failed_call} response"}]
    reports = [result["report"] for result in summary["results"] if "report" in result]
    assert [(r["worker_id"], r["verdict"]) for r in reports] == [("desk-s2", "pass")] * 2
    assert all(not tree.parent.exists() for tree in checkouts)
    assert _git(clone, "worktree", "list", "--porcelain") == original_tree_list


def test_empty_queue_stops_drain(tmp_path, capsys):
    client = Mock()
    client.request.return_value = {"claimed": False}
    assert _dispatch_command(worker_args(tmp_path, "--drain", "--concurrency", "3", "--max-jobs", "8"), client) == 0
    assert json.loads(capsys.readouterr().out) == {"project_id": "demo", "worker_id": "desk", "processed": 0, "results": []}
    assert 1 <= client.request.call_count <= 3


@pytest.mark.parametrize("include_stale_base", [False, True])
def test_purge_forwards_flag_and_emits_response(capsys, include_stale_base):
    command = ["acceptance", "pre-land-purge", "--project", "demo"]
    if include_stale_base:
        command.append("--include-stale-base")
    client = Mock()
    client.request.return_value = {"purged": 3}
    assert _dispatch_command(build_parser().parse_args(command), client) == 0
    client.request.assert_called_once_with("POST", "/v1/projects/demo/pre-land-reviews/purge-stale",
                                           {"include_stale_base": include_stale_base})
    assert json.loads(capsys.readouterr().out) == {"purged": 3}
