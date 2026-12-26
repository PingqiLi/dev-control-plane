"""Prefer the running Codex turn's mailbox hooks to a second user submission."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import tomllib
from typing import Any

from .hook_files import _locked_directory, _read_json, _write_json
from .hooks import HostHooks
from .protocol import MessageWakeRef

_UUID_RE = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_DCP_NOTICE_PREFIX = "DCP coordination notice for "
_HUMAN_TURN_GRACE_SECONDS = 10.0
_HUMAN_GRACE_POLL_SECONDS = 0.25
ARCHIVED_SESSION_ERROR_MARKERS = (
    "is archived",
    "unarchive it first",
    "archived session",
    "archived thread",
)
_ARCHIVED_REBIND_HINT = "target Codex session is archived; re-claim the task or rebind an active session"


def is_archived_session_error(detail: str | None) -> bool:
    if not detail:
        return False
    lowered = detail.lower()
    return any(marker in lowered for marker in ARCHIVED_SESSION_ERROR_MARKERS)


def format_archived_session_error(detail: str, *, max_chars: int = 512) -> str:
    clean = str(detail or "").strip()
    lowered = clean.lower()
    if "rebind" in lowered or "re-claim" in lowered:
        return clean[:max_chars]
    suffix = f" ({_ARCHIVED_REBIND_HINT})"
    budget = max(0, max_chars - len(suffix))
    return f"{clean[:budget].rstrip()}{suffix}" if clean else _ARCHIVED_REBIND_HINT[:max_chars]
_BOOTSTRAP_USER_PREFIXES = (
    "# AGENTS.md instructions for ",
    "<environment_context>",
    "<INSTRUCTIONS>",
)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def thread_delivery_lock(thread: str) -> threading.Lock:
    """Serialize Codex wake routing + enqueue per thread so concurrent bursts never stack queue items."""
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(thread)
        if lock is not None:
            return lock
        if len(_THREAD_LOCKS) >= 256:
            stale = [k for k, existing in _THREAD_LOCKS.items() if not existing.locked()]
            for k in stale[: len(stale) // 2 + 1]:
                _THREAD_LOCKS.pop(k, None)
        lock = threading.Lock()
        _THREAD_LOCKS[thread] = lock
        return lock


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


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    else:
        return None
    if ts != ts or ts <= 0:
        return None
    return ts / 1000.0 if ts > 1e12 else ts


def _extract_content_texts(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        texts: list[str] = []
        for part in obj:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
        return texts
    if isinstance(obj, dict):
        if isinstance(obj.get("UserInput"), dict):
            return _extract_content_texts(obj["UserInput"])
        if "content" in obj:
            return _extract_content_texts(obj["content"])
        if isinstance(obj.get("message"), (str, list)):
            return _extract_content_texts(obj["message"])
        if isinstance(obj.get("text"), str):
            return [obj["text"]]
    return []


def _is_dcp_wake_text(text: str) -> bool:
    return text.lstrip().startswith(_DCP_NOTICE_PREFIX)


def _classify_prompt_texts(texts: list[str]) -> bool | None:
    """Return True for a human prompt, False for a DCP wake prompt, None if bootstrap/empty."""
    for raw in texts:
        stripped = raw.lstrip()
        if not stripped or stripped.startswith(_BOOTSTRAP_USER_PREFIXES):
            continue
        return not _is_dcp_wake_text(stripped)
    return None


def has_queued_item(
    home: Path,
    thread: str,
    *,
    item_id: str | None = None,
    dcp_notice_only: bool = False,
) -> bool:
    """Read-only check against Codex's local `queue_<N>.sqlite` for pending queued wakes."""
    path = _latest_versioned_db(home, "queue")
    if path is None or not thread:
        return False
    try:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            if item_id:
                row = db.execute(
                    "SELECT 1 FROM queued_items WHERE id=? AND thread_id=? LIMIT 1",
                    (item_id, thread),
                ).fetchone()
                return row is not None
            if dcp_notice_only:
                rows = db.execute(
                    "SELECT payload_json FROM queued_items WHERE thread_id=? LIMIT 32",
                    (thread,),
                ).fetchall()
                for (payload_json,) in rows:
                    if not isinstance(payload_json, str) or _DCP_NOTICE_PREFIX not in payload_json:
                        continue
                    try:
                        parsed = json.loads(payload_json)
                    except ValueError:
                        continue
                    if any(_is_dcp_wake_text(t) for t in _extract_content_texts(parsed)):
                        return True
                return False
            row = db.execute(
                "SELECT 1 FROM queued_items WHERE thread_id=? LIMIT 1",
                (thread,),
            ).fetchone()
            return row is not None
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


def _latest_turn_state(
    home: Path,
    thread: str,
    *,
    session_files=None,
    grace_seconds: float | None = None,
) -> tuple[bool, float | None, bool] | None:
    """Read latest turn `(is_active, completed_at, is_human_turn)` from `thread_history_<N>.sqlite`.

    Rotated Codex rollouts record new turns in `thread_turns` under the segment UUID
    suffix (`<thread>_<segment>.jsonl`) while the base thread ID stays on its final
    pre-rotation status (`interrupted` / `completed`).
    """
    path = _latest_versioned_db(home, "thread_history")
    if path is None:
        return None
    lookup_id = _active_segment_id(home, thread, session_files=session_files) or thread
    grace = _HUMAN_TURN_GRACE_SECONDS if grace_seconds is None else max(0.0, float(grace_seconds))
    try:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            try:
                row = db.execute(
                    "SELECT status, completed_at, first_user_item_id FROM thread_turns "
                    "WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1",
                    (lookup_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = db.execute(
                    "SELECT status FROM thread_turns WHERE thread_id=? "
                    "ORDER BY rollout_ordinal DESC LIMIT 1",
                    (lookup_id,),
                ).fetchone()
                return (row[0] == "inProgress", None, False) if row else None
            if not row:
                return None
            status, raw_completed_at, first_user_item_id = row
            if status == "inProgress":
                return True, None, False
            completed_at = _parse_timestamp(raw_completed_at)
            is_human_turn = False
            if (
                completed_at is not None
                and grace > 0
                and isinstance(first_user_item_id, str)
                and first_user_item_id
                and (time.time() - completed_at) < grace
            ):
                try:
                    item_row = db.execute(
                        "SELECT item_json FROM thread_items WHERE thread_id=? AND item_id=? LIMIT 1",
                        (lookup_id, first_user_item_id),
                    ).fetchone()
                except sqlite3.OperationalError:
                    item_row = None
                if item_row and isinstance(item_row[0], str):
                    try:
                        parsed = json.loads(item_row[0])
                    except ValueError:
                        parsed = None
                    classified = _classify_prompt_texts(_extract_content_texts(parsed))
                    is_human_turn = classified is True
            return False, completed_at, is_human_turn
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return None


def _in_progress(home: Path, thread: str, *, session_files=None) -> bool | None:
    """One indexed read. A loaded desktop thread can hold its writer lock while idle."""
    state = _latest_turn_state(home, thread, session_files=session_files, grace_seconds=0.0)
    return state[0] if state is not None else None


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


def _rollout_turn_state(thread, session_files, new_steps) -> tuple[bool, float | None, bool]:
    for path in session_files(thread):
        if path.parent.name == "archived_sessions":
            continue
        completed_at: float | None = None
        saw_complete = False
        for step, _ in reversed(list(new_steps(path, 0))):
            payload = step.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = payload.get("type")
            if not saw_complete:
                if kind in ("task_complete", "turn_aborted"):
                    saw_complete = True
                    completed_at = _parse_timestamp(step.get("timestamp", step.get("created_at")))
                    continue
                if kind in (
                    "task_started",
                    "function_call",
                    "custom_tool_call",
                    "function_call_output",
                    "custom_tool_call_output",
                ):
                    return True, None, False
            else:
                if kind in ("task_started", "task_complete", "turn_aborted"):
                    return False, completed_at, False
                if kind == "user_message" or (kind == "message" and payload.get("role") == "user"):
                    classified = _classify_prompt_texts(_extract_content_texts(payload))
                    if classified is not None:
                        return False, completed_at, classified
        if saw_complete:
            return False, completed_at, False
        # Inspect only the newest active segment; do not fall back to older rotated segments.
        break
    return False, None, False


def active_turn(home, thread, session_files, new_steps) -> bool:
    active = _in_progress(home, thread, session_files=session_files)
    if active is not None:
        return active
    # Older clients (or newly rotated segments not yet projected to SQLite) fall back to rollout tail.
    return _rollout_turn_state(thread, session_files, new_steps)[0]


def route_delivery(
    home: Path,
    thread: str,
    ref: MessageWakeRef,
    session_files,
    new_steps,
    *,
    desktop_loaded: bool,
    hooks_installed: bool,
    allow_headless_resume: bool,
    grace_seconds: float | None = None,
    poll_interval: float | None = None,
) -> str | None:
    """Decide whether Codex delivery should route to hooks instead of enqueueing a new wake.

    Encapsulates three Codex-specific safeguards:
    1. Active Desktop turn -> route directly to coordination hooks.
    2. Recently completed human-interactive Desktop turn -> yield briefly within a short grace
       window so an immediate human follow-up transitions cleanly to hooks without queue pollution,
       while unattended idle sessions and DCP-woken sessions wake with zero delay.
    3. Existing pending DCP wake in `queue_<N>.sqlite` -> coalesce onto hooks so at most one
       DCP notice occupies a thread's queue at any time.
    """
    if not hooks_installed:
        return hook_route(ref, False)

    already = hook_route(ref, False)
    if already:
        return already

    grace = _HUMAN_TURN_GRACE_SECONDS if grace_seconds is None else max(0.0, float(grace_seconds))
    poll = _HUMAN_GRACE_POLL_SECONDS if poll_interval is None else max(0.01, float(poll_interval))

    if desktop_loaded:
        state = _latest_turn_state(home, thread, session_files=session_files, grace_seconds=grace)
        if state is None:
            state = _rollout_turn_state(thread, session_files, new_steps)
        is_active, completed_at, is_human_turn = state
        if is_active:
            return hook_route(ref, True)
        if has_queued_item(home, thread, dcp_notice_only=True):
            return hook_route(
                ref,
                True,
                reason="Codex queue already has a pending DCP wake: use coordination hooks",
            )
        if is_human_turn and completed_at is not None and grace > 0:
            remaining = grace - max(0.0, time.time() - completed_at)
            if remaining > 0:
                deadline = time.monotonic() + min(grace, remaining)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    time.sleep(min(poll, left))
                    if active_turn(home, thread, session_files, new_steps):
                        return hook_route(ref, True)
                    if has_queued_item(home, thread, dcp_notice_only=True):
                        return hook_route(
                            ref,
                            True,
                            reason="Codex queue already has a pending DCP wake: use coordination hooks",
                        )
    elif not allow_headless_resume and has_queued_item(home, thread, dcp_notice_only=True):
        return hook_route(
            ref,
            True,
            reason="Codex queue already has a pending DCP wake: use coordination hooks",
        )

    return hook_route(ref, False)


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


def hook_route(
    ref: MessageWakeRef,
    active: bool,
    *,
    reason: str = "Active Codex turn: use coordination hooks",
) -> str | None:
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
                return reason
        except BlockingIOError:
            time.sleep(0.01 * (attempt + 1))
        except (AttributeError, OSError, TypeError, ValueError):
            break
    return None
