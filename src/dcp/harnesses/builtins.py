"""Local harness contracts for session identity, hook notices and observable delivery."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from itertools import islice

from .protocol import (
    CAP_EXTERNAL_QUEUE, CAP_HOOK_ONLY, CAP_OBSERVED_WAKE, MessageWakeRef, WakeAttemptResult,
    format_fixed_wake_prompt, valid_session_address,
)

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_CODEX_DESKTOP = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
_SESSION_SCAN_LIMIT = 4096
_DCP_NOTICE_ID_BYTES = re.compile(rb"dcp msg read --project [A-Za-z0-9_.-]+ --id ([A-Za-z0-9_.-]+)")
_UNRELATED_AGY_TURN_TYPES = frozenset({
    "USER_INPUT", "SYSTEM_MESSAGE", "TOOL_CALL", "TOOL_RESULT", "TOOL_USE", "COMMAND_STATUS",
})


def _uuid(value: Any) -> str | None:
    return value.lower() if isinstance(value, str) and _UUID.fullmatch(value) and int(value.replace("-", ""), 16) else None


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _codex_user_fallbacks() -> tuple[Path, ...]:
    """Stable user-home CLI locations reachable even from minimal GUI sidecar PATHs."""
    home = Path.home()
    return (
        home / ".local/share/fnm/aliases/default/bin/codex",
        home / ".volta/bin/codex",
        home / ".local/bin/codex",
    )


def _env_for_executable(executable: str, base_env=None) -> dict[str, str]:
    """Ensure sibling runtimes (e.g. fnm/volta node next to codex) are on PATH."""
    env = dict(os.environ if base_env is None else base_env)
    path = Path(executable)
    if path.is_absolute():
        bin_dir = str(path.parent)
        parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        if bin_dir not in parts:
            env["PATH"] = os.pathsep.join([bin_dir, *parts])
    return env


def _candidates(
    name: str,
    override: str,
    bundled: Path,
    *,
    prefer_path: bool = False,
    user_fallbacks: tuple[Path, ...] = (),
) -> Iterator[Path]:
    if value := os.getenv(override):
        yield Path(value).expanduser()
    if prefer_path:
        if found := shutil.which(name):
            yield Path(found)
        yield from user_fallbacks
        yield bundled
    else:
        yield bundled
        if found := shutil.which(name):
            yield Path(found)
        yield from user_fallbacks


def resolve_agentapi_binary() -> str | None:
    paths = _candidates(
        "agentapi", "DCP_AGENTAPI_BIN", Path.home() / ".gemini/antigravity/bin/agentapi"
    )
    return next((str(p.absolute()) for p in paths if _executable(p)), None)


def resolve_codex_binary() -> str | None:
    paths = _candidates(
        "codex",
        "DCP_CODEX_BIN",
        _CODEX_DESKTOP,
        prefer_path=True,
        user_fallbacks=_codex_user_fallbacks(),
    )
    return next((str(p.absolute()) for p in paths if _executable(p)), None)


def _binary_report(
    name: str,
    override: str,
    bundled: Path,
    *,
    versions: bool = False,
    prefer_path: bool = False,
    user_fallbacks: tuple[Path, ...] = (),
) -> dict[str, Any]:
    paths: list[Path] = []
    if value := os.getenv(override):
        paths.append(Path(value).expanduser())
    path_entries = [
        Path(d) / name for d in os.get_exec_path() if os.path.lexists(Path(d) / name)
    ]
    extra_user = [p for p in user_fallbacks if os.path.lexists(p)]
    if prefer_path:
        paths.extend(path_entries)
        paths.extend(extra_user)
        paths.append(bundled)
    else:
        paths.append(bundled)
        paths.extend(path_entries)
        paths.extend(extra_user)

    bundled_real = bundled.resolve() if _executable(bundled) else None
    found: dict[Path, str | None] = {}
    user_found: dict[Path, str | None] = {}
    candidates = []
    broken = []
    for path in dict.fromkeys(paths):
        version = None
        is_broken = path.is_symlink() and not path.exists()
        is_bundled_fallback = prefer_path and path == bundled
        if is_broken:
            broken.append(str(path))
        if _executable(path):
            real = path.resolve()
            if real not in found:
                found[real] = None
                if versions:
                    try:
                        proc = subprocess.run(
                            [str(path.absolute()), "--version"],
                            env=_env_for_executable(str(path.absolute())),
                            capture_output=True,
                            text=True,
                            errors="replace",
                            timeout=2,
                            check=False,
                        )
                        if proc.returncode == 0:
                            found[real] = proc.stdout.strip()[:256]
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            version = found[real]
            if not is_bundled_fallback and (not prefer_path or real != bundled_real):
                user_found[real] = version
        entry: dict[str, Any] = {
            "path": str(path),
            "version": version,
            "broken_link": is_broken,
        }
        if is_bundled_fallback:
            entry["fallback_only"] = True
        candidates.append(entry)
    split_pool = user_found if (prefer_path and user_found) else found
    return {
        "candidates": candidates,
        "distinct_executables": len(split_pool),
        "broken_links": broken,
        "version_split": len(set(split_pool.values()) - {None}) > 1,
    }


def _codex_queue_check(binary: str) -> dict[str, Any]:
    """Probe only the relay's selected command, without queuing a message."""
    try:
        proc = subprocess.run(
            [binary, "queue", "--help"],
            env=_env_for_executable(binary),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=2,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "unverified", "reason": "timed out"}
    except OSError:
        return {"status": "unverified", "reason": "could not launch"}
    if proc.returncode:
        return {"status": "unverified", "reason": f"exit {proc.returncode}"}
    flags = set(re.findall(r"(?<![\w-])--[\w-]+", proc.stdout))
    missing = sorted({"--thread", "--message"} - flags)
    if missing:
        return {"status": "unsupported", "missing_flags": missing}
    return {"status": "supported"}


def _invoke(argv: list[str], timeout: float, *, env=None) -> tuple[WakeAttemptResult, str]:
    try:
        proc = subprocess.run(
            argv,
            env=_env_for_executable(argv[0], env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return WakeAttemptResult(
            "uncertain", "Delivery timed out", capability=CAP_OBSERVED_WAKE
        ), ""
    except OSError as exc:
        return WakeAttemptResult("failed", str(exc)[:512], capability=CAP_OBSERVED_WAKE), ""
    if proc.returncode:
        error = (proc.stderr or proc.stdout).strip() or f"Exit status {proc.returncode}"
        return WakeAttemptResult("failed", error[:512], capability=CAP_OBSERVED_WAKE), ""
    return WakeAttemptResult(
        "wake_enqueued", "Command accepted", capability=CAP_OBSERVED_WAKE
    ), proc.stdout


def _read_tail_lines(
    path: Path,
    *,
    initial_window: int = 256 * 1024,
    max_window: int = 8 * 1024 * 1024,
) -> list[bytes]:
    """Read a bounded tail of complete lines, expanding if the final line exceeds initial_window."""
    try:
        with path.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            if end <= 0:
                return []
            window = initial_window
            while True:
                start = max(0, end - window)
                stream.seek(start)
                chunk = stream.read(end - start)
                if start == 0:
                    return [line for line in chunk.splitlines() if line]
                nl = chunk.find(b"\n")
                if nl >= 0:
                    lines = [line for line in chunk[nl + 1:].splitlines() if line]
                    if lines:
                        return lines
                if window >= max_window:
                    return []
                window = min(window * 4, max_window)
    except OSError:
        return []


def _new_steps(
    path: Path,
    after_ts: float,
    *,
    allow_same_second_for_bytes: bytes | None = None,
    same_second_marker=None,
) -> Iterator[tuple[dict[str, Any], bytes]]:
    """Read a bounded suffix. Ignore incomplete lines and records without a comparable timestamp."""
    lines = _read_tail_lines(path)
    if not lines:
        return
    floor_after = math.floor(after_ts)
    pending = []
    confirmed_second = False
    for raw in lines:
        try:
            step = json.loads(raw)
            if not isinstance(step, dict):
                continue
            ts = step.get("timestamp", step.get("created_at"))
            whole_second = isinstance(ts, str) and "." not in ts
            timestamp = datetime.fromisoformat(ts).timestamp() if isinstance(ts, str) else float(ts)
        except (ValueError, TypeError, OverflowError):
            continue
        if timestamp > after_ts:
            pending.clear()
            yield step, raw
        elif whole_second and timestamp == floor_after and allow_same_second_for_bytes:
            contains_id = allow_same_second_for_bytes in raw
            if same_second_marker is None:
                if contains_id:
                    yield step, raw
            elif confirmed_second:
                yield step, raw
            else:
                # Retain the order of a coarse-timestamp turn only when its exact notice is present.
                pending.append((step, raw))
                if contains_id and same_second_marker(step.get("payload")):
                    confirmed_second = True
                    yield from pending
                    pending.clear()


class AntigravityAdapter:
    name = "antigravity"
    session_env = "ANTIGRAVITY_CONVERSATION_ID"
    require_session = True
    capability = CAP_OBSERVED_WAKE

    def resolve_session_from_hook(self, payload: Mapping[str, Any]) -> str | None:
        return _uuid(payload.get("conversationId"))

    def resolve_session_from_env(self, env: Mapping[str, str]) -> str | None:
        return _uuid(env.get(self.session_env))

    def format_hook_output(
        self, event_name: str, notice_text: str, *, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        if event_name == "PreInvocation":
            return {"injectSteps": [{"systemMessage": {"systemMessage": notice_text}}]}
        payload = payload or {}
        if event_name == "Stop" and payload.get("continuationActive") is not True:
            if payload.get("terminationReason") not in (
                "USER_CANCELED",
                "ERROR",
                "MAX_INVOCATIONS",
                "TERMINAL_CUSTOM_HOOK",
            ):
                return {"decision": "continue", "reason": notice_text}
        return {}

    def deliver_wake(
        self,
        target_thread: str,
        ref: MessageWakeRef,
        *,
        timeout_seconds: float = 15.0,
        allow_headless_resume: bool = False,
    ) -> WakeAttemptResult:
        from .coord_state import hook_already_emitted, record_relay_delivery

        thread = _uuid(target_thread)
        if not thread or thread != ref.target_owner_thread:
            return WakeAttemptResult(
                "failed", "Missing agentapi or invalid target UUID", capability=self.capability
            )
        if hook_already_emitted(ref.project_id, self.name, thread, ref.message_id):
            return WakeAttemptResult(
                "hook_only", "Antigravity coordination hook already emitted this notice"
            )
        binary = resolve_agentapi_binary()
        if not binary:
            return WakeAttemptResult(
                "failed", "Missing agentapi or invalid target UUID", capability=self.capability
            )
        argv = [
            binary,
            "send-message",
            "--title",
            "DCP Coordination Notice",
            thread,
            format_fixed_wake_prompt(ref),
        ]
        result, _ = _invoke(argv, timeout_seconds)
        if result.outcome == "wake_enqueued":
            record_relay_delivery(ref.project_id, self.name, thread, ref.message_id)
        return result

    def observe_turn_started(self, target_thread: str, *, after_ts: float, msg_id: str) -> bool:
        thread = _uuid(target_thread)
        if not thread:
            return False
        path = (
            Path.home()
            / ".gemini/antigravity/brain"
            / thread
            / ".system_generated/logs/transcript.jsonl"
        )
        marker = msg_id.encode() if msg_id else None
        marker_rx = (
            re.compile(rb"(?<![A-Za-z0-9_.-])" + re.escape(marker) + rb"(?![A-Za-z0-9_.-])")
            if marker
            else None
        )
        unrelated_turn = False
        fallback_planner_seen = False
        for step, raw in _new_steps(path, after_ts, allow_same_second_for_bytes=marker):
            if marker_rx is not None and marker_rx.search(raw):
                return True
            if marker is not None:
                notice_ids = _DCP_NOTICE_ID_BYTES.findall(raw)
                if notice_ids and marker not in notice_ids:
                    unrelated_turn = True
                    continue
                if step.get("type") in _UNRELATED_AGY_TURN_TYPES:
                    unrelated_turn = True
                    continue
            if step.get("type") == "PLANNER_RESPONSE" and not unrelated_turn:
                fallback_planner_seen = True
        return fallback_planner_seen

    def owns_local_session(self, target_thread: str) -> bool:
        thread = _uuid(target_thread)
        if not thread:
            return False
        try:
            return (Path.home() / ".gemini/antigravity/brain" / thread).is_dir()
        except OSError:
            return False

    def diagnose(self) -> dict[str, Any]:
        report = _binary_report(
            "agentapi", "DCP_AGENTAPI_BIN", Path.home() / ".gemini/antigravity/bin/agentapi"
        )
        return {
            "name": self.name,
            "capability": self.capability,
            "binary": resolve_agentapi_binary(),
            **report,
        }


def _codex_home() -> Path:
    return Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()


def _session_files(thread: str, after_ts: float | None = None) -> Iterator[Path]:
    from .codex_coord import is_thread_rollout_name, state_rollout_path

    thread = _uuid(thread)
    if not thread:
        return
    home = _codex_home()
    seen: set[Path] = set()
    mtime_floor = math.floor(after_ts) if after_ts is not None else None
    current = state_rollout_path(home, thread)
    if current is not None and (after_ts is None or current.parent.name != "archived_sessions"):
        try:
            if mtime_floor is None or current.stat().st_mtime >= mtime_floor:
                seen.add(current.resolve())
                yield current
        except OSError:
            pass
    day = datetime.fromtimestamp(after_ts).date() if after_ts is not None else datetime.now().date()
    # Rollouts are filed under the session creation date (and rotated segments under their rotation date).
    dates = (day - timedelta(days=offset) for offset in range(-1, 14))
    # UUIDv7 Codex threads also identify their original rollout date.
    # Older live threads can therefore be found without walking older years.
    candidate_dates = set(dates)
    if thread[14] == "7":
        millis = int(thread[:8] + thread[9:13], 16)
        try:
            origin = datetime.fromtimestamp(millis / 1000, timezone.utc).date()
            candidate_dates.update(origin + timedelta(days=d) for d in (-1, 0, 1))
        except (ValueError, OverflowError, OSError):
            pass
    directories = [home / "sessions" / date.strftime("%Y/%m/%d") for date in sorted(candidate_dates, reverse=True)]
    if after_ts is None:
        directories.append(home / "archived_sessions")
    for directory in directories:
        matches: list[tuple[float, Path]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in islice(entries, _SESSION_SCAN_LIMIT):
                    if not (is_thread_rollout_name(entry.name, thread) and entry.is_file(follow_symlinks=False)):
                        continue
                    try:
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    if mtime_floor is None or mtime >= mtime_floor:
                        matches.append((mtime, Path(entry.path)))
        except OSError:
            continue
        matches.sort(key=lambda item: item[0], reverse=True)
        for _, path in matches:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                yield path


def _writer_idle(thread: str) -> bool:
    """Probe the native advisory lock without creating/removing any Codex files.

    Codex itself arbitrates writers again when exec resume opens the session.
    """
    import fcntl

    path = _codex_home() / "thread-writer-locks" / f"{thread}.lock"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


class CodexAdapter:
    name = "codex"
    session_env = "CODEX_THREAD_ID"
    require_session = True
    capability = CAP_OBSERVED_WAKE

    def resolve_session_from_hook(self, payload: Mapping[str, Any]) -> str | None:
        if any(
            payload.get(k)
            for k in (
                "agent_id",
                "agent_type",
                "subagent_id",
                "subagent",
                "is_subagent",
                "parent_thread_id",
                "parent_session_id",
            )
        ):
            return None
        return _uuid(payload.get("session_id"))

    def resolve_session_from_env(self, env: Mapping[str, str]) -> str | None:
        return _uuid(env.get(self.session_env))

    def format_hook_output(
        self, event_name: str, notice_text: str, *, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        if event_name == "PreToolUse":
            return {
                "hookSpecificOutput": {
                    "hookEventName": event_name,
                    "additionalContext": notice_text,
                }
            }
        if event_name == "Stop" and (payload or {}).get("stop_hook_active") is not True:
            return {"decision": "block", "reason": notice_text}
        return {}

    def deliver_wake(
        self,
        target_thread: str,
        ref: MessageWakeRef,
        *,
        timeout_seconds: float = 15.0,
        allow_headless_resume: bool = False,
    ) -> WakeAttemptResult:
        from .codex_coord import (
            format_archived_session_error,
            hooks_ready,
            is_archived_session_error,
            route_delivery,
            thread_delivery_lock,
        )
        from .coord_state import record_relay_delivery

        def _classify_failure(res: WakeAttemptResult) -> WakeAttemptResult:
            if res.outcome == "failed" and is_archived_session_error(res.detail):
                return WakeAttemptResult(
                    "failed",
                    format_archived_session_error(res.detail),
                    external_ref=res.external_ref,
                    capability=res.capability,
                    retryable=False,
                )
            return res

        thread = _uuid(target_thread)
        if not thread or thread != ref.target_owner_thread:
            return WakeAttemptResult("failed", "Invalid target UUID", capability=self.capability)
        prompt = format_fixed_wake_prompt(ref)
        with thread_delivery_lock(thread):
            idle = _writer_idle(thread)
            reason = route_delivery(
                _codex_home(),
                thread,
                ref,
                _session_files,
                _new_steps,
                desktop_loaded=not idle,
                hooks_installed=hooks_ready(self),
                allow_headless_resume=allow_headless_resume,
            )
            if reason:
                return WakeAttemptResult("hook_only", reason)
            binary = resolve_codex_binary()
            if not binary:
                return WakeAttemptResult("failed", "Missing codex", capability=self.capability)
            if allow_headless_resume and idle:
                # A resume already carries the prompt. Queueing it first would deliver twice.
                result, stdout = _invoke(
                    [binary, "exec", "resume", "--json", "--skip-git-repo-check", thread, prompt],
                    timeout_seconds,
                )
                if result.outcome != "wake_enqueued":
                    return _classify_failure(result)
                for line in stdout.splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("type") == "turn.started":
                        record_relay_delivery(ref.project_id, self.name, thread, ref.message_id)
                        return WakeAttemptResult(
                            "turn_started", "Observed turn.started", capability=self.capability
                        )
                return WakeAttemptResult(
                    "start_unconfirmed", "No turn.started event", capability=self.capability
                )
            result, stdout = _invoke(
                [binary, "queue", "--thread", thread, "--message", prompt], timeout_seconds
            )
            if result.outcome != "wake_enqueued":
                return _classify_failure(result)
            receipt = re.search(
                rf"Queued message ([\w-]{{1,512}}) for thread {thread}\.(?:\s|$)", stdout, re.I
            )
            if not receipt:
                return WakeAttemptResult(
                    "uncertain", "Missing queue receipt for target thread", capability=self.capability
                )
            record_relay_delivery(
                ref.project_id, self.name, thread, ref.message_id, external_ref=receipt[1]
            )
            return WakeAttemptResult(result.outcome, result.detail, receipt[1], self.capability)

    def wake_still_pending(
        self,
        target_thread: str,
        *,
        external_ref: str | None = None,
        msg_id: str | None = None,
    ) -> bool:
        from .codex_coord import has_queued_item

        thread = _uuid(target_thread)
        if not thread or not external_ref:
            return False
        return has_queued_item(_codex_home(), thread, item_id=external_ref)

    def observe_turn_started(self, target_thread: str, *, after_ts: float, msg_id: str) -> bool:
        if not msg_id:
            return False
        marker = re.compile(r"DCP coordination notice for [^\r\n]+\. Read the message with:\n"
                            r"dcp msg read --project [A-Za-z0-9_.-]+ --id ([A-Za-z0-9_.-]+)(?: --ack)?")

        def notice_id(payload):
            if not isinstance(payload, dict):
                return None
            kind = payload.get("type")
            if kind != "user_message" and not (kind == "message" and payload.get("role") == "user"):
                return None
            content = payload.get("message", payload.get("content", ""))
            parts = [p.get("text") for p in content if isinstance(p, dict)] if isinstance(content, list) else [content]
            for part in parts:
                if isinstance(part, str) and (match := marker.fullmatch(part.strip())):
                    return match[1]
            return None

        for path in _session_files(target_thread, after_ts):
            started = False
            active_notice = pending_notice = None
            for step, _ in _new_steps(path, after_ts, allow_same_second_for_bytes=msg_id.encode(),
                                      same_second_marker=lambda payload: notice_id(payload) == msg_id):
                payload = step.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type")
                if kind == "task_started" or step.get("type") == "turn.started":
                    started = True
                    active_notice, pending_notice = pending_notice, None
                elif kind in ("task_complete", "turn_aborted"):
                    started = False
                    active_notice = pending_notice = None
                elif notice := notice_id(payload):
                    if started and active_notice is None:
                        active_notice = notice
                    elif notice != active_notice:
                        pending_notice = notice
                elif kind == "agent_message" or (kind == "message" and payload.get("role") == "assistant"):
                    # Assistant output alone cannot confirm a queued notice.
                    pending_notice = None
                if started and active_notice == msg_id:
                    return True
        return False

    def owns_local_session(self, target_thread: str) -> bool:
        return next(_session_files(target_thread), None) is not None

    def diagnose(self) -> dict[str, Any]:
        report = _binary_report(
            "codex",
            "DCP_CODEX_BIN",
            _CODEX_DESKTOP,
            versions=True,
            prefer_path=True,
            user_fallbacks=_codex_user_fallbacks(),
        )
        binary = resolve_codex_binary()
        selected_version = next(
            (c["version"] for c in report["candidates"] if str(Path(c["path"]).absolute()) == binary),
            None,
        )
        return {
            "name": self.name,
            "capability": self.capability,
            "binary": binary,
            "selected_version": selected_version,
            "queue_check": _codex_queue_check(binary) if binary else None,
            **report,
        }


class GenericHarnessAdapter:
    """Hook-only defaults for custom CLIs. Override the methods specific to the host."""

    session_env = "DCP_THREAD_ID"
    require_session = False
    capability = CAP_HOOK_ONLY

    def __init__(self, name: str = "generic"):
        self.name = name

    def resolve_session_from_hook(self, payload: Mapping[str, Any]) -> str | None:
        value = payload.get("session_id", payload.get("thread_id"))
        return value if valid_session_address(value) else None

    def resolve_session_from_env(self, env: Mapping[str, str]) -> str | None:
        return self.resolve_session_from_hook({"thread_id": env.get(self.session_env)})

    def format_hook_output(
        self, event_name: str, notice_text: str, *, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return {"notice": notice_text}

    def deliver_wake(
        self,
        target_thread: str,
        ref: MessageWakeRef,
        *,
        timeout_seconds: float = 15.0,
        allow_headless_resume: bool = False,
    ) -> WakeAttemptResult:
        return WakeAttemptResult("hook_only", "Message available through the local hook")

    def observe_turn_started(self, target_thread: str, *, after_ts: float, msg_id: str) -> bool:
        return False

    def owns_local_session(self, target_thread: str) -> bool:
        return False

    def diagnose(self) -> dict[str, Any]:
        return {"name": self.name, "capability": self.capability}


class ClaudeAdapter(GenericHarnessAdapter):
    session_env = "CLAUDE_CODE_SESSION_ID"
    capability = CAP_HOOK_ONLY

    def __init__(self, name="claude-code"):
        super().__init__(name)

    def resolve_session_from_hook(self, payload):
        if any(payload.get(key) for key in ("agent_id", "agent_type", "subagent_id", "subagent",
                                             "is_subagent", "parent_thread_id", "parent_session_id")):
            return None
        return super().resolve_session_from_hook(payload)

    def owns_local_session(self, target_thread: str) -> bool:
        thread = _uuid(target_thread)
        if not thread:
            return False
        root = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
        try:
            with os.scandir(root / "projects") as projects:
                for project in islice(projects, _SESSION_SCAN_LIMIT):
                    try:
                        if project.is_dir(follow_symlinks=False) and (Path(project.path) / f"{thread}.jsonl").is_file():
                            return True
                    except OSError:
                        continue
        except OSError:
            pass
        return False

    def diagnose(self):
        from .hooks import HostHooks

        hooks = HostHooks(self.name, "claude-code", self, ("claude",))
        try:
            report = hooks.inspect(hooks.path, ("coord-watch",))
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            report = {"path": str(hooks.path), "error": str(exc)}
        return {**super().diagnose(), "binary": shutil.which("claude"), "hooks": report}

    def format_hook_output(self, event_name, notice_text, *, payload=None):
        return CodexAdapter.format_hook_output(self, event_name, notice_text, payload=payload)

    def deliver_wake(self, target_thread, ref, *, timeout_seconds=15, allow_headless_resume=False):
        if not allow_headless_resume:
            return super().deliver_wake(target_thread, ref)
        if not _uuid(target_thread):
            return WakeAttemptResult("failed", "Invalid Claude session UUID", capability=self.capability)
        result, _ = _invoke(["claude", "--resume", target_thread, "--print", format_fixed_wake_prompt(ref)],
                            timeout_seconds)
        return WakeAttemptResult(result.outcome, result.detail, capability=CAP_EXTERNAL_QUEUE)


_NATIVE = {"codex": CodexAdapter, "antigravity": AntigravityAdapter, "claude-code": ClaudeAdapter}


def infer_hook_host(payload):
    if any(k in payload for k in ("conversationId", "workspacePaths", "hookEventName")):
        return "antigravity"
    return "claude-code" if "transcript_path" in payload and "permission_mode" in payload else "codex"


def coord_hook_host(name, payload):
    """Resolve stock hooks without loading Core, reviewers or plugin entry points."""
    from types import SimpleNamespace
    from .hooks import HostHooks

    key = (name or infer_hook_host(payload)).strip().casefold()
    key = {"claude": "claude-code", "agy": "antigravity"}.get(key, key)
    if (key in (*_NATIVE, "generic") and not os.getenv("DCP_HARNESSES_FILE")
            and not (Path.home() / ".config/dcp/harnesses.toml").exists()):
        identity = _NATIVE.get(key, GenericHarnessAdapter)()
        return SimpleNamespace(name=key, identity=identity, hooks=HostHooks(key, key, identity))
    from .registry import hook_host
    return hook_host(name, payload)


def compose(name, spec):
    """Compose native defaults and validated per-capability overrides."""
    from .acp import ACPHeadlessRunner, ACPWakeAdapter
    from .commands import ClaudeInvocation, CommandInvocation, ExternalWake, WorkspaceInvocation
    from .headless import AgyReviewerHarness, CodexReviewerHarness, HeadlessRunner
    from .hooks import HostHooks
    from .http_llm import HTTPReviewer
    from .permissions import DEFAULT_MAX_PERMISSION
    from .protocol import Harness
    from .presets import PRESETS
    from ..core.harness_policy import ALIASES

    native = _NATIVE
    base = native[name]() if name in native else GenericHarnessAdapter(name)
    identity = base
    if "session_env" in spec:
        identity = native[name]() if name in native else GenericHarnessAdapter(name)
        identity.session_env = spec["session_env"]
        identity.require_session = True
    elif name not in ("generic", *native):
        identity = GenericHarnessAdapter(name)
        identity.session_env = ""  # only explicitly configured sessions participate in detection
    style = spec.get("hook_format", name if name in native else "generic")
    style = ALIASES.get(style, style)
    formatter = native[style]() if style in native else base
    aliases = tuple(a for a, n in ALIASES.items() if n == name) + tuple(spec.get("aliases", ()))
    hooks = HostHooks(name, style, formatter, aliases)
    family = spec.get("family", PRESETS[name].family if name in native else "")
    wake = base
    if spec.get("wake_driver") == "acp":
        wake = ACPWakeAdapter(name, spec)
    elif "wake_cmd" in spec or "wake_driver" in spec or spec.get("wake_mode") == "hook_only":
        wake = ExternalWake(name, spec)
    elif "wake_mode" in spec:
        wake.capability = spec["wake_mode"]
    ceiling = spec.get("max_permission", DEFAULT_MAX_PERMISSION)
    if "acp_cmd" in spec:
        runner = ACPHeadlessRunner(spec, name=name, max_permission=ceiling)
        return Harness(name, identity, hooks, wake, runner, family, aliases)
    env = spec.get("env_allowlist", ())
    read = writer = full_writer = None
    if name == "http_llm" or "wire_format" in spec or "api_base" in spec:
        read = HTTPReviewer(name, spec)
    elif name in native:
        readers = {"codex": CodexReviewerHarness, "antigravity": AgyReviewerHarness, "claude-code": ClaudeInvocation}
        read = readers[name]()
        writer = WorkspaceInvocation(PRESETS[name], env_allowlist=env)
        if PRESETS[name].full_cmd:
            full_writer = WorkspaceInvocation(PRESETS[name], full=True, env_allowlist=env)
    elif name == "generic":
        # Generic print CLIs read the prompt on stdin. A profile or machine
        # configuration supplies the executable without another Python adapter.
        read = CommandInvocation(name, [os.getenv("DCP_GENERIC_READONLY_BIN", "")], env)
        writer = CommandInvocation(name, [os.getenv("DCP_GENERIC_WRITE_BIN", "")], env)
    if "readonly_cmd" in spec:
        read = CommandInvocation(name, spec["readonly_cmd"], env, model=spec.get("model", ""))
    if dev := spec.get("dev_cmd", spec.get("write_cmd")):
        writer = CommandInvocation(name, dev, env)
    if "full_cmd" in spec:
        full_writer = CommandInvocation(name, spec["full_cmd"], env)
    headless = HeadlessRunner(read, writer, name=name, full_writer=full_writer, max_permission=ceiling,
                              model=spec.get("model", ""), schema=spec.get("json_schema"),
                              timeout_sec=spec.get("timeout_sec", 600), binary=spec.get("binary", ""),
                              env_allowlist=env)
    return Harness(name, identity, hooks, wake, headless, family, aliases)
