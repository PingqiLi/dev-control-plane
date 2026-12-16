"""Live local service metadata. Kernel locks disappear when a service exits."""
from contextlib import contextmanager
import fcntl
from glob import escape
import json
import os
from pathlib import Path
import tempfile
import time


def _path(db, name):
    return Path(str(Path(db).resolve()) + "." + name)


@contextmanager
def worker_presence(db):
    prefix = _path(db, f"worker.{os.getpid()}.")
    prefix.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=prefix.parent, prefix=f".{prefix.name}", suffix=".tmp")
    tmp_path = Path(tmp_name)
    token = tmp_path.name.removeprefix(f".{prefix.name}").removesuffix(".tmp")
    lock_path = prefix.parent / f"{prefix.name}{token}.lock"
    with os.fdopen(fd, "wb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX)
            os.replace(tmp_path, lock_path)
            yield
        finally:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _writer_is_live(stream):
    try:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(stream, fcntl.LOCK_UN)
    return False


def has_standalone_worker(db):
    prefix = _path(db, "worker.")
    live = False
    for path in prefix.parent.glob(escape(prefix.name) + "*.lock"):
        try:
            with path.open("rb") as stream:
                if _writer_is_live(stream):
                    live = True
                    continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        except (FileNotFoundError, OSError):  # Worker exited between listing and opening.
            continue
    return live


def _atomic_write_json(path: Path, info: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(info, stream)
            stream.flush()
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def publish_service(db, info):
    # Keep the lock on a stable inode while atomically replacing the JSON payload file.
    lock_path = _path(db, "service.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as stream:
        for attempt in range(5):
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 4:
                    raise
                time.sleep(0.002)
        _atomic_write_json(_path(db, "service"), info)
        yield


def live_service(db):
    lock_path = _path(db, "service.lock")
    data_path = _path(db, "service")
    try:
        with lock_path.open("rb") as lock_stream:
            if _writer_is_live(lock_stream):
                with data_path.open(encoding="utf-8") as data_stream:
                    info = json.load(data_stream)
                    return info if isinstance(info, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        pass
    # Fallback for legacy publishers holding LOCK_EX directly on the `.service` file.
    try:
        with data_path.open(encoding="utf-8") as stream:
            if _writer_is_live(stream):
                info = json.load(stream)
                return info if isinstance(info, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        pass
    return {}
