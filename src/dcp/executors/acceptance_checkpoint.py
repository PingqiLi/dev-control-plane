"""Fingerprint-bound atomic local checkpoint store for resumable AI acceptance reviews.

Each task checkpoint is stored as a single compact JSON file under
`<base_dir>/<project_id>/<safe_task_id>.json`, keyed by the immutable
`review_fingerprint` (commit SHA + description/issue-body/acceptance digests +
unaccepted goal node IDs). Any spec or commit change automatically invalidates
prior checkpoints; settled tasks delete their checkpoint immediately.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core.schema import sha256_json

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
DEFAULT_CHECKPOINT_TTL_SEC = 24 * 3600.0


def default_checkpoint_base_dir() -> Path:
    """Return default local checkpoint directory (overridable via DCP_ACCEPTANCE_CHECKPOINT_DIR)."""
    env_dir = os.environ.get("DCP_ACCEPTANCE_CHECKPOINT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local/state/dcp/acceptance-checkpoints"


def compute_review_snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
    """Compute canonical immutable fingerprint matching server-side AcceptanceRouterMixin."""
    return sha256_json(
        {
            "commit_sha": str(snapshot.get("commit_sha") or ""),
            "description_cas_sha256": snapshot.get("description_cas_sha256") or None,
            "issue_body_cas_sha256": snapshot.get("issue_body_cas_sha256") or None,
            "acceptance_sha256": snapshot.get("acceptance_sha256") or None,
            "node_ids": sorted(
                str(x).strip() for x in (snapshot.get("node_ids") or []) if str(x).strip()
            ),
        }
    )


def _safe_segment(raw: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(raw or "").strip()).strip("._-")
    if not cleaned:
        cleaned = "item"
    if len(cleaned) > 64 or cleaned != str(raw or "").strip():
        digest = hashlib.sha256(str(raw or "").encode("utf-8")).hexdigest()[:10]
        return f"{cleaned[:48]}-{digest}"
    return cleaned


class _AtomicJsonStore:
    @contextmanager
    def _locked(self):
        self.project_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            fd = os.open(self.project_dir, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _prune_temps(self, cutoff, target_glob):
        removed = 0
        for path in self.project_dir.glob(f".{target_glob}.*.*.tmp"):
            if not re.fullmatch(r"\.[A-Za-z0-9._-]+\.json\.[0-9]+\.[0-9]+\.tmp", path.name):
                continue
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def _read_raw_unlocked(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_atomic_unlocked(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp_path = path.parent / tmp_name
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise


class AcceptanceCheckpointStore(_AtomicJsonStore):
    """Thread-safe atomic JSON checkpoint store keyed by `(project_id, task_id, review_fingerprint)`."""

    def __init__(
        self,
        base_dir: Path | str,
        project_id: str,
        *,
        ttl_sec: float = DEFAULT_CHECKPOINT_TTL_SEC,
    ) -> None:
        self.base_dir = Path(base_dir).expanduser()
        self.project_id = str(project_id).strip()
        self.ttl_sec = max(60.0, float(ttl_sec))
        self.project_dir = self.base_dir / _safe_segment(self.project_id)
        self._lock = threading.Lock()

    def task_path(self, task_id: str) -> Path:
        return self.project_dir / f"{_safe_segment(task_id)}.json"

    def load_task_slots(
        self,
        task_id: str,
        review_fingerprint: str,
        *,
        now: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Load valid, non-expired cached reviewer slot results matching `review_fingerprint`."""
        ts_now = time.time() if now is None else float(now)
        fp = str(review_fingerprint or "").strip()
        if not fp or not self.project_dir.is_dir():
            return {}
        path = self.task_path(task_id)
        with self._locked():
            doc = self._read_raw_unlocked(path)
            if not doc:
                return {}
            if str(doc.get("project_id") or "") != self.project_id or str(doc.get("task_id") or "") != str(task_id):
                return {}
            if str(doc.get("review_fingerprint") or "") != fp:
                return {}
            raw_slots = doc.get("slots")
            if not isinstance(raw_slots, dict):
                return {}
            valid: dict[str, dict[str, Any]] = {}
            for prof_id, entry in raw_slots.items():
                if not isinstance(entry, dict):
                    continue
                saved_at = float(entry.get("saved_at") or 0.0)
                if saved_at <= 0.0 or (ts_now - saved_at) > self.ttl_sec:
                    continue
                run = entry.get("run")
                if not isinstance(run, dict) or not run.get("ok") or not isinstance(run.get("payload"), dict):
                    continue
                results = run["payload"].get("results")
                if not isinstance(results, list) or not results:
                    continue
                origin_prof = str(entry.get("origin_profile") or prof_id).strip() or str(prof_id)
                valid[str(prof_id)] = {
                    "profile_id": str(prof_id),
                    "origin_profile": origin_prof,
                    "saved_at": saved_at,
                    "run": dict(run),
                }
            return valid

    def save_slot(
        self,
        task_id: str,
        review_fingerprint: str,
        profile_id: str,
        run: dict[str, Any],
        *,
        origin_profile: str | None = None,
        now: float | None = None,
    ) -> Path | None:
        """Atomically persist one completed successful reviewer slot for `task_id`."""
        if not isinstance(run, dict) or not run.get("ok") or not isinstance(run.get("payload"), dict):
            return None
        fp = str(review_fingerprint or "").strip()
        pid = str(profile_id or "").strip()
        if not fp or not pid:
            return None
        ts_now = time.time() if now is None else float(now)
        path = self.task_path(task_id)
        with self._locked():
            existing = self._read_raw_unlocked(path)
            if (
                isinstance(existing, dict)
                and str(existing.get("project_id") or "") == self.project_id
                and str(existing.get("task_id") or "") == str(task_id)
                and str(existing.get("review_fingerprint") or "") == fp
                and isinstance(existing.get("slots"), dict)
            ):
                slots = dict(existing["slots"])
            else:
                slots = {}
            slots[pid] = {
                "profile_id": pid,
                "origin_profile": str(origin_profile or pid).strip() or pid,
                "saved_at": ts_now,
                "run": dict(run),
            }
            doc = {
                "version": 1,
                "project_id": self.project_id,
                "task_id": str(task_id),
                "review_fingerprint": fp,
                "updated_at": ts_now,
                "slots": slots,
            }
            self._write_atomic_unlocked(path, doc)
            return path

    def clear_task(self, task_id: str) -> bool:
        """Delete checkpoint file for a settled task."""
        path = self.task_path(task_id)
        if not self.project_dir.is_dir():
            return False
        with self._locked():
            try:
                if path.exists():
                    path.unlink()
                    return True
            except OSError:
                return False
            return False

    def prune_expired(self, *, now: float | None = None) -> int:
        """Remove expired or corrupt checkpoint files for this project."""
        ts_now = time.time() if now is None else float(now)
        removed = 0
        if not self.project_dir.is_dir():
            return 0
        with self._locked():
            removed += self._prune_temps(ts_now - self.ttl_sec, "*.json")
            for path in list(self.project_dir.glob("*.json")):
                doc = self._read_raw_unlocked(path)
                if doc is None:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass
                    continue
                updated_at = float(doc.get("updated_at") or 0.0)
                if updated_at <= 0.0 or (ts_now - updated_at) > self.ttl_sec:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass
        return removed


class ReviewerCooldownStore(_AtomicJsonStore):
    """Persist temporary reviewer outages across acceptance batches."""

    # Multiple store instances in one process can share the same file.
    _lock = threading.Lock()

    def __init__(self, base_dir: Path | str, *, ttl_sec: float = 1800.0) -> None:
        self.path = Path(base_dir).expanduser() / "reviewer_cooldowns.json"
        self.project_dir = self.path.parent
        self.ttl_sec = ttl_sec

    def record_cooldown(
        self, profile_id: str, category: str, *, ttl_sec: float | None = None,
        reason: str = "", now: float | None = None,
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        ttl = max(0.0, self.ttl_sec if ttl_sec is None else ttl_sec)
        entry = {"profile_id": profile_id, "category": category, "until": timestamp + ttl, "reason": reason}
        with self._locked():
            records = self._read_raw_unlocked(self.path) or {}
            records[profile_id] = entry
            self._write_atomic_unlocked(self.path, records)
        return {**entry, "remaining_sec": ttl}

    @staticmethod
    def _active_records(records: dict[str, Any], timestamp: float) -> dict[str, dict[str, Any]]:
        return {
            pid: entry for pid, entry in records.items()
            if isinstance(entry, dict) and isinstance(entry.get("until"), (float, int))
            and entry["until"] > timestamp
        }

    def active_cooldowns(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        timestamp = time.time() if now is None else now
        if not self.project_dir.is_dir():
            return {}
        with self._locked():
            records = self._read_raw_unlocked(self.path) or {}
            return {
                pid: {**entry, "remaining_sec": entry["until"] - timestamp}
                for pid, entry in self._active_records(records, timestamp).items()
            }

    def clear_profile(self, profile_id: str) -> bool:
        if not self.project_dir.is_dir():
            return False
        with self._locked():
            records = self._read_raw_unlocked(self.path) or {}
            if profile_id not in records:
                return False
            del records[profile_id]
            self._write_atomic_unlocked(self.path, records)
            return True

    def prune_expired(self, *, now: float | None = None) -> int:
        timestamp = time.time() if now is None else now
        if not self.project_dir.is_dir():
            return 0
        with self._locked():
            records = self._read_raw_unlocked(self.path) or {}
            active = self._active_records(records, timestamp)
            removed = len(records) - len(active)
            if removed:
                self._write_atomic_unlocked(self.path, active)
            return removed + self._prune_temps(timestamp - self.ttl_sec, self.path.name)
