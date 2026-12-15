"""Local, opt-in preparation of newly created Git worktrees."""

import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

_PATHS = ("copy_paths", "cow_clone_paths", "shared_readonly_paths")


def _git_metadata(path: Path) -> bool:
    return any(part.casefold() == ".git" for part in path.parts)


def _parent(primary: Path, configured: Any, explicit: Path | None) -> Path:
    if explicit is not None:
        # Preserve the CLI's cwd-relative --root/--worktree-dir semantics.
        parent = explicit.expanduser()
    elif configured is None:
        parent = Path(tempfile.gettempdir()) / "dcp-worktrees"
    else:
        if not isinstance(configured, str) or not configured.strip() or "\0" in configured:
            raise ValueError("worktree.root_dir must be a non-empty path")
        parent = Path(configured).expanduser()
        if not parent.is_absolute():
            parent = primary / parent
            if ".." in parent.parts or not parent.resolve().is_relative_to(primary):
                raise ValueError("relative worktree.root_dir must stay inside the primary checkout")
    if _git_metadata(parent) or _git_metadata(parent.resolve()):
        raise ValueError("worktree root cannot be inside .git")
    return parent.resolve()


def configure(primary: Path, document: dict, mirror: dict, explicit: Path | None,
              enabled: bool) -> tuple[Path, dict | None]:
    """Merge per-machine mirror settings over the primary checkout's anchor."""
    project = document.get("worktree", {})
    local = mirror.get("worktree", {})
    if not isinstance(project, dict) or not isinstance(local, dict):
        raise ValueError("worktree must be a table")
    settings = {**project, **local}
    parent = _parent(primary, settings.get("root_dir"), explicit)
    if not enabled:
        return parent, None
    if settings.get("cow_fallback", "skip") not in ("skip", "copy"):
        raise ValueError("worktree.cow_fallback must be 'skip' or 'copy'")
    for key in _PATHS:
        items = settings.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError(f"worktree.{key} must be an array of paths")
    venv_path = settings.get("python_venv")
    if venv_path is not None:
        if not isinstance(venv_path, str):
            raise ValueError("worktree.python_venv must be a repository-relative path string")
        _relative(venv_path)
    return parent, settings


def _relative(raw: str) -> Path:
    path = Path(raw)
    if (not raw.strip() or not path.parts or "\0" in raw or "\\" in raw or path.is_absolute() or PureWindowsPath(raw).anchor
            or ".." in path.parts or _git_metadata(path)):
        raise ValueError("expected a repository-relative path without traversal or .git")
    return path


def _internal_link(item: Path, source: Path) -> bool:
    link = item.readlink()
    if link.is_absolute() or _git_metadata(link):
        return False
    # A link can leave the tree and return through its original name. Such a
    # link would point at the primary checkout after moving the copy.
    current = item.parent
    for part in link.parts:
        current = (current / part).resolve(strict=True)
        if not current.is_relative_to(source):
            return False
    return True


def _check_tree(source: Path, shared: bool) -> None:
    """Inspect directories without following links, including nested dependencies."""
    device = source.lstat().st_dev
    pending = [source]
    while pending:
        item = pending.pop()
        info = item.lstat()
        if info.st_dev != device or item.name.casefold() == ".git":
            raise ValueError("nested filesystem or .git metadata")
        if stat.S_ISLNK(info.st_mode):
            # Only relocatable links internal to an independent copy can survive.
            if shared or not _internal_link(item, source):
                raise ValueError("unsafe symlink in source tree")
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("special file in source tree")
        if shared and (info.st_mode & 0o222 or os.access(item, os.W_OK)):
            raise ValueError("shared source must already be read-only throughout")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(item.iterdir())


def _validate(primary: Path, worktree: Path, path: Path, shared: bool, git) -> None:
    source = primary / path
    if worktree.is_relative_to(source):
        raise ValueError("source contains the new worktree")
    for root in (primary, worktree):
        current = root
        for part in path.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("symlink in source or destination path")
        tracked = git(root, "--literal-pathspecs", "ls-files", "-z", "--", path.parts[0])
        if tracked.returncode:
            raise ValueError("cannot verify tracked paths")
        name = os.fsencode(path)
        if any(entry == name or entry.startswith(name + b"/") or name.startswith(entry + b"/")
               for entry in tracked.stdout.split(b"\0") if entry):
            raise ValueError("tracked path or directory containing tracked files")
    if (worktree / path).exists():
        raise ValueError("destination already exists")
    if not source.exists():
        raise ValueError("source does not exist")
    _check_tree(source, shared)


def _check_clone_volume(source: Path, scratch: Path) -> None:
    # macOS cp -cR silently falls back to copying on unsupported volumes.
    # Probe clonefile directly on the destination before asking cp to recurse.
    import ctypes

    if source.stat().st_dev != scratch.stat().st_dev:
        raise OSError("source and destination are on different volumes")
    probe = scratch / "probe"
    probe.write_bytes(b"probe")
    clonefile = ctypes.CDLL(None, use_errno=True).clonefile
    if clonefile(os.fsencode(probe), os.fsencode(scratch / "clone"), 0):
        raise OSError(ctypes.get_errno(), "volume does not support clonefile")


def _clone(source: Path, target: Path) -> None:
    if sys.platform == "darwin":
        _check_clone_volume(source, target.parent)
        args = ["cp", "-cR"]
    elif sys.platform == "linux":
        args = ["cp", "-a", "--reflink=always"]
    else:
        raise OSError("no strict clone operation on this platform")
    result = subprocess.run([*args, "--", str(source), str(target)], capture_output=True)
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace").strip() or "cp failed")


def _install(source: Path, dest: Path, kind: str, fallback: str) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if kind == "shared_readonly_paths":
        dest.symlink_to(source, target_is_directory=source.is_dir())
        return "shared"

    # A failed recursive cp may have left a partial tree. Never expose it or
    # merge a subsequent copy with it.
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".dcp-hydrate-") as tmp:
        outcome = "copied"
        if kind == "cow_clone_paths":
            staged = Path(tmp) / "clone-data"
            try:
                _clone(source, staged)
            except OSError as exc:
                if fallback != "copy":
                    raise ValueError(f"CoW clone unavailable: {exc}") from exc
            else:
                outcome = "cow_cloned"
        if outcome == "copied":
            staged = Path(tmp) / "copy-data"
            if source.is_dir():
                shutil.copytree(source, staged, symlinks=True)
            else:
                shutil.copy2(source, staged)
        if os.path.lexists(dest):
            raise ValueError("destination already exists")
        staged.rename(dest)
        return outcome


def hydrate(primary: Path, worktree: Path, settings: dict | None, git) -> dict[str, Any]:
    """Reject individual unsafe or unavailable entries without losing the checkout."""
    result = {"copied": [], "cow_cloned": [], "shared": [], "skipped": [], "disabled": settings is None}
    if settings is None:
        return result
    for kind in _PATHS:
        for raw in settings.get(kind, []):
            try:
                path = _relative(raw)
                _validate(primary, worktree, path, kind == "shared_readonly_paths", git)
                outcome = _install(primary / path, worktree / path, kind, settings.get("cow_fallback", "skip"))
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                result["skipped"].append({"path": raw, "reason": str(exc)})
            else:
                result[outcome].append(raw)
    venv_raw = settings.get("python_venv")
    if venv_raw is not None:
        from .worktree_venv import hydrate_python_venv

        try:
            venv_info = hydrate_python_venv(
                primary,
                worktree,
                venv_raw,
                cow_fallback=settings.get("cow_fallback", "skip"),
                git=git,
                relative_fn=_relative,
                internal_link_fn=_internal_link,
                clone_fn=_clone,
            )
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result["skipped"].append({"path": venv_raw, "reason": str(exc)})
        else:
            result[venv_info["outcome"]].append(venv_raw)
            result["python_venv"] = venv_info
    return result
