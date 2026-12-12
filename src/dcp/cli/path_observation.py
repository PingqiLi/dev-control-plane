"""Bounded, advisory worktree snapshots at existing CLI boundaries only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

from ..core.schema import canonical_bytes, check_branch_name, check_git_sha, check_safe_relpath, sha256_json
from ..core.tasks.path_observations import MAX_OBSERVATION_BYTES, MAX_OBSERVED_PATHS
from .client import _find_git_toplevel, _q, _read_project_from_local_config, _with_request_timeout
from .errors import BOUNDARY_ERRORS
from .workspace_guard import (
    _claim_identity, _claim_pointer_lock, _git_text, _resolve_git_meta_path, _subproc_env, atomic_write_json,
    load_json_dict, read_local_claim_state, resolve_canonical_remote,
)

_UNAVAILABLE = (*BOUNDARY_ERRORS, subprocess.SubprocessError, KeyError, TypeError)
_LOCAL_SECONDS = 2.0
_MAX_OUTPUT = MAX_OBSERVATION_BYTES * 2
_MAX_RETRY_DELAY = 60
_retry_clock = time.time


def _bounded_git(root, deadline, *args):
    """Stop parsing on a size or time limit. Never publish a partial listing."""
    env = _subproc_env()
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    cmd = ["git", "-C", str(root), "-c", "core.fsmonitor=false", *args]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as child:
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("snapshot deadline")
                    chunk = os.read(child.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > _MAX_OUTPUT:
                        raise ValueError("worktree path listing too large")
            if child.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("git cannot read this worktree")
            return bytes(output).decode("utf-8")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def _snapshot(root, target, commit=None):
    deadline = time.monotonic() + _LOCAL_SECONDS
    tip = _bounded_git(root, deadline, "rev-parse", "--verify", "HEAD").strip()
    check_git_sha(tip, "head")
    if commit is not None and commit != tip:
        raise ValueError("submitted commit differs from the bound worktree")
    # Use the existing local tracking ref. Never fetch or enter a submodule.
    base = _bounded_git(root, deadline, "merge-base", target, tip).strip()
    check_git_sha(base, "base")
    args = (tip,) if commit else ()
    diff = _bounded_git(root, deadline, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                        "--ignore-submodules=dirty", "--name-status", "-z", base, *args, "--")
    if diff and not diff.endswith("\0"):
        raise ValueError("incomplete status listing")
    names = diff.split("\0")[:-1]
    if len(names) % 2 or any(status not in ("A", "M", "D", "T") for status in names[::2]):
        raise ValueError("incomplete worktree changes")
    files = set(names[1::2])
    added = {p for code, p in zip(names[::2], names[1::2]) if code == "A"}
    if not commit:
        new = _bounded_git(root, deadline, "ls-files", "--others", "--exclude-standard", "-z", "--")
        if new and not new.endswith("\0"):
            raise ValueError("incomplete untracked listing")
        for name in new.split("\0")[:-1]:
            if name not in files:
                added.add(name)
                files.add(name)
    if len(files) > MAX_OBSERVED_PATHS:
        raise ValueError("too many files")
    for name in files:
        if (name != check_safe_relpath(name) or name == "." or ".git" in name.split("/")
                or "\\" in name or name.endswith("/")):
            raise ValueError("invalid observed path")
    report = {"paths": sorted(files), "added_paths": sorted(added)}
    if len(canonical_bytes({**report, "owner": "0" * 64})) > MAX_OBSERVATION_BYTES:
        raise ValueError("oversized path report")
    if _bounded_git(root, deadline, "rev-parse", "--verify", "HEAD").strip() != tip:
        raise ValueError("worktree moved")
    return report


def _target(root, branch):
    check_branch_name(branch)
    remote = resolve_canonical_remote(root)
    for ref in (f"refs/remotes/{remote}/{branch}", f"refs/heads/{branch}"):
        if _git_text(root, "rev-parse", "--verify", "--end-of-options", ref, timeout=1).returncode == 0:
            return ref
    raise ValueError("missing local target")


def _identity(client, claim, root):
    origin = (str(client.app.db.path.resolve()) if getattr(client, "is_local", False)
              else getattr(client, "base_url", None))
    if not origin:
        raise ValueError("unknown target")
    return sha256_json([_claim_identity(claim), origin, str(root)])


def _bound(client, pid, tid, token, cwd):
    if any(os.getenv(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        return None
    root = _find_git_toplevel((cwd or Path.cwd()).resolve())
    if not root or _read_project_from_local_config(root, root) not in (None, pid):
        return None
    claim = read_local_claim_state(root)
    if not token or not claim or (claim["project_id"], claim["task_id"], claim["claim_token"]) != (pid, tid, token):
        return None
    path = _resolve_git_meta_path("dcp-path-observation.json", root)
    if not path or not path.parent.is_dir():
        return None
    return root, path, _identity(client, claim, root)


def _refresh(client, pid, tid, token, offer, *, cwd=None, present=False, commit=None, initialize=False):
    if (not isinstance(offer, dict) or offer.get("version") != 1
            or offer.get("mode") != "adaptive" or offer.get("observations") is not True):
        return {}
    bound = _bound(client, pid, tid, token, cwd)
    if not bound:
        return {}
    root, cache_file, identity = bound
    project_branch = check_branch_name(offer["target_branch"])
    branch = _git_text(root, "symbolic-ref", "-q", "HEAD", timeout=1).stdout.strip()
    if not branch or branch == f"refs/heads/{project_branch}":
        return {}
    generation, revision = offer["owner_gen"], offer["revision"]
    with _claim_pointer_lock(cache_file, blocking=False):
        cache = load_json_dict(cache_file) if cache_file.is_file() else {}
        if cache.get("identity") != identity:
            cache = {"identity": identity, "branch": branch, "owner_gen": generation}
            atomic_write_json(cache_file, cache)
        elif cache.get("owner_gen") != generation or cache.get("branch") != branch:
            return {}
        if initialize:
            return {}
        report = _snapshot(root, _target(root, project_branch), commit)
        digest = sha256_json(report)
        present = present and bool(report["paths"])
        same = (cache.get("revision"), cache.get("digest")) == (revision, digest)
        if same:
            if cache.get("accepted") and (not present or cache.get("presented")):
                return {}
            # An earlier denial did not register the snapshot. The holder can
            # release it without changing our server revision or our local files.
            # A real land always gets a chance to recheck a denied observation.
            remaining = cache.get("retry_after", 0) - _retry_clock()
            if not commit and not cache.get("accepted") and 0 < remaining <= _MAX_RETRY_DELAY:
                return {}
        if not revision and not report["paths"]:
            return {}
        if _bound(client, pid, tid, token, root) != bound:
            return {}
        payload = {"claim_token": token, "expected_owner_gen": generation, "expected_revision": revision,
                   "present": present}
        if not same or not cache.get("accepted"):
            payload.update(report, complete=True)
        endpoint = f"/v1/projects/{_q(pid)}/tasks/{_q(tid)}/path-observations"
        response = _with_request_timeout(client, 3).request("POST", endpoint, payload)
        result = {}
        conflicts = response.get("conflicts") or []
        if offer.get("automatic_delivery") is True:
            conflicts = [
                {**item, "next_action": "DCP can wait for release at land. Follow the original delivery receipt."}
                if item.get("reason") == "path_lease_conflict" and not item.get("holder_operation_id") else item
                for item in conflicts
            ]
        conflict_hash = sha256_json(conflicts)
        if conflicts and (not same or conflict_hash != cache.get("conflict_hash")):
            result["conflicts"] = conflicts
        if present and response.get("compound_lessons"):
            result["compound_lessons"] = response["compound_lessons"]
        accepted = response["accepted"] is True
        previous_delay = cache.get("delay", 0) if same else 0
        delay = 0 if accepted else min(_MAX_RETRY_DELAY, max(5, 2 * previous_delay))
        cache.update(digest=digest, revision=response["revision"], accepted=accepted,
                     presented=present and accepted, conflict_hash=conflict_hash,
                     delay=delay, retry_after=_retry_clock() + delay if delay else 0)
        try:
            atomic_write_json(cache_file, cache)
        except OSError:
            pass  # The author must still see any checks the server already returned.
        return result


def refresh(client, pid, tid, token, offer, **kwargs):
    """Discovery is optional. A failure never clears a prior report or blocks land."""
    try:
        return _refresh(client, pid, tid, token, offer, **kwargs)
    except _UNAVAILABLE:
        return {}


def before_land(client, pid, args, commit):
    """Read the current capability and owner before sending any local path names."""
    try:
        bound = _bound(client, pid, args.task_id, args.claim_token, None)
        if not bound or not bound[1].is_file() or load_json_dict(bound[1]).get("identity") != bound[2]:
            return
        scope = f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}"
        reply = _with_request_timeout(client, 2).request("GET", scope + "/spec-rev?path_observation=1")
        if (reply.get("project_id"), reply.get("task_id"), reply.get("claim_token")) != (
                pid, args.task_id, args.claim_token):
            return
        delta = refresh(client, pid, args.task_id, args.claim_token, reply.get("path_observation"),
                        present=True, commit=commit)
        if delta:
            print(json.dumps({"path_advisory": delta}, ensure_ascii=False), file=sys.stderr, flush=True)
    except _UNAVAILABLE:
        return
