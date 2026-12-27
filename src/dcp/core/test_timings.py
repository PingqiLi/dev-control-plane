"""Rolling pytest file timings for deterministic, commit-aware shard planning."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass

from .contracts import StepResult

FileTimings = Mapping[str, Mapping[str, float]]
active_file_timings: ContextVar[FileTimings | None] = ContextVar("active_file_timings", default=None)


@dataclass(frozen=True)
class LaneHint:
    """Prior grouping for scheduling only. A passing hint is never evidence."""

    name: str
    argv: tuple[str, ...]
    passed: bool


active_lane_history: ContextVar[tuple[LaneHint, ...]] = ContextVar("active_lane_history", default=())


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'test_file_timings'"
    ).fetchone() is not None


def ensure_test_timings_schema(conn: sqlite3.Connection) -> None:
    if _table_exists(conn):
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS test_file_timings (
            project_id TEXT NOT NULL,
            lane_family TEXT NOT NULL,
            test_file TEXT NOT NULL,
            ewma_seconds REAL NOT NULL,
            prev_ewma_seconds REAL,
            last_commit_sha TEXT,
            max_seconds REAL NOT NULL,
            sample_count INTEGER NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL,
            PRIMARY KEY (project_id, lane_family, test_file)
        )
    """)


def normalize_lane_family(lane_name: str) -> str:
    if lane_name.startswith(("fast-shard-", "fast-domain-")):
        return "fast"
    if lane_name.startswith("integration-shard-"):
        return "integration"
    return lane_name


def record_step_file_timings(
    conn: sqlite3.Connection,
    project_id: str,
    steps: Sequence[StepResult],
    *,
    commit_sha: str,
    now: float,
    alpha: float = 0.35,
) -> None:
    ensure_test_timings_schema(conn)
    for step in steps:
        if step.cached or not isinstance(step.test_summary, dict):
            continue
        durations = step.test_summary.get("file_durations")
        if not durations:
            continue
        family = normalize_lane_family(step.name)
        # Freeze the pre-commit estimate across all shards and reruns of this commit.
        conn.executemany(
            """
            INSERT INTO test_file_timings
                (project_id, lane_family, test_file, ewma_seconds, last_commit_sha, max_seconds, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, lane_family, test_file) DO UPDATE SET
                prev_ewma_seconds = CASE WHEN last_commit_sha IS NOT excluded.last_commit_sha
                    THEN ewma_seconds ELSE prev_ewma_seconds END,
                last_commit_sha = excluded.last_commit_sha,
                ewma_seconds = ewma_seconds + ? * (excluded.ewma_seconds - ewma_seconds),
                max_seconds = max(max_seconds, excluded.max_seconds),
                sample_count = sample_count + 1,
                updated_at = excluded.updated_at
            """,
            ((project_id, family, path, sec, commit_sha, sec, now, alpha) for path, sec in durations.items()),
        )


def load_file_timings(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    lane_family: str | None = None,
    exclude_commit_sha: str | None = None,
) -> dict[str, float]:
    if not _table_exists(conn):
        return {}
    sql = """
        SELECT test_file, CASE WHEN last_commit_sha = ? THEN prev_ewma_seconds ELSE ewma_seconds END
        FROM test_file_timings WHERE project_id = ?
    """
    params = [exclude_commit_sha, project_id]
    if lane_family is not None:
        sql += " AND lane_family = ?"
        params.append(lane_family)
    return {path: seconds for path, seconds in conn.execute(sql, params) if seconds is not None}
