"""Locked, atomic updates to shared host settings and private hook state."""
import json
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Keep the directory inode locked across read/modify/replace. Locking the JSON
# file itself would let concurrent hooks lock different inodes after a rename.
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_CONFIG_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)


@contextmanager
def _locked_directory(path: Path, *, cache: bool = False, base_dir: Path | None = None) -> Iterator[int]:
    import fcntl

    if cache:
        root = Path(base_dir).expanduser() if base_dir is not None else Path.home()
        fd = os.open(root, _DIR_FLAGS)
        try:
            for name in path.relative_to(root).parts:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
    else:
        path.mkdir(mode=0o700, exist_ok=True, parents=True)
        fd = os.open(path, _CONFIG_DIR_FLAGS)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if cache else 0))
        yield fd
    finally:
        os.close(fd)


def _read_json(directory: int, name: str, *, cache: bool = False) -> dict[str, Any]:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected regular JSON file")
        if cache and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 32768):
            raise ValueError("Invalid hook cache")
        data = json.load(stream)
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        return data


def _write_json(directory: int, name: str, data: dict[str, Any]) -> None:
    temp = f".dcp-{uuid.uuid4().hex}.tmp"
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


def _update_config(path: Path, edit) -> bool:
    with _locked_directory(path.parent) as directory:
        config = _read_json(directory, path.name)
        if edit(config):
            _write_json(directory, path.name, config)
            return True
    return False


def _inspect_json(path: Path) -> dict[str, Any]:
    try:
        fd = os.open(path.parent, _CONFIG_DIR_FLAGS)
    except FileNotFoundError:
        return {}
    try:
        return _read_json(fd, path.name)
    finally:
        os.close(fd)
