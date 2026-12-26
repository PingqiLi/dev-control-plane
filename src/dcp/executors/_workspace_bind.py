"""Fail-closed incremental bind-access helpers for Warm Worktree reuse."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..core.schema import check_git_sha

BIND_MARKER_FILENAME = ".dcp-bind-uid"
_MARKER_VERSION = 1


@dataclass(frozen=True)
class BindMarker:
    uid: int
    gid: int
    head_sha: str
    source_name: str


def consume_bind_marker(work_dir: Path) -> BindMarker | None:
    """Read and immediately remove the warm-worktree bind marker (fail-closed on interruption)."""
    marker_path = work_dir / BIND_MARKER_FILENAME
    raw: str | None = None
    try:
        info = os.lstat(marker_path)
        if not stat.S_ISREG(info.st_mode):
            return None
        raw = marker_path.read_text(encoding="utf-8")
    except OSError:
        return None
    finally:
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass

    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != _MARKER_VERSION:
            return None
        uid = data.get("uid")
        gid = data.get("gid")
        head_sha = data.get("head_sha")
        source_name = data.get("source_name")
        if (
            type(uid) is not int
            or type(gid) is not int
            or not isinstance(head_sha, str)
            or not isinstance(source_name, str)
            or not source_name
        ):
            return None
        check_git_sha(head_sha, "bind_marker.head_sha")
        return BindMarker(uid=uid, gid=gid, head_sha=head_sha, source_name=source_name)
    except Exception:
        return None


def write_bind_marker(work_dir: Path, marker: BindMarker) -> None:
    """Atomically persist the warm-worktree bind marker after permissions succeed."""
    payload = json.dumps(
        {
            "version": _MARKER_VERSION,
            "uid": marker.uid,
            "gid": marker.gid,
            "head_sha": marker.head_sha,
            "source_name": marker.source_name,
        },
        sort_keys=True,
    )
    tmp = work_dir / f".{BIND_MARKER_FILENAME}.{uuid.uuid4().hex[:8]}"
    try:
        tmp.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp, work_dir / BIND_MARKER_FILENAME)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_worktree_head_and_dirty(source_dir: Path) -> tuple[str | None, tuple[str, ...] | None]:
    """Return `(head_sha, dirty_tracked_paths)` for a warm worktree prior to checkout."""
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if head_proc.returncode != 0:
            return None, None
        head_sha = check_git_sha(head_proc.stdout.strip(), "worktree_head")
        dirty_proc = subprocess.run(
            ["git", "-C", str(source_dir), "diff", "--no-renames", "--name-only", "-z", "HEAD", "--"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if dirty_proc.returncode != 0:
            return head_sha, None
        dirty = tuple(sorted(os.fsdecode(p) for p in dirty_proc.stdout.split(b"\0") if p))
        return head_sha, dirty
    except Exception:
        return None, None


def diff_commit_paths(source_dir: Path, prev_sha: str, new_sha: str) -> tuple[str, ...] | None:
    """Compute changed tracked paths between `prev_sha` and `new_sha`, or None on error."""
    if prev_sha == new_sha:
        return ()
    try:
        proc = subprocess.run(
            ["git", "-C", str(source_dir), "diff", "--no-renames", "--name-only", "-z", prev_sha, new_sha, "--"],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return tuple(sorted(os.fsdecode(p) for p in proc.stdout.split(b"\0") if p))
    except Exception:
        return None


def grant_incremental_bind_access(
    source_dir: Path,
    rel_paths: Iterable[str],
    uid: int,
    gid: int,
    *,
    grant_stat: Callable[..., None],
    grant_tree: Callable[..., None],
) -> None:
    """Grant container bind permissions incrementally to `source_dir`, `.git` (ro), and changed paths."""
    src_str = os.fspath(source_dir)
    root_info = os.lstat(src_str)
    grant_stat(src_str, root_info, uid, gid, writable=True)
    if not stat.S_ISDIR(root_info.st_mode):
        return

    dot_git = source_dir / ".git"
    try:
        dot_git_info = os.lstat(dot_git)
        if not stat.S_ISLNK(dot_git_info.st_mode):
            grant_stat(dot_git, dot_git_info, uid, gid, writable=False)
    except FileNotFoundError:
        pass

    visited_dirs: set[str] = {src_str}
    for raw_rel in rel_paths:
        rel = raw_rel.strip("/")
        if not rel or rel == ".git" or rel.startswith(".git/"):
            continue
        parts = PurePosixPath(rel).parts
        if not parts or any(p in ("", ".", "..") for p in parts):
            continue
        cur = source_dir
        for idx, part in enumerate(parts):
            cur = cur / part
            cur_str = os.fspath(cur)
            is_last = idx == len(parts) - 1
            if not is_last and cur_str in visited_dirs:
                continue
            try:
                info = os.lstat(cur_str)
            except FileNotFoundError:
                break
            st_mode = info.st_mode
            if stat.S_ISLNK(st_mode):
                break  # Never follow or modify symlinks into the host filesystem.
            if stat.S_ISDIR(st_mode):
                if is_last:
                    grant_tree(cur, uid, gid, writable=True, readonly_file=dot_git)
                else:
                    grant_stat(cur_str, info, uid, gid, writable=True)
                visited_dirs.add(cur_str)
            elif is_last and stat.S_ISREG(st_mode):
                grant_stat(cur_str, info, uid, gid, writable=True)
            elif not is_last:
                break
