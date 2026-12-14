"""Host hook formats, managed handler installation and read-only trust inspection."""
from pathlib import Path
import os
import re
import tomllib
from typing import Any, Iterator

from .hook_files import _inspect_json, _update_config

RUNTIME_EVENTS = ("PreToolUse", "Stop", "SessionStart", "UserPromptSubmit", "SubagentStart", "SubagentStop",
                  "Notification")
LEGACY_SESSION_START_MATCHER = "startup|resume|clear"
SESSION_START_MATCHER = "startup|resume|clear|compact|fork"
CODEX_EVENT_KEYS: dict[str, str] = {
    "SessionStart": "session_start",
    "SubagentStart": "subagent_start",
    "PostCompact": "post_compact",
    "UserPromptSubmit": "user_prompt_submit",
    "PreToolUse": "pre_tool_use",
    "Stop": "stop",
}


def matcher_covers_compact(matcher: Any) -> bool:
    """Return True when a SessionStart matcher matches `compact` (empty/None matches all)."""
    if matcher is None:
        return True
    raw = str(matcher).strip()
    if not raw or raw == "*":
        return True
    try:
        return bool(re.search(raw, "compact"))
    except re.error:
        return "compact" in raw.split("|")


def check_codex_hook_trust(
    codex_hooks_path: Path,
    codex_config_path: Path,
    entry_index: int | None,
    event_key: str = "session_start",
    handler_index: int = 0,
) -> dict[str, Any]:
    """Read-only check of Codex CLI `[hooks.state]` trust status. NEVER writes config.toml."""
    if entry_index is None:
        return {"installed": False, "trusted": False, "state_key": None}
    expanded_hooks = codex_hooks_path.expanduser()
    candidates = [f"{expanded_hooks}:{event_key}:{entry_index}:{handler_index}"]
    try:
        resolved_hooks = expanded_hooks.resolve()
        res_key = f"{resolved_hooks}:{event_key}:{entry_index}:{handler_index}"
        if res_key not in candidates:
            candidates.append(res_key)
    except OSError:
        pass

    state_key = candidates[0]
    if not codex_config_path.expanduser().is_file():
        return {
            "installed": True,
            "trusted": False,
            "state_key": state_key,
            "config_exists": False,
        }
    try:
        cfg = tomllib.loads(codex_config_path.expanduser().read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "installed": True,
            "trusted": False,
            "state_key": state_key,
            "config_error": str(exc),
        }

    hooks_tbl = cfg.get("hooks") if isinstance(cfg.get("hooks"), dict) else {}
    state_tbl = hooks_tbl.get("state") if isinstance(hooks_tbl.get("state"), dict) else {}
    for key in candidates:
        entry = state_tbl.get(key)
        if isinstance(entry, dict) and str(entry.get("trusted_hash") or "").strip():
            return {
                "installed": True,
                "trusted": True,
                "state_key": key,
                "trusted_hash_present": True,
            }
    return {
        "installed": True,
        "trusted": False,
        "state_key": state_key,
        "trusted_hash_present": False,
    }


def hook_locations(entries: list[Any], action: str, host: str, *, flat: bool = False) -> Iterator[tuple[int, int, dict[str, Any]]]:
    """Yield the entry and handler indexes of matching DCP hooks."""
    import shlex

    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        handlers = [entry] if flat else entry.get("hooks")
        if not isinstance(handlers, list):
            continue
        for j, handler in enumerate(handlers):
            if not isinstance(handler, dict):
                continue
            try:
                argv = shlex.split(handler.get("command", ""))
            except (TypeError, ValueError):
                continue
            prefix = 3 if argv[1:3] == ["-m", "dcp"] else 1
            if argv[prefix:prefix + 4] == ["hook", action, "--host", host]:
                yield i, j, handler


class HostHooks:
    def __init__(self, name, style, formatter, aliases=()):
        self.name = name
        self.style = style
        self.formatter = formatter
        self.names = (name, *aliases)
        self.managed = name not in ("generic", "http_llm") or style != "generic"
        self.flat = style == "antigravity"
        self.requires_trust = style == "codex"
        self.mail_events = ("PreInvocation" if self.flat else "PreToolUse", "Stop")
        self.runtime_events = RUNTIME_EVENTS if style in ("claude-code", "generic") else ()
        self.coord_events = self.runtime_events or self.mail_events

    @property
    def path(self):
        if self.style == "codex":
            return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "hooks.json"
        if self.style == "claude-code":
            return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "settings.json"
        if self.flat:
            return Path.home() / ".gemini/config/hooks.json"
        return Path.home() / ".config/dcp/hooks" / f"{self.name}.json"

    def format_hook_output(self, event_name, notice_text, *, payload=None):
        return self.formatter.format_hook_output(event_name, notice_text, payload=payload)

    def format_guard(self, event_name, message):
        if not message:
            return {}
        if self.flat or self.style == "generic":
            return self.format_hook_output("PreInvocation", message)
        return {"suppressOutput": True, "hookSpecificOutput": {"hookEventName": event_name, "additionalContext": message}}

    @property
    def supports_lifecycle_guard(self) -> bool:
        return self.style in ("codex", "claude-code")

    @property
    def guard_actions(self) -> tuple[str, ...]:
        if self.supports_lifecycle_guard:
            return ("session-start", "post-compact", "guard-watch", "task-watch")
        return ("session-start", "task-watch")

    def _events(self, action):
        if action == "coord-watch":
            return self.coord_events
        if action == "session-start":
            return ("SessionStart", "SubagentStart") if self.supports_lifecycle_guard else ("SessionStart",)
        if action == "post-compact":
            return ("PostCompact",) if self.supports_lifecycle_guard else ()
        if action == "guard-watch":
            return ("UserPromptSubmit",) if self.supports_lifecycle_guard else ()
        return self.coord_events[:1]

    def _group(self, action):
        if not self.flat:
            return "hooks"
        return "dcp-coord-watch" if action == "coord-watch" else "dcp-workspace-guard"

    def _locations(self, entries, action):
        for name in self.names:
            yield from hook_locations(entries, action, name, flat=self.flat)

    def _inspect_slot(self, result: dict[str, Any], action: str, event: str) -> dict[str, Any]:
        if action == "session-start" and event == "SessionStart":
            return result
        if action == "session-start" and event == "SubagentStart":
            return result.setdefault("subagent_start", {})
        if action == "post-compact":
            return result.setdefault("post_compact", {})
        if action == "guard-watch":
            return result.setdefault("guard_watch", {})
        if action == "coord-watch":
            return result.setdefault(event, {})
        return result.setdefault("task_watch", {})

    def configure(self, path, commands, *, remove=False, codex_config=None):
        result = {"host": self.name, "path": str(path)}
        def edit(data):
            changed = False
            for action, command in commands.items():
                group = self._group(action)
                hooks = data.setdefault(group, {"enabled": True} if self.flat else {})
                if not isinstance(hooks, dict):
                    raise ValueError(f"{path}: {group} must be an object")
                for event in self._events(action):
                    entries = hooks.get(event, [])
                    if not isinstance(entries, list):
                        raise ValueError(f"{path}: {event} must be an array")
                    matches = sorted(self._locations(entries, action))
                    if remove:
                        for i, j, _ in reversed(matches):
                            if self.flat:
                                entries.pop(i)
                            else:
                                entries[i]["hooks"].pop(j)
                                if not entries[i]["hooks"]:
                                    entries.pop(i)
                            changed = True
                        if not entries:
                            hooks.pop(event, None)
                    elif matches:
                        entry_idx, _, handler = matches[0]
                        if action == "session-start" and event == "SessionStart":
                            if not self.flat and entries[entry_idx].get("matcher") == LEGACY_SESSION_START_MATCHER:
                                entries[entry_idx]["matcher"] = SESSION_START_MATCHER
                                changed = True
                        elif handler.get("command") != command:
                            handler["command"] = command
                            changed = True
                    else:
                        handler = {"type": "command", "command": command, "timeout": 5}
                        entry = {"hooks": [handler]}
                        if action == "session-start" and event == "SessionStart":
                            entry["matcher"] = SESSION_START_MATCHER
                            result["status"] = "installed"
                        entries.append(handler if self.flat else entry)
                        hooks[event] = entries
                        changed = True
                if remove and (not hooks or self.flat and set(hooks) == {"enabled"}):
                    data.pop(group, None)
            return changed
        changed = _update_config(path, edit)
        if remove:
            return dict(result, removed=changed)
        result.update(self.inspect(path, tuple(commands), codex_config=codex_config))
        result.setdefault("status", "updated" if changed else "unchanged")
        return dict(result, changed=changed)

    def inspect(self, path, actions, *, codex_config=None):
        data = _inspect_json(path)
        result = {"path": str(path)}
        for action in actions:
            group = self._group(action)
            hooks = data.get(group, {})
            for event in self._events(action):
                entries = hooks.get(event, [])
                match = next(self._locations(entries, action), None)
                i, j, handler = match or (None, 0, {})
                info = self._inspect_slot(result, action, event)
                info.update(installed=bool(match and hooks.get("enabled", True)), event=event,
                            index=i, command=handler.get("command"))
                if action == "session-start" and event == "SessionStart" and not self.flat:
                    matcher = entries[i].get("matcher") if match is not None and isinstance(entries[i], dict) else None
                    info["matcher"] = matcher
                    info["covers_compact"] = matcher_covers_compact(matcher) if match is not None else False
                if self.requires_trust and event in CODEX_EVENT_KEYS:
                    trust = check_codex_hook_trust(
                        path, codex_config or path.with_name("config.toml"), i, CODEX_EVENT_KEYS[event], j
                    )
                    info["trust" if action == "coord-watch" else "codex_trust"] = trust
                    if match and not trust["trusted"]:
                        info.update(requires_interactive_trust=True,
                                    next_step=f"Approve the hook in interactive Codex ({trust['state_key']}).")
        return result
