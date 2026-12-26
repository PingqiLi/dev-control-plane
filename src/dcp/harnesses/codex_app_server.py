"""Native Codex App-Server v2 stdio JSON-RPC driver.

Provides protocol-native lifecycle control over `codex app-server --listen stdio://`:
- Identity-first (`thread/start` or `thread/resume` returns `threadId` before any LLM turn)
- Fine-grained delta/item/tokenUsage liveness heartbeats & real-time semantic budgets
- Graceful protocol interruption (`turn/interrupt`) preserving rollout integrity & Prompt Cache
- Live mid-turn steering (`turn/steer`) via `<run_dir>/steer.jsonl`
- Fail-safe startup error (`ProtocolStartupError`) allowing zero-side-effect fallback to CLI
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

from .builtins import _env_for_executable, resolve_codex_binary
from .codex_coord import ARCHIVED_SESSION_ERROR_MARKERS
from .headless import (
    RUNTIME_ENV,
    _build_sanitized_env,
    _format_timeout_error,
    _merge_extra_env,
    extract_structured_json_for_schema,
)
from .permissions import PermissionGrant
from .stream_monitor import StreamTracker, read_pending_steers
from .subproc_runner import terminate_process_group

_PROBE_CACHE: dict[tuple[str, int, int], bool] = {}
_STARTUP_TIMEOUT_SEC = 15.0
_MAINTENANCE_TIMEOUT_SEC = 3.0
_INTERRUPT_GRACE_SEC = 5.0
_MAX_LINE_BYTES = 16 * 1024 * 1024
_RUN_ID_RE = re.compile(r"r-[0-9a-f]{6,16}")
_MAX_THREAD_TITLE_LEN = 72
_ARCHIVED_ERR_MARKERS = ARCHIVED_SESSION_ERROR_MARKERS


class ProtocolStartupError(RuntimeError):
    """Raised before `turn/start` is issued, indicating a safe zero-side-effect CLI fallback."""


class _RunStopped(Exception):
    """A caller's run limit, never a protocol startup failure."""

    def __init__(self, outcome: str, limit: float | None = None, reason: str | None = None):
        self.outcome = outcome
        self.limit = limit
        self.reason = reason


def supports_codex_app_server(binary: str | None) -> bool:
    """Return True if `binary` advertises `codex app-server --listen stdio://`."""
    if not binary:
        return False
    path = Path(binary)
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    cached = _PROBE_CACHE.get(key)
    if cached is not None:
        return cached
    ok = False
    try:
        with tempfile.TemporaryDirectory(prefix="dcp-probe-") as probe_dir:
            proc = subprocess.run(
                [str(path), "app-server", "--help"],
                cwd=probe_dir,
                env=_env_for_executable(str(path)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=2.5,
                check=False,
            )
        out = proc.stdout or ""
        ok = proc.returncode == 0 and "--listen" in out and "stdio://" in out
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _PROBE_CACHE[key] = ok
    return ok


def _sandbox_mode_for(permission: str, *, force_sandbox: bool) -> str:
    if permission == "readonly":
        return "read-only"
    if permission == "workspace_full" and not force_sandbox:
        return "danger-full-access"
    return "workspace-write"


def _approval_reply(method: str, *, permission: str, force_sandbox: bool) -> dict[str, Any]:
    allow = permission == "workspace_full" and not force_sandbox
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"decision": "accept" if allow else "decline"}
    if method in ("execCommandApproval", "applyPatchApproval"):
        return {"decision": "approved" if allow else "denied"}
    if method == "item/permissions/requestApproval":
        return {"permissions": {} if not allow else {"granted": True}}
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    return {"error": {"code": -32601, "message": f"unsupported server request: {method}"}}


def _run_id_from_artifacts_dir(artifacts_dir: Path | None) -> str | None:
    if artifacts_dir is None:
        return None
    name = artifacts_dir.name
    return name if _RUN_ID_RE.fullmatch(name) else None


def _format_thread_title(prompt: str, *, run_id: str | None = None, max_len: int = _MAX_THREAD_TITLE_LEN) -> str:
    """Build a concise single-line Codex thread title so UI views never dump raw multi-paragraph prompts."""
    prefix = f"[dcp {run_id}]" if run_id else "[dcp]"
    summary = ""
    for raw_line in (prompt or "").splitlines():
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw_line).strip()
        cleaned = re.sub(r"^[#>*`\-\s]+", "", cleaned)
        cleaned = cleaned.replace("`", "")
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned and any(ch.isalnum() for ch in cleaned):
            summary = cleaned
            break
    if not summary:
        return f"{prefix} subagent"[:max_len]
    budget = max_len - len(prefix) - 1
    if budget <= 4:
        return prefix[:max_len]
    if len(summary) <= budget:
        return f"{prefix} {summary}"
    cut = summary[: budget - 1].rstrip()
    if " " in cut and len(cut) > 16:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(word_cut) >= max(8, budget - 18):
            cut = word_cut
    return f"{prefix} {cut}…"


def _is_archived_thread_error(exc: Exception) -> bool:
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _ARCHIVED_ERR_MARKERS)


class _AppServerSession:
    """Low-level non-blocking JSON-RPC client for one `codex app-server` turn."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        *,
        permission: str,
        force_sandbox: bool,
        tracker: StreamTracker,
        started_mono: float,
        wall_timeout_sec: float | None,
        idle_timeout_sec: float | None,
        cancel_event: threading.Event | None,
        artifacts_dir: Path | None,
    ) -> None:
        self.proc = proc
        self.permission = permission
        self.force_sandbox = force_sandbox
        self.tracker = tracker
        self.wall_timeout_sec = wall_timeout_sec
        self.idle_timeout_sec = idle_timeout_sec
        self.cancel_event = cancel_event
        self.artifacts_dir = artifacts_dir

        self.wall_deadline = started_mono + wall_timeout_sec if wall_timeout_sec else None
        self._req_id = 0
        self._out_buf = bytearray()
        self._err_buf = bytearray()
        self.stderr_tail: list[str] = []
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.turn_sent = False
        self._finishing = False
        self.turn_status: str | None = None
        self.turn_error: str | None = None
        self._created_thread = False
        self._manage_archive = False
        self._completed_messages: list[str] = []
        self._delta_by_item: dict[str, list[str]] = {}
        self._seen_steers: set[str] = set()

    def _poll_interval(self, remaining: float = 0.1) -> float:
        """Check caller limits before all startup and turn I/O, including the first prompt write."""
        wait = min(0.1, remaining)
        if self._finishing:
            return wait  # Interrupt and cleanup RPCs have their own bounded grace periods.
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise _RunStopped("cancelled")
        now = time.monotonic()
        if self.wall_deadline is not None:
            if now >= self.wall_deadline:
                raise _RunStopped("wall_timeout", self.wall_timeout_sec)
            wait = min(wait, self.wall_deadline - now)
        if self.idle_timeout_sec is not None:
            idle_left = self.tracker.last_activity_mono + self.idle_timeout_sec - now
            if idle_left <= 0:
                raise _RunStopped("idle_timeout", self.idle_timeout_sec)
            wait = min(wait, idle_left)
        if self.turn_sent and (reason := self.tracker.budget_exceeded_reason()):
            raise _RunStopped("budget_exceeded", reason=reason)
        return wait

    def _write_json(self, payload: dict[str, Any]) -> None:
        data = memoryview((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        stream = self.proc.stdin
        assert stream is not None
        deadline = time.monotonic() + 5.0
        while data:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("timed out writing to codex app-server stdin")
            _, ready, _ = select.select([], [stream], [], self._poll_interval(rem))
            if ready:
                self._poll_interval()
                with suppress(BlockingIOError):
                    written = os.write(stream.fileno(), data)
                    data = data[written:]

    def _send_request(self, method: str, params: dict[str, Any]) -> int:
        self._req_id += 1
        self._write_json({"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params})
        return self._req_id

    def _send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write_json(msg)

    def _send_response(self, req_id: Any, body: dict[str, Any]) -> None:
        if "error" in body and len(body) == 1:
            self._write_json({"jsonrpc": "2.0", "id": req_id, "error": body["error"]})
        else:
            self._write_json({"jsonrpc": "2.0", "id": req_id, "result": body})

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        with suppress(BlockingIOError, OSError):
            chunk = os.read(stream.fileno(), 16384)
            if chunk:
                self._err_buf.extend(chunk)
                while (nl := self._err_buf.find(b"\n")) >= 0:
                    line = self._err_buf[:nl].decode("utf-8", errors="replace").strip()
                    del self._err_buf[: nl + 1]
                    if line:
                        self.stderr_tail.append(line)
                        if len(self.stderr_tail) > 40:
                            self.stderr_tail.pop(0)
                        self.tracker.ingest_stderr_line(line)

    def _pop_message(self, timeout_sec: float) -> dict[str, Any] | None:
        stdout = self.proc.stdout
        stderr = self.proc.stderr
        assert stdout is not None
        end = self._out_buf.find(b"\n")
        if end >= 0:
            raw = bytes(self._out_buf[:end])
            del self._out_buf[: end + 1]
            return self._parse_line(raw)

        watch = [s for s in (stdout, stderr) if s is not None]
        ready, _, _ = select.select(watch, [], [], timeout_sec)
        if stderr is not None and stderr in ready:
            self._drain_stderr()
        if stdout in ready:
            try:
                chunk = os.read(stdout.fileno(), 65536)
            except BlockingIOError:
                return None
            if not chunk:
                raise EOFError("codex app-server closed stdout")
            if len(self._out_buf) + len(chunk) > _MAX_LINE_BYTES:
                raise ValueError("codex app-server message exceeds 16 MiB")
            self._out_buf.extend(chunk)
            end = self._out_buf.find(b"\n")
            if end >= 0:
                raw = bytes(self._out_buf[:end])
                del self._out_buf[: end + 1]
                return self._parse_line(raw)
        return None

    def _parse_line(self, raw: bytes) -> dict[str, Any] | None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    def _handle_server_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if not isinstance(method, str):
            return
        if "id" in msg:
            reply = _approval_reply(method, permission=self.permission, force_sandbox=self.force_sandbox)
            self._send_response(msg["id"], reply)
            self.tracker.record_codex_notification("item/approval", {"method": method, "reply": reply})
            return

        # ServerNotification
        self.tracker.record_codex_notification(method, params)
        if method == "turn/started" and self.turn_sent and not self.turn_id:
            turn = params.get("turn")
            if isinstance(turn, dict) and params.get("threadId") == self.thread_id:
                self.turn_id = turn.get("id")
        elif method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or "_default")
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                self._delta_by_item.setdefault(item_id, []).append(delta)
        elif method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            if item.get("type") in ("agentMessage", "agent_message"):
                item_id = str(item.get("id") or "")
                text = item.get("text")
                if isinstance(text, str) and text:
                    self._completed_messages.append(text)
                    if item_id:
                        self._delta_by_item.pop(item_id, None)
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = turn.get("id")
            if self.turn_id is None or tid is None or tid == self.turn_id:
                self.turn_status = str(turn.get("status") or "completed")
                err = turn.get("error")
                if isinstance(err, dict):
                    self.turn_error = str(err.get("message") or err)
                elif isinstance(err, str) and err:
                    self.turn_error = err

    def _rpc_call(self, method: str, params: dict[str, Any], *, timeout_sec: float) -> dict[str, Any]:
        req_id = self._send_request(method, params)
        if method == "turn/start":
            # Once the complete frame is sent, a lost acknowledgement cannot justify replay.
            self.turn_sent = True
        deadline = time.monotonic() + timeout_sec
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"codex app-server {method} timed out after {timeout_sec}s")
            msg = self._pop_message(self._poll_interval(rem))
            if msg is None:
                continue
            if "method" in msg:
                self._handle_server_message(msg)
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                detail = err.get("message") if isinstance(err, dict) else str(err)
                raise ValueError(f"codex app-server {method} failed: {detail}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    def _flush_steers(self) -> None:
        if not self.thread_id or not self.turn_id or self.artifacts_dir is None:
            return
        pending = read_pending_steers(self.artifacts_dir, self._seen_steers)
        for entry in pending:
            prompt = entry["prompt"]
            steer_id = entry["steer_id"]
            with suppress(OSError, TimeoutError):
                self._send_request(
                    "turn/steer",
                    {
                        "threadId": self.thread_id,
                        "expectedTurnId": self.turn_id,
                        "input": [{"type": "text", "text": prompt}],
                    },
                )
                self.tracker.record_steer(steer_id, prompt)

    def _graceful_interrupt(self) -> None:
        if not self.thread_id or not self.turn_id:
            return
        with suppress(OSError, TimeoutError):
            self._send_request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})
        deadline = time.monotonic() + _INTERRUPT_GRACE_SEC
        while self.turn_status is None and time.monotonic() < deadline:
            try:
                msg = self._pop_message(0.1)
            except (EOFError, OSError, ValueError):
                break
            if msg is not None and "method" in msg:
                self._handle_server_message(msg)

    def final_response_text(self) -> str:
        if self._completed_messages:
            return "\n".join(self._completed_messages)
        if self._delta_by_item:
            return "\n".join("".join(parts) for parts in self._delta_by_item.values() if parts)
        return self.tracker.partial_response_text()

    def _set_thread_name(self, prompt: str) -> None:
        if not self.thread_id or self.proc.poll() is not None:
            return
        title = _format_thread_title(prompt, run_id=_run_id_from_artifacts_dir(self.artifacts_dir))
        with suppress(OSError, EOFError, ValueError, TimeoutError):
            self._rpc_call(
                "thread/name/set",
                {"threadId": self.thread_id, "name": title},
                timeout_sec=_MAINTENANCE_TIMEOUT_SEC,
            )

    def _finalize_thread_hygiene(self, *, discard_empty: bool) -> None:
        """Archive dcp-managed threads after the turn so Codex Desktop's active sidebar stays uncluttered.

        If a brand-new thread failed before `turn/start`, delete the empty orphan thread instead.
        """
        if not self._manage_archive or not self.thread_id or self.proc.poll() is not None:
            return
        if discard_empty and self._created_thread and not self.turn_sent:
            try:
                self._rpc_call(
                    "thread/delete",
                    {"threadId": self.thread_id},
                    timeout_sec=_MAINTENANCE_TIMEOUT_SEC,
                )
                return
            except Exception:
                pass
        with suppress(Exception):
            self._rpc_call(
                "thread/archive",
                {"threadId": self.thread_id},
                timeout_sec=_MAINTENANCE_TIMEOUT_SEC,
            )

    def _open_thread(
        self,
        *,
        cwd: Path,
        sandbox: str,
        model: str,
        prompt: str,
        session_id: str,
        persist_session: bool,
    ) -> None:
        if session_id:
            t_params: dict[str, Any] = {
                "threadId": session_id,
                "cwd": str(cwd),
                "sandbox": sandbox,
                "approvalPolicy": "never",
            }
            if model:
                t_params["model"] = model
            try:
                t_res = self._rpc_call("thread/resume", t_params, timeout_sec=_STARTUP_TIMEOUT_SEC)
            except ValueError as exc:
                if not _is_archived_thread_error(exc):
                    raise
                self._rpc_call(
                    "thread/unarchive",
                    {"threadId": session_id},
                    timeout_sec=_MAINTENANCE_TIMEOUT_SEC,
                )
                self.thread_id = session_id
                self._manage_archive = True
                t_res = self._rpc_call("thread/resume", t_params, timeout_sec=_STARTUP_TIMEOUT_SEC)
            thread_obj = t_res.get("thread") if isinstance(t_res.get("thread"), dict) else {}
            tid = thread_obj.get("id") or t_res.get("threadId") or session_id
            if not isinstance(tid, str) or not tid.strip():
                raise ProtocolStartupError("codex app-server did not return a thread id")
            self.thread_id = tid.strip()
            self.tracker.set_session_id(self.thread_id)
            if thread_obj.get("originator") == "dcp":
                self._manage_archive = True
                if not thread_obj.get("name"):
                    self._set_thread_name(prompt)
            return

        t_params = {
            "cwd": str(cwd),
            "sandbox": sandbox,
            "approvalPolicy": "never",
            "ephemeral": not persist_session,
            "threadSource": "subagent",
        }
        if model:
            t_params["model"] = model
        try:
            t_res = self._rpc_call("thread/start", t_params, timeout_sec=_STARTUP_TIMEOUT_SEC)
        except ValueError as exc:
            if "threadSource" not in str(exc) and "unknown field" not in str(exc).lower():
                raise
            t_params.pop("threadSource", None)
            t_res = self._rpc_call("thread/start", t_params, timeout_sec=_STARTUP_TIMEOUT_SEC)
        thread_obj = t_res.get("thread") if isinstance(t_res.get("thread"), dict) else {}
        tid = thread_obj.get("id") or t_res.get("threadId")
        if not isinstance(tid, str) or not tid.strip():
            raise ProtocolStartupError("codex app-server did not return a thread id")
        self.thread_id = tid.strip()
        self._created_thread = True
        self.tracker.set_session_id(self.thread_id)
        if persist_session:
            self._manage_archive = True
            self._set_thread_name(prompt)

    def execute(
        self,
        *,
        cwd: Path,
        prompt: str,
        model: str,
        effort: str,
        session_id: str,
        persist_session: bool,
        schema: dict[str, Any] | None,
    ) -> tuple[str, str | None, float | None]:
        """Run initialize -> thread/start|resume -> turn/start -> stream loop.

        Returns `(outcome, reason, timeout_limit_sec)`.
        """
        sandbox = _sandbox_mode_for(self.permission, force_sandbox=self.force_sandbox)
        try:
            self._rpc_call(
                "initialize",
                {
                    "clientInfo": {"name": "dcp", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                },
                timeout_sec=_STARTUP_TIMEOUT_SEC,
            )
            self._send_notification("initialized")
            self._open_thread(
                cwd=cwd,
                sandbox=sandbox,
                model=model,
                prompt=prompt,
                session_id=session_id,
                persist_session=persist_session,
            )

            turn_params: dict[str, Any] = {
                "threadId": self.thread_id,
                "cwd": str(cwd),
                "input": [{"type": "text", "text": prompt}],
                "approvalPolicy": "never",
            }
            if model:
                turn_params["model"] = model
            if effort:
                turn_params["effort"] = effort
            if schema is not None:
                turn_params["outputSchema"] = schema

            turn_res = self._rpc_call("turn/start", turn_params, timeout_sec=_STARTUP_TIMEOUT_SEC)
            turn_obj = turn_res.get("turn") if isinstance(turn_res.get("turn"), dict) else {}
            self.turn_id = turn_obj.get("id") or turn_res.get("turnId") or self.turn_id

            while self.turn_status is None:
                self._flush_steers()
                self.tracker.flush_if_due()
                msg = self._pop_message(self._poll_interval())
                if msg is not None and "method" in msg:
                    self._handle_server_message(msg)

            if self.turn_status == "completed":
                self._poll_interval()
                return "completed", None, None
            if self.turn_status == "interrupted":
                return "cancelled", self.turn_error or "turn interrupted", None
            return "failed", self.turn_error or f"turn ended with status {self.turn_status}", None
        except _RunStopped as stop:
            self._finishing = True
            if self.turn_sent and self.turn_status is None:
                self._graceful_interrupt()
            return stop.outcome, stop.reason, stop.limit
        finally:
            # A stopped run can still expose a resumable session in its receipt.
            discard_empty = not self._finishing
            self._finishing = True
            self._finalize_thread_hygiene(discard_empty=discard_empty)


def _build_app_server_result(
    *,
    outcome: str,
    reason: str | None,
    timeout_limit: float | None,
    elapsed: float,
    session: _AppServerSession,
    tracker: StreamTracker,
    grant: PermissionGrant,
    ephemeral: bool,
    json_schema: dict[str, Any] | None,
    required_keys: tuple[str, ...] | frozenset[str],
    artifacts_dir: Path | None,
    returncode: int | None,
) -> dict[str, Any]:
    final_sid = session.thread_id or tracker.session_id
    resumable = bool(final_sid) and not ephemeral
    progress = tracker.progress_snapshot()
    common: dict[str, Any] = {
        "transport": "codex_app_server",
        "capabilities": {"streaming": True, "steer": True, "graceful_interrupt": True},
        "elapsed_s": elapsed,
        "returncode": returncode if outcome == "completed" else None,
        "stdout_text": "",
        "stderr_text": "\n".join(session.stderr_tail),
        "session_id": final_sid,
        "resumable": resumable,
        "usage": tracker.usage,
        "progress": progress,
        "denied_actions": tracker.denied_actions,
        "events_file": str(tracker.events_path) if tracker.events_path else None,
        "partial_response_file": str(tracker.partial_response_path) if tracker.partial_response_path else None,
        **asdict(grant),
    }

    if outcome == "completed":
        raw_text = session.final_response_text()
        payload: Any = raw_text
        structured_output = None
        if json_schema is not None:
            try:
                keys = required_keys or json_schema.get("required", ())
                payload = extract_structured_json_for_schema(raw_text, required_keys=keys)
                structured_output = payload
            except Exception as exc:
                return {
                    **common,
                    "ok": False,
                    "cancelled": False,
                    "raw_output": raw_text,
                    "response": "",
                    "payload": None,
                    "structured_output": None,
                    "error_code": "invalid_json_output",
                    "error": f"invalid JSON output: {exc}",
                    "parse_error": str(exc),
                }
        if artifacts_dir is not None:
            with suppress(OSError):
                (artifacts_dir / "partial_response.txt").unlink(missing_ok=True)
            common["partial_response_file"] = None
        return {
            **common,
            "ok": True,
            "cancelled": False,
            "raw_output": raw_text,
            "response": raw_text,
            "payload": payload,
            "structured_output": structured_output,
            "partial_response_preview": None,
            "error_code": None,
            "error": None,
        }

    base_fail: dict[str, Any] = {
        **common,
        "ok": False,
        "cancelled": outcome == "cancelled",
        "raw_output": "",
        "response": "",
        "payload": None,
        "structured_output": None,
        "partial_response_preview": tracker.partial_response_preview(),
    }
    if outcome == "cancelled":
        return {**base_fail, "error_code": "cancelled", "error": reason or "cancelled", "uncertain": False}
    if outcome in ("idle_timeout", "wall_timeout"):
        tkind = "idle" if outcome == "idle_timeout" else "wall"
        return {
            **base_fail,
            "error_code": outcome,
            "timeout_kind": tkind,
            "error": _format_timeout_error(outcome, timeout_limit, elapsed, progress),
            "uncertain": session.turn_sent,
        }
    if outcome == "budget_exceeded":
        return {
            **base_fail,
            "error_code": "budget_exceeded",
            "budget_detected_at": "completion" if session.turn_status == "completed" else "runtime",
            "error": reason or "budget exceeded",
            "uncertain": grant.effective_permission != "readonly",
        }
    err_text = reason or ("\n".join(session.stderr_tail[-5:]) if session.stderr_tail else "codex app-server turn failed")
    return {
        **base_fail,
        "error_code": "harness_status_error",
        "error": err_text[:500],
        "uncertain": outcome == "uncertain" or (grant.effective_permission != "readonly" and session.turn_sent),
    }


def run_codex_app_server(
    *,
    binary: str,
    grant: PermissionGrant,
    prompt: str,
    workdir: Path,
    model: str = "",
    effort: str = "",
    session_id: str = "",
    force_sandbox: bool = False,
    json_schema: dict[str, Any] | None = None,
    required_keys: tuple[str, ...] | frozenset[str] = (),
    started_mono: float | None = None,
    wall_timeout_sec: float | None = None,
    idle_timeout_sec: float | None = None,
    persist_session: bool = True,
    max_tool_calls: int | None = None,
    max_tokens: int | None = None,
    cancel_event: threading.Event | None = None,
    artifacts_dir: Path | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
    disable_dcp_config: bool = False,
    dry_run: bool = False,
    strip_env_prefixes: tuple[str, ...] = (),
    strip_env_keys: frozenset[str] = frozenset(),
    strip_env_values: frozenset[str] = frozenset(),
    env_allowlist: Any = None,
) -> dict[str, Any]:
    """Execute one Codex turn via native `codex app-server --listen stdio://`."""
    resolved_bin = binary or resolve_codex_binary() or "codex"
    argv = [resolved_bin, "app-server", "--listen", "stdio://"]
    if env_allowlist is None and (disable_dcp_config or not (strip_env_keys or strip_env_prefixes or strip_env_values)):
        env_allowlist = RUNTIME_ENV
    base_env = _env_for_executable(resolved_bin)
    run_env = _build_sanitized_env(
        base_env,
        env_allowlist=env_allowlist,
        strip_env_prefixes=strip_env_prefixes,
        strip_env_keys=strip_env_keys,
        strip_env_values=strip_env_values,
    )
    if disable_dcp_config:
        run_env["DCP_CONFIG"] = os.devnull
    run_env = _merge_extra_env(run_env, extra_env)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "transport": "codex_app_server",
            "capabilities": {"streaming": True, "steer": True, "graceful_interrupt": True},
            "argv": argv,
            "cwd": str(workdir),
            "env_keys": sorted(run_env.keys()),
            "stdin_present": True,
            "elapsed_s": 0.0,
            "error": None,
            **asdict(grant),
        }

    def _wrapped_progress(update: dict[str, Any]) -> None:
        if on_progress is not None:
            on_progress({
                "transport": "codex_app_server",
                "capabilities": {"streaming": True, "steer": True, "graceful_interrupt": True},
                **update,
            })

    started = started_mono if started_mono is not None else time.monotonic()
    tracker = StreamTracker(
        "codex",
        artifacts_dir=artifacts_dir,
        on_progress=_wrapped_progress if on_progress is not None else None,
        max_tool_calls=max_tool_calls,
        max_tokens=max_tokens,
    )
    ephemeral = not persist_session and not session_id
    proc = subprocess.Popen(
        argv,
        cwd=str(workdir),
        env=run_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    session = _AppServerSession(
        proc,
        permission=grant.effective_permission,
        force_sandbox=force_sandbox,
        tracker=tracker,
        started_mono=started,
        wall_timeout_sec=wall_timeout_sec,
        idle_timeout_sec=idle_timeout_sec,
        cancel_event=cancel_event,
        artifacts_dir=artifacts_dir,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        os.set_blocking(proc.stderr.fileno(), False)
        outcome, reason, timeout_limit = session.execute(
            cwd=workdir,
            prompt=prompt,
            model=model,
            effort=effort,
            session_id=session_id,
            persist_session=persist_session,
            schema=json_schema,
        )
    except ProtocolStartupError:
        terminate_process_group(proc, grace_sec=0.3)
        tracker.close()
        raise
    except (OSError, EOFError, ValueError, TimeoutError) as exc:
        if not session.turn_sent:
            terminate_process_group(proc, grace_sec=0.3)
            tracker.close()
            raise ProtocolStartupError(str(exc)) from exc
        outcome, reason, timeout_limit = "uncertain", str(exc)[:300], None
    finally:
        with suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            proc.wait(timeout=0.5)
        except Exception:
            terminate_process_group(proc, grace_sec=0.5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        tracker.close()

    return _build_app_server_result(
        outcome=outcome,
        reason=reason,
        timeout_limit=timeout_limit,
        elapsed=round(time.monotonic() - started, 2),
        session=session,
        tracker=tracker,
        grant=grant,
        ephemeral=ephemeral,
        json_schema=json_schema,
        required_keys=required_keys,
        artifacts_dir=artifacts_dir,
        returncode=proc.returncode,
    )
