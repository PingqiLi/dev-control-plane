"""Opt-in, CoW-first Python virtual environment hydration with safe relocation.

Security invariants:
- Pure Python standard library only.
- Validates PEP 405 `pyvenv.cfg` and rejects arbitrary external symlinks; only `bin/python*`
  (or `Scripts/python*`) symlinks resolving to executable files owned by `pyvenv.cfg`'s `home`
  toolchain are permitted.
- Never mutates the primary checkout's `.venv`: all relocated files are written atomically to
  fresh inodes (`os.replace`) inside the staged worktree clone.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from typing import Any

_MAX_TEXT_RELOCATE_BYTES = 512 * 1024
_ACTIVATE_NAMES = frozenset({"activate", "activate.csh", "activate.fish", "activate.nu", "activate.ps1"})
_LOCKFILE_CANDIDATES: tuple[str, ...] = (
    "uv.lock",
    "pyproject.toml",
    "poetry.lock",
    "pdm.lock",
    "requirements.txt",
)


def _parse_pyvenv_home(venv_root: Path) -> tuple[Path, Path]:
    cfg = venv_root / "pyvenv.cfg"
    if not cfg.is_file() or cfg.is_symlink():
        raise ValueError("python_venv source must contain a regular pyvenv.cfg file")
    home_raw: str | None = None
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "home":
            home_raw = value.strip()
            break
    if not home_raw:
        raise ValueError("pyvenv.cfg is missing a 'home' directory")
    raw_path = Path(home_raw)
    if not raw_path.is_absolute():
        raise ValueError("pyvenv.cfg 'home' must be an absolute path")
    try:
        resolved = raw_path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"pyvenv.cfg 'home' does not exist: {home_raw}") from exc
    if not resolved.is_dir():
        raise ValueError("pyvenv.cfg 'home' must be a directory")
    return raw_path, resolved


def _is_trusted_interpreter_symlink(
    item: Path,
    source: Path,
    primary: Path,
    home_raw: Path,
    home_resolved: Path,
) -> bool:
    try:
        rel = item.relative_to(source)
    except ValueError:
        return False
    if len(rel.parts) != 2 or rel.parts[0] not in ("bin", "Scripts"):
        return False
    if not rel.parts[1].lower().startswith("python"):
        return False
    try:
        raw_target = item.readlink()
        resolved = item.resolve(strict=True)
    except OSError:
        return False
    if resolved.is_relative_to(primary):
        return False
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        return False
    if resolved.is_relative_to(home_resolved):
        return True
    # Handle toolchain wrapper directories (e.g. Homebrew opt/python@3.x/bin symlinks).
    candidate_in_home = home_raw / raw_target.name
    try:
        if candidate_in_home.resolve(strict=True) == resolved:
            return True
    except OSError:
        pass
    return raw_target.is_absolute() and raw_target.parent == home_raw


def _check_venv_tree(source: Path, primary: Path, internal_link_fn) -> None:
    home_raw, home_resolved = _parse_pyvenv_home(source)
    if home_resolved.is_relative_to(primary):
        raise ValueError("pyvenv.cfg 'home' cannot reside inside the primary checkout")
    device = source.lstat().st_dev
    pending = [source]
    while pending:
        item = pending.pop()
        info = item.lstat()
        if info.st_dev != device or item.name.casefold() == ".git":
            raise ValueError("nested filesystem or .git metadata")
        if stat.S_ISLNK(info.st_mode):
            if internal_link_fn(item, source):
                continue
            if _is_trusted_interpreter_symlink(item, source, primary, home_raw, home_resolved):
                continue
            raise ValueError(f"unsafe symlink in python_venv: {item.relative_to(source)}")
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("special file in python_venv")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(item.iterdir())


def _atomic_replace_bytes(path: Path, data: bytes, mode: int) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(tmp_path, stat.S_IMODE(mode))
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _relocate_bin_scripts(staged: Path, primary_venv: Path, dest_venv: Path) -> int:
    old_b = os.fsencode(primary_venv)
    new_b = os.fsencode(dest_venv)
    if old_b == new_b:
        return 0
    changed = 0
    for dirname in ("bin", "Scripts"):
        bin_dir = staged / dirname
        if not bin_dir.is_dir() or bin_dir.is_symlink():
            continue
        for entry in bin_dir.iterdir():
            try:
                info = entry.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_TEXT_RELOCATE_BYTES:
                continue
            data = entry.read_bytes()
            if b"\x00" in data[:4096]:
                continue
            updated: bytes | None = None
            if entry.name in _ACTIVATE_NAMES and old_b in data:
                updated = data.replace(old_b, new_b)
            elif data.startswith(b"#!") and old_b in data[:512]:
                first_nl = data.find(b"\n")
                if first_nl == -1:
                    updated = data.replace(old_b, new_b)
                else:
                    head = data[: first_nl + 1]
                    rest = data[first_nl + 1 :]
                    # Handle Python's `#!/bin/sh\n'''exec' '/abs/venv/bin/python' ...` wrapper too.
                    if old_b in head:
                        updated = head.replace(old_b, new_b) + rest
                    elif rest.startswith(b"'''exec'") and old_b in rest[:512]:
                        second_nl = rest.find(b"\n")
                        if second_nl != -1:
                            updated = head + rest[: second_nl + 1].replace(old_b, new_b) + rest[second_nl + 1 :]
            if updated is not None and updated != data:
                _atomic_replace_bytes(entry, updated, info.st_mode)
                changed += 1
    return changed


def _iter_site_packages(staged: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    candidates: list[Path] = [staged / "Lib" / "site-packages"]
    for lib_name in ("lib", "lib64"):
        lib_dir = staged / lib_name
        if not lib_dir.is_dir() or lib_dir.is_symlink():
            continue
        for child in lib_dir.iterdir():
            if child.is_dir() and not child.is_symlink() and child.name.startswith("python"):
                candidates.append(child / "site-packages")
    for sp in candidates:
        if sp.is_dir() and not sp.is_symlink():
            resolved = sp.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(sp)
    return found


def _relocate_path_string(raw: str, old_prefix: str, new_prefix: str) -> str | None:
    if raw == old_prefix:
        return new_prefix
    if raw.startswith(old_prefix + os.sep):
        return new_prefix + raw[len(old_prefix) :]
    return None


def _relocate_site_packages(staged: Path, primary: Path, worktree: Path) -> int:
    old_prefix = str(primary.resolve())
    new_prefix = str(worktree.resolve())
    if old_prefix == new_prefix:
        return 0
    old_uri = primary.resolve().as_uri().rstrip("/")
    new_uri = worktree.resolve().as_uri().rstrip("/")
    changed = 0

    for sp in _iter_site_packages(staged):
        for entry in sp.iterdir():
            try:
                info = entry.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_TEXT_RELOCATE_BYTES:
                if entry.suffix in (".pth", ".egg-link"):
                    text = entry.read_text(encoding="utf-8", errors="surrogateescape")
                    lines = text.splitlines(keepends=True)
                    new_lines: list[str] = []
                    dirty = False
                    for line in lines:
                        stripped = line.rstrip("\r\n")
                        ending = line[len(stripped) :]
                        mapped = _relocate_path_string(stripped, old_prefix, new_prefix)
                        if mapped is not None:
                            new_lines.append(mapped + ending)
                            dirty = True
                        else:
                            new_lines.append(line)
                    if dirty:
                        _atomic_replace_bytes(
                            entry,
                            "".join(new_lines).encode("utf-8", errors="surrogateescape"),
                            info.st_mode,
                        )
                        changed += 1
                elif entry.name.startswith("__editable__") and entry.suffix == ".py":
                    text = entry.read_text(encoding="utf-8", errors="surrogateescape")
                    if old_prefix in text:
                        updated = text.replace(old_prefix, new_prefix)
                        if updated != text:
                            _atomic_replace_bytes(
                                entry,
                                updated.encode("utf-8", errors="surrogateescape"),
                                info.st_mode,
                            )
                            changed += 1
            elif stat.S_ISDIR(info.st_mode) and entry.name.endswith(".dist-info"):
                direct_url = entry / "direct_url.json"
                try:
                    dinfo = direct_url.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(dinfo.st_mode) or dinfo.st_size > _MAX_TEXT_RELOCATE_BYTES:
                    continue
                try:
                    doc = json.loads(direct_url.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict):
                    continue
                url = doc.get("url")
                editable = isinstance(doc.get("dir_info"), dict) and doc["dir_info"].get("editable") is True
                if editable and isinstance(url, str) and (url == old_uri or url.startswith(old_uri + "/")):
                    doc["url"] = new_uri + url[len(old_uri) :]
                    _atomic_replace_bytes(
                        direct_url,
                        (json.dumps(doc, ensure_ascii=False) + "\n").encode("utf-8"),
                        dinfo.st_mode,
                    )
                    changed += 1
    return changed


def _lockfile_digest(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def detect_lockfile_changes(primary: Path, worktree: Path) -> list[str]:
    """List dependency lock/manifest files whose contents differ between primary and worktree."""
    changed: list[str] = []
    for name in _LOCKFILE_CANDIDATES:
        d1 = _lockfile_digest(primary / name)
        d2 = _lockfile_digest(worktree / name)
        if (d1 is not None or d2 is not None) and d1 != d2:
            changed.append(name)
    return changed


def hydrate_python_venv(
    primary: Path,
    worktree: Path,
    raw_path: str,
    *,
    cow_fallback: str,
    git,
    relative_fn,
    internal_link_fn,
    clone_fn,
) -> dict[str, Any]:
    """Validate, CoW-clone (or fallback-copy), and atomically relocate a Python virtual environment."""
    rel = relative_fn(raw_path)
    source = primary / rel
    dest = worktree / rel
    if worktree.is_relative_to(source):
        raise ValueError("source contains the new worktree")
    for root in (primary, worktree):
        current = root
        for part in rel.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("symlink in source or destination path")
        tracked = git(root, "--literal-pathspecs", "ls-files", "-z", "--", rel.parts[0])
        if tracked.returncode:
            raise ValueError("cannot verify tracked paths")
        name = os.fsencode(rel)
        if any(
            entry == name or entry.startswith(name + b"/") or name.startswith(entry + b"/")
            for entry in tracked.stdout.split(b"\0")
            if entry
        ):
            raise ValueError("tracked path or directory containing tracked files")
    if dest.exists() or dest.is_symlink():
        raise ValueError("destination already exists")
    if not source.exists():
        raise ValueError("source does not exist")

    _check_venv_tree(source, primary.resolve(), internal_link_fn)
    dest.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".dcp-hydrate-venv-") as tmp:
        outcome = "copied"
        staged = Path(tmp) / "venv-clone"
        try:
            clone_fn(source, staged)
        except OSError as exc:
            if cow_fallback != "copy":
                raise ValueError(f"CoW clone unavailable: {exc}") from exc
            staged = Path(tmp) / "venv-copy"
            shutil.copytree(source, staged, symlinks=True)
        else:
            outcome = "cow_cloned"

        scripts_relocated = _relocate_bin_scripts(staged, source.resolve(), dest.resolve())
        editable_relocated = _relocate_site_packages(staged, primary.resolve(), worktree.resolve())
        if os.path.lexists(dest):
            raise ValueError("destination already exists")
        staged.rename(dest)

    lock_changes = detect_lockfile_changes(primary, worktree)
    return {
        "path": raw_path,
        "outcome": outcome,
        "scripts_relocated": scripts_relocated,
        "editable_relocated": editable_relocated,
        "lockfiles_changed": lock_changes,
    }
