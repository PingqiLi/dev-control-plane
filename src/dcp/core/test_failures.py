"""Minimal persistent CI test failure history store with prune-independent retention.

Persists factual CI failure records in two tables independent of ``verification_runs``
and CAS retention cycles:
- ``test_failure_cases``: aggregated by ``(project_id, nodeid, error_fingerprint)``,
  retaining first/last seen run and commit, redacted bounded error summary, occurrence
  and recurrence counts, minimal factual status (``open`` | ``resolved`` | ``unknown``),
  and an optional plain human ``note``.
- ``test_failure_occurrences``: immutable append-only observations linked to
  ``project_id``, ``run_id``, ``task_id``, ``operation_id``, ``lane``, ``commit_sha``,
  ``base_sha``, ``integration_tree_sha``, and ``env_fingerprint``.

Design principles:
- Facts + optional human note only (no automatic attribution engine, no waiver policy
  engine, no multi-stage workflow or extra approval gates).
- Never overwrites earlier runs: subsequent control runs or reruns only append new
  immutable occurrences.
- Missing structured events on failed pytest runs are recorded explicitly as ``unknown``.
- Routine ``verification_runs`` / CAS pruning does not delete failure summaries; reads
  inspect live CAS availability and surface ``raw_evidence_available`` and
  ``raw_evidence_status`` (``available`` | ``pruned`` | ``unavailable``).
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .cas import ContentStore
from .contracts import VerificationResult
from .db import StateDB
from .errors import NotFoundError, ValidationError
from .test_events import (
    MAX_MESSAGE_CHARS,
    MAX_TRACEBACK_CHARS,
    bound_text,
    compute_error_fingerprint,
    redact_sensitive_text,
)
from .test_timings import record_step_file_timings

_LOG = logging.getLogger(__name__)

active_failure_boost: ContextVar[frozenset[str] | None] = ContextVar("active_failure_boost", default=None)

VALID_CASE_STATUSES = frozenset({"open", "resolved", "unknown"})
VALID_MUTABLE_STATUSES = frozenset({"open", "resolved"})
VALID_LAST_OUTCOMES = frozenset({"passed", "failed", "unknown", "interrupted"})
UNKNOWN_NODEID_PREFIX = "<unknown:"
UNKNOWN_FINGERPRINT = "ef-unknown"

_SHELL_BINS = frozenset({"sh", "bash", "dash", "zsh"})
_PYTEST_WORD_RE = re.compile(r"(?:^|[\s;&|(/\"'])pytest(?:\s|$|[;&|)\"'])")

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS test_failure_cases (
        case_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        nodeid TEXT NOT NULL,
        error_fingerprint TEXT NOT NULL,
        phase TEXT NOT NULL,
        exc_type TEXT NOT NULL,
        message TEXT NOT NULL,
        traceback_excerpt TEXT NOT NULL,
        traceback_truncated INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'open',
        first_seen_at REAL NOT NULL,
        first_run_id TEXT NOT NULL,
        first_commit_sha TEXT NOT NULL,
        last_seen_at REAL NOT NULL,
        last_run_id TEXT NOT NULL,
        last_commit_sha TEXT NOT NULL,
        last_outcome TEXT NOT NULL DEFAULT 'failed',
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        recurrence_count INTEGER NOT NULL DEFAULT 0,
        note TEXT,
        note_updated_at REAL,
        resolved_at REAL,
        resolved_run_id TEXT,
        resolved_commit_sha TEXT,
        UNIQUE(project_id, nodeid, error_fingerprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS test_failure_occurrences (
        occurrence_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        task_id TEXT,
        operation_id TEXT,
        lane TEXT NOT NULL,
        commit_sha TEXT NOT NULL,
        base_sha TEXT,
        integration_tree_sha TEXT,
        env_fingerprint TEXT,
        nodeid TEXT NOT NULL,
        phase TEXT NOT NULL,
        outcome TEXT NOT NULL,
        worker TEXT,
        attempt INTEGER NOT NULL DEFAULT 1,
        error_fingerprint TEXT NOT NULL,
        exc_type TEXT,
        message TEXT,
        traceback_excerpt TEXT,
        traceback_truncated INTEGER NOT NULL DEFAULT 0,
        raw_evidence_cas_sha256 TEXT,
        occurred_at REAL NOT NULL,
        UNIQUE(project_id, run_id, lane, nodeid, phase, attempt)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tfc_project_status ON test_failure_cases(project_id, status, last_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tfc_project_nodeid ON test_failure_cases(project_id, nodeid)",
    "CREATE INDEX IF NOT EXISTS idx_tfo_case_time ON test_failure_occurrences(case_id, occurred_at ASC)",
    "CREATE INDEX IF NOT EXISTS idx_tfo_project_run ON test_failure_occurrences(project_id, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_tfo_project_task ON test_failure_occurrences(project_id, task_id, occurred_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tfo_project_commit ON test_failure_occurrences(project_id, commit_sha)",
)


def ensure_test_failures_schema(conn: sqlite3.Connection) -> None:
    """Idempotently create failure-history tables and indexes."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'test_failure_occurrences'"
    ).fetchone()
    if row is not None:
        return
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)


def _table_exists(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'test_failure_cases'"
        ).fetchone()
        is not None
    )


def load_open_failure_files(conn: sqlite3.Connection, project_id: str, *, limit: int = 200) -> frozenset[str]:
    if not _table_exists(conn):
        return frozenset()
    rows = conn.execute(
        "SELECT nodeid FROM test_failure_cases WHERE project_id = ? AND status = 'open' "
        "ORDER BY last_seen_at DESC LIMIT ?",
        (project_id, limit),
    )
    return frozenset(nodeid.split("::", 1)[0] for (nodeid,) in rows)


def compute_case_id(project_id: str, nodeid: str, error_fingerprint: str) -> str:
    digest = hashlib.sha256(f"{project_id}|{nodeid}|{error_fingerprint}".encode("utf-8")).hexdigest()[:16]
    return f"fc-{digest}"


def compute_occurrence_id(
    project_id: str,
    run_id: str,
    lane: str,
    nodeid: str,
    phase: str,
    attempt: int,
) -> str:
    raw = f"{project_id}|{run_id}|{lane}|{nodeid}|{phase}|{attempt}"
    return f"fo-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def compute_env_fingerprint(
    executor: str,
    *,
    docker_image: str | None = None,
    lane: str | None = None,
) -> str:
    raw = f"{executor or ''}|{docker_image or ''}|{lane or ''}"
    return f"env-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]}"


def extract_task_id(aggregate_key: str | None, explicit_task_id: str | None = None) -> str | None:
    if explicit_task_id and str(explicit_task_id).strip():
        return str(explicit_task_id).strip()
    if aggregate_key and aggregate_key.startswith("task:"):
        candidate = aggregate_key[len("task:") :].strip()
        if candidate:
            return candidate
    return None


def _looks_like_pytest_argv(argv: tuple[str, ...]) -> bool:
    if not argv:
        return False
    first_base = Path(argv[0]).name.lower()
    if first_base == "pytest" or first_base.startswith("pytest-"):
        return True
    for i, tok in enumerate(argv):
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1] == "pytest":
            return True
        if tok in ("pytest", "py.test") and i > 0:
            return True
    if first_base in _SHELL_BINS:
        for i, tok in enumerate(argv):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:] and i + 1 < len(argv):
                if _PYTEST_WORD_RE.search(argv[i + 1]):
                    return True
    return False


def is_synthetic_unknown_nodeid(nodeid: str) -> bool:
    return not nodeid or nodeid.startswith(UNKNOWN_NODEID_PREFIX)


def load_step_event_payloads(cas: ContentStore, result: VerificationResult) -> dict[str, dict[str, Any]]:
    """Preload step event JSON payloads from CAS outside any SQLite write lock."""
    payloads: dict[str, dict[str, Any]] = {}
    for step in result.steps:
        digest = step.test_events_cas_sha256
        if not digest:
            continue
        try:
            if cas.exists(digest):
                raw = cas.get_json(digest)
                if isinstance(raw, dict):
                    payloads[step.name] = raw
        except Exception:
            continue
    return payloads


def _raw_evidence_status(cas: ContentStore, digest: str | None) -> tuple[bool, str]:
    if not digest:
        return False, "unavailable"
    try:
        if cas.exists(digest):
            return True, "available"
    except Exception:
        pass
    return False, "pruned"


def _upsert_case_and_occurrence(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    run_id: str,
    task_id: str | None,
    operation_id: str | None,
    lane: str,
    commit_sha: str,
    base_sha: str | None,
    integration_tree_sha: str | None,
    env_fingerprint: str,
    nodeid: str,
    phase: str,
    outcome: str,
    worker: str | None,
    attempt: int,
    error_fingerprint: str,
    exc_type: str,
    message: str,
    traceback_excerpt: str,
    traceback_truncated: bool,
    raw_evidence_cas_sha256: str | None,
    occurred_at: float,
    initial_case_status: str = "open",
) -> bool:
    case_id = compute_case_id(project_id, nodeid, error_fingerprint)
    occ_id = compute_occurrence_id(project_id, run_id, lane, nodeid, phase, attempt)

    existing = conn.execute(
        "SELECT status, first_seen_at, last_seen_at, occurrence_count, recurrence_count "
        "FROM test_failure_cases WHERE case_id = ?",
        (case_id,),
    ).fetchone()

    if existing is None:
        conn.execute(
            "INSERT OR IGNORE INTO test_failure_cases("
            "case_id, project_id, nodeid, error_fingerprint, phase, exc_type, message, "
            "traceback_excerpt, traceback_truncated, status, first_seen_at, first_run_id, "
            "first_commit_sha, last_seen_at, last_run_id, last_commit_sha, last_outcome, "
            "occurrence_count, recurrence_count"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
            (
                case_id,
                project_id,
                nodeid,
                error_fingerprint,
                phase,
                exc_type,
                message,
                traceback_excerpt,
                int(traceback_truncated),
                initial_case_status,
                occurred_at,
                run_id,
                commit_sha,
                occurred_at,
                run_id,
                commit_sha,
                outcome,
            ),
        )

    cur = conn.execute(
        "INSERT OR IGNORE INTO test_failure_occurrences("
        "occurrence_id, case_id, project_id, run_id, task_id, operation_id, lane, "
        "commit_sha, base_sha, integration_tree_sha, env_fingerprint, nodeid, phase, "
        "outcome, worker, attempt, error_fingerprint, exc_type, message, traceback_excerpt, "
        "traceback_truncated, raw_evidence_cas_sha256, occurred_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            occ_id,
            case_id,
            project_id,
            run_id,
            task_id,
            operation_id,
            lane,
            commit_sha,
            base_sha,
            integration_tree_sha,
            env_fingerprint,
            nodeid,
            phase,
            outcome,
            worker,
            attempt,
            error_fingerprint,
            exc_type,
            message,
            traceback_excerpt,
            int(traceback_truncated),
            raw_evidence_cas_sha256,
            occurred_at,
        ),
    )
    if cur.rowcount == 0:
        return False

    row = conn.execute(
        "SELECT status, last_seen_at, occurrence_count, recurrence_count "
        "FROM test_failure_cases WHERE case_id = ?",
        (case_id,),
    ).fetchone()
    if row is None:
        return True

    cur_status = str(row["status"])
    new_status = cur_status
    new_recurrence = int(row["recurrence_count"])
    if outcome == "failed" and cur_status == "resolved":
        new_status = "open"
        new_recurrence += 1

    new_count = int(row["occurrence_count"]) + 1
    if occurred_at >= float(row["last_seen_at"]):
        conn.execute(
            "UPDATE test_failure_cases SET "
            "status = ?, last_seen_at = ?, last_run_id = ?, last_commit_sha = ?, "
            "last_outcome = ?, occurrence_count = ?, recurrence_count = ?, "
            "exc_type = CASE WHEN ? != '' THEN ? ELSE exc_type END, "
            "message = CASE WHEN ? != '' THEN ? ELSE message END, "
            "traceback_excerpt = CASE WHEN ? != '' THEN ? ELSE traceback_excerpt END, "
            "traceback_truncated = CASE WHEN ? != '' THEN ? ELSE traceback_truncated END "
            "WHERE case_id = ?",
            (
                new_status,
                occurred_at,
                run_id,
                commit_sha,
                outcome,
                new_count,
                new_recurrence,
                exc_type,
                exc_type,
                message,
                message,
                traceback_excerpt,
                traceback_excerpt,
                traceback_excerpt,
                int(traceback_truncated),
                case_id,
            ),
        )
    else:
        conn.execute(
            "UPDATE test_failure_cases SET status = ?, occurrence_count = ?, recurrence_count = ? "
            "WHERE case_id = ?",
            (new_status, new_count, new_recurrence, case_id),
        )
    return True


def _record_followup_for_existing_cases(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    run_id: str,
    task_id: str | None,
    operation_id: str | None,
    lane: str,
    commit_sha: str,
    base_sha: str | None,
    integration_tree_sha: str | None,
    env_fingerprint: str,
    nodeid: str,
    outcome: str,
    worker: str | None,
    attempt: int,
    raw_evidence_cas_sha256: str | None,
    occurred_at: float,
) -> int:
    """Append a factual follow-up observation (passed/interrupted) to existing cases for ``nodeid``."""
    rows = conn.execute(
        "SELECT case_id, error_fingerprint, last_seen_at FROM test_failure_cases "
        "WHERE project_id = ? AND nodeid = ?",
        (project_id, nodeid),
    ).fetchall()
    inserted = 0
    for row in rows:
        case_id = str(row["case_id"])
        fp = str(row["error_fingerprint"])
        occ_id = compute_occurrence_id(project_id, run_id, lane, nodeid, outcome, attempt)
        cur = conn.execute(
            "INSERT OR IGNORE INTO test_failure_occurrences("
            "occurrence_id, case_id, project_id, run_id, task_id, operation_id, lane, "
            "commit_sha, base_sha, integration_tree_sha, env_fingerprint, nodeid, phase, "
            "outcome, worker, attempt, error_fingerprint, exc_type, message, traceback_excerpt, "
            "traceback_truncated, raw_evidence_cas_sha256, occurred_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, ?, ?)",
            (
                occ_id,
                case_id,
                project_id,
                run_id,
                task_id,
                operation_id,
                lane,
                commit_sha,
                base_sha,
                integration_tree_sha,
                env_fingerprint,
                nodeid,
                outcome,
                outcome,
                worker,
                attempt,
                fp,
                raw_evidence_cas_sha256,
                occurred_at,
            ),
        )
        if cur.rowcount == 1:
            inserted += 1
            if occurred_at >= float(row["last_seen_at"]):
                conn.execute(
                    "UPDATE test_failure_cases SET last_seen_at = ?, last_run_id = ?, "
                    "last_commit_sha = ?, last_outcome = ? WHERE case_id = ?",
                    (occurred_at, run_id, commit_sha, outcome, case_id),
                )
    return inserted


def ingest_verification_result(
    conn: sqlite3.Connection,
    result: VerificationResult,
    *,
    step_payloads: dict[str, dict[str, Any]] | None = None,
    task_id: str | None = None,
    operation_id: str | None = None,
    base_sha: str | None = None,
    integration_tree_sha: str | None = None,
    docker_image: str | None = None,
    env_fingerprint: str | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Ingest factual test failures and follow-up observations from one ``VerificationResult``.

    Executes inside a SQLite ``SAVEPOINT`` so failure-history ingestion stays atomic and
    cannot break verification settlement.
    """
    ensure_test_failures_schema(conn)
    eff_now = time.time() if now is None else float(now)
    eff_task_id = extract_task_id(result.aggregate_key, task_id)
    payloads = step_payloads or {}
    counts = {"failures_recorded": 0, "followups_recorded": 0, "unknown_recorded": 0}

    sp = f"tf_ingest_{abs(hash((result.run_id, eff_now))) % 1_000_000_000}"
    conn.execute(f"SAVEPOINT {sp}")
    try:
        record_step_file_timings(conn, result.project_id, result.steps, commit_sha=result.commit_sha, now=eff_now)
        for step in result.steps:
            if step.cached:
                continue
            step_env_fp = env_fingerprint or compute_env_fingerprint(
                result.executor, docker_image=docker_image, lane=step.name
            )
            raw_cas = step.test_events_cas_sha256 or step.stdout_cas_sha256 or step.stderr_cas_sha256
            payload = payloads.get(step.name)
            summary = step.test_summary

            if summary is None and payload is None:
                if not step.passed and _looks_like_pytest_argv(step.argv):
                    nodeid = f"{UNKNOWN_NODEID_PREFIX}{step.name}>"
                    msg, _ = bound_text(
                        redact_sensitive_text(
                            f"Pytest step '{step.name}' failed without captured test events ({step.failure_summary()})"
                        ),
                        MAX_MESSAGE_CHARS,
                    )
                    if _upsert_case_and_occurrence(
                        conn,
                        project_id=result.project_id,
                        run_id=result.run_id,
                        task_id=eff_task_id,
                        operation_id=operation_id,
                        lane=step.name,
                        commit_sha=result.commit_sha,
                        base_sha=base_sha,
                        integration_tree_sha=integration_tree_sha,
                        env_fingerprint=step_env_fp,
                        nodeid=nodeid,
                        phase="unknown",
                        outcome="unknown",
                        worker=None,
                        attempt=1,
                        error_fingerprint=UNKNOWN_FINGERPRINT,
                        exc_type="UnknownTestFailure",
                        message=msg,
                        traceback_excerpt="",
                        traceback_truncated=False,
                        raw_evidence_cas_sha256=raw_cas,
                        occurred_at=eff_now,
                        initial_case_status="unknown",
                    ):
                        counts["unknown_recorded"] += 1
                continue

            source = payload if isinstance(payload, dict) else (summary if isinstance(summary, dict) else {})
            capture_status = str(source.get("capture_status") or "")
            failures = source.get("failures") or []

            internal = source.get("internal_error")
            internal = internal.get("message") if isinstance(internal, dict) else None
            # pytest exit 3 is a session error even when its event stream ended cleanly.
            # Preserve the original node counts and never target an unexecuted test.
            session_error = not step.passed and not failures and not step.cancelled and (
                internal or (step.exit_code == 3 and _looks_like_pytest_argv(step.argv))
            )
            if (session_error or capture_status == "unknown"
                    or (not step.passed and not failures and capture_status != "complete")):
                unknown_reason = str(source.get("unknown_reason") or "no_events_captured")
                if session_error:
                    unknown_reason = (
                        f"pytest internal error: {internal or 'exit 3'}, not_run={source.get('not_run', 'unknown')}"
                    )
                nodeid = f"{UNKNOWN_NODEID_PREFIX}{step.name}>"
                msg, _ = bound_text(
                    redact_sensitive_text(
                        f"No failing test identified for lane '{step.name}' "
                        f"({unknown_reason}; {step.failure_summary()})"
                    ),
                    MAX_MESSAGE_CHARS,
                )
                if _upsert_case_and_occurrence(
                    conn,
                    project_id=result.project_id,
                    run_id=result.run_id,
                    task_id=eff_task_id,
                    operation_id=operation_id,
                    lane=step.name,
                    commit_sha=result.commit_sha,
                    base_sha=base_sha,
                    integration_tree_sha=integration_tree_sha,
                    env_fingerprint=step_env_fp,
                    nodeid=nodeid,
                    phase="unknown",
                    outcome="unknown",
                    worker=None,
                    attempt=1,
                    error_fingerprint=UNKNOWN_FINGERPRINT,
                    exc_type="UnknownTestFailure",
                    message=msg,
                    traceback_excerpt="",
                    traceback_truncated=False,
                    raw_evidence_cas_sha256=raw_cas,
                    occurred_at=eff_now,
                    initial_case_status="unknown",
                ):
                    counts["unknown_recorded"] += 1
                continue

            for item in failures:
                if not isinstance(item, dict):
                    continue
                nodeid = str(item.get("nodeid") or "").strip()
                if not nodeid:
                    continue
                phase = str(item.get("phase") or "call")
                exc_type = str(item.get("exc_type") or "TestFailure")
                msg, msg_t = bound_text(redact_sensitive_text(str(item.get("message") or "")), MAX_MESSAGE_CHARS)
                tb, tb_t = bound_text(
                    redact_sensitive_text(str(item.get("traceback_excerpt") or "")), MAX_TRACEBACK_CHARS
                )
                fp = str(item.get("error_fingerprint") or "").strip() or compute_error_fingerprint(phase, exc_type, msg or tb)
                attempt = max(1, int(item.get("attempt") or 1))
                ts = eff_now if now is not None else (float(item.get("ts") or 0.0) or eff_now)
                if _upsert_case_and_occurrence(
                    conn,
                    project_id=result.project_id,
                    run_id=result.run_id,
                    task_id=eff_task_id,
                    operation_id=operation_id,
                    lane=step.name,
                    commit_sha=result.commit_sha,
                    base_sha=base_sha,
                    integration_tree_sha=integration_tree_sha,
                    env_fingerprint=step_env_fp,
                    nodeid=nodeid,
                    phase=phase,
                    outcome="failed",
                    worker=str(item.get("worker")) if item.get("worker") is not None else None,
                    attempt=attempt,
                    error_fingerprint=fp,
                    exc_type=exc_type,
                    message=msg,
                    traceback_excerpt=tb,
                    traceback_truncated=bool(item.get("traceback_truncated")) or msg_t or tb_t,
                    raw_evidence_cas_sha256=raw_cas,
                    occurred_at=ts,
                    initial_case_status="open",
                ):
                    counts["failures_recorded"] += 1

            # Record factual follow-up observations for previously tracked cases without
            # creating spurious failure cases for interrupted or passing tests.
            for passed_nid in source.get("passed_nodeids") or ():
                nid = str(passed_nid or "").strip()
                if nid:
                    counts["followups_recorded"] += _record_followup_for_existing_cases(
                        conn,
                        project_id=result.project_id,
                        run_id=result.run_id,
                        task_id=eff_task_id,
                        operation_id=operation_id,
                        lane=step.name,
                        commit_sha=result.commit_sha,
                        base_sha=base_sha,
                        integration_tree_sha=integration_tree_sha,
                        env_fingerprint=step_env_fp,
                        nodeid=nid,
                        outcome="passed",
                        worker=None,
                        attempt=1,
                        raw_evidence_cas_sha256=raw_cas,
                        occurred_at=eff_now,
                    )

            for it in source.get("interrupted_tests") or ():
                if not isinstance(it, dict):
                    continue
                nid = str(it.get("nodeid") or "").strip()
                if nid:
                    counts["followups_recorded"] += _record_followup_for_existing_cases(
                        conn,
                        project_id=result.project_id,
                        run_id=result.run_id,
                        task_id=eff_task_id,
                        operation_id=operation_id,
                        lane=step.name,
                        commit_sha=result.commit_sha,
                        base_sha=base_sha,
                        integration_tree_sha=integration_tree_sha,
                        env_fingerprint=step_env_fp,
                        nodeid=nid,
                        outcome="interrupted",
                        worker=str(it.get("worker")) if it.get("worker") is not None else None,
                        attempt=max(1, int(it.get("attempt") or 1)),
                        raw_evidence_cas_sha256=raw_cas,
                        occurred_at=eff_now if now is not None else (float(it.get("started_ts") or 0.0) or eff_now),
                    )
        conn.execute(f"RELEASE SAVEPOINT {sp}")
        return counts
    except Exception:
        conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
        conn.execute(f"RELEASE SAVEPOINT {sp}")
        raise


class TestFailureStore:
    """Query, annotate, and resolve targeted reruns over persistent CI failure history."""

    __test__ = False

    def __init__(self, db: StateDB) -> None:
        self.db = db

    def _row_to_case(
        self,
        row: sqlite3.Row,
        *,
        latest_raw_cas: str | None = None,
        latest_lane: str | None = None,
        latest_task_id: str | None = None,
    ) -> dict[str, Any]:
        raw_avail, raw_status = _raw_evidence_status(self.db.cas, latest_raw_cas)
        return {
            "case_id": row["case_id"],
            "project_id": row["project_id"],
            "nodeid": row["nodeid"],
            "error_fingerprint": row["error_fingerprint"],
            "phase": row["phase"],
            "exc_type": row["exc_type"],
            "message": row["message"],
            "traceback_excerpt": row["traceback_excerpt"],
            "traceback_truncated": bool(row["traceback_truncated"]),
            "status": row["status"],
            "first_seen_at": row["first_seen_at"],
            "first_run_id": row["first_run_id"],
            "first_commit_sha": row["first_commit_sha"],
            "last_seen_at": row["last_seen_at"],
            "last_run_id": row["last_run_id"],
            "last_commit_sha": row["last_commit_sha"],
            "last_outcome": row["last_outcome"],
            "occurrence_count": int(row["occurrence_count"]),
            "recurrence_count": int(row["recurrence_count"]),
            "note": row["note"],
            "note_updated_at": row["note_updated_at"],
            "resolved_at": row["resolved_at"],
            "resolved_run_id": row["resolved_run_id"],
            "resolved_commit_sha": row["resolved_commit_sha"],
            "latest_lane": latest_lane,
            "latest_task_id": latest_task_id,
            "raw_evidence_cas_sha256": latest_raw_cas,
            "raw_evidence_available": raw_avail,
            "raw_evidence_status": raw_status,
        }

    def _row_to_occurrence(self, row: sqlite3.Row) -> dict[str, Any]:
        raw_cas = row["raw_evidence_cas_sha256"]
        raw_avail, raw_status = _raw_evidence_status(self.db.cas, raw_cas)
        return {
            "occurrence_id": row["occurrence_id"],
            "case_id": row["case_id"],
            "project_id": row["project_id"],
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "operation_id": row["operation_id"],
            "lane": row["lane"],
            "commit_sha": row["commit_sha"],
            "base_sha": row["base_sha"],
            "integration_tree_sha": row["integration_tree_sha"],
            "env_fingerprint": row["env_fingerprint"],
            "nodeid": row["nodeid"],
            "phase": row["phase"],
            "outcome": row["outcome"],
            "worker": row["worker"],
            "attempt": int(row["attempt"]),
            "error_fingerprint": row["error_fingerprint"],
            "exc_type": row["exc_type"],
            "message": row["message"],
            "traceback_excerpt": row["traceback_excerpt"],
            "traceback_truncated": bool(row["traceback_truncated"]),
            "raw_evidence_cas_sha256": raw_cas,
            "raw_evidence_available": raw_avail,
            "raw_evidence_status": raw_status,
            "occurred_at": row["occurred_at"],
        }

    def list_cases(
        self,
        project_id: str,
        *,
        status: str | None = None,
        last_outcome: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        lane: str | None = None,
        nodeid: str | None = None,
        commit_sha: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_CASE_STATUSES:
            raise ValidationError(f"invalid failure status {status!r}; expected one of {sorted(VALID_CASE_STATUSES)}")
        if last_outcome is not None and last_outcome not in VALID_LAST_OUTCOMES:
            raise ValidationError(
                f"invalid last_outcome {last_outcome!r}; expected one of {sorted(VALID_LAST_OUTCOMES)}"
            )
        eff_limit = max(1, min(int(limit), 500))
        with self.db.read() as conn:
            if not _table_exists(conn):
                return []
            where = ["c.project_id = ?"]
            params: list[Any] = [project_id]
            if status is not None:
                where.append("c.status = ?")
                params.append(status)
            if last_outcome is not None:
                where.append("c.last_outcome = ?")
                params.append(last_outcome)
            if nodeid is not None:
                where.append("c.nodeid = ?")
                params.append(nodeid)

            occ_preds: list[str] = ["o.case_id = c.case_id", "o.project_id = c.project_id"]
            if task_id is not None:
                occ_preds.append("o.task_id = ?")
                params.append(task_id)
            if run_id is not None:
                occ_preds.append("o.run_id = ?")
                params.append(run_id)
            if lane is not None:
                occ_preds.append("o.lane = ?")
                params.append(lane)
            if commit_sha is not None:
                occ_preds.append("o.commit_sha = ?")
                params.append(commit_sha)
            if len(occ_preds) > 2:
                where.append(f"EXISTS (SELECT 1 FROM test_failure_occurrences o WHERE {' AND '.join(occ_preds)})")

            rows = conn.execute(
                f"SELECT c.*, "
                f"(SELECT o2.raw_evidence_cas_sha256 FROM test_failure_occurrences o2 "
                f" WHERE o2.case_id = c.case_id ORDER BY o2.occurred_at DESC, o2.rowid DESC LIMIT 1) AS _latest_raw_cas, "
                f"(SELECT o2.lane FROM test_failure_occurrences o2 "
                f" WHERE o2.case_id = c.case_id ORDER BY o2.occurred_at DESC, o2.rowid DESC LIMIT 1) AS _latest_lane, "
                f"(SELECT o2.task_id FROM test_failure_occurrences o2 "
                f" WHERE o2.case_id = c.case_id AND o2.task_id IS NOT NULL "
                f" ORDER BY o2.occurred_at DESC, o2.rowid DESC LIMIT 1) AS _latest_task_id "
                f"FROM test_failure_cases c WHERE {' AND '.join(where)} "
                f"ORDER BY c.last_seen_at DESC, c.case_id ASC LIMIT ?",
                (*params, eff_limit),
            ).fetchall()
        return [
            self._row_to_case(
                r,
                latest_raw_cas=r["_latest_raw_cas"],
                latest_lane=r["_latest_lane"],
                latest_task_id=r["_latest_task_id"],
            )
            for r in rows
        ]

    def get_case(self, project_id: str, case_id: str, *, occurrence_limit: int = 200) -> dict[str, Any]:
        eff_limit = max(1, min(int(occurrence_limit), 1000))
        with self.db.read() as conn:
            if not _table_exists(conn):
                raise NotFoundError(f"test failure case {case_id!r} not found")
            row = conn.execute(
                "SELECT * FROM test_failure_cases WHERE project_id = ? AND case_id = ?",
                (project_id, case_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"test failure case {case_id!r} not found")
            occ_rows = conn.execute(
                "SELECT * FROM test_failure_occurrences WHERE project_id = ? AND case_id = ? "
                "ORDER BY occurred_at ASC, rowid ASC LIMIT ?",
                (project_id, case_id, eff_limit),
            ).fetchall()
        occurrences = [self._row_to_occurrence(r) for r in occ_rows]
        latest = occurrences[-1] if occurrences else None
        latest_task = next((o["task_id"] for o in reversed(occurrences) if o.get("task_id")), None)
        case = self._row_to_case(
            row,
            latest_raw_cas=latest["raw_evidence_cas_sha256"] if latest else None,
            latest_lane=latest["lane"] if latest else None,
            latest_task_id=latest_task,
        )
        case["occurrences"] = occurrences
        return case

    def update_note(
        self,
        project_id: str,
        case_id: str,
        *,
        note: str | None = None,
        status: str | None = None,
        resolved_run_id: str | None = None,
        resolved_commit_sha: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in VALID_MUTABLE_STATUSES:
            raise ValidationError(f"invalid status {status!r}; expected 'open' or 'resolved'")
        if note is None and status is None:
            raise ValidationError("provide at least one of 'note' or 'status'")
        ts = time.time() if now is None else float(now)
        clean_note = redact_sensitive_text(note.strip())[:2000] if note is not None else None
        with self.db.write() as conn:
            ensure_test_failures_schema(conn)
            row = conn.execute(
                "SELECT * FROM test_failure_cases WHERE project_id = ? AND case_id = ?",
                (project_id, case_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"test failure case {case_id!r} not found")
            new_note = row["note"] if clean_note is None else (clean_note or None)
            new_note_at = row["note_updated_at"] if clean_note is None else ts
            new_status = row["status"] if status is None else status
            new_resolved_at = row["resolved_at"]
            new_resolved_run = row["resolved_run_id"]
            new_resolved_commit = row["resolved_commit_sha"]
            if status == "resolved":
                new_resolved_at = ts
                new_resolved_run = resolved_run_id or row["resolved_run_id"]
                new_resolved_commit = resolved_commit_sha or row["resolved_commit_sha"]
            elif status == "open":
                new_resolved_at = None
                new_resolved_run = None
                new_resolved_commit = None
            conn.execute(
                "UPDATE test_failure_cases SET note = ?, note_updated_at = ?, status = ?, "
                "resolved_at = ?, resolved_run_id = ?, resolved_commit_sha = ? "
                "WHERE project_id = ? AND case_id = ?",
                (
                    new_note,
                    new_note_at,
                    new_status,
                    new_resolved_at,
                    new_resolved_run,
                    new_resolved_commit,
                    project_id,
                    case_id,
                ),
            )
        return self.get_case(project_id, case_id)

    def resolve_targeted_nodeids(
        self,
        project_id: str,
        *,
        case_ids: tuple[str, ...] = (),
        nodeids: tuple[str, ...] = (),
        run_id: str | None = None,
        task_id: str | None = None,
        lane: str | None = None,
    ) -> dict[str, Any]:
        """Resolve exact runnable pytest node IDs for managed targeted rerun (fail-closed)."""
        resolved_nodes: list[str] = []
        seen_nodes: set[str] = set()
        unknown_cases: list[dict[str, Any]] = []
        missing_case_ids: list[str] = []
        lanes: list[str] = []
        seen_lanes: set[str] = set()

        def _add_node(nid: str) -> None:
            s = nid.strip()
            if s and not is_synthetic_unknown_nodeid(s) and s not in seen_nodes:
                seen_nodes.add(s)
                resolved_nodes.append(s)

        def _add_lane(ln: str | None) -> None:
            if ln and ln not in seen_lanes:
                seen_lanes.add(ln)
                lanes.append(ln)

        for raw_nid in nodeids:
            _add_node(str(raw_nid))

        with self.db.read() as conn:
            has_tables = _table_exists(conn)
            for cid in case_ids:
                if not has_tables:
                    missing_case_ids.append(cid)
                    continue
                row = conn.execute(
                    "SELECT case_id, nodeid, status, message FROM test_failure_cases "
                    "WHERE project_id = ? AND case_id = ?",
                    (project_id, cid),
                ).fetchone()
                if row is None:
                    missing_case_ids.append(cid)
                    continue
                lane_row = conn.execute(
                    "SELECT lane FROM test_failure_occurrences WHERE project_id = ? AND case_id = ? "
                    "ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
                    (project_id, cid),
                ).fetchone()
                if lane_row is not None:
                    _add_lane(str(lane_row["lane"]))
                if is_synthetic_unknown_nodeid(str(row["nodeid"])):
                    unknown_cases.append(
                        {"case_id": row["case_id"], "nodeid": row["nodeid"], "message": row["message"]}
                    )
                else:
                    _add_node(str(row["nodeid"]))

            if (run_id is not None or task_id is not None) and has_tables:
                preds = ["project_id = ?", "outcome IN ('failed', 'unknown')"]
                params: list[Any] = [project_id]
                if run_id is not None:
                    preds.append("run_id = ?")
                    params.append(run_id)
                if task_id is not None:
                    preds.append("task_id = ?")
                    params.append(task_id)
                if lane is not None:
                    preds.append("lane = ?")
                    params.append(lane)
                occ_rows = conn.execute(
                    f"SELECT case_id, nodeid, lane, outcome, message FROM test_failure_occurrences "
                    f"WHERE {' AND '.join(preds)} ORDER BY occurred_at ASC, rowid ASC",
                    params,
                ).fetchall()
                for r in occ_rows:
                    _add_lane(str(r["lane"]))
                    if r["outcome"] == "unknown" or is_synthetic_unknown_nodeid(str(r["nodeid"])):
                        unknown_cases.append(
                            {"case_id": r["case_id"], "nodeid": r["nodeid"], "message": r["message"]}
                        )
                    else:
                        _add_node(str(r["nodeid"]))

        return {
            "nodeids": resolved_nodes,
            "unknown_cases": unknown_cases,
            "missing_case_ids": missing_case_ids,
            "lanes": lanes,
        }
