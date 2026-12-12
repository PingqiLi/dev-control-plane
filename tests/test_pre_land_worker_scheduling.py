"""Exercise the pull worker with late arrivals and independent Git transfers."""

import importlib
import json
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from dcp.core import ValidationError
from dcp.server.worker import ReviewCancellation
from test_land_fencing import _git
from test_pre_land_shadow_review import candidate
from test_pre_land_worker_concurrency import worker_args

cli = importlib.import_module("dcp.cli.main")


def test_late_job_starts_while_first_review_is_still_running(tmp_path, monkeypatch, capsys):
    first = threading.Event()
    empty = threading.Event()
    second = threading.Event()
    lock = threading.Lock()
    claims = []
    # Use the production command and keep both claims inside the original two-job budget.
    monkeypatch.setattr("dcp.cli.pre_land_worker.IDLE_POLL_SECONDS", .02)

    def request(method, path, payload):
        assert path.endswith("/claim")
        with lock:
            claims.append(payload["worker_id"])
            if len(claims) == 1:
                return {"claimed": True, "job": 1}
            if len(claims) == 2:
                empty.set()
                return {"claimed": False}
            return {"claimed": True, "job": 2}

    def run_job(client, path, args, claim, worker_id, git_lock):
        if claim["job"] == 1:
            first.set()
            assert empty.wait(2) and second.wait(2), "idle slot never polled for the next candidate"
        else:
            assert first.wait(2)
            second.set()
        return {"worker_id": worker_id, "job": claim["job"]}

    monkeypatch.setattr(cli, "_run_pre_land_job", run_job)
    args = worker_args(tmp_path, "--drain", "--concurrency", "2", "--max-jobs", "2")
    assert cli._dispatch_command(args, SimpleNamespace(request=request)) == 0
    results = json.loads(capsys.readouterr().out)["results"]
    assert sorted(r.get("job", 0) for r in results) == [1, 2], results
    assert len(claims) == 3 and claims[0] != claims[1] == claims[2]


def _claim(base, head, digit):
    fp = digit * 64
    return {"job": {"fingerprint": fp, "git_ref": f"refs/dcp/pre-land/{fp[:16]}",
                    "authoritative_base_sha": base, "commit_sha": head, "candidate_tree_oid": "a" * 40},
            "project_config": {}, "task_packet": {}}


def _stall_origin(tmp_path, clone):
    """Hold an actual upload-pack open without affecting any other repository."""
    marker = tmp_path / "started"
    release = tmp_path / "release"
    helper = tmp_path / "upload-pack"
    helper.write_text(f"""#!/bin/sh
if mkdir {shlex.quote(str(marker))} 2>/dev/null; then
    while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.05; done
fi
exec git-upload-pack "$@"
""")
    helper.chmod(0o755)
    _git(clone, "config", "remote.origin.uploadpack", shlex.quote(str(helper)))
    return marker, release


def _wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert path.exists()


@pytest.mark.parametrize("cached", [True, False])
def test_slow_fetch_does_not_block_other_checkout_or_cleanup(candidate, tmp_path, monkeypatch, cached):
    _, _, bare, _, base, head = candidate
    clone = tmp_path / "worker"
    _git(tmp_path, "clone", "--no-local", "--depth=1", "-b", "main", str(bare), str(clone))
    fast_head = base if cached else _git(bare, "rev-parse", head + "^")
    fast = _claim(base, fast_head, "b")
    _git(bare, "update-ref", fast["job"]["git_ref"], fast_head)
    slow = _claim(base, head, "a")
    _git(bare, "update-ref", slow["job"]["git_ref"], head)
    marker, release = _stall_origin(tmp_path, clone)
    sentinel = clone / ".git" / "FETCH_HEAD"
    sentinel.write_text("unrelated fetch\n")
    lock = threading.Lock()
    trees = []

    def review(workdir, head_sha, **kwargs):
        assert _git(workdir, "rev-parse", "HEAD") == head_sha
        trees.append(workdir)
        return head_sha

    monkeypatch.setattr(cli, "run_pre_land_candidate_review", review)
    cancel = ReviewCancellation(threading.Event(), time.monotonic() + 12)
    with ThreadPoolExecutor(max_workers=2) as pool:
        blocked = pool.submit(cli._review_pulled_candidate, clone, slow, lock, cancel=cancel)
        try:
            _wait_for(marker)
            ready = pool.submit(cli._review_pulled_candidate, clone, fast, lock, cancel=cancel)
            assert ready.result(timeout=3) == fast_head
            assert len(trees) == 1 and not trees[0].exists()
        finally:
            release.touch()
        assert blocked.result(timeout=5) == head
    assert sentinel.read_text() == "unrelated fetch\n"
    assert all(not tree.exists() for tree in trees)
    assert _git(clone, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("reason", ["expired", "revoked"])
def test_fetch_stops_when_claim_ends(candidate, tmp_path, monkeypatch, reason):
    _, _, bare, _, base, head = candidate
    clone = tmp_path / "worker"
    _git(tmp_path, "clone", "--no-local", "--single-branch", str(bare), str(clone))
    claim = _claim(base, head, "c")
    _git(bare, "update-ref", claim["job"]["git_ref"], head)
    marker, release = _stall_origin(tmp_path, clone)
    parent = threading.Event()
    cancel = ReviewCancellation(parent, time.monotonic() + 15)
    monkeypatch.setattr(cli, "run_pre_land_candidate_review", lambda **kw: pytest.fail("review after cancellation"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cli._review_pulled_candidate, clone, claim, cancel=cancel)
        try:
            _wait_for(marker)
            if reason == "expired":
                cancel.deadline = time.monotonic()
            else:
                parent.set()
            with pytest.raises(TimeoutError, match="claim"):
                future.result(timeout=3)
        finally:
            release.touch()
    assert _git(clone, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_invalid_ref_is_rejected_before_git(tmp_path):
    claim = _claim("a" * 40, "b" * 40, "c")
    claim["job"]["git_ref"] = "refs/heads/main"
    cancel = ReviewCancellation(threading.Event(), time.monotonic() + 10)
    with pytest.raises(ValidationError, match="fingerprint"):
        cli._review_pulled_candidate(tmp_path, claim, cancel=cancel)
