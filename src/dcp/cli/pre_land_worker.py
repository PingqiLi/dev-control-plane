"""Bounded pull-worker scheduling and disposable candidate checkouts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..core import ValidationError
from ..core.schema import check_git_sha, check_sha256
from ..executors.local_sandbox import _terminate_pg
from .daemon_mirror import compact_repo_if_needed, parse_pack_threshold

IDLE_POLL_SECONDS = 15.0


def maybe_compact_preland_workdir(workdir: Path) -> dict | None:
    """Compact accumulated candidate packfiles once concurrent pre-land slots have drained."""
    threshold = parse_pack_threshold("DCP_PRELAND_GC_PACK_THRESHOLD")
    if threshold <= 0:
        return None
    return compact_repo_if_needed(Path(workdir), pack_threshold=threshold)


def drain_pre_land_slots(args, claim, review):
    """Refill completed slots immediately and probe one idle slot while peers run."""
    slots = min(args.concurrency, args.max_jobs)
    results = {f"{args.worker_id}-s{i}": [] for i in range(1, slots + 1)}
    git_lock = threading.Lock()
    pending = {}
    reviewing = set()
    idle = deque()
    remaining = args.max_jobs

    def submit(worker_id):
        nonlocal remaining
        remaining -= 1
        pending[pool.submit(claim, worker_id)] = worker_id

    with ThreadPoolExecutor(max_workers=slots) as pool:
        for worker_id in results:
            submit(worker_id)
        while pending:
            timeout = IDLE_POLL_SECONDS if reviewing and idle and remaining else None
            done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                submit(idle.popleft())
                continue
            for future in done:
                worker_id = pending.pop(future)
                was_review = future in reviewing
                reviewing.discard(future)
                try:
                    result = future.result()
                except Exception as exc:
                    # A lost response may have consumed a lease. Retire this slot and its reservation.
                    results[worker_id].append({"worker_id": worker_id, "error": f"{type(exc).__name__}: {exc}"})
                    continue
                if was_review:
                    results[worker_id].append(result)
                    if remaining:
                        submit(worker_id)
                elif result is None:
                    remaining += 1
                    idle.append(worker_id)
                else:
                    job = pool.submit(review, worker_id, result, git_lock)
                    pending[job] = worker_id
                    reviewing.add(job)

    flat = [result for batch in results.values() for result in batch]
    if flat and getattr(args, "workdir", None):
        maybe_compact_preland_workdir(args.workdir)
    return flat


def _check_claim(cancel):
    if cancel.is_set():
        raise TimeoutError("pre-land claim expired or changed during checkout")


def _fetch(git, ref, cancel):
    """Fetch objects only. Concurrent slots must not update shared refs or FETCH_HEAD."""
    _check_claim(cancel)
    cmd = [*git, "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
           "--no-write-commit-graph", "--no-prune", "--no-recurse-submodules", "--refmap=", "origin", ref]
    with subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}) as proc:
        while True:
            try:
                return proc.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    # A stalled transport (including ssh and index-pack) must not outlive its lease.
                    try:
                        _terminate_pg(proc.pid)
                    except PermissionError:
                        # macOS may report EPERM on the second signal after the group exits.
                        if proc.poll() is None:
                            proc.kill()
                    raise TimeoutError("pre-land claim expired or changed during fetch") from None


def _ensure_commit(git, sha, cancel, *, ref=None, required=True):
    def present():
        _check_claim(cancel)
        return subprocess.run([*git, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0

    if present():
        return
    if ref:
        _fetch(git, ref, cancel)
        if present():
            return
    _fetch(git, sha, cancel)
    if not present() and required:
        raise RuntimeError(f"pre-land fetch did not provide commit {sha}")


@contextmanager
def candidate_checkout(workdir, job, git_lock, cancel):
    git = ["git", "-C", str(workdir)]
    base = check_git_sha(job["authoritative_base_sha"], "authoritative_base_sha")
    head = check_git_sha(job["commit_sha"], "commit_sha")
    fp = check_sha256(job["fingerprint"], "fingerprint")
    ref = f"refs/dcp/pre-land/{fp[:16]}"
    if job["git_ref"] != ref:
        raise ValidationError("candidate ref does not match fingerprint")

    _ensure_commit(git, head, cancel, ref=ref)
    _ensure_commit(git, base, cancel)
    prior = job.get("prior_review_commit_sha")
    if isinstance(prior, str) and prior.strip():
        try:
            prior = check_git_sha(prior.strip(), "prior_review_commit_sha")
        except ValidationError:
            prior = None
        if prior:
            previous_ref = ref + "-prev" if job.get("prior_review_git_ref") == ref + "-prev" else None
            _ensure_commit(git, prior, cancel, ref=previous_ref, required=False)

    # Only worktree metadata needs serialization. Never prune unrelated worktrees.
    metadata_lock = git_lock if git_lock is not None else nullcontext()
    with tempfile.TemporaryDirectory(prefix="dcp-preland-wt-") as temp:
        tree = Path(temp).resolve() / "candidate"
        with metadata_lock:
            _check_claim(cancel)
            subprocess.run([*git, "worktree", "add", "--detach", str(tree), head], check=True, capture_output=True)
        try:
            _check_claim(cancel)
            yield tree, base, head
        finally:
            with metadata_lock:
                subprocess.run([*git, "worktree", "remove", "--force", str(tree)], check=True, capture_output=True)
