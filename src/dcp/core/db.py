"""Hot transactional SQLite state store with cold CAS offloading and complete pin tracking.

- Sets `PRAGMA synchronous = NORMAL` on EVERY connection (not just init).
- Non-reentrant `threading.Lock()` prevents nested-connection self-deadlocks.
- `event_dedup` separates delivery idempotency from coalesced events. `events.lease_until` bounds claims.
- `operations.lock_key` serializes operations across branch and migration chains.
- `cas_pins` tracks ALL CAS references (including verification step stdout/stderr logs).
- `merge_intents` records durable intent before ref mutation for crash recovery.
- `schedules` supports built-in periodic tasks (e.g. 300s GitHub discovery fallback).
- `tasks` & `path_leases` provide the deterministic multi-agent blackboard.
- `prune_terminal` cleans old events, event_dedup, operations, attempts, verification_runs,
  failed rows, and sweeps unpinned CAS under an enforced byte quota (`cas_max_bytes`).
"""

from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .storage_schema import add_queue_indexes, add_storage_governance_indexes
from .storage_roots import migrate_legacy_objects, snapshot_roots
from .storage_prune import BATCH_SIZE, delete_batch, prune_history
from .review_policy import review_pre_land_cfg
from .cas import ContentStore
from .coordination_schema import TASK_MESSAGES_SCHEMA, install_coordination_fences, migrate_harness_names
from .errors import ConflictError, ValidationError
from .schema import canonical_text, loads_strict_json

SCHEMA_VERSION = 12
APPLICATION_ID = 0x44435032  # "DCP2"
INLINE_THRESHOLD_BYTES = 2048
DEFAULT_CAS_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB default CAS quota

PRE_LAND_QUEUE = "pre_land_review_queue"
PRE_LAND_REPORT = "pre_land_review"
PRE_LAND_ATTEMPT = "pre_land_review_attempt"
_PRE_LAND_NAMESPACES = (PRE_LAND_QUEUE, PRE_LAND_REPORT, PRE_LAND_ATTEMPT)
LANE_CACHE_TTL_SECONDS = 30 * 86400

_TASKS_SCHEMA = """(
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT NOT NULL,
    title TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    state TEXT NOT NULL CHECK (state IN (
        'pending', 'ready', 'claimed', 'verifying', 'awaiting_acceptance', 'done', 'blocked', 'escalated', 'cancelled'
    )),
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    owned_paths_json TEXT NOT NULL DEFAULT '[]',
    acceptance_json TEXT NOT NULL DEFAULT '[]',
    context_json TEXT NOT NULL DEFAULT '{}',
    owner_thread TEXT,
    pr_aggregate TEXT,
    failure_count INTEGER NOT NULL DEFAULT 0,
    max_auto_retries INTEGER NOT NULL DEFAULT 3,
    escalation_reason TEXT,
    blocked_reason TEXT,
    defer_until REAL,
    claim_token TEXT,
    claim_lease_until REAL,
    local_number INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, task_id)
)
"""

_SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        project_id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        host TEXT NOT NULL,
        repository_id TEXT NOT NULL,
        repository_slug TEXT NOT NULL,
        adapter TEXT NOT NULL,
        config_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active', 'paused')),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(provider, host, repository_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_dedup (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        event_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        target_event_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (project_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_event_dedup_created ON event_dedup(created_at)",
    """
    CREATE TABLE IF NOT EXISTS events (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        event_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        coalesce_key TEXT,
        payload_sha256 TEXT NOT NULL,
        payload_inline TEXT,
        payload_cas_sha256 TEXT,
        source TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'succeeded', 'failed', 'coalesced')),
        coalesced_count INTEGER NOT NULL DEFAULT 1,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        claim_token TEXT,
        lease_until REAL,
        available_at REAL NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_error TEXT,
        PRIMARY KEY (project_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_runnable ON events(state, available_at, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_events_coalesce ON events(project_id, aggregate_key, coalesce_key, state)",
    "CREATE INDEX IF NOT EXISTS idx_events_lease ON events(state, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_events_updated ON events(state, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS operations (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        operation_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        lock_key TEXT,
        kind TEXT NOT NULL,
        payload_inline TEXT,
        payload_cas_sha256 TEXT,
        authority_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'queued', 'running', 'cancel_requested', 'uncertain',
            'succeeded', 'failed', 'cancelled'
        )),
        version INTEGER NOT NULL DEFAULT 1,
        attempts INTEGER NOT NULL DEFAULT 0,
        claim_token TEXT,
        worker_id TEXT,
        lease_until REAL,
        result_inline TEXT,
        result_cas_sha256 TEXT,
        error TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        available_at REAL NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, operation_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ops_claimable ON operations(state, available_at, created_at, project_id)",
    "CREATE INDEX IF NOT EXISTS idx_ops_aggregate ON operations(project_id, aggregate_key, state)",
    "CREATE INDEX IF NOT EXISTS idx_ops_lock ON operations(project_id, lock_key, state)",
    "CREATE INDEX IF NOT EXISTS idx_ops_lease ON operations(state, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_ops_updated ON operations(state, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS execution_attempts (
        project_id TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        attempt_no INTEGER NOT NULL,
        claim_token TEXT NOT NULL UNIQUE,
        worker_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'running', 'uncertain', 'succeeded', 'failed', 'cancelled'
        )),
        started_at REAL NOT NULL,
        lease_until REAL NOT NULL,
        ended_at REAL,
        result_cas_sha256 TEXT,
        error TEXT,
        PRIMARY KEY (project_id, operation_id, attempt_no),
        FOREIGN KEY (project_id, operation_id) REFERENCES operations(project_id, operation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS verification_runs (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        run_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        commit_sha TEXT NOT NULL,
        executor TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'passed', 'failed', 'uncertain')),
        summary_json TEXT NOT NULL,
        evidence_cas_sha256 TEXT,
        owner_id TEXT,
        boot_epoch TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, run_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vruns_lookup ON verification_runs(project_id, aggregate_key, commit_sha, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_vruns_updated ON verification_runs(status, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS lane_cache (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        lane_name TEXT NOT NULL,
        tree_sha TEXT NOT NULL,
        env_key TEXT NOT NULL,
        cmd_digest TEXT NOT NULL,
        run_id TEXT NOT NULL,
        commit_sha TEXT NOT NULL,
        result_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (project_id, lane_name, tree_sha, env_key, cmd_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cas_pins (
        owner_type TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (owner_type, owner_id, sha256)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cas_pins_sha ON cas_pins(sha256)",
    """
    CREATE TABLE IF NOT EXISTS merge_intents (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        intent_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        target_branch TEXT NOT NULL,
        expected_base_sha TEXT NOT NULL,
        source_commit TEXT NOT NULL,
        strategy TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'merged', 'failed', 'uncertain')),
        expected_result_sha TEXT,
        settlement_cas_sha256 TEXT,
        resulting_head_sha TEXT,
        error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, intent_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_merge_intents_state ON merge_intents(state, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS kv_state (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        namespace TEXT NOT NULL,
        key TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        value_inline TEXT,
        value_cas_sha256 TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, namespace, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pre_land_records (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        namespace TEXT NOT NULL,
        key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        status TEXT NOT NULL,
        task_id TEXT,
        operation_id TEXT,
        commit_sha TEXT,
        gated INTEGER NOT NULL,
        authors_json TEXT,
        lease_until REAL,
        visible_review INTEGER NOT NULL,
        would_block INTEGER NOT NULL,
        elapsed_s REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL,
        packet_sha256 TEXT,
        evidence_sha256 TEXT,
        version INTEGER NOT NULL,
        value_inline TEXT,
        value_cas_sha256 TEXT,
        PRIMARY KEY (project_id, namespace, key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pre_land_pin_owner ON pre_land_records(namespace,key)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_fp ON pre_land_records(project_id, fingerprint)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_claim ON pre_land_records(project_id, namespace, status, gated DESC, created_at, key)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_lease ON pre_land_records(project_id, namespace, status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_queue_page ON pre_land_records(project_id, namespace, created_at DESC, key)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_review_page ON pre_land_records(project_id, created_at DESC, namespace, key) WHERE visible_review",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_verdict ON pre_land_records(project_id, status, would_block) WHERE visible_review",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_duration ON pre_land_records(project_id, elapsed_s) WHERE visible_review",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_expiry ON pre_land_records(expires_at) WHERE expires_at IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_packet ON pre_land_records(project_id, packet_sha256) WHERE packet_sha256 IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_evidence ON pre_land_records(project_id, evidence_sha256) WHERE evidence_sha256 IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_updated ON pre_land_records(project_id, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_op ON pre_land_records(project_id, operation_id)",
    "CREATE INDEX IF NOT EXISTS idx_pre_land_task ON pre_land_records(project_id, task_id, commit_sha)",
    "CREATE INDEX IF NOT EXISTS idx_kv_namespace ON kv_state(namespace, project_id, key)",
    """
    CREATE TABLE IF NOT EXISTS wake_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        delivery_id TEXT NOT NULL,
        aggregate_key TEXT NOT NULL,
        target TEXT NOT NULL,
        payload_inline TEXT,
        payload_cas_sha256 TEXT,
        state TEXT NOT NULL CHECK (state IN ('pending', 'delivering', 'delivered', 'uncertain', 'failed')),
        claim_token TEXT,
        lease_until REAL,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(project_id, delivery_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wake_pending ON wake_outbox(state, created_at)",
    """
    CREATE TABLE IF NOT EXISTS operator_notifications (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id TEXT NOT NULL UNIQUE,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        task_id TEXT,
        event_kind TEXT NOT NULL,
        dedupe_key TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        channel TEXT NOT NULL DEFAULT 'operator_relay',
        subject TEXT NOT NULL,
        payload_inline TEXT,
        payload_cas_sha256 TEXT,
        state TEXT NOT NULL CHECK (state IN (
            'pending', 'delivering', 'submitted', 'uncertain', 'failed', 'suppressed'
        )),
        claim_token TEXT,
        claimed_by TEXT,
        lease_until REAL,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        available_at REAL NOT NULL,
        external_id TEXT,
        next_reconcile_at REAL,
        reconcile_attempts INTEGER NOT NULL DEFAULT 0,
        provider_id TEXT,
        last_http_status INTEGER,
        last_error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_op_notify_state ON operator_notifications(state, available_at, seq)",
    "CREATE INDEX IF NOT EXISTS idx_op_notify_proj_dedupe ON operator_notifications(project_id, dedupe_key, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_op_notify_task ON operator_notifications(project_id, task_id, state)",
    """
    CREATE TABLE IF NOT EXISTS schedules (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        schedule_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        interval_seconds REAL NOT NULL,
        payload_json TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        next_run_at REAL NOT NULL,
        last_run_at REAL,
        cursor_json TEXT,
        PRIMARY KEY (project_id, schedule_id)
    )
    """,
    f"CREATE TABLE IF NOT EXISTS tasks {_TASKS_SCHEMA}",
    "CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(project_id, state, priority, created_at)",
    """
    CREATE TABLE IF NOT EXISTS path_leases (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        path_prefix TEXT NOT NULL,
        task_id TEXT NOT NULL,
        owner_thread TEXT NOT NULL,
        acquired_at REAL NOT NULL,
        PRIMARY KEY (project_id, path_prefix, task_id),
        FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_path_leases_proj ON path_leases(project_id)",
    f"CREATE TABLE IF NOT EXISTS task_messages {TASK_MESSAGES_SCHEMA}",
    "CREATE INDEX IF NOT EXISTS idx_message_inbox ON task_messages(project_id, target_task_id, state, seq)",
    "CREATE INDEX IF NOT EXISTS idx_message_delivery ON task_messages(delivery_state, expires_at, seq)",
    "CREATE INDEX IF NOT EXISTS idx_message_reply ON task_messages(project_id, in_reply_to)",
    """
    CREATE TABLE IF NOT EXISTS resource_leases (
        physical_resource_id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        resource_key TEXT NOT NULL,
        holder_task_id TEXT NOT NULL,
        grant_token TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL CHECK (mode IN ('shared','exclusive')),
        guarantee TEXT NOT NULL CHECK (guarantee IN ('advisory','fenced')),
        fence_epoch INTEGER NOT NULL DEFAULT 0,
        owner_thread TEXT,
        owner_gen INTEGER NOT NULL DEFAULT 0,
        harness TEXT,
        reason TEXT NOT NULL DEFAULT '',
        expires_at REAL NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (physical_resource_id, project_id, resource_key, holder_task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_resource_key ON resource_leases(project_id, resource_key)",
    "CREATE INDEX IF NOT EXISTS idx_resource_expiry ON resource_leases(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS resource_epochs (
        physical_resource_id TEXT PRIMARY KEY,
        epoch INTEGER NOT NULL DEFAULT 0,
        holder_project_id TEXT,
        holder_task_id TEXT,
        holder_owner_gen INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        action TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT,
        diff_inline TEXT,
        diff_cas_sha256 TEXT,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_proj_time ON audit_log(project_id, created_at DESC, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(project_id, entity_type, entity_id, seq DESC)",
    """
    CREATE TABLE IF NOT EXISTS patrol_action_receipts (
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        action_key TEXT NOT NULL,
        dossier_sha256 TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        action_kind TEXT NOT NULL,
        target_task_id TEXT,
        claim_epoch TEXT,
        evidence_fingerprint TEXT,
        status TEXT NOT NULL,
        result_json TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, action_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_patrol_receipts_lookup ON patrol_action_receipts(project_id, finding_id, target_task_id, claim_epoch, action_kind, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_patrol_receipts_dossier ON patrol_action_receipts(project_id, dossier_sha256)",
)


class DatabaseBusyError(sqlite3.OperationalError):
    """A lock error that escaped a StateDB scope."""


def is_sqlite_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xff) in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY)
    message = str(exc).lower()
    return isinstance(exc, DatabaseBusyError) or "locked" in message or "busy" in message


def _close_conns_ref(conns: set[sqlite3.Connection], lock: threading.Lock) -> None:
    with lock:
        while conns:
            conns.pop().close()


class _CachedConnection:
    """Retire the connection when its thread exits or the cache is cleared."""

    def __init__(self, conn: sqlite3.Connection, conns: set[sqlite3.Connection], lock: threading.Lock):
        self.conn = conn
        self.close = weakref.finalize(self, self._release, conn, conns, lock)

    @staticmethod
    def _release(conn: sqlite3.Connection, conns: set[sqlite3.Connection], lock: threading.Lock) -> None:
        with lock:
            if conn in conns:
                conns.remove(conn)
                conn.close()


class StateDB:
    """Single-host SQLite state store paired with a race-free ContentStore."""

    def __init__(
        self,
        db_path: Path,
        *,
        cas: ContentStore | None = None,
        busy_timeout_ms: int = 30_000,
    ) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cas = cas if cas is not None else ContentStore(ContentStore.database_root(self.path))
        self.busy_timeout_ms = busy_timeout_ms
        self._write_lock = threading.Lock()
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._scope = threading.local()
        self._open_conns: set[sqlite3.Connection] = set()
        self._closed = False
        weakref.finalize(self, _close_conns_ref, self._open_conns, self._conns_lock)
        self._init_schema()
        if cas is None:
            migrate_legacy_objects(self)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            # Long-lived connections no longer checkpoint on every last close.
            conn.execute("PRAGMA wal_autocheckpoint = 32")
        except BaseException:
            conn.close()
            raise
        return conn

    def close(self) -> None:
        """Release idle connections. Active scopes retain theirs until they exit."""
        with self._conns_lock:
            old_cache = self._local
            self._local = threading.local()
            self._closed = True
        del old_cache  # Active scopes pin their entry until exit.

    def _get_thread_conn(self, local: threading.local | None = None) -> sqlite3.Connection:
        if local is None:
            local = self._local
        cached = getattr(local, "cached", None)
        connect = self._connect
        factory = getattr(connect, "__func__", connect)
        if cached is not None and cached.close.alive and not self._closed and local.factory is factory:
            try:
                # This property checks the SQLite handle without issuing SQL.
                _ = cached.conn.in_transaction
            except sqlite3.ProgrammingError:
                pass
            else:
                return cached.conn
        if cached is not None:
            cached.close()
        conn = connect()
        with self._conns_lock:
            self._open_conns.add(conn)
            if local is self._local:
                self._closed = False
        local.cached = _CachedConnection(conn, self._open_conns, self._conns_lock)
        local.factory = factory
        return conn

    @staticmethod
    def _schema_version(conn: sqlite3.Connection) -> int:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if app_id not in (0, APPLICATION_ID):
            raise ValidationError(f"database belongs to another application: {app_id:#x}")
        if not 0 <= version <= SCHEMA_VERSION:
            raise ValidationError(f"unsupported DCP schema version: {version}")
        if version >= 5:
            # Older writers stamped the header before rebuilding constraints. Restores
            # can likewise pair a current header with legacy tables. Check the actual
            # layout read-only, including the wake CHECK (its index name did not change).
            features = {
                "tasks": ("'awaiting_acceptance'", "claim_lease_until", "local_number"),
                "wake_outbox": ("'uncertain'",),
                "operator_notifications": ("next_reconcile_at", "reconcile_attempts"),
                "resource_leases": ("grant_token",),
                "verification_runs": ("owner_id", "boot_epoch"),
                "merge_intents": ("expected_result_sha", "settlement_cas_sha256") if version >= 6 else ("expected_result_sha",),
                "pre_land_records": (), "patrol_action_receipts": (),
                "resource_epochs": (), "task_messages": ("path_release_request" if version >= 8 else "target_owner_thread IS NOT NULL",),
            }
            marks = ",".join("?" for _ in features)
            layout = dict(conn.execute(
                f"SELECT name,sql FROM sqlite_schema WHERE type='table' AND name IN ({marks})", tuple(features),
            ))
            if any(name not in layout or any(token not in layout[name] for token in tokens)
                   for name, tokens in features.items()):
                return 2
        if version == 12 and not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name='prune_attempt_snapshot'"
        ).fetchone():
            return 11  # Early v12 databases installed the trigger only on their first runner claim.
        return version

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            version = self._schema_version(conn)
            if version == SCHEMA_VERSION:
                return
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("PRAGMA journal_mode = WAL")
            # Replacing the tasks parent table must not cascade into path_leases.
            # Validate foreign keys before committing the rebuilt schema.
            conn.execute("PRAGMA foreign_keys = OFF")
            while version < SCHEMA_VERSION:
                conn.execute("BEGIN IMMEDIATE")
                version = self._schema_version(conn)  # Another opener may have migrated first.
                header = conn.execute("PRAGMA user_version").fetchone()[0]
                # Initialize empty databases (and repair mis-stamped legacy layouts)
                # atomically. Upgrade valid intermediate versions one commit at a time.
                through_latest = header == 0 or header != version
                for target, migrate in self._migrations():
                    if target <= version:
                        continue
                    migrate(conn)
                    version = target
                    if not through_latest:
                        break
                if version != header or through_latest:
                    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _migrations(self) -> tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...]:
        # All historical v2 layouts converge before installing the mailbox indexes.
        return (
            (3, self._upgrade_legacy_schema),
            (4, self._add_message_indexes),
            (5, self._allow_session_addressed_messages),
            (6, self._add_merge_settlement),
            (7, self._install_board_health),
            (8, self._add_path_release_requests),
            (9, install_coordination_fences),
            (10, self._add_history_indexes),
            (11, add_storage_governance_indexes),
            (12, add_queue_indexes),
        )

    @staticmethod
    def _add_history_indexes(conn: sqlite3.Connection) -> None:
        for statement in (
            "CREATE INDEX IF NOT EXISTS idx_tasks_project_history ON tasks(project_id, updated_at DESC, task_id)",
            "CREATE INDEX IF NOT EXISTS idx_tasks_done_history ON tasks(project_id, updated_at DESC, task_id) "
            "WHERE state='done'",
            "CREATE INDEX IF NOT EXISTS idx_task_review_history ON tasks(project_id, updated_at DESC, task_id) "
            "WHERE json_type(context_json, '$.last_acceptance_review')='object'",
            "CREATE INDEX IF NOT EXISTS idx_vruns_project_history ON verification_runs(project_id, updated_at DESC, run_id)",
            "CREATE INDEX IF NOT EXISTS idx_delivered_history ON operations(project_id, updated_at DESC, operation_id) "
            "WHERE kind='deliver' AND state='succeeded'",
            "CREATE INDEX IF NOT EXISTS idx_delivery_history ON operations(project_id, updated_at DESC, operation_id) "
            "WHERE kind='deliver' AND state IN ('failed','succeeded')",
        ):
            conn.execute(statement)

    @staticmethod
    def _install_board_health(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ops_project_state ON operations(project_id, state, aggregate_key, lock_key)")
        conn.execute("DROP TABLE IF EXISTS patrol_reports")
        conn.execute("DELETE FROM kv_state WHERE namespace='patrol' AND key != 'event_seq'")

    @staticmethod
    def _add_merge_settlement(conn: sqlite3.Connection) -> None:
        if "settlement_cas_sha256" not in {r["name"] for r in conn.execute("PRAGMA table_info(merge_intents)")}:
            conn.execute("ALTER TABLE merge_intents ADD COLUMN settlement_cas_sha256 TEXT")

    @staticmethod
    def _add_message_indexes(conn: sqlite3.Connection) -> None:
        for statement in (
            "CREATE INDEX IF NOT EXISTS idx_message_project_seq ON task_messages(project_id, seq, expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_message_task_seq ON task_messages(project_id, target_task_id, seq, expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_message_active_expiry ON task_messages(expires_at, seq) "
            "WHERE state IN ('pending','delivered')",
            "CREATE INDEX IF NOT EXISTS idx_message_claim ON task_messages(state, delivery_state, delivery_lease_until, seq)",
            "CREATE INDEX IF NOT EXISTS idx_message_expiry ON task_messages(expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_message_terminal_updated ON task_messages(updated_at) "
            "WHERE state IN ('acknowledged','expired','suppressed')",
        ):
            conn.execute(statement)

    @staticmethod
    def _allow_session_addressed_messages(conn: sqlite3.Connection) -> None:
        """Allow session-addressed messages (nullable target_task_id) while preserving rows and seq."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'task_messages'"
        ).fetchone()
        if row is not None and "path_release_request" not in str(row["sql"] or ""):
            has_seq = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
            old_seq = 0
            if has_seq is not None:
                seq_row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'task_messages'"
                ).fetchone()
                old_seq = int(seq_row["seq"]) if seq_row else 0
            conn.execute("ALTER TABLE task_messages RENAME TO task_messages_legacy")
            for idx in (
                "idx_message_inbox", "idx_message_delivery", "idx_message_reply",
                "idx_message_project_seq", "idx_message_task_seq", "idx_message_thread_seq",
                "idx_message_active_expiry", "idx_message_claim", "idx_message_expiry",
                "idx_message_terminal_updated",
            ):
                conn.execute(f"DROP INDEX IF EXISTS {idx}")
            conn.execute(f"CREATE TABLE task_messages {TASK_MESSAGES_SCHEMA}")
            columns = ", ".join(r["name"] for r in conn.execute("PRAGMA table_info(task_messages_legacy)"))
            conn.execute(f"INSERT INTO task_messages ({columns}) SELECT {columns} FROM task_messages_legacy")
            # Preserve the AUTOINCREMENT high-water mark even if all legacy rows were pruned.
            if old_seq > 0:
                cur = conn.execute(
                    "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'task_messages'",
                    (old_seq,),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        "INSERT INTO sqlite_sequence(name, seq) VALUES ('task_messages', ?)",
                        (old_seq,),
                    )
            conn.execute("DROP TABLE task_messages_legacy")
            violation = conn.execute("PRAGMA foreign_key_check").fetchone()
            if violation:
                raise ValidationError(f"foreign key violation after task_messages migration: {tuple(violation)}")
        for statement in (
            "CREATE INDEX IF NOT EXISTS idx_message_inbox ON task_messages(project_id, target_task_id, state, seq)",
            "CREATE INDEX IF NOT EXISTS idx_message_delivery ON task_messages(delivery_state, expires_at, seq)",
            "CREATE INDEX IF NOT EXISTS idx_message_reply ON task_messages(project_id, in_reply_to)",
            "CREATE INDEX IF NOT EXISTS idx_message_thread_seq "
            "ON task_messages(project_id, target_owner_thread, target_harness, seq, expires_at)",
        ):
            conn.execute(statement)
        StateDB._add_message_indexes(conn)

    def _add_path_release_requests(self, conn):
        self._allow_session_addressed_messages(conn)
        install_coordination_fences(conn)
        migrate_harness_names(conn)

    def _upgrade_legacy_schema(self, conn: sqlite3.Connection) -> None:
        """Install missing base objects and normalize all historical unnumbered changes."""
        wake_schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'wake_outbox'"
        ).fetchone()
        rebuild_wakes = wake_schema is not None and "'uncertain'" not in wake_schema["sql"]
        if rebuild_wakes:
            # Preserve the original rows and AUTOINCREMENT high-water mark.
            conn.execute("ALTER TABLE wake_outbox RENAME TO wake_outbox_legacy")
            conn.execute("DROP INDEX IF EXISTS idx_wake_pending")

        self._ensure_tasks_awaiting_acceptance_state(conn)
        for stmt in _SCHEMA_SQL:
            conn.execute(stmt)

        if rebuild_wakes:
            columns = ", ".join(row["name"] for row in conn.execute("PRAGMA table_info(wake_outbox_legacy)"))
            conn.execute(f"INSERT INTO wake_outbox ({columns}) SELECT {columns} FROM wake_outbox_legacy")
            # Pruning may already have removed the highest issued sequence number.
            conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE("
                "(SELECT seq FROM sqlite_sequence WHERE name = 'wake_outbox_legacy'), 0)) "
                "WHERE name = 'wake_outbox'"
            )
            conn.execute("DROP TABLE wake_outbox_legacy")

        self._ensure_tasks_schema_upgrades(conn)
        self._ensure_runtime_schema_upgrades(conn)
        self._import_pre_land_kv(conn)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('writer_epoch', '1')")
        violation = conn.execute("PRAGMA foreign_key_check").fetchone()
        if violation:
            raise ValidationError(f"foreign key violation after schema migration: {tuple(violation)}")

    @staticmethod
    def _ensure_tasks_awaiting_acceptance_state(conn: sqlite3.Connection) -> None:
        """Idempotently migrate existing `tasks` CHECK constraint to permit `awaiting_acceptance`."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
        ).fetchone()
        if row is None or "'awaiting_acceptance'" in str(row["sql"] or ""):
            return
        conn.execute(f"CREATE TABLE tasks__migration {_TASKS_SCHEMA}")
        columns = ", ".join(row["name"] for row in conn.execute("PRAGMA table_info(tasks)"))
        conn.execute(f"INSERT INTO tasks__migration ({columns}) SELECT {columns} FROM tasks")
        conn.execute("DROP TABLE tasks")
        conn.execute("ALTER TABLE tasks__migration RENAME TO tasks")

    @staticmethod
    def _ensure_tasks_schema_upgrades(conn: sqlite3.Connection) -> None:
        """Idempotently add blocking & claim-lease columns and supporting indexes inside one write transaction."""
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for col_name, col_ddl in (
            ("blocked_reason", "TEXT"),
            ("defer_until", "REAL"),
            ("claim_token", "TEXT"),
            ("claim_lease_until", "REAL"),
            ("local_number", "INTEGER"),
        ):
            if col_name not in cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_blocked_defer ON tasks(project_id, state, defer_until)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_claim_lease ON tasks(project_id, state, claim_lease_until)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_local_number "
            "ON tasks(project_id, local_number) WHERE local_number IS NOT NULL"
        )

    @staticmethod
    def _ensure_runtime_schema_upgrades(conn: sqlite3.Connection) -> None:
        """Apply incremental runtime table upgrades within a single write transaction."""
        lease_cols = {row["name"] for row in conn.execute("PRAGMA table_info(resource_leases)")}
        if "grant_token" not in lease_cols:
            conn.execute("ALTER TABLE resource_leases ADD COLUMN grant_token TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE resource_leases SET grant_token = 'rgt-legacy-' || lower(hex(randomblob(12))) "
            "WHERE grant_token = ''"
        )
        vcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(verification_runs)").fetchall()}
        for col_name, col_ddl in (
            ("owner_id", "TEXT"),
            ("boot_epoch", "TEXT"),
        ):
            if col_name not in vcols:
                conn.execute(f"ALTER TABLE verification_runs ADD COLUMN {col_name} {col_ddl}")
        mcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(merge_intents)").fetchall()}
        if "expected_result_sha" not in mcols:
            conn.execute("ALTER TABLE merge_intents ADD COLUMN expected_result_sha TEXT")
        notify_cols = {r["name"] for r in conn.execute("PRAGMA table_info(operator_notifications)")}
        if "next_reconcile_at" not in notify_cols:
            conn.execute("ALTER TABLE operator_notifications ADD COLUMN next_reconcile_at REAL")
            # Older relays could retry an already accepted message. Recover it by receipt lookup.
            conn.execute(
                "UPDATE operator_notifications SET state = 'uncertain' "
                "WHERE state = 'pending' AND external_id != ''"
            )
        if "reconcile_attempts" not in notify_cols:
            conn.execute(
                "ALTER TABLE operator_notifications ADD COLUMN reconcile_attempts INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_op_notify_reconcile_due "
            "ON operator_notifications(COALESCE(next_reconcile_at, 0), seq) "
            "WHERE state = 'uncertain' AND external_id != ''"
        )

    @contextmanager
    def _connection(self, *, begin_write: bool = False) -> Iterator[_CachedConnection]:
        cached = getattr(self._scope, "active", None)
        outermost = cached is None
        try:
            for attempt in range(3):
                try:
                    if cached is None:
                        local = self._local
                        self._get_thread_conn(local)
                        self._scope.active = cached = local.cached
                        del local  # Pin just this entry, so close() can retire other threads.
                    if begin_write:
                        cached.conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if attempt == 2 or not is_sqlite_lock_error(exc):
                        raise
                    delay = (0.02, 0.05)[attempt]
                    time.sleep(random.uniform(delay / 2, delay))
            yield cached
        except sqlite3.DatabaseError as exc:
            if is_sqlite_lock_error(exc) and not isinstance(exc, DatabaseBusyError):
                busy = DatabaseBusyError(*exc.args)
                busy.__dict__.update(vars(exc))  # Preserve SQLite's extended error code and name.
                raise busy from exc
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if cached is not None and code in (
                sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_IOERR,
            ):
                cached.close()
            raise
        finally:
            if outermost and cached is not None:
                del self._scope.active

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as cached:
            conn = cached.conn
            in_transaction = conn.in_transaction
            try:
                yield conn
            finally:
                # Read callers can BEGIN a snapshot and rely on scope exit to end it.
                if not in_transaction and cached.close.alive:
                    try:
                        conn.rollback()
                    except sqlite3.ProgrammingError:
                        # The caller may already have closed the handle.
                        cached.close()
                    except sqlite3.Error:
                        cached.close()
                        raise

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        callbacks = []
        with self._write_lock, self._connection(begin_write=True) as cached:
            self._scope.after_commit = callbacks
            conn = cached.conn
            try:
                yield conn
            except BaseException:
                self._scope.after_commit = None
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    cached.close()
                raise
            try:
                conn.execute("COMMIT")
            except BaseException:
                cached.close()
                raise

            finally:
                self._scope.after_commit = None
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).warning("Post-commit callback failed", exc_info=True)

    def after_commit(self, callback: Callable[[], None]) -> None:
        """Run deferred work after this writer commits and releases the write lock."""
        callbacks = getattr(self._scope, "after_commit", None)
        if callbacks is None:
            raise RuntimeError("after_commit() requires an active db.write() transaction")
        callbacks.append(callback)

    @staticmethod
    def task_owner(conn: sqlite3.Connection, project_id: str, task_id: str) -> sqlite3.Row | None:
        """Read the public ownership snapshot in the caller's transaction."""
        return conn.execute(
            "SELECT state, owner_thread, claim_lease_until, "
            "COALESCE(json_extract(context_json, '$.owner_gen'), 0) AS owner_gen, "
            "json_extract(context_json, '$.last_owner_harness') AS harness "
            "FROM tasks WHERE project_id = ? AND task_id = ?", (project_id, task_id),
        ).fetchone()

    @staticmethod
    def thread_harnesses(conn: sqlite3.Connection, project_id: str, thread_id: str) -> list[str]:
        """Return distinct known harnesses for a session thread within one project."""
        rows = conn.execute(
            "SELECT DISTINCT harness FROM ("
            "  SELECT json_extract(context_json, '$.last_owner_harness') AS harness "
            "  FROM tasks WHERE project_id = ? "
            "    AND (owner_thread = ? OR json_extract(context_json, '$.last_owner_thread') = ?) "
            "  UNION "
            "  SELECT target_harness AS harness FROM task_messages "
            "  WHERE project_id = ? AND target_owner_thread = ? "
            "  UNION "
            "  SELECT from_harness AS harness FROM task_messages "
            "  WHERE project_id = ? AND from_thread = ?"
            ") WHERE harness IS NOT NULL AND harness != '' ORDER BY harness",
            (project_id, thread_id, thread_id, project_id, thread_id, project_id, thread_id),
        ).fetchall()
        return [str(r["harness"]) for r in rows]

    def writer_epoch(self) -> int:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'writer_epoch'").fetchone()
            return int(row["value"]) if row else 1

    def advance_writer_epoch(self, expected: int) -> int:
        with self.write() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'writer_epoch'").fetchone()
            current = int(row["value"]) if row else 1
            if current != expected:
                raise ConflictError(f"writer epoch mismatch: expected {expected}, current {current}")
            nxt = current + 1
            conn.execute("UPDATE meta SET value = ? WHERE key = 'writer_epoch'", (str(nxt),))
            return nxt

    # --- Hot/Cold helpers & explicit CAS pins ---

    def pack_json(self, value: Any) -> tuple[str | None, str | None]:
        if value is None:
            return None, None
        text = canonical_text(value)
        if len(text.encode("ascii")) <= INLINE_THRESHOLD_BYTES:
            return text, None
        ref = self.cas.put_bytes(text.encode("ascii"), media_type="application/json")
        return None, ref.sha256

    def publication_writer(self, owner: str) -> ContentStore:
        def protect(digest):
            with self.write() as conn:
                self.pin_cas(conn, "publication", owner, [digest])
        return self.cas.with_publication_pin(protect)

    def release_publication(self, owner: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM cas_pins WHERE owner_type='publication' AND owner_id=?", (owner,))

    @contextmanager
    def publication_scope(self, owner: str):
        """On failure, release pins after the caller's settlement transaction rolls back."""
        try:
            yield self.publication_writer(owner)
        except BaseException:
            try:
                self.release_publication(owner)
            except Exception:
                logging.getLogger(__name__).exception("Could not release publication pins for %s", owner)
            raise

    @staticmethod
    def transfer_publication(conn, owner, digests):
        """An expired staging lease must never publish a possibly collected object."""
        rows = conn.execute("DELETE FROM cas_pins WHERE owner_type='publication' AND owner_id=? RETURNING sha256",
                            (owner,)).fetchall()
        if not set(digests).issubset(row[0] for row in rows):
            raise ConflictError("CAS publication lease expired")

    @contextmanager
    def packed_write(self, value: Any, *, force_cold: bool = False):
        """Stage the cold value with a temporary GC root, then transfer ownership at commit."""
        text = canonical_text(value) if value is not None or force_cold else None
        if not force_cold and (text is None or len(text) <= INLINE_THRESHOLD_BYTES):
            with self.write() as conn:
                yield conn, (text, None)
            return
        owner = uuid.uuid4().hex
        with self.publication_scope(owner) as writer:
            digest = writer.put_bytes(text.encode("ascii"), media_type="application/json").sha256
            with self.write() as conn:
                self.transfer_publication(conn, owner, [digest])
                yield conn, (None, digest)

    def unpack_json(self, inline: str | None, cas_sha256: str | None) -> Any:
        if cas_sha256:
            return self.cas.get_json(cas_sha256)
        if inline is not None:
            return loads_strict_json(inline)
        return None

    def pin_cas(
        self,
        conn: sqlite3.Connection,
        owner_type: str,
        owner_id: str,
        digests: list[str | None] | tuple[str | None, ...],
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        for d in digests:
            if d:
                conn.execute(
                    "INSERT OR IGNORE INTO cas_pins(owner_type, owner_id, sha256, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (owner_type, owner_id, d, ts),
                )

    def _store_pre_land(self, conn, pid, namespace, key, value, version, ts, packed=None):
        job = namespace == PRE_LAND_QUEUE
        receipt = namespace == PRE_LAND_ATTEMPT
        item = value["report"] if receipt else value
        report = (item.get("report") or {}) if job else item
        fp = item.get("fingerprint", key)
        status = item["status"] if job else report["verdict"]
        # A historical report without recorded_at sorts behind dated reports.
        created = item.get("created_at", ts) if job else report.get("recorded_at", 0)
        updated = item.get("updated_at", ts) if job else ts
        expires = None
        if not job or status in ("completed", "failed"):
            cfg = conn.execute(
                "SELECT json_extract(config_json, '$.config') FROM projects "
                "WHERE project_id=?", (pid,),
            ).fetchone()
            cfg = review_pre_land_cfg(loads_strict_json(cfg[0]) if cfg and cfg[0] else {})
            ttl = cfg.get("job_ttl_seconds", 86400)
            if receipt and cfg.get("mode") == "gated":
                ttl = max(ttl, cfg.get("timeout_seconds", 300))
            if job:
                completed = item.get("completed_at")
            elif receipt:
                completed = ts  # Receipt retention starts at publication.
            else:
                completed = report.get("recorded_at")
            expires = value.get("expires_at")
            if expires is None:
                expires = (updated if completed is None else completed) + ttl
        if namespace == PRE_LAND_REPORT:
            # Old SQL readers still enumerate cache keys. Share a single cold summary
            # with their point-readable KV reference, including frozen rejection aliases.
            inline, digest = packed or (None, self.cas.put_json(value).sha256)
            conn.execute(
                "INSERT OR REPLACE INTO kv_state(project_id,namespace,key,version,value_cas_sha256,updated_at) "
                "VALUES (?,?,?,?,?,?)", (pid, namespace, key, version, digest, ts),
            )
        else:
            inline, digest = packed or self.pack_json(value)
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", (pid, namespace, key))
        conn.execute(
            "INSERT OR REPLACE INTO pre_land_records(project_id,namespace,key,fingerprint,status,task_id,"
            "operation_id,commit_sha,gated,authors_json,lease_until,visible_review,would_block,elapsed_s,created_at,"
            "updated_at,expires_at,packet_sha256,evidence_sha256,version,value_inline,value_cas_sha256) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, namespace, key, fp, status, item.get("task_id"), item.get("operation_id"),
             item.get("commit_sha"), item.get("mode") == "gated", canonical_text(item.get("authors", [])) if job else None,
             item.get("lease_until"),
             receipt or (not job and key == fp), bool(report.get("would_block")), report.get("elapsed_s"),
             created, updated, expires, item.get("task_packet_cas_sha256"), report.get("cas_sha256"),
             version, inline, digest),
        )

    def _import_pre_land_kv(self, conn):
        # Materialize keys before moving rows out of the source index. Versions survive
        # upgrade, and repeating the migration never resurrects a superseded attempt.
        rows = conn.execute(
            "SELECT k.project_id,k.namespace,k.key FROM kv_state k WHERE k.namespace IN (?,?,?) "
            "AND NOT EXISTS (SELECT 1 FROM pre_land_records r WHERE "
            "(r.project_id,r.namespace,r.key)=(k.project_id,k.namespace,k.key) AND r.version>=k.version)",
            _PRE_LAND_NAMESPACES,
        ).fetchall()
        for pid, namespace, key in rows:
            row = conn.execute("SELECT * FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                               (pid, namespace, key)).fetchone()
            value = self.unpack_json(row["value_inline"], row["value_cas_sha256"])
            self._store_pre_land(conn, pid, namespace, key, value, row["version"], row["updated_at"])

    def reusable_pre_land_report(self, conn, pid, fingerprint, now):
        row = conn.execute(
            "SELECT value_inline,value_cas_sha256 FROM pre_land_records WHERE project_id=? "
            "AND namespace=? AND key=? AND status IN ('pass','reject') AND expires_at>?",
            (pid, PRE_LAND_REPORT, fingerprint, now),
        ).fetchone()
        return self.unpack_json(*row) if row else None

    def reusable_pre_land_pass_candidates(self, conn, pid, task_id, commit_sha, now, *, limit=20):
        rows = conn.execute(
            "SELECT value_inline,value_cas_sha256 FROM pre_land_records WHERE project_id=? "
            "AND namespace=? AND task_id=? AND commit_sha=? AND status='pass' AND expires_at>? "
            "ORDER BY created_at DESC LIMIT ?", (pid, PRE_LAND_REPORT, task_id, commit_sha, now, limit),
        )
        return [self.unpack_json(*row) for row in rows]

    def kv_get_in_tx(
        self, conn: sqlite3.Connection, project_id: str, namespace: str, key: str
    ) -> tuple[int, Any] | None:
        if namespace in _PRE_LAND_NAMESPACES:
            row = conn.execute(
                "SELECT version,value_inline,value_cas_sha256 FROM pre_land_records "
                "WHERE project_id=? AND namespace=? AND key=?", (project_id, namespace, key),
            ).fetchone()
            if row:
                return row["version"], self.unpack_json(row["value_inline"], row["value_cas_sha256"])
        row = conn.execute(
            "SELECT version, value_inline, value_cas_sha256 FROM kv_state "
            "WHERE project_id = ? AND namespace = ? AND key = ?",
            (project_id, namespace, key),
        ).fetchone()
        if row is None:
            return None
        return int(row["version"]), self.unpack_json(row["value_inline"], row["value_cas_sha256"])

    def kv_cas_put_in_tx(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        namespace: str,
        key: str,
        value: Any,
        *,
        packed: tuple[str | None, str | None] | None = None,
        expected_version: int | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)
        if namespace not in _PRE_LAND_NAMESPACES:
            return self.put_packed_kv_in_tx(conn, project_id, namespace, key, packed or self.pack_json(value),
                                            expected_version=expected_version, now=ts)
        row = conn.execute(
            "SELECT version FROM pre_land_records WHERE project_id = ? AND namespace = ? AND key = ?",
            (project_id, namespace, key),
        ).fetchone()
        if row is None:
            row = conn.execute("SELECT version FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                               (project_id, namespace, key)).fetchone()
        current = int(row["version"]) if row is not None else 0
        if expected_version is not None and current != expected_version:
            raise ConflictError(
                f"kv version conflict for {namespace}/{key}: expected {expected_version}, got {current}"
            )
        nxt = current + 1
        self._store_pre_land(conn, project_id, namespace, key, value, nxt, ts, packed)
        return nxt

    def kv_get(self, project_id: str, namespace: str, key: str) -> tuple[int, Any] | None:
        with self.read() as conn:
            return self.kv_get_in_tx(conn, project_id, namespace, key)

    def kv_cas_put(
        self,
        project_id: str,
        namespace: str,
        key: str,
        value: Any,
        *,
        expected_version: int | None = None,
        now: float | None = None,
    ) -> int:
        with self.packed_write(value, force_cold=namespace == PRE_LAND_REPORT) as (conn, packed):
            return self.kv_cas_put_in_tx(conn, project_id, namespace, key, value,
                                         expected_version=expected_version, now=now, packed=packed)

    @staticmethod
    def put_packed_kv_in_tx(
        conn: sqlite3.Connection, project_id: str, namespace: str, key: str, packed: tuple[str | None, str | None],
        *, expected_version: int | None = None, now: float | None = None,
    ) -> int:
        """Commit an ordinary KV value staged by pack_json before acquiring the write lock."""
        ts = time.time() if now is None else now
        inline, cas_sha = packed
        row = conn.execute(
            "SELECT version FROM kv_state WHERE project_id = ? AND namespace = ? AND key = ?",
            (project_id, namespace, key),
        ).fetchone()
        current = int(row["version"]) if row is not None else 0
        if expected_version is not None and current != expected_version:
            raise ConflictError(
                f"kv version conflict for {namespace}/{key}: expected {expected_version}, got {current}"
            )
        nxt = current + 1
        if row is None:
            conn.execute(
                "INSERT INTO kv_state(project_id, namespace, key, version, "
                "value_inline, value_cas_sha256, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project_id, namespace, key, nxt, inline, cas_sha, ts),
            )
        else:
            conn.execute(
                "UPDATE kv_state SET version = ?, value_inline = ?, "
                "value_cas_sha256 = ?, updated_at = ? "
                "WHERE project_id = ? AND namespace = ? AND key = ?",
                (nxt, inline, cas_sha, ts, project_id, namespace, key),
            )
        return nxt

    # --- Transactional Patrol Event Watermark, Action Receipts ---

    def get_patrol_event_seq(self, project_id: str, *, conn: sqlite3.Connection | None = None) -> int:
        def _read(c: sqlite3.Connection) -> int:
            kv = self.kv_get_in_tx(c, project_id, "patrol", "event_seq")
            if kv is None or not isinstance(kv[1], dict):
                return 0
            try:
                return max(0, int(kv[1].get("seq") or 0))
            except (TypeError, ValueError):
                return 0

        if conn is not None:
            return _read(conn)
        with self.read() as rconn:
            return _read(rconn)

    def bump_patrol_event_seq(
        self,
        project_id: str,
        *,
        reason: str = "",
        now: float | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)

        def _bump(c: sqlite3.Connection) -> int:
            cur = self.get_patrol_event_seq(project_id, conn=c)
            nxt = cur + 1
            self.kv_cas_put_in_tx(
                c,
                project_id,
                "patrol",
                "event_seq",
                {"seq": nxt, "last_reason": str(reason or "")[:120], "updated_at": ts},
                now=ts,
            )
            return nxt

        if conn is not None:
            return _bump(conn)
        with self.write() as wconn:
            return _bump(wconn)

    @staticmethod
    def _row_to_patrol_receipt(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "project_id": str(row["project_id"]),
            "action_key": str(row["action_key"]),
            "dossier_sha256": str(row["dossier_sha256"]),
            "finding_id": str(row["finding_id"]),
            "action_kind": str(row["action_kind"]),
            "target_task_id": row["target_task_id"],
            "claim_epoch": row["claim_epoch"],
            "evidence_fingerprint": row["evidence_fingerprint"],
            "status": str(row["status"]),
            "result": loads_strict_json(row["result_json"]),
            "actor": str(row["actor"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def get_patrol_action_receipt(
        self,
        project_id: str,
        action_key: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        def _q(c: sqlite3.Connection) -> dict[str, Any] | None:
            row = c.execute(
                "SELECT * FROM patrol_action_receipts WHERE project_id = ? AND action_key = ?",
                (project_id, action_key),
            ).fetchone()
            return self._row_to_patrol_receipt(row) if row is not None else None

        if conn is not None:
            return _q(conn)
        with self.read() as rconn:
            return _q(rconn)

    def record_patrol_action_receipt(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        action_key: str,
        dossier_sha256: str,
        finding_id: str,
        action_kind: str,
        target_task_id: str | None = None,
        claim_epoch: str | None = None,
        evidence_fingerprint: str | None = None,
        status: str,
        result: dict[str, Any],
        actor: str,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically persist a patrol action receipt inside caller's SQLite write tx."""
        ts = time.time() if now is None else float(now)
        cur = conn.execute(
            "INSERT OR IGNORE INTO patrol_action_receipts("
            "project_id, action_key, dossier_sha256, finding_id, action_kind, target_task_id, "
            "claim_epoch, evidence_fingerprint, status, result_json, actor, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                str(action_key),
                str(dossier_sha256 or ""),
                str(finding_id or ""),
                str(action_kind or ""),
                str(target_task_id) if target_task_id else None,
                str(claim_epoch) if claim_epoch else None,
                str(evidence_fingerprint) if evidence_fingerprint else None,
                str(status),
                canonical_text(result),
                str(actor or "patrol"),
                ts,
                ts,
            ),
        )
        inserted = cur.rowcount > 0
        row = conn.execute(
            "SELECT * FROM patrol_action_receipts WHERE project_id = ? AND action_key = ?",
            (project_id, action_key),
        ).fetchone()
        assert row is not None
        return self._row_to_patrol_receipt(row), inserted

    def append_audit(
        self,
        *,
        project_id: str,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str,
        reason: str | None = None,
        diff: Any = None,
        now: float | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Append an immutable audit log record with hot/cold CAS offloading for large diffs."""
        ts = time.time() if now is None else now
        def _insert(c, packed) -> int:
            diff_inline, diff_cas = packed
            cur = c.execute(
                "INSERT INTO audit_log("
                "project_id, entity_type, entity_id, action, actor, reason, "
                "diff_inline, diff_cas_sha256, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id,
                    entity_type,
                    entity_id,
                    action,
                    actor,
                    reason,
                    diff_inline,
                    diff_cas,
                    ts,
                ),
            )
            return int(cur.lastrowid or 0)

        if conn is not None:
            return _insert(conn, self.pack_json(diff))
        with self.packed_write(diff) as (wconn, packed):
            return _insert(wconn, packed)

    def list_audit(
        self,
        project_id: str,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        action: str | None = None,
        after_seq: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return newest records first, or consume records after a cursor oldest first."""
        clauses, params = ["project_id = ?"], [project_id]
        for col, val in (("entity_type", entity_type), ("entity_id", entity_id), ("action", action)):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        if after_seq is not None:
            clauses.append("seq > ?")
            params.append(int(after_seq))
        order = "DESC" if after_seq is None else "ASC"
        params.append(max(1, min(int(limit), 500)))
        sql = f"SELECT * FROM audit_log WHERE {' AND '.join(clauses)} ORDER BY seq {order} LIMIT ?"
        with self.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "audit_id": int(r["seq"]), "project_id": str(r["project_id"]),
                "entity_type": str(r["entity_type"]), "entity_id": str(r["entity_id"]),
                "action": str(r["action"]), "actor": str(r["actor"]), "reason": r["reason"],
                "diff": self.unpack_json(r["diff_inline"], r["diff_cas_sha256"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def _pending_settlements(self, conn):
        # Settlement writes can succeed in either store independently.
        for pid, tid, doc in conn.execute(
            "SELECT project_id,task_id,context_json FROM tasks "
            "WHERE json_type(context_json,'$.merged_pending_settlement')='object'"
        ):
            context = loads_strict_json(doc)
            yield pid, tid, context["merged_pending_settlement"].get("operation_id"), context
        for row in conn.execute(
            "SELECT project_id,key,value_inline,value_cas_sha256 FROM kv_state WHERE namespace='merged_pending_settlement'"
        ):
            pending = self.unpack_json(row["value_inline"], row["value_cas_sha256"])
            tid, _, oid = row["key"].partition(":")
            yield row["project_id"], pending.get("task_id", tid), pending.get("operation_id", oid), pending

    def _pre_land_sources(self, conn, settlements):
        """Include the terminal operation behind an outstanding settlement receipt."""
        yield from settlements
        settling = {(pid, oid) for pid, _, oid, _ in settlements if oid}
        active = conn.execute(
            "SELECT * FROM operations WHERE state IN ('queued','running','cancel_requested','uncertain')"
        )
        for row in active:
            settling.discard((row["project_id"], row["operation_id"]))
            yield from self._operation_documents(row)
        for pid, oid in settling:
            row = conn.execute("SELECT * FROM operations WHERE project_id=? AND operation_id=?", (pid, oid)).fetchone()
            if row:
                yield from self._operation_documents(row)

    def _operation_documents(self, row):
        payload = self.unpack_json(row["payload_inline"], row["payload_cas_sha256"])
        aggregate = row["aggregate_key"]
        tid = aggregate[5:] if aggregate.startswith("task:") else None
        if isinstance(payload, dict):
            tid = payload.get("task_id") or tid
        yield row["project_id"], tid, row["operation_id"], payload
        if row["result_inline"] or row["result_cas_sha256"]:
            yield row["project_id"], None, None, self.unpack_json(row["result_inline"], row["result_cas_sha256"])

    @staticmethod
    def _json_reference_fields(value):
        if isinstance(value, dict):
            for name, child in value.items():
                if isinstance(child, str):
                    yield name, child
                else:
                    yield from StateDB._json_reference_fields(child)
        elif isinstance(value, list):
            for child in value:
                yield from StateDB._json_reference_fields(child)

    def _prune_pre_land(self, conn, current, settlements):
        self._import_pre_land_kv(conn)
        # A fingerprint links the queue row, cache aliases and all attempt receipts.
        # Older local reports have only the task and candidate commit to link them.
        conn.execute("CREATE TEMP TABLE live_reviews(project_id,fingerprint, PRIMARY KEY(project_id,fingerprint))")
        mark = "INSERT OR IGNORE INTO live_reviews SELECT project_id,fingerprint FROM pre_land_records WHERE project_id=? AND "
        for pid, tid, oid, doc in self._pre_land_sources(conn, settlements):
            if oid:
                conn.execute(mark + "operation_id=?", (pid, oid))
            if isinstance(tid, str):
                pending = doc.get("merged_pending_settlement") if isinstance(doc, dict) else None
                snapshot = pending if isinstance(pending, dict) else doc
                commit = snapshot.get("commit_sha") if isinstance(snapshot, dict) else None
                if isinstance(commit, str):
                    conn.execute(mark + "task_id=? AND (commit_sha=? OR commit_sha IS NULL)", (pid, tid, commit))
                else:
                    conn.execute(mark + "task_id=?", (pid, tid))
            for name, value in self._json_reference_fields(doc):
                if name in ("fingerprint", "pre_land_review_fingerprint", "review_fingerprint", "attempt_id"):
                    conn.execute("INSERT OR IGNORE INTO live_reviews VALUES (?,?)", (pid, value))
                    conn.execute(mark + "namespace IN (?,?) AND key=?", (pid, PRE_LAND_REPORT, PRE_LAND_ATTEMPT, value))
                elif name == "cas_sha256" or name.endswith("_cas_sha256"):
                    conn.execute(mark + "(packet_sha256=? OR evidence_sha256=?)", (pid, value, value))

        removed = conn.execute(
            "DELETE FROM pre_land_records WHERE rowid IN (SELECT rowid FROM pre_land_records WHERE expires_at<=? "
            "AND (project_id,fingerprint) NOT IN (SELECT project_id,fingerprint FROM live_reviews) LIMIT ?) "
            "RETURNING project_id,namespace,key", (current, BATCH_SIZE),
        ).fetchall()
        counts = dict.fromkeys(_PRE_LAND_NAMESPACES, 0)
        for pid, ns, key in removed:
            if ns == PRE_LAND_REPORT:
                conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?", (pid, ns, key))
            counts[ns] += 1
        # Legacy pins are not project-qualified. Keep superseded evidence while
        # a live owner may still hold that version of a review in memory.
        conn.execute(
            "DELETE FROM cas_pins WHERE owner_type IN (?,?,?) AND NOT EXISTS ("
            "SELECT 1 FROM pre_land_records r WHERE r.namespace=cas_pins.owner_type AND r.key=cas_pins.owner_id "
            "AND (cas_pins.sha256 IN (r.packet_sha256,r.evidence_sha256) OR "
            "(r.project_id,r.fingerprint) IN (SELECT project_id,fingerprint FROM live_reviews)))", _PRE_LAND_NAMESPACES,
        )
        conn.execute("DROP TABLE temp.live_reviews")
        return counts

    def active_cas_digests(self) -> set[str]:
        """Collect all CAS digests referenced by live rows AND explicit `cas_pins`."""
        with self.read() as conn:
            conn.execute("BEGIN")
            return snapshot_roots(conn, self.cas)

    @staticmethod
    def prune_resource_epochs(conn: sqlite3.Connection, cutoff: float, current: float) -> None:
        delete_batch(
            conn, "resource_epochs", "updated_at < ? AND NOT EXISTS ("
            "SELECT 1 FROM resource_leases l WHERE l.physical_resource_id = resource_epochs.physical_resource_id "
            "AND l.expires_at > ?)",
            (cutoff, current),
        )

    def prune_terminal(
        self,
        *,
        older_than_seconds: float = 14 * 86400,
        failed_older_than_seconds: float = 30 * 86400,
        cas_max_bytes: int = DEFAULT_CAS_MAX_BYTES,
        min_grace_seconds: float = 3600.0,
        now: float | None = None,
        sweep_cas: bool = True,
    ) -> dict[str, int]:
        """Prune old terminal & aged failed rows across all tables, vacuum, and sweep CAS."""
        current = time.time() if now is None else now
        cutoff = current - older_than_seconds
        failed_cutoff = current - failed_older_than_seconds
        with self.write() as conn:
            settlements = list(self._pending_settlements(conn))
            pre_land = self._prune_pre_land(conn, current, settlements)
        counts = prune_history(self, current, cutoff, failed_cutoff, min_grace_seconds)
        with self._write_lock, self.read() as conn:
            conn.execute("PRAGMA incremental_vacuum(128)")
        cas_result = self.cas.sweep(
            pinned_provider=self.active_cas_digests,
            max_age_seconds=older_than_seconds,
            max_total_bytes=cas_max_bytes,
            min_grace_seconds=min_grace_seconds,
            now=current,
        ) if sweep_cas else {}
        return {
            **counts,
            "pruned_pre_land_jobs": pre_land[PRE_LAND_QUEUE],
            "pruned_pre_land_reports": pre_land[PRE_LAND_REPORT],
            "pruned_pre_land_attempts": pre_land[PRE_LAND_ATTEMPT],
            **cas_result,
        }

    def checkpoint(self, *, reclaim: bool = False) -> dict[str, int]:
        with self.read() as conn:
            values = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            # Reclaim a large fully-checkpointed file only during periodic maintenance.
            # A newly arrived reader/writer must not stall while waiting for TRUNCATE.
            wal = Path(str(self.path) + "-wal")
            try:
                wal_bytes = wal.stat().st_size
            except FileNotFoundError:
                wal_bytes = 0
            if reclaim and values[0] == 0 and values[1] == values[2] and wal_bytes >= 64 << 20:
                timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                conn.execute("PRAGMA busy_timeout=0")
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                finally:
                    conn.execute(f"PRAGMA busy_timeout={timeout}")
        return dict(zip(("busy", "log", "checkpointed"), values))

    def db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.path}{suffix}")
            if p.is_file():
                total += p.stat().st_size
        return total
