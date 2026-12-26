"""Bounded streaming subprocess runner with PGID lifecycle and liveness/budget enforcement."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import signal
import subprocess
import threading
import time
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .stream_monitor import StreamTracker

_MAX_MEM_STDOUT_BYTES = 8 * 1024 * 1024
_MAX_MEM_STDERR_BYTES = 64 * 1024
DEFAULT_TERMINATE_GRACE_SEC = 5.0


@dataclass
class StreamRunResult:
    stdout_text: str
    stderr_text: str
    returncode: int | None
    outcome: str  # "exited" | "cancelled" | "idle_timeout" | "wall_timeout" | "budget_exceeded"
    timeout_limit_sec: float | None = None
    budget_reason: str | None = None
    elapsed_s: float = 0.0
    session_id: str | None = None
    usage: dict[str, Any] | None = None
    progress: dict[str, Any] = field(default_factory=dict)
    partial_response: str = ""
    partial_response_preview: str | None = None
    events_file: str | None = None
    partial_response_file: str | None = None


def signal_process_group(popen: subprocess.Popen[Any], sig: int) -> None:
    pid = getattr(popen, "pid", None)
    if isinstance(pid, int) and pid > 1:
        try:
            os.killpg(pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if sig == signal.SIGKILL:
            popen.kill()
        else:
            popen.terminate()
    except Exception:
        pass


def terminate_process_group(popen: subprocess.Popen[Any], *, grace_sec: float) -> None:
    signal_process_group(popen, signal.SIGTERM)
    pid = getattr(popen, "pid", None)
    deadline = time.monotonic() + max(0.05, grace_sec)
    if isinstance(pid, int) and pid > 1:
        while time.monotonic() < deadline:
            try:
                popen.poll()
            except Exception:
                pass
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError, OSError):
                break
            time.sleep(0.02)
        else:
            signal_process_group(popen, signal.SIGKILL)
        try:
            popen.wait(timeout=1.5)
        except Exception:
            pass
    else:
        try:
            popen.wait(timeout=max(0.05, grace_sec))
        except Exception:
            signal_process_group(popen, signal.SIGKILL)
            try:
                popen.wait(timeout=1.5)
            except Exception:
                pass


def _run_mock_popen(
    popen: Any,
    *,
    stdin_text: str | None,
    wall_timeout_sec: float | None,
    mock_grace_sec: float,
    tracker: StreamTracker,
    started: float,
) -> StreamRunResult:
    """Compatibility path for unit tests that monkeypatch subprocess.Popen with a Mock."""
    try:
        out_raw, err_raw = popen.communicate(input=stdin_text, timeout=wall_timeout_sec)
        stdout_text = out_raw if isinstance(out_raw, str) else ""
        stderr_text = err_raw if isinstance(err_raw, str) else ""
        for line in stdout_text.splitlines():
            tracker.ingest_stdout_line(line)
        for line in stderr_text.splitlines():
            tracker.ingest_stderr_line(line)
        rc = getattr(popen, "returncode", 0)
        reason = tracker.budget_exceeded_reason()
        return StreamRunResult(
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            returncode=rc if isinstance(rc, int) else 0,
            outcome="budget_exceeded" if reason else "exited",
            budget_reason=reason,
            elapsed_s=round(time.monotonic() - started, 2),
            session_id=tracker.session_id,
            usage=tracker.usage,
            progress=tracker.progress_snapshot(),
            partial_response=tracker.partial_response_text(),
            partial_response_preview=tracker.partial_response_preview(),
            events_file=str(tracker.events_path) if tracker.events_path else None,
            partial_response_file=str(tracker.partial_response_path) if tracker.partial_response_path else None,
        )
    except subprocess.TimeoutExpired:
        try:
            popen.terminate()
        except Exception:
            pass
        try:
            out_raw, err_raw = popen.communicate(input=None, timeout=mock_grace_sec)
            stdout_text = out_raw if isinstance(out_raw, str) else ""
            stderr_text = err_raw if isinstance(err_raw, str) else ""
            for line in stdout_text.splitlines():
                tracker.ingest_stdout_line(line)
            for line in stderr_text.splitlines():
                tracker.ingest_stderr_line(line)
        except Exception:
            stdout_text, stderr_text = "", ""
        return StreamRunResult(
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            returncode=None,
            outcome="wall_timeout",
            timeout_limit_sec=wall_timeout_sec,
            elapsed_s=round(time.monotonic() - started, 2),
            session_id=tracker.session_id,
            usage=tracker.usage,
            progress=tracker.progress_snapshot(),
            partial_response=tracker.partial_response_text(),
            partial_response_preview=tracker.partial_response_preview(),
            events_file=str(tracker.events_path) if tracker.events_path else None,
            partial_response_file=str(tracker.partial_response_path) if tracker.partial_response_path else None,
        )
    finally:
        tracker.close()


def run_streaming_popen(
    cmd: list[str],
    *,
    run_cwd: str,
    run_env: dict[str, str] | None,
    stdin_text: str | None,
    wall_timeout_sec: float | None,
    idle_timeout_sec: float | None,
    supports_streaming: bool,
    tracker: StreamTracker,
    cancel_event: threading.Event | None = None,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    mock_grace_sec: float = 30.0,
    popen_factory: Any = subprocess.Popen,
    started_mono: float | None = None,
) -> StreamRunResult:
    """Execute a subprocess with real-time pipe draining, liveness timeout and lossless interruption."""
    started = started_mono if started_mono is not None else time.monotonic()
    wall_deadline = started + wall_timeout_sec if wall_timeout_sec else None
    cancelled = cancel_event is not None and cancel_event.is_set()
    if cancelled or (wall_deadline is not None and time.monotonic() >= wall_deadline):
        tracker.close()
        return StreamRunResult(
            stdout_text="",
            stderr_text="",
            returncode=None,
            outcome="cancelled" if cancelled else "wall_timeout",
            timeout_limit_sec=None if cancelled else wall_timeout_sec,
            elapsed_s=round(time.monotonic() - started, 2),
            session_id=tracker.session_id,
            usage=tracker.usage,
            progress=tracker.progress_snapshot(),
            events_file=str(tracker.events_path) if tracker.events_path else None,
            partial_response_file=str(tracker.partial_response_path) if tracker.partial_response_path else None,
        )

    popen_kwargs: dict[str, Any] = {
        "cwd": run_cwd,
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
        "bufsize": 1,
        "start_new_session": True,
    }
    if run_env is not None:
        popen_kwargs["env"] = run_env
    popen = popen_factory(cmd, **popen_kwargs)

    if not isinstance(getattr(popen, "pid", None), int):
        return _run_mock_popen(
            popen,
            stdin_text=stdin_text,
            wall_timeout_sec=wall_timeout_sec,
            mock_grace_sec=mock_grace_sec,
            tracker=tracker,
            started=started,
        )

    stdout_parts: list[str] = []
    stdout_mem_bytes = 0
    stderr_parts: list[str] = []
    stderr_mem_bytes = 0
    buf_lock = threading.Lock()

    def _feed_stdin() -> None:
        assert popen.stdin is not None
        try:
            popen.stdin.write(stdin_text or "")
            popen.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                popen.stdin.close()
            except OSError:
                pass

    def _drain_stdout() -> None:
        nonlocal stdout_mem_bytes
        assert popen.stdout is not None
        try:
            for line in popen.stdout:
                tracker.ingest_stdout_line(line)
                encoded_len = len(line.encode("utf-8", errors="replace"))
                with buf_lock:
                    if stdout_mem_bytes + encoded_len <= _MAX_MEM_STDOUT_BYTES:
                        stdout_parts.append(line)
                        stdout_mem_bytes += encoded_len
        except (OSError, ValueError):
            pass

    def _drain_stderr() -> None:
        nonlocal stderr_mem_bytes
        assert popen.stderr is not None
        try:
            for line in popen.stderr:
                tracker.ingest_stderr_line(line)
                encoded_len = len(line.encode("utf-8", errors="replace"))
                with buf_lock:
                    stderr_parts.append(line)
                    stderr_mem_bytes += encoded_len
                    while stderr_mem_bytes > _MAX_MEM_STDERR_BYTES and len(stderr_parts) > 1:
                        dropped = stderr_parts.pop(0)
                        stderr_mem_bytes -= len(dropped.encode("utf-8", errors="replace"))
        except (OSError, ValueError):
            pass

    stdin_thread = threading.Thread(target=_feed_stdin, daemon=True) if stdin_text is not None else None
    out_thread = threading.Thread(target=_drain_stdout, daemon=True)
    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    if stdin_thread is not None:
        stdin_thread.start()
    out_thread.start()
    err_thread.start()

    effective_idle = (
        idle_timeout_sec
        if (supports_streaming and idle_timeout_sec is not None and idle_timeout_sec > 0)
        else None
    )

    outcome = "exited"
    timeout_limit: float | None = None
    budget_reason: str | None = None
    returncode: int | None = None

    try:
        while True:
            rc = popen.poll()
            if rc is not None:
                returncode = rc
                break
            if cancel_event is not None and cancel_event.is_set():
                outcome = "cancelled"
                terminate_process_group(popen, grace_sec=min(grace_sec, 1.0))
                break
            reason = tracker.budget_exceeded_reason()
            if reason is not None:
                outcome = "budget_exceeded"
                budget_reason = reason
                terminate_process_group(popen, grace_sec=grace_sec)
                break
            now = time.monotonic()
            if wall_deadline is not None and now >= wall_deadline:
                outcome = "wall_timeout"
                timeout_limit = wall_timeout_sec
                terminate_process_group(popen, grace_sec=grace_sec)
                break
            if effective_idle is not None and (now - tracker.last_activity_mono) >= effective_idle:
                outcome = "idle_timeout"
                timeout_limit = effective_idle
                terminate_process_group(popen, grace_sec=grace_sec)
                break
            tracker.flush_if_due()
            time.sleep(0.05)

        out_thread.join(timeout=2.0)
        err_thread.join(timeout=2.0)
        if stdin_thread is not None:
            stdin_thread.join(timeout=0.5)
    finally:
        for stream in (popen.stdin, popen.stdout, popen.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        tracker.close()

    # Final usage often arrives in the last line, after poll() has observed process exit.
    if outcome == "exited" and (reason := tracker.budget_exceeded_reason()):
        outcome, budget_reason = "budget_exceeded", reason

    with buf_lock:
        stdout_text = "".join(stdout_parts)
        stderr_text = "".join(stderr_parts)

    return StreamRunResult(
        stdout_text=stdout_text,
        stderr_text=stderr_text,
        returncode=returncode,
        outcome=outcome,
        timeout_limit_sec=timeout_limit,
        budget_reason=budget_reason,
        elapsed_s=round(time.monotonic() - started, 2),
        session_id=tracker.session_id,
        usage=tracker.usage,
        progress=tracker.progress_snapshot(),
        partial_response=tracker.partial_response_text(),
        partial_response_preview=tracker.partial_response_preview(),
        events_file=str(tracker.events_path) if tracker.events_path else None,
        partial_response_file=str(tracker.partial_response_path) if tracker.partial_response_path else None,
    )
