"""Prefer the running Codex turn's mailbox hooks to a second user submission."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import tomllib

from .hook_files import _locked_directory, _read_json, _write_json
from .hooks import HostHooks
from .protocol import MessageWakeRef

_UUID_RE = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def cache_name(project: str, host: str, thread: str) -> str:
    key = json.dumps([project, host, thread]).encode()
    return hashlib.sha256(key).hexdigest() + ".json"


def segment_id_from_rollout(path_or_name: Path | str, thread: str) -> str | None:
    """Extract the rotated segment UUID from `<prefix>-<thread>_<segment>.jsonl`."""
    name = path_or_name.name if isinstance(path_or_name, Path) else str(path_or_name)
    if not name.endswith(".jsonl") or not thread:
        return None
    match = re.search(rf"(?:^|-){re.escape(thread)}_({_UUID_RE})\.jsonl$", name, re.IGNORECASE)
    return match.group(1).lower() if match else None


def is_thread_rollout_name(name: str, thread: str) -> bool:
    """Match both `<prefix><thread>.jsonl` and rotated `<prefix>-<thread>_<segment>.jsonl`."""
    if not name.endswith(".jsonl") or not thread:
        return False
    return name.lower().endswith(f"{thread.lower()}.jsonl") or segment_id_from_rollout(name, thread) is not None


def _latest_versioned_db(home: Path, prefix: str, *, max_version: int = 16) -> Path | None:
    """Locate the highest-versioned `<prefix>_<N>.sqlite` via O(1) stat probes without scanning `home`."""
    for version in range(max_version, 0, -1):
        candidate = home / f"{prefix}_{version}.sqlite"
        try:
            if not candidate.is_symlink() and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _safe_under_home(home: Path, candidate: Path) -> bool:
    try:
        root = home.resolve(strict=True)
        if candidate.is_symlink() or not candidate.is_file():
            return False
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return False
        # Reject symlinked intermediate directories inside home.
        rel = candidate.relative_to(home) if candidate.is_relative_to(home) else resolved.relative_to(root)
        cur = home
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return True
    except (OSError, ValueError):
        return False


def state_rollout_path(home: Path, thread: str) -> Path | None:
    """Read the authoritative current rollout path for `thread` from `state_<N>.sqlite`."""
    db_path = _latest_versioned_db(home, "state")
    if db_path is None:
        return None
    try:
        db = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            row = db.execute("SELECT rollout_path FROM threads WHERE id=?", (thread,)).fetchone()
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return None
    if not row or not isinstance(row[0], str) or not row[0].strip():
        return None
    candidate = Path(row[0])
    if not is_thread_rollout_name(candidate.name, thread) or not _safe_under_home(home, candidate):
        return None
    return candidate


def _active_segment_id(home: Path, thread: str, session_files=None) -> str | None:
    current = state_rollout_path(home, thread)
    if current is not None and current.parent.name != "archived_sessions":
        return segment_id_from_rollout(current, thread)
    if session_files is not None:
        for path in session_files(thread):
            if path.parent.name == "archived_sessions":
                continue
            return segment_id_from_rollout(path, thread)
    return None


def _in_progress(home: Path, thread: str, *, session_files=None) -> bool | None:
    """One indexed read. A loaded desktop thread can hold its writer lock while idle.

    Rotated Codex rollouts record new turns in `thread_turns` under the segment UUID
    suffix (`<thread>_<segment>.jsonl`) while the base thread ID stays on its final
    pre-rotation status (`interrupted` / `completed`).
    """
    path = _latest_versioned_db(home, "thread_history")
    if path is None:
        return None
    lookup_id = _active_segment_id(home, thread, session_files=session_files) or thread
    try:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            row = db.execute(
                "SELECT status FROM thread_turns WHERE thread_id=? "
                "ORDER BY rollout_ordinal DESC LIMIT 1", (lookup_id,),
            ).fetchone()
            return row[0] == "inProgress" if row else None
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return None


def hooks_ready(adapter) -> bool:
    hooks = HostHooks("codex", "codex", adapter)
    try:
        config = tomllib.loads(hooks.path.with_name("config.toml").read_text(encoding="utf-8"))
        if config.get("features", {}).get("hooks") is False:
            return False
        status = hooks.inspect(hooks.path, ("coord-watch",))
        return all(
            status[event]["installed"] and status[event]["trust"]["trusted"]
            for event in hooks.coord_events
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def active_turn(home, thread, session_files, new_steps) -> bool:
    active = _in_progress(home, thread, session_files=session_files)
    if active is not None:
        return active
    # Older clients (or newly rotated segments not yet projected to SQLite) fall back to rollout tail.
    for path in session_files(thread):
        if path.parent.name == "archived_sessions":
            continue
        for step, _ in reversed(list(new_steps(path, 0))):
            payload = step.get("payload")
            if not isinstance(payload, dict):
                continue
            if payload.get("type") in ("task_complete", "turn_aborted"):
                return False
            if payload.get("type") in ("task_started", "function_call", "custom_tool_call"):
                return True
    return False


def _hint_file(thread):
    return cache_name("", "codex", thread)


def _hints(directory, thread):
    projects = _read_json(directory, _hint_file(thread), cache=True)
    now = time.time()
    return {
        name: until for name, until in projects.items()
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name)
        and isinstance(until, (int, float)) and until > now
    }


def hinted_projects(thread: str) -> tuple[str, ...]:
    """The relay knows the project even if the thread started outside a checkout."""
    path = Path.home() / ".local/state/dcp/coord-watch"
    if path.is_dir():
        try:
            with _locked_directory(path, cache=True) as directory:
                return tuple(reversed(_hints(directory, thread)))
        except (OSError, ValueError):
            pass
    return ()


def hook_route(ref: MessageWakeRef, active: bool) -> str | None:
    """Return a hook-only reason. Hints contain no message text or authorization."""
    path = Path.home() / ".local/state/dcp/coord-watch"
    if not active and not path.is_dir():
        return None
    thread = ref.target_owner_thread
    name = cache_name(ref.project_id, "codex", thread)
    # A concurrent hook can be recording the exact notice as the relay wakes.
    for attempt in range(5):
        try:
            with _locked_directory(path, cache=True) as directory:
                state = _read_json(directory, name, cache=True)
                flags = state.get("seen", {}).get(ref.message_id)
                if isinstance(flags, list) and any(phase in ("pre", "stop") for phase in flags):
                    return "Codex coordination hook already emitted this notice"
                if not active:
                    return None
                hints = _hints(directory, thread)
                hints.pop(ref.project_id, None)
                hints[ref.project_id] = time.time() + 3600
                if len(hints) > 8:
                    return None
                _write_json(directory, _hint_file(thread), hints)
                return "Active Codex turn: use coordination hooks"
        except BlockingIOError:
            time.sleep(0.01 * (attempt + 1))
        except (AttributeError, OSError, TypeError, ValueError):
            break
    return None
