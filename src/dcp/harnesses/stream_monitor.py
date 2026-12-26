"""Internal streaming monitor, liveness/idle timeout engine and progress tracker.

Streaming happens strictly inside the local `dcp` supervisor <-> child CLI pipe.
Raw event streams are persisted to `events.jsonl` on disk (bounded) and NEVER
forwarded verbatim into a parent agent's context window.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from .subproc_runner import (
    DEFAULT_TERMINATE_GRACE_SEC,
    StreamRunResult,
    run_streaming_popen,
)

# Effort-tiered defaults for `dcp agent call` (wall-clock safety cap + idle liveness).
EFFORT_IDLE_TIMEOUT_SEC: dict[str, float] = {
    "none": 180.0,
    "low": 180.0,
    "medium": 180.0,
    "high": 300.0,
    "xhigh": 480.0,
    "max": 480.0,
}
EFFORT_WALL_TIMEOUT_SEC: dict[str, float] = {
    "none": 900.0,
    "low": 900.0,
    "medium": 900.0,
    "high": 1800.0,
    "xhigh": 3600.0,
    "max": 3600.0,
}
DEFAULT_IDLE_TIMEOUT_SEC = 300.0
DEFAULT_WALL_TIMEOUT_SEC = 1800.0

DEFAULT_EVENTS_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB on-disk cap for events.jsonl
_MAX_MEM_AGENT_MSG_CHARS = 2 * 1024 * 1024   # 2 MiB partial agent_message cap
_SUMMARY_MAX_CHARS = 120
_INSPECT_SUMMARY_MAX_CHARS = 160
DEFAULT_PARTIAL_PREVIEW_CHARS = 500
_PROGRESS_THROTTLE_SEC = 1.5


def resolve_agent_timeouts(
    *,
    effort: str = "",
    explicit_timeout: float | None = None,
    explicit_idle_timeout: float | None = None,
    no_wall_timeout: bool = False,
    configured_timeout: float | None = None,
    configured_idle_timeout: float | None = None,
) -> tuple[float | None, float | None]:
    """Resolve `(wall_timeout_sec, idle_timeout_sec)` for `dcp agent call`.

    `--timeout` must be positive when supplied. Use `no_wall_timeout=True` to disable the
    wall-clock safety cap while keeping `--idle-timeout` active.
    """
    norm_effort = str(effort or "").strip().casefold()

    if no_wall_timeout and explicit_timeout is not None:
        raise ValueError("cannot combine --timeout with --no-wall-timeout")

    if explicit_timeout is not None:
        if (
            isinstance(explicit_timeout, bool)
            or not isinstance(explicit_timeout, (int, float))
            or not math.isfinite(explicit_timeout)
            or explicit_timeout <= 0
        ):
            raise ValueError("--timeout must be a positive finite number")
        wall: float | None = float(explicit_timeout)
    elif no_wall_timeout:
        wall = None
    elif configured_timeout is not None:
        wall = None if configured_timeout == 0 else float(configured_timeout)
    else:
        wall = EFFORT_WALL_TIMEOUT_SEC.get(norm_effort, DEFAULT_WALL_TIMEOUT_SEC)

    if explicit_idle_timeout is not None:
        if (
            isinstance(explicit_idle_timeout, bool)
            or not isinstance(explicit_idle_timeout, (int, float))
            or not math.isfinite(explicit_idle_timeout)
            or explicit_idle_timeout < 0
        ):
            raise ValueError("--idle-timeout must be a non-negative finite number")
        idle: float | None = None if explicit_idle_timeout == 0 else float(explicit_idle_timeout)
    elif configured_idle_timeout is not None:
        idle = None if configured_idle_timeout == 0 else float(configured_idle_timeout)
    else:
        idle = EFFORT_IDLE_TIMEOUT_SEC.get(norm_effort, DEFAULT_IDLE_TIMEOUT_SEC)

    if wall is None and idle is None:
        raise ValueError("cannot disable both wall timeout and --idle-timeout simultaneously")
    return wall, idle


def _short_single_line(text: Any, limit: int = _SUMMARY_MAX_CHARS) -> str:
    if not isinstance(text, str):
        return ""
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 3)] + "..."


def _parse_json_dict(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _atomic_write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_item_summary(item: dict[str, Any]) -> tuple[str, str]:
    itype = str(item.get("type") or "item")
    if itype in ("command_execution", "commandExecution"):
        cmd = item.get("command") or item.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        exit_code = item.get("exit_code")
        prefix = f"cmd(exit={exit_code}): " if isinstance(exit_code, int) else "cmd: "
        return itype, _short_single_line(f"{prefix}{cmd}")
    if itype in ("file_change", "fileChange"):
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            first = changes[0]
            path = first.get("path") if isinstance(first, dict) else str(first)
            extra = f" (+{len(changes) - 1})" if len(changes) > 1 else ""
            return itype, _short_single_line(f"file_change: {path}{extra}")
        return itype, "file_change"
    if itype in ("mcp_tool_call", "mcpToolCall"):
        tool = item.get("tool") or item.get("name") or ""
        return itype, _short_single_line(f"mcp: {tool}" if tool else "mcp_tool_call")
    if itype in ("web_search", "webSearch"):
        query = item.get("query") or ""
        return itype, _short_single_line(f"web_search: {query}" if query else "web_search")
    if itype in ("agent_message", "agentMessage"):
        text = item.get("text")
        chars = len(text) if isinstance(text, str) else 0
        return itype, f"agent_message ({chars} chars)"
    if itype == "reasoning":
        return itype, "reasoning"
    return itype, _short_single_line(itype)


_TOOL_ITEM_TYPES = frozenset({
    "command_execution",
    "commandExecution",
    "file_change",
    "fileChange",
    "mcp_tool_call",
    "mcpToolCall",
    "web_search",
    "webSearch",
    "dynamic_tool_call",
    "dynamicToolCall",
})


class StreamTracker:
    """Thread-safe liveness, session_id and bounded disk event tracker."""

    def __init__(
        self,
        harness_name: str,
        *,
        artifacts_dir: Path | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        events_max_bytes: int = DEFAULT_EVENTS_MAX_BYTES,
        progress_interval_sec: float = _PROGRESS_THROTTLE_SEC,
        max_tool_calls: int | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self.harness_name = harness_name
        self.artifacts_dir = artifacts_dir
        self._on_progress = on_progress
        self._events_max_bytes = max(4096, int(events_max_bytes))
        self._progress_interval_sec = max(0.05, float(progress_interval_sec))
        self.max_tool_calls = int(max_tool_calls) if (max_tool_calls is not None and max_tool_calls > 0) else None
        self.max_tokens = int(max_tokens) if (max_tokens is not None and max_tokens > 0) else None

        now_mono = time.monotonic()
        now_wall = time.time()
        self.started_mono = now_mono
        self.started_wall = now_wall
        self.last_activity_mono = now_mono
        self.last_activity_wall = now_wall

        self.session_id: str | None = None
        self.phase: str = "starting"
        self.event_count: int = 0
        self.tool_calls: int = 0
        self.in_flight_tools: int = 0
        self.last_event_type: str = ""
        self.last_event_summary: str = ""
        self.agent_messages: list[str] = []
        self._agent_msg_chars: int = 0
        self.usage: dict[str, Any] | None = None
        self.denied_actions: list[Any] = []
        self.steer_count: int = 0
        self.bytes_stdout: int = 0
        self.bytes_stderr: int = 0
        self.events_truncated: bool = False

        self._lock = threading.Lock()
        self._last_reported_mono = 0.0
        self._last_reported_sid: str | None = None
        self._last_reported_phase: str = ""
        self._dirty: bool = False
        self._events_fp = None
        self._events_bytes_written = 0
        self._events_path: Path | None = None
        self._partial_path: Path | None = None
        self._active_tool_ids: set[str] = set()
        self._seen_tool_ids: set[str] = set()

        if artifacts_dir is not None:
            artifacts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._events_path = artifacts_dir / "events.jsonl"
            self._partial_path = artifacts_dir / "partial_response.txt"
            fd = os.open(self._events_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            self._events_fp = os.fdopen(fd, "w", encoding="utf-8", buffering=1)

    @property
    def events_path(self) -> Path | None:
        if self._events_path is not None and self._events_path.is_file():
            return self._events_path
        return None

    @property
    def partial_response_path(self) -> Path | None:
        if self._partial_path is not None and self._partial_path.is_file():
            return self._partial_path
        return None

    def set_session_id(self, session_id: str | None) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            return
        sid = session_id.strip()
        callback_payload = None
        with self._lock:
            if self.session_id != sid:
                self.session_id = sid
                callback_payload = self._build_progress_update_locked(force=True)
        if callback_payload is not None and self._on_progress is not None:
            self._safe_callback(callback_payload)

    def _touch_activity_locked(self) -> None:
        self.last_activity_mono = time.monotonic()
        self.last_activity_wall = time.time()

    def _write_event_record_locked(self, stream: str, event_type: str, summary: str, raw_obj: dict[str, Any] | None = None) -> None:
        if self._events_fp is None or self.events_truncated:
            return
        record: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "stream": stream,
            "type": event_type,
            "summary": summary,
        }
        if raw_obj is not None:
            record["event"] = raw_obj
        encoded = json.dumps(record, ensure_ascii=False) + "\n"
        size = len(encoded.encode("utf-8", errors="replace"))
        if self._events_bytes_written + size > self._events_max_bytes:
            self.events_truncated = True
            return
        try:
            self._events_fp.write(encoded)
            self._events_bytes_written += size
        except OSError:
            self.events_truncated = True

    def _append_agent_message_locked(self, text: str, *, chunk: bool = False) -> str | None:
        if not text:
            return None
        remain = max(0, _MAX_MEM_AGENT_MSG_CHARS - self._agent_msg_chars)
        if remain <= 0:
            return None
        piece = text[:remain]
        if chunk and self.agent_messages:
            self.agent_messages[-1] += piece
        else:
            self.agent_messages.append(piece)
        self._agent_msg_chars += len(piece)
        return "\n".join(self.agent_messages)

    def _mark_tool_started_locked(self, tool_id: str) -> None:
        key = tool_id or f"anon-{self.tool_calls + 1}"
        if key not in self._seen_tool_ids:
            if len(self._seen_tool_ids) < 10000:
                self._seen_tool_ids.add(key)
            self.tool_calls += 1
        self._active_tool_ids.add(key)
        self.in_flight_tools = len(self._active_tool_ids)
        self.phase = "tool"

    def _mark_tool_finished_locked(self, tool_id: str) -> None:
        if tool_id:
            if tool_id not in self._seen_tool_ids:
                if len(self._seen_tool_ids) < 10000:
                    self._seen_tool_ids.add(tool_id)
                self.tool_calls += 1
            self._active_tool_ids.discard(tool_id)
        else:
            anon = next((k for k in self._active_tool_ids if k.startswith("anon-")), None)
            if anon is not None:
                self._active_tool_ids.discard(anon)
            else:
                self.tool_calls += 1
        self.in_flight_tools = len(self._active_tool_ids)
        self.phase = "tool" if self.in_flight_tools else "thinking"

    def _build_progress_update_locked(self, *, force: bool = False) -> dict[str, Any] | None:
        if self._on_progress is None:
            return None
        now = time.monotonic()
        sid_changed = bool(self.session_id and self.session_id != self._last_reported_sid)
        phase_changed = bool(self.phase and self.phase != self._last_reported_phase)
        elapsed_since = now - self._last_reported_mono
        if not force and not sid_changed:
            min_gap = 0.25 if phase_changed else self._progress_interval_sec
            if elapsed_since < min_gap:
                self._dirty = True
                return None
        self._last_reported_mono = now
        self._last_reported_phase = self.phase
        self._dirty = False
        if self.session_id:
            self._last_reported_sid = self.session_id
        update: dict[str, Any] = {"progress": self._progress_dict_locked()}
        if self.session_id:
            update["session_id"] = self.session_id
        return update

    def flush_if_due(self) -> None:
        """Flush buffered progress updates when the throttle interval has elapsed."""
        payload = None
        with self._lock:
            if self._dirty:
                payload = self._build_progress_update_locked(force=False)
        if payload is not None:
            self._safe_callback(payload)

    def _total_tokens_locked(self) -> int:
        if not isinstance(self.usage, dict):
            return 0
        total = self.usage.get("total_tokens")
        if isinstance(total, int) and total >= 0:
            return total
        inp = self.usage.get("input_tokens")
        out = self.usage.get("output_tokens")
        return (inp if isinstance(inp, int) and inp > 0 else 0) + (out if isinstance(out, int) and out > 0 else 0)

    def budget_exceeded_reason(self) -> str | None:
        with self._lock:
            if self.max_tool_calls is not None and self.tool_calls > self.max_tool_calls:
                return f"tool_calls budget exceeded ({self.tool_calls} > {self.max_tool_calls})"
            if self.max_tokens is not None:
                total = self._total_tokens_locked()
                if total >= self.max_tokens:
                    return f"token budget exceeded ({total} >= {self.max_tokens})"
            return None

    def _progress_dict_locked(self) -> dict[str, Any]:
        prog: dict[str, Any] = {
            "phase": self.phase,
            "last_activity_at": round(self.last_activity_wall, 3),
            "event_count": self.event_count,
            "tool_calls": self.tool_calls,
            "in_flight_tools": self.in_flight_tools,
            "last_event_type": self.last_event_type,
            "last_event_summary": self.last_event_summary,
            "agent_message_count": len(self.agent_messages),
            "events_truncated": self.events_truncated,
        }
        total_toks = self._total_tokens_locked()
        if total_toks > 0:
            prog["total_tokens"] = total_toks
        if self.steer_count > 0:
            prog["steer_count"] = self.steer_count
        return prog

    def _safe_callback(self, payload: dict[str, Any]) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress(payload)
        except Exception:
            pass

    def _write_partial_file(self, text: str) -> None:
        if self._partial_path is None or not text:
            return
        try:
            _atomic_write_private(self._partial_path, text)
        except OSError:
            pass

    def ingest_stdout_line(self, line: str) -> None:
        raw_bytes = len(line.encode("utf-8", errors="replace"))
        stripped = line.strip()
        if not stripped:
            return
        obj = _parse_json_dict(stripped)
        partial_to_write: str | None = None
        callback_payload: dict[str, Any] | None = None
        with self._lock:
            self.bytes_stdout += raw_bytes
            self.event_count += 1
            self._touch_activity_locked()
            if obj is not None:
                etype, summary, partial_to_write = self._process_json_event_locked(obj)
                self.last_event_type = etype
                self.last_event_summary = summary
                self._write_event_record_locked("stdout", etype, summary, obj)
            else:
                self.last_event_type = "stdout_line"
                self.last_event_summary = _short_single_line(stripped)
                self._write_event_record_locked("stdout", "stdout_line", self.last_event_summary)
            callback_payload = self._build_progress_update_locked()
        if partial_to_write is not None:
            self._write_partial_file(partial_to_write)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def record_codex_notification(self, method: str, params: dict[str, Any]) -> None:
        """Record one Codex app-server v2 JSON-RPC notification without flooding events.jsonl with raw deltas."""
        if not isinstance(params, dict):
            return
        partial_to_write: str | None = None
        callback_payload: dict[str, Any] | None = None
        with self._lock:
            self.event_count += 1
            self._touch_activity_locked()
            if method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage")
                total = tu.get("total") if isinstance(tu, dict) else None
                if isinstance(total, dict):
                    self.usage = {
                        "input_tokens": int(total.get("inputTokens") or 0),
                        "cached_input_tokens": int(total.get("cachedInputTokens") or 0),
                        "cache_write_input_tokens": int(total.get("cacheWriteInputTokens") or 0),
                        "output_tokens": int(total.get("outputTokens") or 0),
                        "reasoning_output_tokens": int(total.get("reasoningOutputTokens") or 0),
                        "total_tokens": int(total.get("totalTokens") or 0),
                    }
                    self.last_event_type = method
                    self.last_event_summary = f"tokens: {self.usage['total_tokens']}"
                    self._write_event_record_locked("codex-rpc", method, self.last_event_summary, {"usage": self.usage})
            elif method in (
                "item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
                "item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/plan/delta",
            ):
                delta = params.get("delta")
                if isinstance(delta, str) and delta:
                    self.bytes_stdout += len(delta.encode("utf-8", errors="replace"))
                if method == "item/agentMessage/delta":
                    self.phase = "responding"
                elif "reasoning" in method or "plan" in method:
                    self.phase = "thinking"
                else:
                    self.phase = "tool"
                self.last_event_type = method
                # Keep delta heartbeats out of events.jsonl to avoid per-token disk bloat.
            elif method == "item/started":
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_started_locked(str(item.get("id") or ""))
                elif itype == "reasoning":
                    self.phase = "thinking"
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                self.last_event_type = f"{method}:{itype}"
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", self.last_event_type, summary, item)
            elif method == "item/completed":
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_finished_locked(str(item.get("id") or ""))
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        partial_to_write = self._append_agent_message_locked(text)
                elif itype == "reasoning":
                    self.phase = "thinking"
                self.last_event_type = f"{method}:{itype}"
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", self.last_event_type, summary, item)
            elif method == "turn/started":
                self.phase = "thinking"
                self.last_event_type = method
                self.last_event_summary = "turn started"
                self._write_event_record_locked("codex-rpc", method, self.last_event_summary)
            elif method == "turn/completed":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                status = str(turn.get("status") or "completed")
                self.in_flight_tools = 0
                self._active_tool_ids.clear()
                self.phase = "completed"
                self.last_event_type = method
                self.last_event_summary = f"turn {status}"
                self._write_event_record_locked("codex-rpc", method, self.last_event_summary, {"status": status})
            elif method == "error":
                err = params.get("error") or params.get("message") or "error"
                summary = _short_single_line(err.get("message") if isinstance(err, dict) else str(err))
                self.last_event_type = method
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", method, summary)
            callback_payload = self._build_progress_update_locked()
        if partial_to_write is not None:
            self._write_partial_file(partial_to_write)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def record_steer(self, steer_id: str, prompt: str) -> None:
        callback_payload = None
        with self._lock:
            self.steer_count += 1
            self.event_count += 1
            self._touch_activity_locked()
            self.last_event_type = "steer.applied"
            self.last_event_summary = _short_single_line(f"steer: {prompt}")
            self._write_event_record_locked("control", "steer.applied", self.last_event_summary, {"steer_id": steer_id})
            callback_payload = self._build_progress_update_locked(force=True)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def ingest_stderr_line(self, line: str) -> None:
        raw_bytes = len(line.encode("utf-8", errors="replace"))
        stripped = line.strip()
        if not stripped:
            return
        callback_payload: dict[str, Any] | None = None
        with self._lock:
            self.bytes_stderr += raw_bytes
            self.event_count += 1
            self._touch_activity_locked()
            summary = _short_single_line(stripped)
            self.last_event_type = "stderr"
            self.last_event_summary = summary
            self._write_event_record_locked("stderr", "stderr", summary)
            callback_payload = self._build_progress_update_locked()
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def record_acp_update(self, update: dict[str, Any]) -> None:
        """Record one ACP `session/update` notification for liveness and disk telemetry."""
        if not isinstance(update, dict):
            return
        kind = str(update.get("sessionUpdate") or "update")
        partial_to_write: str | None = None
        callback_payload: dict[str, Any] | None = None
        with self._lock:
            self.event_count += 1
            self._touch_activity_locked()
            summary = kind
            if kind == "agent_message_chunk":
                self.phase = "responding"
                block = update.get("content")
                text = block.get("text") if isinstance(block, dict) and block.get("type") == "text" else ""
                if isinstance(text, str) and text:
                    self.bytes_stdout += len(text.encode("utf-8", errors="replace"))
                    partial_to_write = self._append_agent_message_locked(text, chunk=True)
                summary = f"agent_message_chunk ({len(text) if isinstance(text, str) else 0} chars)"
            elif kind == "agent_thought_chunk":
                self.phase = "thinking"
                summary = "thinking"
            elif kind in ("tool_call", "tool_call_update"):
                status = str(update.get("status") or "").casefold()
                tool_id = str(update.get("toolCallId") or "")
                title = update.get("title") or update.get("kind") or "tool"
                if status in ("completed", "failed", "cancelled"):
                    self._mark_tool_finished_locked(tool_id)
                elif tool_id or kind == "tool_call":
                    self._mark_tool_started_locked(tool_id)
                else:
                    self.phase = "tool"
                summary = _short_single_line(f"{title} ({status})" if status else str(title))
            elif kind == "plan":
                self.phase = "thinking"
                summary = "plan updated"
            self.last_event_type = f"acp:{kind}"
            self.last_event_summary = summary
            self._write_event_record_locked("acp", self.last_event_type, summary, update)
            callback_payload = self._build_progress_update_locked()
        if partial_to_write is not None:
            self._write_partial_file(partial_to_write)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def record_codex_notification(self, method: str, params: dict[str, Any]) -> None:
        """Record one Codex app-server v2 JSON-RPC notification without flooding events.jsonl with raw deltas."""
        if not isinstance(params, dict):
            return
        partial_to_write: str | None = None
        callback_payload: dict[str, Any] | None = None
        with self._lock:
            self.event_count += 1
            self._touch_activity_locked()
            if method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage")
                total = tu.get("total") if isinstance(tu, dict) else None
                if isinstance(total, dict):
                    self.usage = {
                        "input_tokens": int(total.get("inputTokens") or 0),
                        "cached_input_tokens": int(total.get("cachedInputTokens") or 0),
                        "cache_write_input_tokens": int(total.get("cacheWriteInputTokens") or 0),
                        "output_tokens": int(total.get("outputTokens") or 0),
                        "reasoning_output_tokens": int(total.get("reasoningOutputTokens") or 0),
                        "total_tokens": int(total.get("totalTokens") or 0),
                    }
                    self.last_event_type = method
                    self.last_event_summary = f"tokens: {self.usage['total_tokens']}"
                    self._write_event_record_locked("codex-rpc", method, self.last_event_summary, {"usage": self.usage})
            elif method in (
                "item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
                "item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/plan/delta",
            ):
                delta = params.get("delta")
                if isinstance(delta, str) and delta:
                    self.bytes_stdout += len(delta.encode("utf-8", errors="replace"))
                if method == "item/agentMessage/delta":
                    self.phase = "responding"
                elif "reasoning" in method or "plan" in method:
                    self.phase = "thinking"
                else:
                    self.phase = "tool"
                self.last_event_type = method
                # Keep delta heartbeats out of events.jsonl to avoid per-token disk bloat.
            elif method == "item/started":
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_started_locked(str(item.get("id") or ""))
                elif itype == "reasoning":
                    self.phase = "thinking"
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                self.last_event_type = f"{method}:{itype}"
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", self.last_event_type, summary, item)
            elif method == "item/completed":
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_finished_locked(str(item.get("id") or ""))
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        partial_to_write = self._append_agent_message_locked(text)
                elif itype == "reasoning":
                    self.phase = "thinking"
                self.last_event_type = f"{method}:{itype}"
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", self.last_event_type, summary, item)
            elif method == "turn/started":
                self.phase = "thinking"
                self.last_event_type = method
                self.last_event_summary = "turn started"
                self._write_event_record_locked("codex-rpc", method, self.last_event_summary)
            elif method == "turn/completed":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                status = str(turn.get("status") or "completed")
                self.in_flight_tools = 0
                self._active_tool_ids.clear()
                self.phase = "completed"
                self.last_event_type = method
                self.last_event_summary = f"turn {status}"
                self._write_event_record_locked("codex-rpc", method, self.last_event_summary, {"status": status})
            elif method == "error":
                err = params.get("error") or params.get("message") or "error"
                summary = _short_single_line(err.get("message") if isinstance(err, dict) else str(err))
                self.last_event_type = method
                self.last_event_summary = summary
                self._write_event_record_locked("codex-rpc", method, summary)
            callback_payload = self._build_progress_update_locked()
        if partial_to_write is not None:
            self._write_partial_file(partial_to_write)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def record_steer(self, steer_id: str, prompt: str) -> None:
        callback_payload = None
        with self._lock:
            self.steer_count += 1
            self.event_count += 1
            self._touch_activity_locked()
            self.last_event_type = "steer.applied"
            self.last_event_summary = _short_single_line(f"steer: {prompt}")
            self._write_event_record_locked("control", "steer.applied", self.last_event_summary, {"steer_id": steer_id})
            callback_payload = self._build_progress_update_locked(force=True)
        if callback_payload is not None:
            self._safe_callback(callback_payload)

    def _process_json_event_locked(self, event: dict[str, Any]) -> tuple[str, str, str | None]:
        partial: str | None = None
        etype = str(event.get("type") or "")

        # Generic session ID discovery across harnesses.
        for key in ("thread_id", "conversation_id", "conversationId", "session_id"):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                self.session_id = val.strip()
                break

        if self.harness_name == "codex" or etype in (
            "thread.started", "turn.started", "turn.completed", "turn.failed",
            "item.started", "item.updated", "item.completed",
        ):
            if etype == "thread.started":
                self.phase = "thinking"
                return etype, "thread started", None
            if etype == "turn.started":
                self.phase = "thinking"
                return etype, "turn started", None
            if etype == "item.started":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_started_locked(str(item.get("id") or ""))
                elif itype == "reasoning":
                    self.phase = "thinking"
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                return f"{etype}:{itype}", summary, None
            if etype == "item.completed":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                itype, summary = _extract_item_summary(item)
                if itype in _TOOL_ITEM_TYPES:
                    self._mark_tool_finished_locked(str(item.get("id") or ""))
                elif itype in ("agent_message", "agentMessage"):
                    self.phase = "responding"
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        partial = self._append_agent_message_locked(text)
                elif itype == "reasoning":
                    self.phase = "thinking"
                return f"{etype}:{itype}", summary, partial
            if etype == "turn.completed":
                if isinstance(event.get("usage"), dict):
                    self.usage = event["usage"]
                self.in_flight_tools = 0
                self._active_tool_ids.clear()
                self.phase = "completed"
                return etype, "turn completed", None
            if etype in ("turn.failed", "error"):
                err = event.get("error") or event.get("message") or "error"
                if isinstance(err, dict):
                    err = err.get("message") or str(err)
                return etype, _short_single_line(str(err)), None

        # Claude stream-json / JSON envelope support.
        if etype == "system" and event.get("subtype") == "init":
            self.phase = "thinking"
            return "system:init", "session initialized", None
        if etype == "assistant" and isinstance(event.get("message"), dict):
            content = event["message"].get("content")
            if isinstance(content, list):
                last_label = "assistant"
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        self.tool_calls += 1
                        self.phase = "tool"
                        last_label = _short_single_line(f"tool: {block.get('name') or 'tool'}")
                    elif btype == "text" and isinstance(block.get("text"), str) and block["text"]:
                        self.phase = "responding"
                        partial = self._append_agent_message_locked(block["text"])
                        last_label = f"assistant ({len(block['text'])} chars)"
                return "assistant", last_label, partial
        if etype == "result" or ("result" in event and "session_id" in event):
            if isinstance(event.get("usage"), dict):
                self.usage = event["usage"]
            if isinstance(event.get("result"), str) and event["result"]:
                partial = self._append_agent_message_locked(event["result"])
            self.phase = "completed"
            return "result", "result completed", partial

        # Antigravity JSON / stream-json envelope support.
        if "denied_actions" in event and isinstance(event["denied_actions"], list):
            self.denied_actions = event["denied_actions"]
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        if isinstance(event.get("response"), str) and event["response"]:
            self.phase = "completed"
            partial = self._append_agent_message_locked(event["response"])
            return etype or "response", f"response ({len(event['response'])} chars)", partial

        return etype or "json_event", _short_single_line(etype or "event"), partial

    def partial_response_text(self) -> str:
        with self._lock:
            return "\n".join(self.agent_messages)

    def partial_response_preview(self, max_chars: int = DEFAULT_PARTIAL_PREVIEW_CHARS) -> str | None:
        text = self.partial_response_text().strip()
        if not text:
            return None
        if len(text) <= max_chars:
            return text
        return "..." + text[-max(1, max_chars - 3):]

    def idle_seconds(self) -> float:
        with self._lock:
            return round(max(0.0, time.monotonic() - self.last_activity_mono), 2)

    def progress_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = self._progress_dict_locked()
            snap["idle_s"] = round(max(0.0, time.monotonic() - self.last_activity_mono), 2)
            return snap

    def flush(self) -> None:
        payload = None
        with self._lock:
            payload = self._build_progress_update_locked(force=True)
        if payload is not None:
            self._safe_callback(payload)

    def close(self) -> None:
        self.flush()
        with self._lock:
            if self._events_fp is not None:
                try:
                    self._events_fp.flush()
                    self._events_fp.close()
                except OSError:
                    pass
                self._events_fp = None


def inspect_run_events(run_dir: Path, *, tail: int = 10) -> tuple[list[dict[str, Any]], bool]:
    """Read a strictly bounded tail of summarized events from `events.jsonl`."""
    events_path = run_dir / "events.jsonl"
    if not events_path.is_file() or tail <= 0:
        return [], False
    max_read = 256 * 1024
    try:
        with events_path.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - max_read)
            stream.seek(start)
            chunk = stream.read(end - start)
    except OSError:
        return [], False
    if start > 0:
        nl = chunk.find(b"\n")
        chunk = chunk[nl + 1:] if nl >= 0 else b""
    lines = [ln for ln in chunk.splitlines() if ln.strip()]
    truncated = start > 0 or len(lines) > tail
    items: list[dict[str, Any]] = []
    for raw in lines[-tail:]:
        try:
            rec = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        items.append({
            "ts": rec.get("ts"),
            "stream": rec.get("stream"),
            "type": rec.get("type"),
            "summary": _short_single_line(str(rec.get("summary") or ""), _INSPECT_SUMMARY_MAX_CHARS),
        })
    return items, truncated


def append_steer_message(run_dir: Path, prompt: str) -> dict[str, Any]:
    """Append a bounded, private runtime steer request to `<run_dir>/steer.jsonl`."""
    entry = {
        "steer_id": f"st-{uuid.uuid4().hex[:8]}",
        "ts": round(time.time(), 3),
        "prompt": prompt,
    }
    path = run_dir / "steer.jsonl"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
            stream.flush()
    except Exception:
        raise
    return entry


def read_pending_steers(run_dir: Path | None, seen_ids: set[str]) -> list[dict[str, Any]]:
    """Read any unconsumed steer entries from `<run_dir>/steer.jsonl`."""
    if run_dir is None:
        return []
    path = run_dir / "steer.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        obj = _parse_json_dict(raw)
        if not obj:
            continue
        sid = obj.get("steer_id")
        prompt = obj.get("prompt")
        if isinstance(sid, str) and sid and sid not in seen_ids and isinstance(prompt, str) and prompt.strip():
            seen_ids.add(sid)
            out.append(obj)
    return out
