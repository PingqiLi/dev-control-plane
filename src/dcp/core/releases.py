"""Bounded rolling release slot manager (max 3 slots, flock-serialized atomic switch)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConflictError, NotFoundError, ValidationError

_LOG = logging.getLogger(__name__)
SLOTS: tuple[str, ...] = ("slot-a", "slot-b", "slot-c")
_LEGACY_RELEASE_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^v?\d+\.\d+\.\d+(?:[-._+][0-9A-Za-z._+-]+)?$", re.IGNORECASE),
    re.compile(
        r"^(?:release|rel|dcp)[-_](?:v?\d+\.\d+\.\d+|\d{8})(?:[-._+][0-9A-Za-z._+-]+)?$",
        re.IGNORECASE,
    ),
    re.compile(r"^\d{8}[-_][0-9a-fA-F]{6,40}$"),
)


def _is_legacy_dcp_release_dir(entry: Path) -> bool:
    """Return True iff `entry` matches DCP pre-slot release naming or contains DCP release metadata."""
    name = entry.name
    if any(pat.match(name) for pat in _LEGACY_RELEASE_NAME_PATTERNS):
        return True
    if (entry / ".release.json").is_file() or (entry / "release.json").is_file():
        return True
    if (entry / "wheel").is_dir():
        return True
    for pattern in ("dcp-*.whl", "dev_control_plane-*.whl"):
        if any(p.is_file() for p in entry.glob(pattern)):
            return True
    return False


def _resolve_git_dir(repo_path: Path) -> Path:
    dot_git = repo_path / ".git"
    return dot_git if dot_git.exists() else repo_path


STAGE_TTL = 1800


def _artifact_digest(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if relative == ".release.json":
            continue
        if path.is_symlink():
            content = ["link", os.readlink(path)]
        elif path.is_dir():
            content = ["dir"]
        else:
            with path.open("rb") as stream:
                content = ["file", hashlib.file_digest(stream, "sha256").hexdigest()]
        digest.update(json.dumps([relative, content]).encode() + b"\n")
    return digest.hexdigest()


@dataclass(frozen=True)
class ReleaseSlot:
    slot: str
    version: str
    commit_sha: str
    installed_at: float
    path: Path
    wheel_sha256: str | None = None

    generation: str | None = None
    digest: str | None = None
    lease_until: float = 0
    baseline: str | None = None
    baseline_generation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "slot": self.slot,
            "version": self.version,
            "commit_sha": self.commit_sha,
            "installed_at": self.installed_at,
            "path": str(self.path),
            "generation": self.generation,
            "digest": self.digest,
        }
        if self.wheel_sha256 is not None:
            out["wheel_sha256"] = self.wheel_sha256
        return out


class ReleaseManager:
    slots: tuple[str, ...] = SLOTS

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.current_link = self.root / "current"
        self.previous_link = self.root / "previous"
        self._lock_file = self.root / ".release.lock"
        self._mem_lock = threading.Lock()
        self._staged = {}
        self._seen_slots = set()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._mem_lock:
            with self._lock_file.open("a+b") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _slot_meta_path(self, slot: str) -> Path:
        return self.root / slot / ".release.json"

    def current_slot(self) -> str | None:
        if self.current_link.is_symlink():
            return os.readlink(self.current_link)
        return None

    def _read_slot(self, slot: str) -> ReleaseSlot | None:
        meta = self._slot_meta_path(slot)
        if not meta.is_file():
            return None
        data = json.loads(meta.read_text(encoding="utf-8"))
        return ReleaseSlot(
            slot=slot,
            version=data["version"],
            commit_sha=data["commit_sha"],
            installed_at=float(data["installed_at"]),
            path=self.root / slot,
            wheel_sha256=data.get("wheel_sha256"),
            generation=data.get("generation"), digest=data.get("digest"),
            lease_until=data.get("lease_until", 0), baseline=data.get("baseline"),
            baseline_generation=data.get("baseline_generation"),
        )

    def current_release(self) -> ReleaseSlot | None:
        curr = self.current_slot()
        if curr is None:
            return None
        return self._read_slot(curr)

    def previous_slot(self) -> str | None:
        if self.previous_link.is_symlink():
            return os.readlink(self.previous_link)
        return None

    def find_slot_wheel(self, slot: str | None = None) -> Path | None:
        """Return the `.whl` file inside `slot` (or `current` when `slot is None`), if present."""
        target_slot = slot or self.current_slot()
        if not target_slot:
            return None
        slot_dir = self.root / target_slot
        if not slot_dir.is_dir():
            return None
        wheels = sorted(slot_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
        return wheels[0] if wheels else None

    def list_slots(self) -> list[ReleaseSlot]:
        out: list[ReleaseSlot] = []
        for slot in SLOTS:
            rec = self._read_slot(slot)
            if rec is not None:
                out.append(rec)
        return out

    def _pick_next_slot(self) -> str:
        curr = self.current_slot()
        prev = self.previous_slot()
        for slot in SLOTS:
            if slot in (curr, prev):
                continue
            record = self._read_slot(slot)
            if record is None or record.lease_until <= time.time():
                return slot
        raise ConflictError("all inactive release slots are reserved")

    def _atomic_symlink(self, link: Path, target_name: str) -> None:
        tmp = self.root / f".{link.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        os.symlink(target_name, tmp)
        os.replace(tmp, link)

    def _verify_descendant(self, repo_path: Path, current_sha: str, new_sha: str) -> None:
        if current_sha.startswith("-") or new_sha.startswith("-"):
            raise ValidationError("commit_sha must not start with '-'")
        repo = Path(repo_path)
        if not repo.exists():
            raise ValidationError(f"git repository not found: {repo}")
        git_dir = _resolve_git_dir(repo)
        proc = subprocess.run(
            ["git", "--git-dir", str(git_dir), "merge-base", "--is-ancestor", current_sha, new_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return
        if proc.returncode == 1:
            raise ConflictError(
                f"refusing non-descendant release: {new_sha} is not a descendant of current "
                f"commit {current_sha}; merge latest main first or pass allow_rollback=True"
            )
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise ConflictError(
            f"cannot verify release ancestry ({current_sha} -> {new_sha}) in {repo}: {detail}; "
            "merge latest main first or pass allow_rollback=True"
        )

    def _check_cas_unlocked(
        self,
        expected_current_sha: str | None,
        *,
        allow_rollback: bool = False,
    ) -> str | None:
        curr_release = self.current_release()
        current_sha = curr_release.commit_sha if curr_release is not None else None
        if expected_current_sha is not None and not allow_rollback:
            if (current_sha or "") != expected_current_sha:
                raise ConflictError(
                    f"release CAS conflict: expected current commit_sha={expected_current_sha!r}, "
                    f"actual={current_sha!r}; refresh baseline or pass allow_rollback=True"
                )
        return current_sha

    def _stage_unlocked(
        self,
        src: Path,
        *,
        version: str,
        commit_sha: str,
        now: float | None = None,
        expected_current_sha: str | None = None,
        repo_path: Path | None = None,
        allow_rollback: bool = False,
        wheel_sha256: str | None = None,
    ) -> ReleaseSlot:
        current_sha = self._check_cas_unlocked(expected_current_sha, allow_rollback=allow_rollback)
        if (
            repo_path is not None
            and current_sha
            and current_sha != commit_sha
            and not allow_rollback
        ):
            self._verify_descendant(Path(repo_path), current_sha, commit_sha)

        self._prune_legacy_dirs_unlocked(staging_only=True, preserve=src)
        baseline = self.current_release()
        slot = self._pick_next_slot()
        dest = self.root / slot
        if self.root.resolve().is_relative_to(src.resolve()):
            raise ValidationError("release source contains the slot directory")
        with tempfile.TemporaryDirectory(prefix=".staging.", dir=self.root) as tmp:
            prepared = Path(tmp) / "payload"
            shutil.copytree(src, prepared, symlinks=True)
            ts = time.time() if now is None else now
            meta = {"version": version, "commit_sha": commit_sha, "installed_at": ts,
                    "generation": uuid.uuid4().hex, "digest": _artifact_digest(prepared),
                    "lease_until": time.time() + STAGE_TTL, "baseline": current_sha,
                    "baseline_generation": baseline.generation if baseline else None}
            if wheel_sha256 is not None:
                meta["wheel_sha256"] = wheel_sha256
            metadata = prepared / ".release.json"
            metadata.unlink(missing_ok=True)
            metadata.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            if dest.exists():
                shutil.rmtree(dest)
            os.replace(prepared, dest)
        record = self._read_slot(slot)
        # Legacy same-instance activation is unambiguous only for a slot's first generation.
        self._staged[slot] = None if slot in self._seen_slots else (threading.current_thread(), record)
        self._seen_slots.add(slot)
        return record

    def _activate_unlocked(
        self,
        slot: str,
        *,
        expected_current_sha: str | None = None,
        allow_rollback: bool = False,
        generation=None, commit_sha=None, digest=None,
    ) -> ReleaseSlot:
        if slot not in SLOTS:
            raise ValidationError(f"invalid release slot: {slot!r}")
        rec = self._read_slot(slot)
        if rec is None:
            raise NotFoundError(f"release slot metadata not found for {slot!r}")
        self._check_cas_unlocked(expected_current_sha, allow_rollback=allow_rollback)
        if generation is None and commit_sha is None and digest is None:
            staged = self._staged.get(slot)
            if staged and staged[0] is threading.current_thread():
                receipt = staged[1]
                generation, commit_sha, digest = receipt.generation, receipt.commit_sha, receipt.digest
        if (not generation or (generation, commit_sha, digest) != (rec.generation, rec.commit_sha, rec.digest)
                or rec.lease_until <= time.time() or rec.digest != _artifact_digest(rec.path)):
            raise ConflictError("staged release generation, commit, digest or lease conflict")
        self._check_cas_unlocked(rec.baseline or "", allow_rollback=allow_rollback)
        current = self.current_release()
        if rec.baseline_generation != (current.generation if current else None):
            raise ConflictError("current release generation changed since staging")
        prev = self.current_slot()
        # Switch current first, then previous, so `current` is always valid
        self._atomic_symlink(self.current_link, slot)
        if prev is not None and prev != slot:
            self._atomic_symlink(self.previous_link, prev)
        meta_path = self._slot_meta_path(slot)
        meta = json.loads(meta_path.read_text())
        meta["lease_until"] = 0
        with tempfile.TemporaryDirectory(prefix=".staging.", dir=self.root) as directory:
            tmp = Path(directory) / "release.json"
            tmp.write_text(json.dumps(meta))
            os.replace(tmp, meta_path)
        self._staged.pop(slot, None)
        try:
            self._prune_legacy_dirs_unlocked()
        except Exception:
            _LOG.warning("best-effort legacy release pruning failed in %s", self.root, exc_info=True)
        return rec

    def stage(
        self,
        source_dir: Path,
        *,
        version: str,
        commit_sha: str,
        now: float | None = None,
        expected_current_sha: str | None = None,
        repo_path: Path | None = None,
        allow_rollback: bool = False,
        wheel_sha256: str | None = None,
    ) -> ReleaseSlot:
        """Populate an inactive slot with release payload & metadata WITHOUT switching `current`."""
        src = Path(source_dir)
        if not src.is_dir():
            raise ValidationError(f"release source directory not found: {src}")
        with self._locked():
            return self._stage_unlocked(
                src,
                version=version,
                commit_sha=commit_sha,
                now=now,
                expected_current_sha=expected_current_sha,
                repo_path=repo_path,
                allow_rollback=allow_rollback,
                wheel_sha256=wheel_sha256,
            )

    def abort_stage(self, slot: str, generation: str | None = None) -> bool:
        """Release an unactivated reservation, fencing stale deployment receipts."""
        if slot not in SLOTS:
            raise ValidationError(f"invalid release slot: {slot!r}")
        with self._locked():
            if slot in (self.current_slot(), self.previous_slot()):
                return False
            record = self._read_slot(slot)
            if not record or not record.lease_until or (generation is not None and record.generation != generation):
                return False
            shutil.rmtree(record.path)
            self._staged.pop(slot, None)
            return True

    def activate(
        self,
        slot: str,
        *,
        expected_current_sha: str | None = None,
        allow_rollback: bool = False,
        generation: str | None = None, commit_sha: str | None = None, digest: str | None = None,
    ) -> ReleaseSlot:
        """Atomically switch `current` to a previously staged `slot` after CAS verification."""
        with self._locked():
            return self._activate_unlocked(
                slot, generation=generation, commit_sha=commit_sha, digest=digest,
                expected_current_sha=expected_current_sha,
                allow_rollback=allow_rollback,
            )

    def install(
        self,
        source_dir: Path,
        *,
        version: str,
        commit_sha: str,
        now: float | None = None,
        expected_current_sha: str | None = None,
        repo_path: Path | None = None,
        allow_rollback: bool = False,
        wheel_sha256: str | None = None,
    ) -> ReleaseSlot:
        src = Path(source_dir)
        if not src.is_dir():
            raise ValidationError(f"release source directory not found: {src}")
        with self._locked():
            staged = self._stage_unlocked(
                src,
                version=version,
                commit_sha=commit_sha,
                now=now,
                expected_current_sha=expected_current_sha,
                repo_path=repo_path,
                allow_rollback=allow_rollback,
                wheel_sha256=wheel_sha256,
            )
            return self._activate_unlocked(staged.slot, generation=staged.generation, commit_sha=staged.commit_sha,
                                           digest=staged.digest, allow_rollback=True)

    def _protected_symlink_targets(self) -> tuple[set[str], set[Path]]:
        protected_names: set[str] = set(self.slots) | {"current", "previous"}
        protected_paths: set[Path] = set()
        for link in (self.current_link, self.previous_link):
            if not link.is_symlink():
                continue
            try:
                raw_target = os.readlink(link)
            except OSError:
                continue
            if raw_target:
                protected_names.add(raw_target)
                protected_names.add(Path(raw_target).name)
                try:
                    protected_paths.add((self.root / raw_target).resolve())
                except OSError:
                    pass
            try:
                protected_paths.add(link.resolve())
            except OSError:
                pass
        return protected_names, protected_paths

    def _prune_legacy_dirs_unlocked(self, *, staging_only=False, preserve=None) -> list[str]:
        if not self.root.is_dir():
            return []
        protected_names, protected_paths = self._protected_symlink_targets()
        if preserve is not None:
            protected_paths.add(preserve.resolve())
        removed: list[str] = []
        for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                stale_upload = entry.name.startswith(".staging.") and entry.stat().st_mtime < time.time() - STAGE_TTL
            except OSError:
                continue
            if (staging_only or entry.name.startswith(".")) and not stale_upload:
                continue
            if entry.name in protected_names:
                continue
            try:
                resolved_entry = entry.resolve()
            except OSError:
                continue
            if any(resolved_entry == p or resolved_entry in p.parents for p in protected_paths):
                continue
            if not stale_upload and not _is_legacy_dcp_release_dir(entry):
                continue
            try:
                shutil.rmtree(entry)
            except FileNotFoundError:
                continue
            except OSError:
                _LOG.warning("Could not prune release directory %s", entry, exc_info=True)
                continue
            removed.append(entry.name)
        return removed

    def prune_legacy_dirs(self) -> list[str]:
        """Safely remove pre-slot DCP release directories directly under `self.root`.

        Never touches:
        - symlinks (`current`, `previous`) or the resolved real targets they point to,
        - managed rolling slots (`slot-a`, `slot-b`, `slot-c`),
        - fresh staging uploads, other hidden directories or unrelated non-DCP directories.
        """
        with self._locked():
            return self._prune_legacy_dirs_unlocked()

    def rollback(self) -> ReleaseSlot:
        with self._locked():
            prev = self.previous_slot()
            curr = self.current_slot()
            if prev is None or prev == curr:
                raise NotFoundError("no previous release slot available for rollback")
            rec = self._read_slot(prev)
            if rec is None:
                raise NotFoundError("no previous release slot available for rollback")
            self._atomic_symlink(self.current_link, prev)
            if curr is not None:
                self._atomic_symlink(self.previous_link, curr)
            return rec

    def total_bytes(self) -> int:
        total = 0
        for slot in SLOTS:
            d = self.root / slot
            if not d.is_dir():
                continue
            for p in d.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    try:
                        st = p.lstat()
                        total += getattr(st, "st_blocks", 0) * 512 or st.st_size
                    except FileNotFoundError:
                        pass
        return total
