"""Host-side ingestion, redaction, fingerprinting, and classification of pytest event streams.

Parses per-worker append-only NDJSON event files produced by ``pytest_event_plugin.py``
after step exit, timeout kill, OOM kill, or container removal. Strictly distinguishes
confirmed failures (``failed``), in-flight interrupted tests (``interrupted``), unstarted
collected tests (``not_run``), and missing/unparseable event streams (``unknown``).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

MAX_MESSAGE_CHARS = 512
MAX_TRACEBACK_CHARS = 4096
MAX_OUTPUT_CHARS = 1024
MAX_SUMMARY_FAILURES = 200
MAX_SUMMARY_INTERRUPTED = 100
MAX_SUMMARY_NOT_RUN_SAMPLE = 25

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

_NORM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"0x[0-9a-fA-F]+"), "0xADDR"),
    (
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
        "<UUID>",
    ),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TS>"),
    (re.compile(r"/(?:tmp|var/folders|dcp-pytest-tmp|dcp-tmp)/[^\s'\",:)]+"), "<TMP>"),
    (re.compile(r"\bpid\s*[=:]\s*\d+\b", re.IGNORECASE), "pid=<PID>"),
    (re.compile(r"([A-Za-z0-9_.-]+\.py):\d+"), r"\1:<LINE>"),
    (re.compile(r"\s+"), " "),
)


def redact_sensitive_text(text: str) -> str:
    """Scrub credentials, tokens, DSN passwords, and private keys from text."""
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


def bound_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Bound text to ``max_chars`` preserving head and tail excerpts."""
    if len(text) <= max_chars:
        return text, False
    head = max(64, int(max_chars * 0.65))
    tail = max(32, max_chars - head - 40)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}", True


def compute_error_fingerprint(phase: str, exc_type: str, message: str) -> str:
    """Compute a deterministic fingerprint normalizing volatile runtime tokens."""
    norm_phase = (phase or "call").strip().lower()
    norm_exc = (exc_type or "TestFailure").strip()
    lines = [ln.strip() for ln in redact_sensitive_text(message or "").splitlines() if ln.strip()]
    base_msg = " | ".join(lines[:2])
    for pat, repl in _NORM_PATTERNS:
        base_msg = pat.sub(repl, base_msg)
    base_msg = base_msg.strip()[:240]
    digest = hashlib.sha256(f"{norm_phase}|{norm_exc}|{base_msg}".encode("utf-8")).hexdigest()[:16]
    return f"ef-{digest}"


def _build_unknown_payload(
    *,
    step_name: str,
    reason: str,
    exit_code: int,
    timed_out: bool,
    cancelled: bool,
    oom_killed: bool | None,
    malformed_lines: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    summary: dict[str, Any] = {
        "schema": 1,
        "capture_status": "unknown",
        "unknown_reason": reason,
        "collected": 0,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "xfail": 0,
        "interrupted": 0,
        "not_run": 0,
        "worker_crashes": 0,
        "collect_errors": 0,
        "malformed_lines": malformed_lines,
        "failed_nodeids": [],
        "failures": [],
        "interrupted_tests": [],
        "not_run_sample": [],
    }
    cas_payload: dict[str, Any] = {
        **summary,
        "step_name": step_name,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "oom_killed": oom_killed,
        "collected_nodeids": [],
        "passed_nodeids": [],
        "skipped_nodeids": [],
        "xfail_nodeids": [],
        "not_run_nodeids": [],
        "worker_downs": [],
    }
    return summary, cas_payload


def _normalize_failure_event(raw: dict[str, Any]) -> dict[str, Any]:
    event_kind = str(raw.get("event") or "test_report")
    nodeid = str(raw.get("nodeid") or "<unknown>")
    phase = str(raw.get("phase") or ("collect" if event_kind == "collect_error" else "call"))
    worker = str(raw.get("worker") or "main")
    attempt = max(1, int(raw.get("attempt") or 1))
    exc_type = str(raw.get("exc_type") or ("WorkerCrash" if event_kind == "worker_crash" else "TestFailure"))
    raw_msg = redact_sensitive_text(str(raw.get("message") or ""))
    msg, msg_trunc = bound_text(raw_msg, MAX_MESSAGE_CHARS)
    raw_tb = redact_sensitive_text(str(raw.get("traceback") or ""))
    tb, tb_trunc = bound_text(raw_tb, MAX_TRACEBACK_CHARS)
    cap_out, out_trunc1 = bound_text(redact_sensitive_text(str(raw.get("captured_stdout") or "")), MAX_OUTPUT_CHARS)
    cap_err, out_trunc2 = bound_text(redact_sensitive_text(str(raw.get("captured_stderr") or "")), MAX_OUTPUT_CHARS)
    failure_kind = (
        "worker_crash"
        if event_kind == "worker_crash"
        else ("collect_error" if event_kind == "collect_error" else "test_failure")
    )
    entry: dict[str, Any] = {
        "nodeid": nodeid,
        "phase": phase,
        "status": "failed",
        "failure_kind": failure_kind,
        "worker": worker,
        "attempt": attempt,
        "ts": float(raw.get("ts") or 0.0),
        "duration_seconds": round(float(raw.get("duration") or 0.0), 4),
        "exc_type": exc_type,
        "message": msg,
        "traceback_excerpt": tb,
        "traceback_truncated": bool(raw.get("traceback_truncated")) or msg_trunc or tb_trunc,
        "output_truncated": bool(raw.get("output_truncated")) or out_trunc1 or out_trunc2,
        "error_fingerprint": compute_error_fingerprint(phase, exc_type, msg or tb),
    }
    if cap_out:
        entry["captured_stdout"] = cap_out
    if cap_err:
        entry["captured_stderr"] = cap_err
    return entry


def _file_durations(durations: dict[tuple[str, str, str, int], float]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for (nid, _, _, _), seconds in durations.items():
        path = nid.split("::", 1)[0]
        if path and not path.startswith("<unknown"):
            totals[path] = totals.get(path, 0.0) + seconds
    return {path: round(sec, 2) for path, sec in sorted(totals.items()) if sec > 0}


def _internal_error(previous, event):
    """Prefer the worker's primary exception over controller teardown noise."""
    worker = str(event.get("worker") or "main")
    if previous and (previous["worker"] != "controller" or worker == "controller"):
        return previous
    return {
        "worker": redact_sensitive_text(worker)[:80],
        "message": bound_text(redact_sensitive_text(str(event.get("message") or "")), MAX_MESSAGE_CHARS)[0],
    }


def parse_pytest_events_dir(
    events_dir: Path,
    *,
    step_name: str,
    exit_code: int,
    timed_out: bool = False,
    cancelled: bool = False,
    oom_killed: bool | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Parse per-worker NDJSON files into ``(test_summary, cas_payload)``.

    Returns ``(None, None)`` only when the step passed cleanly and wrote zero events
    (e.g., a shell step mentioning pytest without invoking it). When a pytest step failed
    or was terminated without emitting parseable events, returns an explicit ``unknown``
    summary so missing evidence is never silently dropped.
    """
    step_aborted = timed_out or cancelled or (oom_killed is True)
    step_failed = (exit_code != 0) or step_aborted

    files = sorted(events_dir.glob("events-*.ndjson")) if events_dir.is_dir() else []
    events: list[dict[str, Any]] = []
    malformed_lines = 0
    for fpath in files:
        try:
            raw_bytes = fpath.read_bytes()
        except OSError:
            continue
        for raw_line in raw_bytes.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line.decode("utf-8", errors="replace"))
            except Exception:
                malformed_lines += 1
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("event"), str):
                events.append(parsed)
            else:
                malformed_lines += 1

    if not events:
        if not step_failed:
            return None, None
        reason = "corrupt_event_stream" if malformed_lines > 0 else "no_events_captured"
        return _build_unknown_payload(
            step_name=step_name,
            reason=reason,
            exit_code=exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
            oom_killed=oom_killed,
            malformed_lines=malformed_lines,
        )

    collected_order: list[str] = []
    collected_seen: set[str] = set()
    started_attempts: dict[tuple[str, int], dict[str, Any]] = {}
    finished_attempts: set[tuple[str, int]] = set()
    passed_nodeids: set[str] = set()
    skipped_nodeids: set[str] = set()
    xfail_nodeids: set[str] = set()
    crashed_nodeids: set[str] = set()
    failed_attempts: set[tuple[str, int]] = set()
    durations: dict[tuple[str, str, str, int], float] = {}
    # Dedupe failures across worker + controller mirror writes by (nodeid, phase, worker, error_fingerprint)
    # while preserving distinct retry attempts when attempt differs on the worker side.
    failures_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    controller_dedup_seen: dict[tuple[str, str, str, str], tuple[str, str, str, int]] = {}
    worker_downs: list[dict[str, Any]] = []
    internal_error = None
    saw_session_finish = False
    xdist_controller_seen = False

    events.sort(key=lambda e: (float(e.get("ts") or 0.0), 0 if e.get("source") != "controller" else 1))

    for ev in events:
        kind = ev.get("event")
        if kind == "session_start":
            if ev.get("xdist_mode") == "controller":
                xdist_controller_seen = True
        elif kind == "collection_batch":
            for nid in ev.get("nodeids") or ():
                s = str(nid)
                if s and s not in collected_seen:
                    collected_seen.add(s)
                    collected_order.append(s)
        elif kind == "test_start":
            nid = str(ev.get("nodeid") or "")
            attempt = max(1, int(ev.get("attempt") or 1))
            if nid:
                started_attempts[(nid, attempt)] = {
                    "nodeid": nid,
                    "worker": str(ev.get("worker") or "main"),
                    "attempt": attempt,
                    "started_ts": float(ev.get("ts") or 0.0),
                }
        elif kind == "test_finish":
            nid = str(ev.get("nodeid") or "")
            attempt = max(1, int(ev.get("attempt") or 1))
            if nid:
                finished_attempts.add((nid, attempt))
        elif kind in ("test_report", "collect_error", "worker_crash"):
            outcome = str(ev.get("outcome") or "failed")
            nid = str(ev.get("nodeid") or "<unknown>")
            attempt = max(1, int(ev.get("attempt") or 1))
            phase = str(ev.get("phase") or "call")
            if (kind == "test_report" and phase in ("setup", "call", "teardown")
                    and outcome in ("passed", "failed", "skipped", "xfail")):
                seconds = ev.get("duration")
                key = (nid, phase, str(ev.get("worker") or "main"), attempt)
                if type(seconds) in (float, int) and math.isfinite(seconds) and seconds >= 0:
                    if ev.get("source") == "controller":
                        durations.setdefault(key, seconds)
                    else:
                        durations[key] = seconds
            if outcome == "failed" or kind in ("collect_error", "worker_crash"):
                norm = _normalize_failure_event(ev)
                source = str(ev.get("source") or "worker")
                fp_key = (norm["nodeid"], norm["phase"], norm["worker"], norm["error_fingerprint"])
                slot_key = (norm["nodeid"], norm["phase"], norm["worker"], norm["attempt"])
                if source == "controller" and fp_key in controller_dedup_seen:
                    existing_slot = controller_dedup_seen[fp_key]
                    existing = failures_by_key.get(existing_slot)
                    if existing is not None and len(norm["traceback_excerpt"]) > len(existing["traceback_excerpt"]):
                        failures_by_key[existing_slot] = norm
                else:
                    existing = failures_by_key.get(slot_key)
                    if existing is None or len(norm["traceback_excerpt"]) > len(existing["traceback_excerpt"]):
                        failures_by_key[slot_key] = norm
                    controller_dedup_seen.setdefault(fp_key, slot_key)
                failed_attempts.add((norm["nodeid"], norm["attempt"]))
                if kind == "worker_crash":
                    crashed_nodeids.add(norm["nodeid"])
            elif outcome == "passed" and phase == "call":
                passed_nodeids.add(nid)
            elif outcome == "skipped":
                skipped_nodeids.add(nid)
            elif outcome == "xfail":
                xfail_nodeids.add(nid)
        elif kind == "internal_error":
            internal_error = _internal_error(internal_error, ev)
        elif kind == "worker_down":
            worker_downs.append(
                {
                    "worker": str(ev.get("worker") or "unknown"),
                    "message": redact_sensitive_text(str(ev.get("message") or ""))[:MAX_MESSAGE_CHARS],
                    "ts": float(ev.get("ts") or 0.0),
                }
            )
        elif kind == "session_finish":
            if not xdist_controller_seen or ev.get("worker") == "controller":
                saw_session_finish = True

    failures = sorted(
        (
            f
            for f in failures_by_key.values()
            if not (
                f["failure_kind"] == "test_failure"
                and f["nodeid"] in crashed_nodeids
                and "crashed while running" in (f["message"] + " " + f["traceback_excerpt"]).lower()
            )
        ),
        key=lambda f: (f["ts"], f["nodeid"], f["phase"], f["attempt"]),
    )
    failed_nodeids_set = {f["nodeid"] for f in failures}
    # A node that failed in setup/teardown or crashed is not counted as purely passed.
    effective_passed = sorted(passed_nodeids - failed_nodeids_set)
    effective_skipped = sorted(skipped_nodeids - failed_nodeids_set)
    effective_xfail = sorted(xfail_nodeids - failed_nodeids_set)

    interrupted_tests: list[dict[str, Any]] = []
    interrupted_nodeids: set[str] = set()
    for (nid, attempt), meta in sorted(started_attempts.items(), key=lambda kv: (kv[1]["started_ts"], kv[0])):
        if (nid, attempt) in finished_attempts:
            continue
        if nid in crashed_nodeids:
            continue
        if (nid, attempt) in failed_attempts:
            # Already captured as a confirmed failure prior to kill; don't double-report as interrupted.
            continue
        interrupted_nodeids.add(nid)
        interrupted_tests.append(
            {
                "nodeid": nid,
                "status": "interrupted",
                "worker": meta["worker"],
                "attempt": attempt,
                "started_ts": meta["started_ts"],
            }
        )

    touched_nodeids = (
        failed_nodeids_set
        | passed_nodeids
        | skipped_nodeids
        | xfail_nodeids
        | interrupted_nodeids
        | {nid for nid, _ in started_attempts}
    )
    not_run_nodeids = [nid for nid in collected_order if nid not in touched_nodeids]

    capture_status = "complete" if (saw_session_finish and not step_aborted) else "partial"
    worker_crash_count = sum(1 for f in failures if f["failure_kind"] == "worker_crash")
    collect_error_count = sum(1 for f in failures if f["failure_kind"] == "collect_error")

    summary: dict[str, Any] = {
        "schema": 1,
        "capture_status": capture_status,
        "collected": len(collected_order),
        "passed": len(effective_passed),
        "failed": len(failures),
        "skipped": len(effective_skipped),
        "xfail": len(effective_xfail),
        "interrupted": len(interrupted_tests),
        "not_run": len(not_run_nodeids),
        "worker_crashes": worker_crash_count,
        "collect_errors": collect_error_count,
        "malformed_lines": malformed_lines,
        "failed_nodeids": sorted(failed_nodeids_set),
        "failures": failures[:MAX_SUMMARY_FAILURES],
        "failures_truncated": len(failures) > MAX_SUMMARY_FAILURES,
        "interrupted_tests": interrupted_tests[:MAX_SUMMARY_INTERRUPTED],
        "not_run_sample": not_run_nodeids[:MAX_SUMMARY_NOT_RUN_SAMPLE],
    }
    if internal_error:
        summary["internal_error"] = internal_error
    if file_seconds := _file_durations(durations):
        summary["file_durations"] = file_seconds
    if worker_downs:
        summary["worker_downs"] = worker_downs[:20]

    cas_payload: dict[str, Any] = {
        **summary,
        "step_name": step_name,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "oom_killed": oom_killed,
        "failures": failures,
        "interrupted_tests": interrupted_tests,
        "collected_nodeids": collected_order,
        "passed_nodeids": effective_passed,
        "skipped_nodeids": effective_skipped,
        "xfail_nodeids": effective_xfail,
        "not_run_nodeids": not_run_nodeids,
        "worker_downs": worker_downs,
    }
    return summary, cas_payload
