"""Shared local coordination state for Relay/Hook dedup and sidecar heartbeat shortcuts.

Keep imports strictly within the standard library and `hook_files` so the
`dcp hook coord-watch` fast path never imports `dcp.cli.main` or `dcp.server`.
"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from .hook_files import _locked_directory, _read_json, _write_json

CACHE_LIMIT = 64
_MAX_HINTS = 8
_MAX_RELAYS = 8
_HINT_TTL_SECONDS = 3600.0
_DIRTY_TTL_SECONDS = 3600.0
_CLOCK_SKEW_SECONDS = 5.0
_SAFE_PROJECT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_NO_SHORTCUT_ENV = "DCP_COORD_HOOK_NO_SHORTCUT"


def watch_state_dir() -> Path:
    return Path.home() / ".local/state/dcp/coord-watch"


def relay_state_dir() -> Path:
    return Path.home() / ".local/state/dcp/coord-relay"


def watch_cache_name(project: str, host: str, thread: str) -> str:
    key = json.dumps([project, host, thread]).encode()
    return hashlib.sha256(key).hexdigest() + ".json"


def canonical_origin(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip().rstrip("/")
    return cleaned or None


def _relay_file_name(kind: str, *parts: str) -> str:
    key = json.dumps([kind, *parts]).encode()
    return hashlib.sha256(key).hexdigest() + ".json"


def _retry_locked(path: Path, fn, *, attempts: int = 5):
    for attempt in range(attempts):
        try:
            with _locked_directory(path, cache=True) as directory:
                return fn(directory)
        except BlockingIOError:
            if attempt + 1 >= attempts:
                return None
            time.sleep(0.01 * (attempt + 1))
        except (OSError, ValueError, TypeError, AttributeError):
            return None
    return None


def _active_projects(raw: Any, now: float) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    return {
        name: float(until)
        for name, until in raw.items()
        if isinstance(name, str)
        and _SAFE_PROJECT.fullmatch(name)
        and isinstance(until, (int, float))
        and float(until) > now
    }


def _heartbeat_ttl(poll_seconds: Any) -> float:
    try:
        poll = float(poll_seconds)
    except (TypeError, ValueError):
        poll = 3.0
    if poll < 0 or poll != poll:
        poll = 3.0
    return max(15.0, poll * 3.0 + 5.0)


def hook_already_emitted(project: str, host: str, thread: str, message_id: str) -> bool:
    """Return True if a local Pre/Stop coordination hook already emitted this notice."""
    if not (project and host and thread and message_id):
        return False
    path = watch_state_dir()
    if not path.is_dir():
        return False
    name = watch_cache_name(project, host, thread)

    def check(directory: int) -> bool:
        state = _read_json(directory, name, cache=True)
        seen = state.get("seen")
        if not isinstance(seen, dict):
            return False
        flags = seen.get(message_id)
        return isinstance(flags, list) and any(phase in ("pre", "stop") for phase in flags)

    return bool(_retry_locked(path, check))


def record_relay_delivery(
    project: str,
    host: str,
    thread: str,
    message_id: str,
    *,
    external_ref: str | None = None,
) -> bool:
    """Mark a message as delivered by Relay without advancing Pre/Stop watermarks."""
    if not (project and host and thread and message_id):
        return False
    path = watch_state_dir()
    name = watch_cache_name(project, host, thread)
    ref_value = external_ref.strip() if isinstance(external_ref, str) and external_ref.strip() else None

    def update(directory: int) -> bool:
        state = _read_json(directory, name, cache=True)
        seen = state.get("seen")
        if not isinstance(seen, dict):
            seen = {}
        flags = seen.pop(message_id, [])
        if not isinstance(flags, list):
            flags = []
        if "relay" not in flags:
            flags = [*flags, "relay"]
        seen[message_id] = flags
        pruned_seen = dict(list(seen.items())[-CACHE_LIMIT:])
        state["seen"] = pruned_seen
        raw_refs = state.get("relay_refs")
        relay_refs = (
            {
                mid: val
                for mid, val in raw_refs.items()
                if mid in pruned_seen and isinstance(val, str) and val.strip()
            }
            if isinstance(raw_refs, dict)
            else {}
        )
        if ref_value is not None:
            relay_refs[message_id] = ref_value
        if relay_refs:
            state["relay_refs"] = relay_refs
        else:
            state.pop("relay_refs", None)
        requeue = state.get("requeue")
        if isinstance(requeue, list) and message_id in requeue:
            remaining_requeue = [mid for mid in requeue if mid != message_id]
            if remaining_requeue:
                state["requeue"] = remaining_requeue
            else:
                state.pop("requeue", None)
        _write_json(directory, name, state)
        return True

    return bool(_retry_locked(path, update))


def clear_relay_delivery(project: str, host: str, thread: str, message_id: str) -> bool:
    """Undo a tentative Relay marker (e.g. after start_unconfirmed) so hooks can fall back."""
    if not (project and host and thread and message_id):
        return False
    path = watch_state_dir()
    if not path.is_dir():
        return False
    name = watch_cache_name(project, host, thread)

    def update(directory: int) -> bool:
        state = _read_json(directory, name, cache=True)
        changed = False
        cleared_relay = False
        remaining: list[Any] = []
        seen = state.get("seen")
        if isinstance(seen, dict) and message_id in seen:
            flags = seen.get(message_id)
            if isinstance(flags, list) and "relay" in flags:
                remaining = [phase for phase in flags if phase != "relay"]
                if remaining:
                    seen[message_id] = remaining
                else:
                    seen.pop(message_id, None)
                state["seen"] = seen
                cleared_relay = True
                changed = True
        relay_refs = state.get("relay_refs")
        if isinstance(relay_refs, dict) and message_id in relay_refs:
            relay_refs.pop(message_id, None)
            if relay_refs:
                state["relay_refs"] = relay_refs
            else:
                state.pop("relay_refs", None)
            changed = True
        if not changed:
            return False
        if cleared_relay and "pre" not in remaining:
            raw_requeue = state.get("requeue")
            requeue = (
                [mid for mid in raw_requeue if isinstance(mid, str) and mid != message_id]
                if isinstance(raw_requeue, list)
                else []
            )
            requeue.append(message_id)
            state["requeue"] = requeue[-CACHE_LIMIT:]
        _write_json(directory, name, state)
        return True

    return bool(_retry_locked(path, update))


def touch_relay_heartbeat(
    origin: str | None,
    *,
    relay_id: str,
    poll_seconds: float,
    harness_filter: str | None = None,
    project_ids: Sequence[str] | None = None,
    now: float | None = None,
) -> bool:
    """Record a fresh run_loop heartbeat isolated by Core origin."""
    norm_origin = canonical_origin(origin)
    if not norm_origin or not relay_id:
        return False
    ts = time.time() if now is None else float(now)
    path = relay_state_dir()
    name = _relay_file_name("heartbeat", norm_origin)
    projects = (
        sorted({str(p) for p in project_ids if isinstance(p, str) and _SAFE_PROJECT.fullmatch(p)})
        if project_ids is not None
        else None
    )

    def update(directory: int) -> bool:
        data = _read_json(directory, name, cache=True)
        raw_relays = data.get("relays")
        relays: dict[str, dict[str, Any]] = {}
        if isinstance(raw_relays, dict):
            for rid, entry in raw_relays.items():
                if not isinstance(rid, str) or not isinstance(entry, dict):
                    continue
                updated = entry.get("updated_at")
                if not isinstance(updated, (int, float)):
                    continue
                if ts - float(updated) <= max(60.0, _heartbeat_ttl(entry.get("poll_seconds")) * 2.0):
                    relays[rid] = entry
        relays[relay_id] = {
            "updated_at": ts,
            "poll_seconds": float(poll_seconds),
            "harness": harness_filter,
            "projects": projects,
        }
        ordered = sorted(relays.items(), key=lambda item: float(item[1].get("updated_at", 0.0)))
        _write_json(directory, name, {"relays": dict(ordered[-_MAX_RELAYS:])})
        return True

    return bool(_retry_locked(path, update))


def mark_session_dirty(
    origin: str | None,
    host: str,
    thread: str,
    project_id: str | None = None,
    *,
    now: float | None = None,
) -> int:
    """Mark a session as needing a hook inbox check, incrementing its monotonic version."""
    norm_origin = canonical_origin(origin)
    if not (norm_origin and host and thread):
        return 0
    ts = time.time() if now is None else float(now)
    path = relay_state_dir()
    name = _relay_file_name("dirty", norm_origin, host, thread)

    def update(directory: int) -> int:
        state = _read_json(directory, name, cache=True)
        prev_version = state.get("version", 0)
        version = (prev_version if type(prev_version) is int and prev_version >= 0 else 0) + 1
        projects = _active_projects(state.get("projects"), ts)
        if isinstance(project_id, str) and _SAFE_PROJECT.fullmatch(project_id):
            projects.pop(project_id, None)
            projects[project_id] = ts + _HINT_TTL_SECONDS
            if len(projects) > _MAX_HINTS:
                projects = dict(list(projects.items())[-_MAX_HINTS:])
        _write_json(
            directory,
            name,
            {"version": version, "dirty": True, "updated_at": ts, "projects": projects},
        )
        return version

    result = _retry_locked(path, update)
    return result if isinstance(result, int) else 0


def read_session_dirty(
    origin: str | None,
    host: str,
    thread: str,
    *,
    now: float | None = None,
) -> tuple[int, tuple[str, ...]]:
    """Return `(dirty_version, hinted_projects)` for a session, or `(0, ())` if clean."""
    norm_origin = canonical_origin(origin)
    if not (norm_origin and host and thread):
        return 0, ()
    path = relay_state_dir()
    if not path.is_dir():
        return 0, ()
    ts = time.time() if now is None else float(now)
    name = _relay_file_name("dirty", norm_origin, host, thread)

    def read(directory: int) -> tuple[int, tuple[str, ...]]:
        state = _read_json(directory, name, cache=True)
        version = state.get("version", 0)
        is_dirty = state.get("dirty", True) is not False
        updated = state.get("updated_at")
        projects = _active_projects(state.get("projects"), ts)
        if (
            not is_dirty
            or type(version) is not int
            or version <= 0
            or not isinstance(updated, (int, float))
            or ts - float(updated) > _DIRTY_TTL_SECONDS
        ):
            return 0, tuple(reversed(projects))
        return version, tuple(reversed(projects))

    result = _retry_locked(path, read)
    return result if isinstance(result, tuple) else (0, ())


def clear_session_dirty(
    origin: str | None,
    host: str,
    thread: str,
    expected_version: int,
    *,
    now: float | None = None,
) -> bool:
    """Clear the dirty flag only if Relay has not advanced its version concurrently."""
    norm_origin = canonical_origin(origin)
    if not (norm_origin and host and thread) or expected_version <= 0:
        return False
    path = relay_state_dir()
    if not path.is_dir():
        return False
    ts = time.time() if now is None else float(now)
    name = _relay_file_name("dirty", norm_origin, host, thread)

    def update(directory: int) -> bool:
        state = _read_json(directory, name, cache=True)
        if state.get("version") != expected_version or state.get("dirty") is False:
            return False
        _write_json(
            directory,
            name,
            {"version": expected_version, "dirty": False, "cleared_at": ts, "projects": {}},
        )
        return True

    return bool(_retry_locked(path, update))


def inspect_hook_shortcut(
    origin: str | None,
    host: str,
    thread: str,
    project: str | None,
    *,
    now: float | None = None,
) -> tuple[bool, int, tuple[str, ...]]:
    """Decide whether a high-frequency Pre hook can skip HTTP polling safely.

    Returns `(can_shortcut, dirty_version, dirty_projects)`.
    """
    norm_origin = canonical_origin(origin)
    if not (norm_origin and host and thread) or os.getenv(_NO_SHORTCUT_ENV) == "1":
        return False, 0, ()
    path = relay_state_dir()
    if not path.is_dir():
        return False, 0, ()
    ts = time.time() if now is None else float(now)
    dirty_file = _relay_file_name("dirty", norm_origin, host, thread)
    hb_file = _relay_file_name("heartbeat", norm_origin)

    def inspect(directory: int) -> tuple[bool, int, tuple[str, ...]]:
        dirty = _read_json(directory, dirty_file, cache=True)
        version = dirty.get("version", 0)
        is_dirty = dirty.get("dirty", True) is not False
        dirty_updated = dirty.get("updated_at")
        projects = _active_projects(dirty.get("projects"), ts)
        if (
            is_dirty
            and type(version) is int
            and version > 0
            and isinstance(dirty_updated, (int, float))
            and ts - float(dirty_updated) <= _DIRTY_TTL_SECONDS
        ):
            return False, version, tuple(reversed(projects))

        hb = _read_json(directory, hb_file, cache=True)
        relays = hb.get("relays")
        if not isinstance(relays, dict):
            return False, 0, tuple(reversed(projects))
        for entry in relays.values():
            if not isinstance(entry, dict):
                continue
            updated = entry.get("updated_at")
            if not isinstance(updated, (int, float)):
                continue
            age = ts - float(updated)
            if not (-_CLOCK_SKEW_SECONDS <= age <= _heartbeat_ttl(entry.get("poll_seconds"))):
                continue
            harness_scope = entry.get("harness")
            if harness_scope is not None and harness_scope != host:
                continue
            project_scope = entry.get("projects")
            if project_scope is not None:
                if not isinstance(project_scope, list) or project is None or project not in project_scope:
                    continue
            return True, 0, ()
        return False, 0, tuple(reversed(projects))

    result = _retry_locked(path, inspect)
    return result if isinstance(result, tuple) else (False, 0, ())
