"""Isolate SQLite sidecars, schema migrations and service initialization during local previews."""
from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from ..core.cas import ContentStore
from ..core.db import StateDB
from ..core.errors import ConflictError, ValidationError
from ..server import ControlPlaneApp
from .client import _LocalAppClient


def _file_version(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _copy_database_file(source, dest):
    # Prefer a filesystem clone of hot metadata. The CAS and workspaces are never copied.
    if sys.platform in ("darwin", "linux") and shutil.which("cp"):
        option = "-c" if sys.platform == "darwin" else "--reflink=auto"
        if subprocess.run(["cp", option, str(source), str(dest)], capture_output=True).returncode == 0:
            return
    shutil.copyfile(source, dest)


def _snapshot(source, scratch):
    # Even SQLite mode=ro can create -wal/-shm beside a closed WAL database.
    # Include committed WAL frames and any hot rollback journal. SQLite rebuilds
    # the shared-memory index in scratch. Retry if a writer changed the inputs.
    suffixes = ("", "-wal", "-journal")
    files = [Path(str(source) + suffix) for suffix in suffixes]
    for _ in range(3):
        before = [_file_version(path) for path in files]
        if before[0] is None:
            raise ValidationError(f"no local database to preview: {source}")
        try:
            for path, version, suffix in zip(files, before, suffixes):
                dest = scratch / ("preview.sqlite3" + suffix)
                dest.unlink(missing_ok=True)
                if version is not None:
                    _copy_database_file(path, dest)
        except FileNotFoundError:
            continue
        if before == [_file_version(path) for path in files]:
            return scratch / "preview.sqlite3"
    raise ConflictError("database changed while taking the preview snapshot; retry the preview")


class _PreviewEvidence(ContentStore):
    def _path_for(self, digest):
        current = super()._path_for(digest)
        if self.legacy_objects is None or current.is_file():
            return current
        return self.legacy_objects / current.relative_to(self.objects_dir)

    def put_bytes(self, *args, **kwargs):
        raise ValidationError("cannot publish evidence during a preview")


@contextmanager
def local_preview_client(source):
    with TemporaryDirectory(prefix="dcp-preview-") as tmp:
        scratch = Path(tmp)
        resolved = Path(source).expanduser().resolve()
        path = _snapshot(resolved, scratch)
        cas = _PreviewEvidence(scratch / "cas")
        store_root = ContentStore.database_root(resolved)
        cas.objects_dir = store_root / "objects"
        cas.legacy_objects = None if (store_root / ".legacy-imported").exists() else resolved.parent / "cas" / "objects"
        with closing(StateDB(path, cas=cas)) as db:
            yield _LocalAppClient(ControlPlaneApp(db))
