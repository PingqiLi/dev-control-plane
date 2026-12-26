"""Safe worktree reclamation helpers: landed-head tracking, fast ignored-dir staging, orphan sweeps & throttled auto-GC.

Design invariants:
- Pure Python standard library only (zero heavy `dcp.server`/`dcp.core` imports).
- Never deletes dirty, locked, active-cwd, or unlanded worktrees.
- Staging ignored heavy directories (e.g. `.venv`, `node_modules`) before `git worktree remove`
  happens only after confirming a clean working tree inside `checkout_lock`, and rolls back
  atomically if Git removal fails.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from typing import Any

DEFAULT_AUTO_GC_INTERVAL_SECONDS = 6 * 3600.0
DEFAULT_AUTO_GC_LANDED_GRACE_SECONDS = 600.0
DEFAULT_AUTO_GC_FRESH_GRACE_SECONDS = 1800.0
DEFAULT_ORPHAN_MIN_AGE_SECONDS = 24 * 3600.0
DEFAULT_TRASH_MIN_AGE_SECONDS = 3600.0
DEFAULT_STALE_SESSION_MAX_AGE_SECONDS = 7 * 86400.0
TRASH_PREFIX = ".dcp-gc-trash-"
HEAVY_IGNORED_DIR_NAMES: tuple[str, ...] = (
    ".venv",
    "node_modules",
    ".tox",
    ".nox",
    "target",
    ".next",
    ".nuxt",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)
_PROTECTED_PARENT_NAMES = frozenset({"dcp-worktrees", "worktrees", "tmp", "T", "temp"})
_LANDED_MARKER_NAME = "dcp-landed.json"


def _utc_now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rm_readonly(func, path: str, _exc) -> None:
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.islink(parent) and os.path.exists(parent):
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        if not os.path.islink(path) and os.path.exists(path):
            os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        func(path)
    except OSError:
        pass


def safe_rmtree(path: Path) -> bool:
    """Remove a directory tree, relaxing read-only file/dir modes when necessary."""
    if not os.path.lexists(path):
        return True
    try:
        shutil.rmtree(path, onexc=_rm_readonly)
    except OSError:
        return not os.path.lexists(path)
    return not os.path.lexists(path)


def linked_worktree_root(cwd: Path | None = None) -> Path | None:
    """Return the resolved linked-worktree root containing `cwd`, or None for primary/non-git dirs."""
    from .workspace_guard import _git_text, resolve_primary_repo_root

    try:
        target = (cwd or Path.cwd()).expanduser().resolve()
        if not target.is_dir():
            return None
        top = _git_text(target, "rev-parse", "--show-toplevel", timeout=3)
        if top.returncode != 0 or not top.stdout.strip():
            return None
        wt_root = Path(top.stdout.strip()).resolve()
        _, is_linked = resolve_primary_repo_root(wt_root)
        return wt_root if is_linked else None
    except Exception:
        return None


def add_mirror_sync_gc_options(parser: Any) -> None:
    """Attach landed-worktree tracking and auto-GC flags to `dcp mirror sync`."""
    parser.add_argument("--land-worktree", dest="land_worktree", default=None, help="linked worktree path landed by --wait-op")
    parser.add_argument("--land-commit", dest="land_commit", default=None, help="commit SHA landed by --wait-op")
    parser.add_argument("--no-auto-gc", dest="no_auto_gc", action="store_true", help="skip periodic throttled worktree GC")


def add_worktree_gc_options(parser: Any, *, default_stale_commits: int) -> None:
    """Register CLI flags for `dcp worktree gc` without inflating `build_parser`."""
    parser.add_argument("--project", default=None, help="target project ID (defaults to all registered mirrors)")
    parser.add_argument(
        "--stale-commits",
        type=int,
        default=default_stale_commits,
        help=f"behind-commit threshold for stale clean worktrees (default: {default_stale_commits})",
    )
    parser.add_argument(
        "--landed-grace-seconds",
        type=float,
        default=None,
        help="minimum age in seconds before reclaiming freshly landed worktrees (default: DCP_WORKTREE_LANDED_GRACE_SECONDS or 600)",
    )
    gc_mode = parser.add_mutually_exclusive_group()
    gc_mode.add_argument("--dry-run", action="store_true", help="inspect only; do not change local Git metadata")
    gc_mode.add_argument("--apply", action="store_true", help="prune dead local Git metadata and remove eligible clean linked worktrees")
    parser.add_argument("--force", action="store_true", help="continue removal after a failed teardown hook")
    parser.add_argument("--no-hooks", action="store_true", help="skip machine-local teardown hooks")
    parser.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")


def mark_landed_worktree(
    project_id: str,
    commit_sha: str,
    *,
    task_id: str | None = None,
    cwd: Path | None = None,
) -> Path | None:
    """Record exact landed commit SHA inside a linked worktree's Git admin directory.

    Stored inside `.git/worktrees/<name>/dcp-landed.json` so it never dirties the
    working tree and automatically disappears when Git removes the worktree.
    """
    from .workspace_guard import _resolve_git_meta_path, atomic_write_json

    sha = str(commit_sha or "").strip()
    pid = str(project_id or "").strip()
    if not pid or not sha:
        return None
    try:
        wt_root = linked_worktree_root(cwd)
        if wt_root is None:
            return None
        marker = _resolve_git_meta_path(_LANDED_MARKER_NAME, cwd=wt_root, timeout=3)
        if marker is None:
            return None
        now_ts = time.time()
        payload = {
            "project_id": pid,
            "commit_sha": sha,
            "task_id": str(task_id or "").strip() or None,
            "landed_at": _utc_now_iso(),
            "landed_at_ts": now_ts,
        }
        atomic_write_json(marker, payload)
        return marker
    except Exception:
        return None


def read_landed_info(wt_path: Path, project_id: str) -> tuple[str | None, float | None]:
    """Return `(commit_sha, landed_at_ts)` for a linked worktree, or `(None, None)`."""
    from .workspace_guard import _resolve_git_meta_path

    try:
        marker = _resolve_git_meta_path(_LANDED_MARKER_NAME, cwd=wt_path, timeout=2)
        if marker is None or not marker.is_file():
            return None, None
        data = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("project_id") != project_id:
            return None, None
        sha = str(data.get("commit_sha") or "").strip()
        if not sha:
            return None, None
        raw_ts = data.get("landed_at_ts")
        ts = float(raw_ts) if isinstance(raw_ts, (int, float)) else marker.stat().st_mtime
        return sha, ts
    except Exception:
        return None, None


def read_landed_commit(wt_path: Path, project_id: str) -> str | None:
    """Return the recorded landed commit SHA for a linked worktree, or None."""
    return read_landed_info(wt_path, project_id)[0]


def stage_ignored_heavy_dirs(wt_path: Path, git) -> list[tuple[Path, Path]]:
    """Atomically move Git-ignored heavy directories out of a clean worktree before removal.

    This avoids `git worktree remove` timing out while unlinking tens of thousands of
    ignored files (such as `.venv` or `node_modules`) while preserving Git's safety
    checks for tracked/untracked files.
    """
    try:
        status = git(wt_path, "--no-optional-locks", "status", "--porcelain", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if status.returncode != 0 or status.stdout.strip():
        return []

    staged: list[tuple[Path, Path]] = []
    parent = wt_path.parent
    for name in HEAVY_IGNORED_DIR_NAMES:
        candidate = wt_path / name
        try:
            if not candidate.is_dir() or candidate.is_symlink():
                continue
            ignored = git(wt_path, "check-ignore", "-q", "--", name, timeout=5)
            if ignored.returncode != 0:
                continue
            dest = parent / f"{TRASH_PREFIX}{uuid.uuid4().hex[:10]}-{name}"
            os.rename(candidate, dest)
            staged.append((candidate, dest))
        except (OSError, subprocess.SubprocessError):
            continue
    return staged


def restore_staged_dirs(staged: list[tuple[Path, Path]]) -> None:
    """Roll back staged ignored directories if `git worktree remove` fails."""
    for original, dest in reversed(staged):
        try:
            if dest.exists() and not os.path.lexists(original) and original.parent.is_dir():
                os.rename(dest, original)
        except OSError:
            pass


def purge_staged_dirs(staged: list[tuple[Path, Path]]) -> int:
    """Best-effort delete previously staged trash directories after Git removal succeeds."""
    removed = 0
    for _, dest in staged:
        if safe_rmtree(dest):
            removed += 1
    return removed


def cleanup_empty_worktree_parent(
    wt_path: Path,
    *,
    mirror_root: Path,
    configured_root: Path | None = None,
) -> bool:
    """Safely `rmdir` an immediately emptied single-level wrapper parent (never recursive)."""
    try:
        parent = wt_path.parent.resolve()
    except OSError:
        return False
    protected = {
        Path("/"),
        mirror_root.resolve(),
        Path.home().resolve(),
        Path(tempfile.gettempdir()).resolve(),
        (Path(tempfile.gettempdir()) / "dcp-worktrees").resolve(),
    }
    if configured_root is not None:
        try:
            protected.add(configured_root.resolve())
        except OSError:
            pass
    if parent in protected or parent == parent.parent or parent.name in _PROTECTED_PARENT_NAMES:
        return False
    if (parent / ".git").exists():
        return False
    try:
        os.rmdir(parent)
        return True
    except OSError:
        return False


def configured_worktree_root(primary: Path, entry: dict[str, Any]) -> Path | None:
    """Resolve the project's worktree parent root without mutating the filesystem."""
    from . import worktree_env
    from .workspace_guard import read_local_dcp_file

    try:
        parent, _ = worktree_env.configure(primary, read_local_dcp_file(primary), entry, None, False)
        return parent
    except (ValueError, OSError):
        return None


def sweep_orphan_worktree_dirs(
    project_id: str,
    primary: Path,
    entry: dict[str, Any],
    registered_paths: set[Path],
    *,
    apply: bool,
    cwd: Path | None = None,
    orphan_min_age_seconds: float = DEFAULT_ORPHAN_MIN_AGE_SECONDS,
    trash_min_age_seconds: float = DEFAULT_TRASH_MIN_AGE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Identify (and on `--apply`, remove) stale orphan/trash directories under the worktree root."""
    from .workspace_guard import _safe_filename

    root = configured_worktree_root(primary, entry)
    if root is None or not root.is_dir():
        return {"root": str(root) if root else None, "candidates": [], "removed_count": 0}

    cur_now = time.time() if now is None else now
    prefix = f"{_safe_filename(project_id)}-"
    candidates: list[dict[str, Any]] = []
    removed = 0

    protected_paths: set[Path] = set()
    for path in registered_paths:
        try:
            protected_paths.add(path.resolve())
        except OSError:
            protected_paths.add(path)
    try:
        protected_paths.add((cwd or Path.cwd()).expanduser().resolve())
    except OSError:
        pass

    try:
        children = sorted(root.iterdir())
    except OSError:
        return {"root": str(root), "candidates": [], "removed_count": 0}

    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        name = child.name
        is_trash = name.startswith(TRASH_PREFIX)
        is_project_orphan = name.startswith(prefix)
        if not (is_trash or is_project_orphan):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            resolved = child
        if any(p == resolved or p.is_relative_to(resolved) for p in protected_paths):
            continue
        if not is_trash and (resolved / ".git").exists():
            continue
        try:
            age_seconds = max(0.0, cur_now - resolved.stat().st_mtime)
        except OSError:
            continue
        min_age = trash_min_age_seconds if is_trash else orphan_min_age_seconds
        if age_seconds < min_age:
            continue
        kind = "trash" if is_trash else "orphan"
        did_remove = False
        if apply:
            did_remove = safe_rmtree(resolved)
            if did_remove:
                removed += 1
        candidates.append(
            {
                "path": str(resolved),
                "kind": kind,
                "age_seconds": round(age_seconds, 1),
                "removed": did_remove,
            }
        )

    return {"root": str(root), "candidates": candidates, "removed_count": removed}


def parse_landed_grace_seconds(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get("DCP_WORKTREE_LANDED_GRACE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_AUTO_GC_LANDED_GRACE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_AUTO_GC_LANDED_GRACE_SECONDS


def parse_fresh_grace_seconds(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get("DCP_WORKTREE_FRESH_GRACE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_AUTO_GC_FRESH_GRACE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_AUTO_GC_FRESH_GRACE_SECONDS


def _worktree_age_seconds(wt_resolved: Path, now_ts: float) -> float | None:
    from .workspace_guard import _resolve_git_meta_path

    mtimes: list[float] = []
    probes: list[Path | None] = [wt_resolved, wt_resolved / ".git"]
    try:
        probes.append(_resolve_git_meta_path("HEAD", cwd=wt_resolved, timeout=2))
    except Exception:
        pass
    for p in probes:
        if p is None:
            continue
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    return max(0.0, now_ts - max(mtimes))


def _detached_head_retain_reason(mirror: Path, head: str, git: Any) -> str:
    if not head:
        return "Detached HEAD is missing; cannot verify a retained ref."
    # Only branches, remote-tracking branches and tags count as retained refs.
    try:
        refs = git(
            mirror, "for-each-ref", "--contains", head, "--count=1", "--format=%(refname)",
            "refs/heads", "refs/remotes", "refs/tags", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "Could not verify whether a retained ref contains the detached HEAD."
    if refs.returncode != 0:
        return "Could not verify whether a retained ref contains the detached HEAD."
    if not refs.stdout.strip():
        return "No retained ref contains the detached HEAD."
    return ""


def _normalize_task_record(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        st = raw.strip().lower()
        return {"state": st, "updated_at": None, "source_commit_sha": None, "commit_sha": None} if st else None
    if not isinstance(raw, dict):
        return None
    st = str(raw.get("state") or "").strip().lower()
    if not st:
        return None
    ctx = raw.get("context") if isinstance(raw.get("context"), dict) else {}
    summary = ctx.get("completion_summary") if isinstance(ctx.get("completion_summary"), dict) else {}
    raw_updated = raw.get("updated_at")
    if raw_updated is None:
        raw_updated = summary.get("landed_at")
    updated_at = (
        float(raw_updated)
        if isinstance(raw_updated, (int, float)) and not isinstance(raw_updated, bool)
        else None
    )
    src_sha = str(raw.get("source_commit_sha") or summary.get("source_commit_sha") or "").strip() or None
    commit_sha = str(raw.get("commit_sha") or summary.get("commit_sha") or "").strip() or None
    return {
        "state": st,
        "updated_at": updated_at,
        "source_commit_sha": src_sha,
        "commit_sha": commit_sha,
    }


def fetch_project_task_states(
    project_id: str,
    *,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    db_path: Path | None = None,
    timeout_seconds: float = 5.0,
) -> dict[str, dict[str, Any]]:
    """Read-only batch lookup of task terminal metadata for one project, degrading to `{}` on error."""
    pid = str(project_id or "").strip()
    if not pid:
        return {}
    if db_path is not None:
        import sqlite3

        path = Path(db_path).expanduser()
        if not path.is_file():
            return {}
        try:
            conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    "SELECT task_id, state, updated_at, context_json FROM tasks WHERE project_id = ?",
                    (pid,),
                ).fetchall()
            finally:
                conn.close()
            out: dict[str, dict[str, Any]] = {}
            for tid, st, updated_at, ctx_json in rows:
                if not tid or not st:
                    continue
                try:
                    ctx = json.loads(ctx_json) if isinstance(ctx_json, str) and ctx_json else {}
                except ValueError:
                    ctx = {}
                out[str(tid)] = {"state": st, "updated_at": updated_at, "context": ctx}
            return out
        except (OSError, sqlite3.Error):
            return {}

    import urllib.error
    import urllib.request
    from urllib.parse import quote
    from .workspace_guard import read_client_origin_and_token

    origin, token = read_client_origin_and_token(
        config_path=config_path, core_url=core_url, token_env=token_env
    )
    if not origin:
        return {}
    url = f"{origin.rstrip('/')}/v1/projects/{quote(pid, safe='')}/tasks"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return {}
    return {
        str(item["task_id"]): item
        for item in tasks
        if isinstance(item, dict) and item.get("task_id")
    }


def make_task_lookup(
    *,
    task_state_fetcher: Any = None,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    db_path: Path | None = None,
):
    """Return a per-project cached `lookup(project_id, task_id) -> task_info | None` callback."""
    cache: dict[str, dict[str, dict[str, Any]]] = {}
    fetcher = task_state_fetcher or (
        lambda project: fetch_project_task_states(
            project, config_path=config_path, core_url=core_url, token_env=token_env, db_path=db_path
        )
    )

    def _lookup(project_id: str, task_id: str) -> dict[str, Any] | None:
        if project_id not in cache:
            try:
                raw = fetcher(project_id)
            except Exception:
                raw = {}
            normalized: dict[str, dict[str, Any]] = {}
            if isinstance(raw, dict):
                for tid, val in raw.items():
                    if tid and (rec := _normalize_task_record(val)) is not None:
                        normalized[str(tid)] = rec
            cache[project_id] = normalized
        return cache[project_id].get(task_id)

    return _lookup


def sweep_stale_session_files(
    sessions_dir: Path | None = None,
    *,
    max_age_seconds: float = DEFAULT_STALE_SESSION_MAX_AGE_SECONDS,
    now: float | None = None,
) -> dict[str, int]:
    """Delegate stale `.json` session cleanup to `guard_session.prune_stale_session_files`."""
    from .guard_session import prune_stale_session_files

    return prune_stale_session_files(sessions_dir, max_age_seconds=max_age_seconds, now=now)


def _is_full_hex_sha(value: str) -> bool:
    return len(value) == 40 and all(ch in "0123456789abcdef" for ch in value)


def _server_done_matches_head(
    mirror_resolved: Path, wt_head: str, task_info: dict[str, Any], git: Any
) -> bool:
    """Confirm that `wt_head` is the unique, explicit source commit delivered by a `done` task."""
    head = wt_head.strip().lower()
    if not _is_full_hex_sha(head):
        return False
    source_sha = task_info.get("source_commit_sha")
    if source_sha:
        clean_src = source_sha.strip().lower()
        return _is_full_hex_sha(clean_src) and clean_src == head
    commit_sha = task_info.get("commit_sha")
    if not commit_sha:
        return False
    try:
        res = git(
            mirror_resolved,
            "log",
            "-1",
            "--format=%(trailers:key=DCP-Source-Commit,valueonly)",
            commit_sha,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if res.returncode != 0:
        return False
    trailers = [line.strip().lower() for line in res.stdout.splitlines() if line.strip()]
    if not trailers or not all(_is_full_hex_sha(val) for val in trailers):
        return False
    unique = set(trailers)
    return len(unique) == 1 and next(iter(unique)) == head


def _claim_identity(claim: dict[str, Any] | None) -> tuple[str, str, str] | None:
    if not claim:
        return None
    return (str(claim.get("project_id") or ""), str(claim.get("task_id") or ""), str(claim.get("claim_token") or ""))


def evaluate_worktree_retention(
    *,
    mirror_resolved: Path,
    wt_resolved: Path,
    item: dict[str, Any],
    wt_head: str,
    canon_sha: str,
    merged: bool,
    behind_count: int | None,
    stale_commits: int,
    landed_exact_head: bool,
    landed_ready: bool,
    eff_landed_grace: float,
    eff_fresh_grace: float,
    exists: bool,
    broken_git: bool,
    now_ts: float,
    git: Any,
    active_claim: dict[str, Any] | None,
    lookup_task: Any = None,
) -> tuple[int | None, str, bool, str | None]:
    """Evaluate unmerged commits, active claims, server terminal states, and grace windows before GC."""
    ahead_count: int | None = None
    if wt_head and canon_sha:
        if wt_head == canon_sha or merged:
            ahead_count = 0
        else:
            try:
                ahead_res = git(mirror_resolved, "rev-list", "--count", f"{canon_sha}..{wt_head}", timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                ahead_res = None
            if ahead_res is not None and ahead_res.returncode == 0:
                try:
                    ahead_count = int(ahead_res.stdout.strip())
                except ValueError:
                    ahead_count = None

    server_task_state: str | None = None
    if active_claim and not landed_exact_head:
        claim_pid = str(active_claim["project_id"])
        claim_tid = str(active_claim["task_id"])
        claim_ref = f"{claim_pid}/{claim_tid}"
        task_info = lookup_task(claim_pid, claim_tid) if lookup_task is not None else None
        server_task_state = task_info["state"] if isinstance(task_info, dict) else None
        if server_task_state == "done":
            if eff_landed_grace > 0:
                completed_at = task_info.get("updated_at")
                if completed_at is None:
                    reason = f"Completed DCP task ({claim_ref}) completion timestamp is unavailable."
                    return ahead_count, reason, False, server_task_state
                if (now_ts - completed_at) < eff_landed_grace:
                    reason = f"Completed DCP task ({claim_ref}) is within {int(eff_landed_grace)}s grace window."
                    return ahead_count, reason, False, server_task_state
            if _server_done_matches_head(mirror_resolved, wt_head, task_info, git):
                return ahead_count, "", True, server_task_state
            if item.get("branch") and not merged:
                if ahead_count is None:
                    return ahead_count, f"Completed DCP task ({claim_ref}) could not verify unmerged commits.", False, server_task_state
                if ahead_count > 0:
                    return (
                        ahead_count,
                        f"Completed DCP task ({claim_ref}) still has {ahead_count} unmerged commit(s) not matching landed commit.",
                        False,
                        server_task_state,
                    )
            if not item.get("branch") and not merged:
                detached_reason = _detached_head_retain_reason(mirror_resolved, wt_head, git)
                if detached_reason:
                    return ahead_count, detached_reason, False, server_task_state
            if ahead_count == 0:
                return ahead_count, "", True, server_task_state
            return ahead_count, f"Completed DCP task ({claim_ref}) HEAD does not match delivered commit.", False, server_task_state
        if server_task_state == "cancelled":
            if ahead_count is None:
                return ahead_count, f"Cancelled DCP task ({claim_ref}) could not verify unmerged commits.", False, server_task_state
            if ahead_count > 0:
                return ahead_count, f"Cancelled DCP task ({claim_ref}) still has {ahead_count} unmerged commit(s).", False, server_task_state
            if not item.get("branch") and not merged:
                detached_reason = _detached_head_retain_reason(mirror_resolved, wt_head, git)
                if detached_reason:
                    return ahead_count, detached_reason, False, server_task_state
            if eff_fresh_grace > 0:
                age = _worktree_age_seconds(wt_resolved, now_ts)
                if age is None or age < eff_fresh_grace:
                    reason = (
                        f"Cancelled DCP task ({claim_ref}) worktree was created recently "
                        f"(within {int(eff_fresh_grace)}s grace window)."
                    )
                    return ahead_count, reason, False, server_task_state
            return ahead_count, "", True, server_task_state
        reason = f"Active DCP claim ({claim_ref}) is not landed."
        return ahead_count, reason, False, server_task_state

    if landed_exact_head and not landed_ready:
        reason = f"Landed worktree is within {int(eff_landed_grace)}s grace window."
        return ahead_count, reason, False, server_task_state

    if eff_fresh_grace > 0 and exists and not broken_git and merged and not landed_exact_head:
        age = _worktree_age_seconds(wt_resolved, now_ts)
        if age is None or age < eff_fresh_grace:
            reason = f"Worktree was created recently (within {int(eff_fresh_grace)}s grace window)."
            return ahead_count, reason, False, server_task_state

    if item.get("branch") and not merged and not landed_exact_head:
        if ahead_count is None:
            return ahead_count, "Could not verify whether branch has unmerged commits ahead of canonical main.", False, server_task_state
        if ahead_count > 0:
            return ahead_count, f"Branch has {ahead_count} unmerged commit(s) ahead of canonical main.", False, server_task_state

    if not item.get("branch") and not merged and not landed_exact_head:
        detached_reason = _detached_head_retain_reason(mirror_resolved, wt_head, git)
        if detached_reason:
            return ahead_count, detached_reason, False, server_task_state

    stale = behind_count is not None and behind_count >= stale_commits
    eligible = merged or landed_ready or stale
    return ahead_count, "", eligible, server_task_state


def inspect_and_collect_worktree(
    *,
    pid: str,
    mirror_resolved: Path,
    configured_root: Path | None,
    item: dict[str, Any],
    canon_sha: str,
    cur_cwd: Path,
    now_ts: float,
    stale_commits: int,
    eff_landed_grace: float,
    eff_fresh_grace: float,
    apply: bool,
    hooks: bool,
    force: bool,
    slots: dict[str, Any],
    git: Any,
    read_claim_fn: Any,
    lookup_task: Any = None,
) -> dict[str, Any] | None:
    """Inspect one linked worktree entry, enforce retention rules, and optionally collect it."""
    from . import worktree_hooks

    wt_p = Path(item["path"])
    try:
        wt_resolved = wt_p.resolve()
    except OSError:
        wt_resolved = wt_p
    if wt_resolved == mirror_resolved:
        return None  # Never treat the primary mirror as a linked worktree candidate

    exists = wt_resolved.exists()
    dirty_count = 0
    broken_git = False
    status_timed_out = False
    if exists:
        try:
            st = git(wt_resolved, "--no-optional-locks", "status", "--porcelain", timeout=10)
        except subprocess.TimeoutExpired:
            status_timed_out = True
        except OSError:
            broken_git = True
        else:
            if st.returncode != 0:
                broken_git = True
            else:
                dirty_count = len([ln for ln in st.stdout.splitlines() if ln.strip()])

    wt_head = str(item.get("head") or "").strip()
    behind_count: int | None = None
    merged = False
    if wt_head and canon_sha:
        if wt_head == canon_sha:
            behind_count = 0
            merged = True
        else:
            try:
                anc = git(mirror_resolved, "merge-base", "--is-ancestor", wt_head, canon_sha, timeout=10)
                merged = anc.returncode == 0
                cnt = git(mirror_resolved, "rev-list", "--count", f"{wt_head}..{canon_sha}", timeout=10)
                if cnt.returncode == 0:
                    try:
                        behind_count = int(cnt.stdout.strip())
                    except ValueError:
                        behind_count = None
            except (OSError, subprocess.TimeoutExpired):
                merged = False
                behind_count = None

    landed_sha, landed_ts = (
        read_landed_info(wt_resolved, pid) if (exists and not broken_git and wt_head) else (None, None)
    )
    landed_exact_head = bool(landed_sha and wt_head and landed_sha == wt_head)
    landed_ready = landed_exact_head and (
        eff_landed_grace <= 0 or (now_ts - (landed_ts or 0.0)) >= eff_landed_grace
    )

    is_current_cwd = cur_cwd == wt_resolved or wt_resolved in cur_cwd.parents
    locked = bool(item.get("locked", False))
    active_claim = read_claim_fn(wt_resolved) if (exists and not broken_git and not status_timed_out) else None
    scanned_claim_id = _claim_identity(active_claim)

    if status_timed_out:
        ahead_count = None
        retain_reason = "Timed out checking working tree status (git status --porcelain)."
        eligible = False
        server_task_state = None
    else:
        ahead_count, retain_reason, eligible, server_task_state = evaluate_worktree_retention(
            mirror_resolved=mirror_resolved, wt_resolved=wt_resolved, item=item,
            wt_head=wt_head, canon_sha=canon_sha, merged=merged, behind_count=behind_count,
            stale_commits=stale_commits, landed_exact_head=landed_exact_head, landed_ready=landed_ready,
            eff_landed_grace=eff_landed_grace, eff_fresh_grace=eff_fresh_grace,
            exists=exists, broken_git=broken_git, now_ts=now_ts,
            git=git, active_claim=active_claim, lookup_task=lookup_task,
        )

    removable = (
        exists
        and not broken_git
        and not status_timed_out
        and not locked
        and not is_current_cwd
        and dirty_count == 0
        and eligible
    )

    def _verify_unchanged_before_remove() -> str:
        try:
            head_res = git(wt_resolved, "rev-parse", "--verify", "HEAD", timeout=5)
            cur_head = head_res.stdout.strip() if head_res.returncode == 0 else ""
            if wt_head and cur_head != wt_head:
                return "Worktree HEAD changed during GC; skipping removal."
            st_res = git(wt_resolved, "--no-optional-locks", "status", "--porcelain", timeout=10)
            if st_res.returncode != 0 or st_res.stdout.strip():
                return "Worktree became dirty during GC; skipping removal."
        except (OSError, subprocess.TimeoutExpired):
            return "Could not re-verify worktree state before removal."
        if _claim_identity(read_claim_fn(wt_resolved)) != scanned_claim_id:
            return "Worktree claim changed during GC; skipping removal."
        return ""

    branch = item.get("branch") or ("detached" if item.get("detached") else "")
    lifecycle = worktree_hooks.collect(
        mirror_resolved, wt_resolved, pid, branch, slots.get(str(wt_resolved)),
        remove=apply and removable, enabled=hooks, force=force, git=git,
        configured_root=configured_root,
        verify_before_remove=_verify_unchanged_before_remove if (apply and removable) else None,
    )
    return {
        "path": str(wt_resolved),
        "branch": branch,
        "head": wt_head[:12],
        "behind_count": behind_count,
        "ahead_count": ahead_count,
        "dirty_files": dirty_count,
        "merged_into_main": merged,
        "landed_exact_head": landed_exact_head,
        "locked": locked,
        "broken_git": broken_git,
        "is_current_cwd": is_current_cwd,
        "removable_candidate": removable,
        **lifecycle,
        **({"server_task_state": server_task_state} if server_task_state else {}),
        **({"retain_reason": retain_reason} if retain_reason else {}),
    }


def rollback_failed_worktree_create(mirror_dir: Path, wt_path: Path, branch: str, git: Any) -> None:
    """Clean up a newly created worktree, branch, and port slot if hydration fails unexpectedly."""
    from . import worktree_hooks

    try:
        git(mirror_dir, "worktree", "remove", "--force", str(wt_path), timeout=30)
    except Exception:
        pass
    if os.path.lexists(wt_path):
        safe_rmtree(wt_path)
    try:
        git(mirror_dir, "worktree", "prune", "--expire=now", timeout=15)
    except Exception:
        pass
    if branch:
        try:
            git(mirror_dir, "branch", "-D", branch, timeout=10)
        except Exception:
            pass
    try:
        worktree_hooks.snapshot(prune=True)
    except Exception:
        pass


def _parse_auto_gc_interval(explicit: float | None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", "").strip().lower()
    if not raw:
        return DEFAULT_AUTO_GC_INTERVAL_SECONDS
    if raw in ("0", "false", "off", "no", "disabled"):
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_AUTO_GC_INTERVAL_SECONDS


def maybe_auto_gc_worktrees(
    *,
    registry_path: Path | None = None,
    interval_seconds: float | None = None,
    now: float | None = None,
    config_path: Path | None = None,
    core_url: str | None = None,
    token_env: str | None = None,
    db_path: Path | None = None,
    task_state_fetcher: Any = None,
    session_max_age_seconds: float = DEFAULT_STALE_SESSION_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Run throttled, non-blocking, safe worktree GC across registered mirrors."""
    from .workspace_guard import _append_guard_log, atomic_write_json, gc_worktrees, guard_state_dir

    interval = _parse_auto_gc_interval(interval_seconds)
    if interval <= 0:
        return {"status": "disabled"}

    state_dir = guard_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "auto-worktree-gc.lock"
    stamp_path = state_dir / "auto-worktree-gc.json"
    cur_now = time.time() if now is None else now

    with lock_path.open("a+b") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "skipped_locked"}
        try:
            if stamp_path.is_file():
                try:
                    prev = json.loads(stamp_path.read_text(encoding="utf-8"))
                    last_run = float(prev.get("last_run_at") or 0.0) if isinstance(prev, dict) else 0.0
                except (OSError, ValueError, TypeError):
                    last_run = 0.0
                if cur_now - last_run < interval:
                    return {
                        "status": "throttled",
                        "next_due_in_seconds": round(interval - (cur_now - last_run), 1),
                    }

            report = gc_worktrees(
                apply=True,
                registry_path=registry_path,
                landed_grace_seconds=None,
                fresh_grace_seconds=parse_fresh_grace_seconds(None),
                config_path=config_path,
                core_url=core_url,
                token_env=token_env,
                db_path=db_path,
                task_state_fetcher=task_state_fetcher,
            )
            sessions_report = sweep_stale_session_files(
                state_dir / "sessions", max_age_seconds=session_max_age_seconds, now=cur_now
            )
            removed_wt = sum(int(p.get("removed_count") or 0) for p in report.get("projects") or [])
            removed_orphans = sum(int(p.get("orphans_removed") or 0) for p in report.get("projects") or [])
            removed_sessions = int(sessions_report.get("removed_files") or 0)
            summary = {
                "status": "completed",
                "last_run_at": cur_now,
                "ran_at": _utc_now_iso(),
                "projects_scanned": len(report.get("projects") or []),
                "removed_worktrees": removed_wt,
                "removed_orphans": removed_orphans,
                "removed_session_files": removed_sessions,
            }
            atomic_write_json(stamp_path, summary)
            if removed_wt or removed_orphans or removed_sessions:
                _append_guard_log(
                    f"AUTO_GC: removed_worktrees={removed_wt} removed_orphans={removed_orphans} "
                    f"removed_session_files={removed_sessions}"
                )
            return summary
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def reclaim_landed_worktree(
    project_id: str,
    worktree_path: Path,
    commit_sha: str,
    *,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Mark a freshly landed worktree and run safe GC for that project."""
    from .workspace_guard import gc_worktrees

    marker = mark_landed_worktree(project_id, commit_sha, cwd=worktree_path)
    report = gc_worktrees(
        project_id=project_id,
        apply=True,
        registry_path=registry_path,
        landed_grace_seconds=0.0,
    )
    projects = report.get("projects") or []
    removed = 0
    target_removed = False
    resolved_target = str(worktree_path.expanduser().resolve())
    for proj in projects:
        removed += int(proj.get("removed_count") or 0)
        for row in proj.get("linked_worktrees") or []:
            if row.get("path") == resolved_target and row.get("removed"):
                target_removed = True
    return {
        "marked": marker is not None,
        "worktree_path": resolved_target,
        "target_removed": target_removed,
        "removed_count": removed,
    }
