"""Live local service metadata. Kernel locks disappear when a service exits."""
from contextlib import contextmanager
import fcntl
from glob import escape
import json
import os
from pathlib import Path
import tempfile


def _path(db, name):
    return Path(str(Path(db).resolve()) + "." + name)


@contextmanager
def worker_presence(db):
    prefix = _path(db, f"worker.{os.getpid()}.")
    with tempfile.NamedTemporaryFile(dir=prefix.parent, prefix=prefix.name, suffix=".lock") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _writer_is_live(stream):
    try:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


def has_standalone_worker(db):
    prefix = _path(db, "worker.")
    for path in prefix.parent.glob(escape(prefix.name) + "*.lock"):
        try:
            with path.open("rb") as stream:
                if _writer_is_live(stream):
                    return True
        except FileNotFoundError:  # Worker exited between listing and opening.
            continue
    return False


@contextmanager
def publish_service(db, info):
    # The workspace service lock serializes startup, the second lock tracks liveness.
    with _path(db, "service").open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stream.truncate(0)
        json.dump(info, stream)
        stream.flush()
        yield


def live_service(db):
    try:
        with _path(db, "service").open() as stream:
            if _writer_is_live(stream):
                info = json.load(stream)
                return info if isinstance(info, dict) else {}
    except (FileNotFoundError, ValueError):
        pass
    return {}
