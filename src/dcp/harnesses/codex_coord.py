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


def cache_name(project: str, host: str, thread: str) -> str:
    key = json.dumps([project, host, thread]).encode()
    return hashlib.sha256(key).hexdigest() + ".json"


def _in_progress(home: Path, thread: str) -> bool | None:
    """One indexed read. A loaded desktop thread can hold its writer lock while idle."""
    path = home / "thread_history_1.sqlite"
    try:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            row = db.execute(
                "SELECT status FROM thread_turns WHERE thread_id=? "
                "ORDER BY rollout_ordinal DESC LIMIT 1", (thread,),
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
    active = _in_progress(home, thread)
    if active is not None:
        return active
    # Older clients may only have a rollout. Restrict the fallback to its bounded tail.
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
