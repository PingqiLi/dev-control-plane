"""Lightweight, per-session observations. Only fixed codes and numbers reach disk."""

import time
from pathlib import Path

from .codex_coord import cache_name
from .hook_files import _locked_directory, _read_json, _write_json
from .hooks import RUNTIME_EVENTS

_PERMISSION_MODES = frozenset({"plan", "default", "acceptEdits", "auto", "dontAsk", "bypassPermissions"})


def runtime_event(payload):
    value = payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event")
    if not isinstance(value, str):
        return None
    key = value.replace("_", "").casefold()
    return next((name for name in RUNTIME_EVENTS if name.casefold() == key), value)


def runtime_session(adapter, event, payload):
    """Lifecycle events describe the child, but belong to the parent session."""
    if event in ("SubagentStart", "SubagentStop"):
        parent = (payload.get("parent_session_id") or payload.get("parent_thread_id")
                  or payload.get("session_id") or payload.get("thread_id") or payload.get("conversationId"))
        return adapter.identity.resolve_session_from_hook({"session_id": parent, "conversationId": parent})
    if any(payload.get(k) for k in ("agent_id", "agent_type", "subagent", "subagent_id", "is_subagent",
                                    "parent_thread_id", "parent_session_id")):
        return None
    return adapter.identity.resolve_session_from_hook(payload)


def _transition(previous, event):
    count = previous.get("active_subagents", 0)
    if type(count) is not int or count < 0:
        count = 0
    waiting = False
    if event in ("SessionStart", "Stop"):
        count = 0
        state = "idle"
    else:
        if event in ("SubagentStart", "SubagentStop"):
            count = max(0, count + (1 if event == "SubagentStart" else -1))
            waiting = previous.get("runtime_state") == "waiting_permission"
        elif event == "Notification":
            waiting = True
        state = "waiting_permission" if waiting else "subagent_active" if count else "working"
    return {"runtime_state": state, "active_subagents": count, "state_updated_at": time.time(),
            "waiting_reason": "permission_prompt" if waiting else None}


def observe(host, session, event, payload):
    if event not in RUNTIME_EVENTS:
        return None
    if event == "Notification":
        kind = payload.get("notification_type") or payload.get("notificationType")
        if kind not in ("permission_prompt", "permission_request", "permission"):
            return None
    path = Path.home() / ".local/state/dcp/coord-runtime"
    name = cache_name("", host, session)
    # Parallel child launches can briefly contend for the same read/modify/write lock.
    deadline = time.monotonic() + 0.025
    while True:
        try:
            with _locked_directory(path, cache=True) as directory:
                previous = _read_json(directory, name, cache=True)
                state = _transition(previous, event)
                _write_json(directory, name, state)
                return state
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.001)


def observe_permission(host, session, payload):
    """Record only allowlisted host permission mode codes in a separate local cache."""
    if not host or not session or not isinstance(payload, dict):
        return None
    mode = payload.get("permission_mode") or payload.get("permissionMode")
    if not isinstance(mode, str) or mode not in _PERMISSION_MODES:
        return None
    path = Path.home() / ".local/state/dcp/coord-permission"
    name = cache_name("", host, session)
    record = {"permission_mode": mode, "updated_at": time.time()}
    deadline = time.monotonic() + 0.025
    while True:
        try:
            with _locked_directory(path, cache=True) as directory:
                _write_json(directory, name, record)
                return record
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.001)


def read_observed_permission(host, session, *, home=None):
    """Read the last cached allowlisted host permission mode for a session."""
    if not host or not session:
        return None
    base = Path(home).expanduser() if home is not None else Path.home()
    path = base / ".local/state/dcp/coord-permission"
    if not path.is_dir():
        return None
    name = cache_name("", host, session)
    try:
        with _locked_directory(path, cache=True, base_dir=base) as directory:
            data = _read_json(directory, name, cache=True)
    except (OSError, ValueError):
        return None
    mode = data.get("permission_mode") if isinstance(data, dict) else None
    if not isinstance(mode, str) or mode not in _PERMISSION_MODES:
        return None
    return data
