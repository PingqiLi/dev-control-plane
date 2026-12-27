"""Zero-dependency stdlib pytest / pytest-xdist live event capture plugin.

Loaded inside target verification processes (local sandbox or Docker container) via
a read-only plugin mount on ``PYTHONPATH`` and ``PYTEST_ADDOPTS="-p _dcp_pytest_events"``.

Design invariants:
- Pure Python standard library only (never imports ``dcp.*`` so arbitrary target
  environments without DCP installed can load it directly).
- Writes per-worker append-only NDJSON files to ``DCP_TEST_EVENTS_DIR`` so concurrent
  xdist workers have zero lock contention and never interleave JSON lines.
- Calls ``flush()`` on every event and ``flush() + os.fsync()`` on failures, collection
  errors, xdist worker crashes, and session finish so evidence survives ``SIGKILL``,
  timeout, OOM kill, and container removal.
- Wraps every hook in ``try/except`` so plugin issues can never alter test execution or
  CI pass/fail verdicts.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

ENV_EVENTS_DIR = "DCP_TEST_EVENTS_DIR"
ENV_DISABLE = "DCP_TEST_EVENTS_DISABLE"
PLUGIN_MODULE_NAME = "_dcp_pytest_events"

_SCHEMA_VERSION = 1
_COLLECTION_BATCH_SIZE = 2000
_MAX_MESSAGE_CHARS = 512
_MAX_TRACEBACK_CHARS = 4096
_MAX_OUTPUT_CHARS = 1024

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)\S+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(\bBearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@\s]+:)([^@\s]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|"
            r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|"
            r"AIza[0-9A-Za-z_\-]{20,}|ct-[0-9a-f]{12,}|"
            r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})\b"
        ),
        "[REDACTED]",
    ),
)

_KV_SECRET_RE = re.compile(
    r"((?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|password|passwd|pwd|private[_-]?key|signing[_-]?secret|"
    r"bearer[_-]?token|token)\s*[:=]\s*['\"]?)([^\s'\",;}\]]{4,})(['\"]?)",
    re.IGNORECASE,
)
_SAFE_KV_LITERALS = frozenset({"none", "null", "true", "false", "[redacted]"})


def _redact(text: str) -> str:
    if not text:
        return ""
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)

    def _kv_sub(match: re.Match[str]) -> str:
        val = match.group(2)
        if val.lower() in _SAFE_KV_LITERALS or val.startswith("[REDACTED"):
            return match.group(0)
        return f"{match.group(1)}[REDACTED]{match.group(3)}"

    return _KV_SECRET_RE.sub(_kv_sub, out)


def _bound(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    head = max(64, int(max_chars * 0.65))
    tail = max(32, max_chars - head - 40)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}", True


def _sanitize_worker_filename(worker: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", worker or "main").strip("._")
    return cleaned or "main"


def _extract_worker_from_report(report: Any, fallback: str) -> str:
    node = getattr(report, "node", None)
    if node is not None:
        gw = getattr(node, "gateway", None)
        gw_id = getattr(gw, "id", None)
        if gw_id:
            return str(gw_id)
    return fallback


def _extract_exc_and_message(report: Any) -> tuple[str, str, str]:
    longrepr_text = ""
    try:
        longrepr_text = str(getattr(report, "longreprtext", "") or "")
    except Exception:
        longrepr_text = ""
    if not longrepr_text:
        raw_lr = getattr(report, "longrepr", None)
        if raw_lr is not None:
            try:
                longrepr_text = str(raw_lr)
            except Exception:
                longrepr_text = ""

    exc_type = ""
    message = ""
    raw_lr = getattr(report, "longrepr", None)
    reprcrash = getattr(raw_lr, "reprcrash", None)
    if reprcrash is not None:
        crash_msg = str(getattr(reprcrash, "message", "") or "").strip()
        if crash_msg:
            message = crash_msg
            if ":" in crash_msg:
                head = crash_msg.split(":", 1)[0].strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", head):
                    exc_type = head

    if not message and longrepr_text:
        lines = [ln.strip() for ln in longrepr_text.splitlines() if ln.strip()]
        e_lines = [ln[2:].strip() for ln in lines if ln.startswith("E ")]
        if e_lines:
            message = e_lines[-1]
        elif lines:
            message = lines[-1]

    if not exc_type and message:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit))\b", message)
        if m:
            exc_type = m.group(1)
        elif "assert " in message.lower() or "assertionerror" in longrepr_text.lower():
            exc_type = "AssertionError"

    return exc_type or "TestFailure", message, longrepr_text


def _extract_captured_outputs(report: Any) -> tuple[str, str, bool]:
    out_parts: list[str] = []
    err_parts: list[str] = []
    sections = getattr(report, "sections", None) or ()
    for heading, content in sections:
        h = str(heading or "").lower()
        c = str(content or "")
        if not c:
            continue
        if "stdout" in h:
            out_parts.append(c)
        elif "stderr" in h:
            err_parts.append(c)
    raw_out = "\n".join(out_parts)
    raw_err = "\n".join(err_parts)
    red_out, t_out = _bound(_redact(raw_out), _MAX_OUTPUT_CHARS) if raw_out else ("", False)
    red_err, t_err = _bound(_redact(raw_err), _MAX_OUTPUT_CHARS) if raw_err else ("", False)
    return red_out, red_err, (t_out or t_err)


def _strip_plugin_from_addopts(raw: str) -> str:
    if not raw:
        return ""
    tokens = raw.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-p" and i + 1 < len(tokens) and tokens[i + 1] == PLUGIN_MODULE_NAME:
            i += 2
            continue
        if tok == f"-p{PLUGIN_MODULE_NAME}" or tok == f"--plugins={PLUGIN_MODULE_NAME}":
            i += 1
            continue
        out.append(tok)
        i += 1
    return " ".join(out)


class _EventStreamPlugin:
    def __init__(self, *, events_dir: str, worker: str, xdist_mode: str) -> None:
        self.events_dir = events_dir
        self.worker = worker
        self.xdist_mode = xdist_mode  # "none" | "worker" | "controller"
        self.pid = os.getpid()
        self.attempts: dict[str, int] = {}
        self.collection_recorded = False
        safe_worker = _sanitize_worker_filename(worker)
        os.makedirs(events_dir, exist_ok=True)
        path = os.path.join(events_dir, f"events-{safe_worker}-{self.pid}.ndjson")
        self._fp = open(path, "a", encoding="utf-8", buffering=1)
        self._closed = False
        self.emit(
            {
                "event": "session_start",
                "xdist_mode": xdist_mode,
            },
            fsync=False,
        )

    def emit(self, payload: dict[str, Any], *, fsync: bool = False) -> None:
        if self._closed:
            return
        try:
            record = {
                "schema": _SCHEMA_VERSION,
                "worker": self.worker,
                "pid": self.pid,
                "ts": round(time.time(), 6),
                **payload,
            }
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            self._fp.write(line)
            self._fp.flush()
            if fsync:
                os.fsync(self._fp.fileno())
        except Exception:
            pass

    def emit_collection(self, nodeids: list[str], *, fsync: bool = False) -> None:
        if self.collection_recorded:
            return
        self.collection_recorded = True
        total = len(nodeids)
        if total == 0:
            self.emit({"event": "collection_batch", "total": 0, "offset": 0, "nodeids": []}, fsync=fsync)
            return
        for offset in range(0, total, _COLLECTION_BATCH_SIZE):
            chunk = nodeids[offset : offset + _COLLECTION_BATCH_SIZE]
            self.emit(
                {
                    "event": "collection_batch",
                    "total": total,
                    "offset": offset,
                    "nodeids": chunk,
                },
                fsync=fsync and (offset + _COLLECTION_BATCH_SIZE >= total),
            )

    def emit_failure_report(
        self,
        report: Any,
        *,
        event_name: str,
        phase: str,
        nodeid: str,
        source: str,
        exc_type_override: str | None = None,
    ) -> None:
        worker = _extract_worker_from_report(report, self.worker)
        attempt = self.attempts.get(nodeid, 1)
        exc_type, raw_msg, raw_tb = _extract_exc_and_message(report)
        if exc_type_override:
            exc_type = exc_type_override
        red_msg, msg_trunc = _bound(_redact(raw_msg), _MAX_MESSAGE_CHARS)
        red_tb, tb_trunc = _bound(_redact(raw_tb), _MAX_TRACEBACK_CHARS)
        cap_out, cap_err, out_trunc = _extract_captured_outputs(report)
        payload: dict[str, Any] = {
            "event": event_name,
            "nodeid": nodeid,
            "phase": phase,
            "outcome": "failed",
            "worker": worker,
            "attempt": attempt,
            "source": source,
            "duration": round(float(getattr(report, "duration", 0.0) or 0.0), 6),
            "exc_type": exc_type,
            "message": red_msg,
            "traceback": red_tb,
            "traceback_truncated": bool(tb_trunc or msg_trunc),
            "output_truncated": bool(out_trunc),
        }
        if cap_out:
            payload["captured_stdout"] = cap_out
        if cap_err:
            payload["captured_stderr"] = cap_err
        self.emit(payload, fsync=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fp.flush()
            os.fsync(self._fp.fileno())
        except Exception:
            pass
        try:
            self._fp.close()
        except Exception:
            pass

    def pytest_collectreport(self, report: Any) -> None:
        try:
            if not getattr(report, "failed", False):
                return
            nodeid = str(getattr(report, "nodeid", "") or "<collection>")
            source = "controller" if self.xdist_mode == "controller" else "worker"
            self.emit_failure_report(
                report,
                event_name="collect_error",
                phase="collect",
                nodeid=nodeid,
                source=source,
            )
        except Exception:
            pass

    def pytest_collection_finish(self, session: Any) -> None:
        try:
            if self.xdist_mode != "none":
                return
            items = getattr(session, "items", None) or ()
            self.emit_collection([str(item.nodeid) for item in items], fsync=True)
        except Exception:
            pass

    def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
        try:
            if self.xdist_mode == "controller":
                return
            nid = str(nodeid)
            attempt = self.attempts.get(nid, 0) + 1
            self.attempts[nid] = attempt
            self.emit({"event": "test_start", "nodeid": nid, "attempt": attempt}, fsync=False)
        except Exception:
            pass

    def pytest_runtest_logreport(self, report: Any) -> None:
        try:
            nid = str(getattr(report, "nodeid", "") or "")
            phase = str(getattr(report, "when", "call") or "call")
            if getattr(report, "failed", False):
                source = "controller" if self.xdist_mode == "controller" else "worker"
                self.emit_failure_report(
                    report,
                    event_name="test_report",
                    phase=phase,
                    nodeid=nid,
                    source=source,
                )
                return
            # Avoid duplicate passing/skipped traffic on xdist controller; workers record locally.
            if self.xdist_mode == "controller":
                return
            attempt = self.attempts.get(nid, 1)
            if getattr(report, "skipped", False):
                outcome = "xfail" if getattr(report, "wasxfail", None) else "skipped"
                self.emit(
                    {
                        "event": "test_report",
                        "nodeid": nid,
                        "phase": phase,
                        "outcome": outcome,
                        "attempt": attempt,
                        "duration": round(float(getattr(report, "duration", 0.0) or 0.0), 6),
                    },
                    fsync=False,
                )
            elif getattr(report, "passed", False):
                self.emit(
                    {
                        "event": "test_report",
                        "nodeid": nid,
                        "phase": phase,
                        "outcome": "passed",
                        "attempt": attempt,
                        "duration": round(float(getattr(report, "duration", 0.0) or 0.0), 6),
                    },
                    fsync=False,
                )
        except Exception:
            pass

    def pytest_runtest_logfinish(self, nodeid: str, location: Any) -> None:
        try:
            if self.xdist_mode == "controller":
                return
            nid = str(nodeid)
            attempt = self.attempts.get(nid, 1)
            self.emit({"event": "test_finish", "nodeid": nid, "attempt": attempt}, fsync=False)
        except Exception:
            pass

    def pytest_internalerror(self, excrepr: Any, excinfo: Any) -> None:
        # A worker can stop during collection without ever emitting a test report.
        # Capture the exception before the controller reports a secondary error.
        try:
            reason = f"{excinfo.typename}: {excinfo.value}"
            message, _ = _bound(_redact(reason), _MAX_MESSAGE_CHARS)
            self.emit({"event": "internal_error", "message": message}, fsync=True)
        except Exception:
            pass

    def pytest_sessionfinish(self, session: Any, exitstatus: Any) -> None:
        try:
            code = int(exitstatus) if isinstance(exitstatus, int) else int(getattr(exitstatus, "value", 0))
        except Exception:
            code = 0
        self.emit({"event": "session_finish", "exitstatus": code}, fsync=True)
        self.close()


class _XdistControllerHooks:
    """Registered only on xdist controllers when pytest-xdist is installed."""

    def __init__(self, core: _EventStreamPlugin) -> None:
        self._core = core

    def pytest_xdist_node_collection_finished(self, node: Any, ids: Any) -> None:
        try:
            self._core.emit_collection([str(i) for i in (ids or ())], fsync=True)
        except Exception:
            pass

    def pytest_handlecrashitem(self, crashitem: str, report: Any, sched: Any) -> None:
        try:
            self._core.emit_failure_report(
                report,
                event_name="worker_crash",
                phase="crash",
                nodeid=str(crashitem),
                source="controller",
                exc_type_override="WorkerCrash",
            )
        except Exception:
            pass
        return None

    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        try:
            if error is None:
                return
            gw = getattr(node, "gateway", None)
            worker = str(getattr(gw, "id", "unknown"))
            msg, _ = _bound(_redact(str(error)), _MAX_MESSAGE_CHARS)
            self._core.emit(
                {
                    "event": "worker_down",
                    "worker": worker,
                    "message": msg,
                },
                fsync=True,
            )
        except Exception:
            pass


def _detect_xdist_mode(config: Any) -> tuple[str, str]:
    workerinput = getattr(config, "workerinput", None)
    if isinstance(workerinput, dict):
        wid = str(workerinput.get("workerid") or f"worker-{os.getpid()}")
        return "worker", wid
    try:
        numproc = getattr(getattr(config, "option", None), "numprocesses", None)
        if numproc not in (None, 0, "0") or config.pluginmanager.hasplugin("dsession"):
            return "controller", "controller"
    except Exception:
        pass
    return "none", "main"


def pytest_configure(config: Any) -> None:
    try:
        if os.environ.get(ENV_DISABLE, "").strip().lower() in ("1", "true", "yes"):
            return
        events_dir = os.environ.get(ENV_EVENTS_DIR, "").strip()
        if not events_dir:
            return
        xdist_mode, worker = _detect_xdist_mode(config)
        # Prevent nested pytest subprocesses spawned inside user tests from polluting this run,
        # while keeping env intact on xdist controllers so their workers inherit capture config.
        if xdist_mode != "controller":
            os.environ.pop(ENV_EVENTS_DIR, None)
            if "PYTEST_ADDOPTS" in os.environ:
                cleaned = _strip_plugin_from_addopts(os.environ.get("PYTEST_ADDOPTS", ""))
                if cleaned:
                    os.environ["PYTEST_ADDOPTS"] = cleaned
                else:
                    os.environ.pop("PYTEST_ADDOPTS", None)

        plugin = _EventStreamPlugin(events_dir=events_dir, worker=worker, xdist_mode=xdist_mode)
        config.pluginmanager.register(plugin, name="_dcp_pytest_event_stream")
        if xdist_mode == "controller":
            try:
                config.pluginmanager.register(_XdistControllerHooks(plugin), name="_dcp_pytest_xdist_hooks")
            except Exception:
                pass
    except Exception:
        pass
