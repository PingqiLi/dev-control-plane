"""Fast, read-only local storage and worktree health diagnostics for `dcp doctor`.

Design invariants:
- Pure Python standard library only (zero heavy `dcp.server`/`dcp.core` imports).
- Strictly bounded O(entries) metadata checks (`shutil.disk_usage`, single-level `iterdir`/`glob`);
  never runs unbounded recursive `du` walks over large trees.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any

from .worktree_gc import TRASH_PREFIX, configured_worktree_root

DEFAULT_MIN_FREE_GIB = 20.0
DEFAULT_WARN_WORKTREES = 15
DEFAULT_WARN_PACK_COUNT = 25
DAEMON_REPO_GROUPS: tuple[str, ...] = (
    "preland-repos",
    "review-repos",
    "compound-repos",
    "daemon-mirrors",
)


def _dcp_state_root(state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return state_dir.expanduser()
    env_state = os.environ.get("DCP_STATE_DIR", "").strip()
    if env_state:
        return Path(env_state).expanduser()
    return Path.home() / ".local" / "state" / "dcp"


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def _pack_count_for_repo(repo_dir: Path) -> int | None:
    """Count Git packfiles in a standard or bare repository using a single-level scan."""
    for pack_dir in (repo_dir / ".git" / "objects" / "pack", repo_dir / "objects" / "pack"):
        if pack_dir.is_dir():
            try:
                return sum(1 for entry in pack_dir.iterdir() if entry.name.endswith(".pack"))
            except OSError:
                return None
    return None


def _count_root_orphans(root: Path | None, project_prefix: str) -> tuple[int, int]:
    """Count unlinked orphan dirs and leftover GC trash dirs (single-level scan)."""
    if root is None or not root.is_dir():
        return 0, 0
    orphans = 0
    trash = 0
    try:
        for child in root.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name.startswith(TRASH_PREFIX):
                trash += 1
            elif child.name.startswith(project_prefix) and not (child / ".git").exists():
                orphans += 1
    except OSError:
        return 0, 0
    return orphans, trash


def inspect_local_storage(
    mirrors: list[dict[str, Any]],
    *,
    registry_path: Path | None = None,
    state_dir: Path | None = None,
    min_free_gib: float | None = None,
    warn_worktrees: int | None = None,
    warn_pack_count: int | None = None,
) -> dict[str, Any]:
    """Inspect local disk free space, registered worktree backlog, orphan dirs & daemon packfiles."""
    from .workspace_guard import _safe_filename, load_mirrors_registry

    eff_min_free = _float_env("DCP_DOCTOR_MIN_FREE_GIB", DEFAULT_MIN_FREE_GIB) if min_free_gib is None else float(min_free_gib)
    eff_warn_wt = _int_env("DCP_DOCTOR_WARN_WORKTREES", DEFAULT_WARN_WORKTREES) if warn_worktrees is None else int(warn_worktrees)
    eff_warn_packs = _int_env("DCP_DOCTOR_WARN_PACK_COUNT", DEFAULT_WARN_PACK_COUNT) if warn_pack_count is None else int(warn_pack_count)

    state_root = _dcp_state_root(state_dir)
    probe = state_root if state_root.exists() else Path.home()
    disk: dict[str, Any] = {}
    warnings: list[str] = []
    try:
        usage = shutil.disk_usage(probe)
        free_gib = round(usage.free / (1024**3), 2)
        total_gib = round(usage.total / (1024**3), 2)
        used_pct = round(((usage.total - usage.free) / usage.total) * 100.0, 1) if usage.total else 0.0
        disk = {
            "path": str(probe),
            "free_gib": free_gib,
            "total_gib": total_gib,
            "used_percent": used_pct,
            "min_free_gib": eff_min_free,
        }
        if eff_min_free > 0 and free_gib < eff_min_free:
            warnings.append(
                f"Low local disk free space: {free_gib:.1f} GiB free (< {eff_min_free:.1f} GiB threshold). "
                "Run `dcp worktree gc --apply` and inspect daemon repos or temporary directories."
            )
    except OSError:
        disk = {"path": str(probe), "error": "disk_usage_unavailable"}

    registry = load_mirrors_registry(registry_path)
    worktree_rows: list[dict[str, Any]] = []
    for item in mirrors:
        pid = str(item.get("project_id") or "").strip()
        if not pid:
            continue
        wt_count = int(item.get("worktree_count") or 0)
        prunable = int(item.get("prunable_worktrees") or 0)
        raw_mirror = str(item.get("mirror_repo_path") or "").strip()
        mirror_path = Path(raw_mirror).expanduser() if raw_mirror else None
        entry = registry.get(pid, item)
        wt_root = configured_worktree_root(mirror_path, entry) if (mirror_path is not None and mirror_path.is_dir()) else None
        orphans, trash = _count_root_orphans(wt_root, f"{_safe_filename(pid)}-")
        row = {
            "project_id": pid,
            "worktree_count": wt_count,
            "prunable_worktrees": prunable,
            "worktree_root": str(wt_root) if wt_root else None,
            "orphan_dirs": orphans,
            "trash_dirs": trash,
        }
        worktree_rows.append(row)
        if wt_count >= eff_warn_wt:
            warnings.append(
                f"Project '{pid}' has {wt_count} linked worktrees (>= {eff_warn_wt}). "
                f"Run `dcp worktree gc --project {pid} --apply` to reclaim eligible checkouts."
            )
        if orphans or trash:
            warnings.append(
                f"Project '{pid}' has {orphans} orphan and {trash} trash directory(s) under {wt_root}. "
                f"Run `dcp worktree gc --project {pid} --apply` to clean stale directories."
            )

    daemon_repos: list[dict[str, Any]] = []
    for group in DAEMON_REPO_GROUPS:
        group_dir = state_root / group
        if not group_dir.is_dir():
            continue
        try:
            children = sorted(group_dir.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            pack_count = _pack_count_for_repo(child)
            if pack_count is None:
                continue
            daemon_repos.append({"group": group, "name": child.name, "path": str(child), "pack_count": pack_count})
            if pack_count >= eff_warn_packs:
                warnings.append(
                    f"Local daemon repo {child} has {pack_count} Git packfiles (>= {eff_warn_packs}). "
                    "Run `dcp mirror gc` to compact local daemon repositories safely."
                )

    return {
        "healthy": len(warnings) == 0,
        "disk": disk,
        "worktrees": worktree_rows,
        "daemon_repos": daemon_repos,
        "warnings": warnings,
    }
