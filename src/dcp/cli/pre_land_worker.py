"""Bounded pull-worker scheduling and disposable candidate checkouts."""

from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..core import ValidationError
from ..core.schema import check_git_sha, check_sha256
from ..executors.local_sandbox import _terminate_pg
from .daemon_mirror import _resolve_git_dir, compact_repo_if_needed, parse_pack_threshold, repo_gc_lock_path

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


@contextmanager
def _shared_gc_lock(workdir: Path, cancel):
    """Hold a shared flock on the repo GC lock so concurrent `dcp mirror gc` cannot prune in-flight objects."""
    if _resolve_git_dir(workdir) is None:
        yield
        return
    lock_path = repo_gc_lock_path(workdir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        while True:
            _check_claim(cancel)
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _ensure_commit(git, sha, cancel, *, ref=None, required=True) -> bool:
    def present():
        _check_claim(cancel)
        return subprocess.run([*git, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0

    if present():
        return True
    if ref:
        _fetch(git, ref, cancel)
        if present():
            return True
    _fetch(git, sha, cancel)
    if present():
        return True
    if required:
        raise RuntimeError(f"pre-land fetch did not provide commit {sha}")
    return False


@contextmanager
def candidate_checkout(workdir, job, git_lock, cancel):
    workdir_path = Path(workdir).expanduser().resolve()
    git = ["git", "-C", str(workdir_path)]
    base = check_git_sha(job["authoritative_base_sha"], "authoritative_base_sha")
    head = check_git_sha(job["commit_sha"], "commit_sha")
    fp = check_sha256(job["fingerprint"], "fingerprint")
    ref = f"refs/dcp/pre-land/{fp[:16]}"
    if job["git_ref"] != ref:
        raise ValidationError("candidate ref does not match fingerprint")

    prior = job.get("prior_review_commit_sha")
    prior_sha: str | None = None
    if isinstance(prior, str) and prior.strip():
        try:
            prior_sha = check_git_sha(prior.strip(), "prior_review_commit_sha")
        except ValidationError:
            prior_sha = None

    metadata_lock = git_lock if git_lock is not None else nullcontext()
    slot_id = f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    keep_refs: list[str] = []

    def _pin(name: str, sha: str) -> None:
        keep_ref = f"refs/dcp-inflight/{slot_id}/{name}"
        with metadata_lock:
            _check_claim(cancel)
            res = subprocess.run([*git, "update-ref", keep_ref, sha], capture_output=True, text=True)
            if res.returncode == 0:
                keep_refs.append(keep_ref)

    def _unpin_all() -> None:
        if not keep_refs:
            return
        with metadata_lock:
            for keep_ref in reversed(keep_refs):
                subprocess.run([*git, "update-ref", "-d", keep_ref], capture_output=True, check=False)
            keep_refs.clear()

    with _shared_gc_lock(workdir_path, cancel):
        try:
            _ensure_commit(git, head, cancel, ref=ref)
            _pin("head", head)
            _ensure_commit(git, base, cancel)
            _pin("base", base)
            if prior_sha:
                previous_ref = ref + "-prev" if job.get("prior_review_git_ref") == ref + "-prev" else None
                if _ensure_commit(git, prior_sha, cancel, ref=previous_ref, required=False):
                    _pin("prior", prior_sha)

            # Only worktree metadata needs serialization. Never prune unrelated worktrees.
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
        finally:
            _unpin_all()
