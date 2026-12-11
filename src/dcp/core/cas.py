"""Content-addressed object store (CAS) with race-free GC, smart compression & physical accounting.

Fixes all v2 adversarial review findings:
- Cross-process flock + in-process RLock coordinate `put_*` and `sweep` (eliminates GC race).
- Mandatory `min_grace_seconds` protects freshly written objects before SQLite commit even during
  quota LRU eviction, and re-checks mtime before unlink.
- Smart compression: skips re-compressing already-compressed formats (PNG, ZIP, GZIP, ZSTD, JPEG)
  via a 1-byte envelope flag (`Z` = zlib level 3, `R` = raw).
- Streaming `put_stream` caps memory usage and cleanly truncates huge logs instead of OOM/crashing.
- Reports both logical bytes AND physical allocated disk bytes (`st_blocks * 512`).
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .storage_roots import cache_sweep_document_refs
from .errors import NotFoundError, ValidationError
from .schema import canonical_bytes, check_sha256, loads_strict_json, sha256_bytes

DEFAULT_MAX_OBJECT_BYTES = 16 * 1024 * 1024  # 16 MiB cap per object
DEFAULT_MIN_GRACE_SECONDS = 3600.0  # Never sweep objects written within the last hour

_PRECOMPRESSED_MAGIC: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"PK\x03\x04",  # ZIP
    b"\x1f\x8b",  # GZIP
    b"\x28\xb5\x2f\xfd",  # ZSTD
    b"\xff\xd8\xff",  # JPEG
)
_PRECOMPRESSED_MEDIA = frozenset(
    {"image/png", "image/jpeg", "application/zip", "application/gzip", "application/zstd"}
)


def _should_compress(data: bytes, media_type: str) -> bool:
    if len(data) < 128:
        return False
    if media_type.split(";")[0].strip().lower() in _PRECOMPRESSED_MEDIA:
        return False
    return not any(data.startswith(sig) for sig in _PRECOMPRESSED_MAGIC)


@dataclass(frozen=True)
class CasRef:
    sha256: str
    raw_bytes: int
    stored_bytes: int
    media_type: str = "application/octet-stream"
    compressed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "raw_bytes": self.raw_bytes,
            "stored_bytes": self.stored_bytes,
            "media_type": self.media_type,
            "compressed": self.compressed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CasRef:
        return cls(
            sha256=check_sha256(data.get("sha256"), "cas.sha256"),
            raw_bytes=int(data["raw_bytes"]),
            stored_bytes=int(data["stored_bytes"]),
            media_type=str(data.get("media_type", "application/octet-stream")),
            compressed=bool(data.get("compressed", True)),
        )


@dataclass(frozen=True)
class CasStats:
    object_count: int
    total_stored_bytes: int
    total_allocated_bytes: int


class PublicationPinError(RuntimeError):
    """The writer could not establish durable ownership of an object."""


class ContentStore:
    """Thread-safe & process-safe CAS with smart compression and grace-protected sweep."""

    def __init__(
        self,
        root: Path,
        *,
        compression_level: int = 3,
        max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES,
    ) -> None:
        self.root = Path(root)
        self.compression_level = compression_level
        self.max_object_bytes = max_object_bytes
        self.objects_dir = self.root / "objects"
        self.tmp_dir = self.root / "tmp"
        self.lock_path = self.root / ".cas.lock"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._mem_lock = threading.RLock()
        self._expiry_walk: Iterator[Path] | None = None
        self._pin_before_put: Callable[[str], None] | None = None

    @staticmethod
    def database_root(path: Path) -> Path:
        path = path.resolve()
        if path.suffix == ".sqlite3":
            return path.with_suffix(".cas")
        # Keep e.g. state.db distinct from state.sqlite3, even with the same stem.
        return path.parent / ".dcp-cas" / path.name

    def with_publication_pin(self, pin: Callable[[str], None]) -> ContentStore:
        """Share the store and its locks, binding a durable owner to this writer only."""
        writer = copy(self)
        writer._pin_before_put = pin
        return writer

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[None]:
        with self._mem_lock:
            with self.lock_path.open("a+b") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def gc_boundary(self, *, collecting: bool = False):
        """Backups may coexist with publication, but neither GC path may unlink objects."""
        with (self.root / ".gc.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if collecting else fcntl.LOCK_SH)
            yield

    @contextmanager
    def publication_boundary(self, *, snapshot: bool):
        """Drain pin-before-put writers before copying their SQLite ownership records."""
        with (self.root / ".publication.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if snapshot else fcntl.LOCK_SH)
            yield

    def _path_for(self, digest: str) -> Path:
        check_sha256(digest, "cas digest")
        return self.objects_dir / digest[:2] / digest[2:4] / f"{digest}.obj"

    def put_bytes(
        self,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
    ) -> CasRef:
        if self._pin_before_put is not None:
            with self.publication_boundary(snapshot=False):
                return self._put_bytes(data, media_type)
        return self._put_bytes(data, media_type)

    def _put_bytes(self, data: bytes, media_type: str) -> CasRef:
        if not isinstance(data, (bytes, bytearray)):
            raise ValidationError("CAS payload must be bytes")
        raw = bytes(data)
        if len(raw) > self.max_object_bytes:
            raise ValidationError(
                f"CAS payload ({len(raw)} bytes) exceeds limit ({self.max_object_bytes})"
            )
        digest = sha256_bytes(raw)
        target = self._path_for(digest)
        # Commit the root before checking for an existing object or publishing a new
        # one. A sweep with an older snapshot holds the CAS lock and must finish first.
        if self._pin_before_put is not None:
            try:
                self._pin_before_put(digest)
            except Exception as exc:
                raise PublicationPinError(f"could not pin CAS object {digest}: {exc}") from exc

        def existing_ref() -> CasRef | None:
            try:
                with target.open("rb") as obj:
                    os.utime(obj.fileno(), None)
                    return CasRef(
                        digest, len(raw), os.fstat(obj.fileno()).st_size, media_type,
                        compressed=obj.read(1) == b"Z",
                    )
            except FileNotFoundError:
                return None

        with ExitStack() as cleanup:
            with self._locked(exclusive=False):
                if (ref := existing_ref()) is not None:
                    return ref
                tmp = cleanup.enter_context(
                    tempfile.NamedTemporaryFile(prefix=".put-", dir=self.tmp_dir, delete=False)
                )
                tmp_path = Path(tmp.name)
                cleanup.callback(tmp_path.unlink, missing_ok=True)
                # Register the writer before sweep can inspect this name. Only this
                # temporary file stays locked during compression and disk I/O.
                fcntl.flock(tmp.fileno(), fcntl.LOCK_EX)

            use_zlib = _should_compress(raw, media_type)
            encoded = (
                b"Z" + zlib.compress(raw, level=self.compression_level)
                if use_zlib
                else b"R" + raw
            )
            tmp.write(encoded)
            tmp.flush()
            os.fsync(tmp.fileno())

            # Serialize publication with sweep and other processes publishing the
            # same digest (possibly using different compression settings).
            with self._locked(exclusive=True):
                if (ref := existing_ref()) is not None:
                    return ref
                target.parent.mkdir(parents=True, exist_ok=True)
                os.utime(tmp.fileno(), None)  # Grace starts at publication, even after a slow fsync.
                os.replace(tmp_path, target)
            return CasRef(digest, len(raw), len(encoded), media_type, compressed=use_zlib)

    def put_stream(
        self,
        stream: IO[bytes],
        *,
        media_type: str = "text/plain; charset=utf-8",
        max_bytes: int | None = None,
        tail_chars: int = 1200,
        strategy: str = "head",
        head_bytes: int = 2 * 1024 * 1024,
    ) -> tuple[CasRef | None, bool, str]:
        """Stream bytes with bounded memory; truncates safely past `max_bytes` instead of OOM.

        - `strategy="head"` (default): keeps the first `cap` bytes.
        - `strategy="head_tail"`: for streams exceeding `cap`, keeps up to `head_bytes` from the start
          plus the trailing bytes up to `cap` (default 2 MiB head + 14 MiB tail under the 16 MiB cap),
          while keeping streams `<= cap` byte-for-byte identical.
        """
        cap = self.max_object_bytes if max_bytes is None else min(max_bytes, self.max_object_bytes)
        if cap <= 0:
            raise ValidationError(f"put_stream max_bytes must be positive, got {cap}")
        use_head_tail = strategy == "head_tail"
        head_cap = min(max(0, head_bytes), max(1, cap // 4)) if use_head_tail else cap
        # Reserve room for the truncation marker so total payload never exceeds `cap`.
        marker_reserve = 160 if use_head_tail else 64
        tail_cap = max(0, cap - head_cap - marker_reserve) if use_head_tail else 0

        chunks: list[bytes] = []
        collected = 0
        total_read = 0
        truncated = False
        tail_buf = bytearray()
        tail_byte_cap = tail_chars * 4
        head_tail_overflow = bytearray()
        overflow_active = False

        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total_read += len(chunk)
            tail_buf.extend(chunk)
            if len(tail_buf) > tail_byte_cap:
                del tail_buf[: len(tail_buf) - tail_byte_cap]

            if not use_head_tail:
                if collected < cap:
                    room = cap - collected
                    piece = chunk[:room]
                    chunks.append(piece)
                    collected += len(piece)
                    if len(chunk) > room:
                        truncated = True
                else:
                    truncated = True
            else:
                if not overflow_active:
                    if collected + len(chunk) <= cap:
                        chunks.append(chunk)
                        collected += len(chunk)
                    else:
                        # Transition once into bounded head + ring-buffered tail mode
                        overflow_active = True
                        truncated = True
                        full_so_far = b"".join(chunks) + chunk
                        chunks = [full_so_far[:head_cap]]
                        collected = len(chunks[0])
                        if tail_cap > 0:
                            rest = full_so_far[head_cap:]
                            head_tail_overflow.extend(rest[-tail_cap:])
                else:
                    if tail_cap > 0:
                        head_tail_overflow.extend(chunk)
                        if len(head_tail_overflow) > tail_cap:
                            del head_tail_overflow[: len(head_tail_overflow) - tail_cap]

        tail_text = tail_buf.decode("utf-8", errors="replace").strip()[-tail_chars:]
        if total_read == 0:
            return None, False, ""

        if not truncated:
            payload = b"".join(chunks)
        elif use_head_tail:
            head_part = chunks[0] if chunks else b""
            tail_part = bytes(head_tail_overflow)
            omitted = max(0, total_read - len(head_part) - len(tail_part))
            notice = (
                f"\n... [DCP log truncated: raw={total_read}B, kept head={len(head_part)}B + "
                f"tail={len(tail_part)}B, omitted={omitted}B] ...\n"
            ).encode("utf-8")
            max_tail = max(0, cap - len(head_part) - len(notice))
            if len(tail_part) > max_tail:
                tail_part = tail_part[-max_tail:] if max_tail > 0 else b""
                omitted = max(0, total_read - len(head_part) - len(tail_part))
                notice = (
                    f"\n... [DCP log truncated: raw={total_read}B, kept head={len(head_part)}B + "
                    f"tail={len(tail_part)}B, omitted={omitted}B] ...\n"
                ).encode("utf-8")
            payload = (head_part + notice + tail_part)[:cap]
        else:
            payload = b"".join(chunks)
            notice = b"\n... [DCP output truncated at byte limit] ...\n"
            if cap <= len(notice):
                payload = payload[:cap]
            else:
                payload = (payload[: cap - len(notice)] + notice)[:cap]

        ref = self.put_bytes(payload, media_type=media_type)
        return ref, truncated, tail_text

    def put_json(self, value: Any) -> CasRef:
        return self.put_bytes(canonical_bytes(value), media_type="application/json")

    def put_text(self, text: str) -> CasRef:
        return self.put_bytes(text.encode("utf-8"), media_type="text/plain; charset=utf-8")

    def exists(self, digest: str) -> bool:
        return self._path_for(digest).is_file()

    def get_bytes(self, digest: str) -> bytes:
        target = self._path_for(digest)
        try:
            encoded = target.read_bytes()
        except FileNotFoundError as exc:
            raise NotFoundError(f"CAS object not found: {digest}") from exc
        if not encoded:
            raise ValidationError(f"corrupted empty CAS object: {digest}")
        flag, body = encoded[:1], encoded[1:]
        if flag == b"Z":
            try:
                raw = zlib.decompress(body)
            except zlib.error as exc:
                raise ValidationError(f"corrupted CAS object {digest}: {exc}") from exc
        elif flag == b"R":
            raw = body
        else:
            raise ValidationError(f"unknown CAS envelope flag for {digest}")
        if sha256_bytes(raw) != digest:
            raise ValidationError(f"CAS integrity mismatch for {digest}")
        return raw

    def get_json(self, digest: str) -> Any:
        return loads_strict_json(self.get_bytes(digest), max_bytes=self.max_object_bytes)

    def get_text(self, digest: str) -> str:
        return self.get_bytes(digest).decode("utf-8", errors="replace")

    def stats(self) -> CasStats:
        count = 0
        logical = 0
        allocated = 0
        for p in self.objects_dir.rglob("*.obj"):
            try:
                st = p.stat()
                logical += st.st_size
                allocated += getattr(st, "st_blocks", 0) * 512 or st.st_size
                count += 1
            except FileNotFoundError:
                continue
        return CasStats(
            object_count=count,
            total_stored_bytes=logical,
            total_allocated_bytes=allocated,
        )

    def _walk_entries(self, directory: Path) -> Iterator[Path]:
        # Yield directories too so an empty shard still counts against the budget.
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                yield path
                if entry.is_dir(follow_symlinks=False):
                    yield from self._walk_entries(path)

    @staticmethod
    def _remove_stale_temp(path: Path, cutoff: float) -> None:
        try:
            if path.stat().st_mtime < cutoff:
                with path.open("rb") as staged:
                    try:
                        fcntl.flock(staged.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return
                    path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    def sweep_expired_batch(self, *, max_age_seconds: float, max_entries: int) -> int:
        """Age out a bounded slice of an ephemeral store between executions."""
        cutoff = time.time() - max(DEFAULT_MIN_GRACE_SECONDS, max_age_seconds)
        removed = 0
        with self.gc_boundary(collecting=True), self._locked(exclusive=True):
            if self._expiry_walk is None:
                self._expiry_walk = self._walk_entries(self.root)
            for _ in range(max_entries):
                path = next(self._expiry_walk, None)
                if path is None:
                    self._expiry_walk = None
                    break
                if path.parent == self.tmp_dir and path.name.startswith(".put-"):
                    self._remove_stale_temp(path, cutoff)
                elif path.suffix == ".obj" and self.objects_dir in path.parents:
                    try:
                        if path.stat().st_mtime <= cutoff:
                            path.unlink()
                            removed += 1
                    except FileNotFoundError:
                        pass
        return removed

    def sweep(
        self,
        *,
        pinned_digests: set[str] | frozenset[str] = frozenset(),
        pinned_provider: Callable[[], set[str] | frozenset[str]] | None = None,
        max_age_seconds: float | None = None,
        max_total_bytes: int | None = None,
        min_grace_seconds: float = DEFAULT_MIN_GRACE_SECONDS,
        now: float | None = None,
    ) -> dict[str, int]:
        """Exclusive-locked mark-and-sweep respecting `pinned_digests` AND `min_grace_seconds`."""
        current = time.time() if now is None else now
        removed_count = 0
        removed_bytes = 0

        with self.gc_boundary(collecting=True), cache_sweep_document_refs():
            # Directory scans and sorting do not block publication. Recheck each
            # candidate's timestamp and current ownership under the publication lock.
            for tmp in self.tmp_dir.glob(".put-*"):
                with self._locked(exclusive=True):
                    self._remove_stale_temp(tmp, current - max(3600.0, min_grace_seconds))

            candidates = []
            total_bytes = 0
            for path in self.objects_dir.rglob("*.obj"):
                try:
                    st = path.stat()
                except FileNotFoundError:
                    continue
                allocated = getattr(st, "st_blocks", 0) * 512 or st.st_size
                total_bytes += allocated
                if current - st.st_mtime >= min_grace_seconds:
                    candidates.append((st.st_mtime, st.st_mtime_ns, path, allocated))
            candidates.sort()
            # Remove expired objects first, then LRU objects until below quota.
            # Avoid marking the whole DB repeatedly for batches of long-lived pins.
            remaining = candidates
            first = True
            batch_size = 512
            offset = 0
            if remaining and pinned_provider is not None:
                # Warm immutable document refs outside the publication lock. Ownership
                # must still be sampled again under the lock, including newly added roots.
                pinned_provider()
            while offset < len(remaining):
                with self._locked(exclusive=True):
                    pins = pinned_digests
                    if pinned_provider is not None:
                        pins = pins | pinned_provider()
                    if first:
                        remaining = [item for item in candidates if item[2].stem not in pins]
                        first = False
                    retain_rest = False
                    for mtime, mtime_ns, path, allocated in remaining[offset:offset + batch_size]:
                        expired = max_age_seconds is not None and current - mtime >= max_age_seconds
                        if not expired and (max_total_bytes is None or total_bytes <= max_total_bytes):
                            retain_rest = True
                            break
                        if path.stem in pins:
                            continue
                        try:
                            if path.stat().st_mtime_ns != mtime_ns:
                                continue
                            path.unlink()
                        except FileNotFoundError:
                            continue
                        removed_count += 1
                        removed_bytes += allocated
                        total_bytes -= allocated
                if retain_rest:
                    break
                offset += batch_size

        return {
            "removed_objects": removed_count,
            "removed_bytes": removed_bytes,
            "remaining_bytes": max(0, total_bytes),
        }
