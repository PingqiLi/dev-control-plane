"""Incremental schema changes for queue access and storage maintenance."""
import sqlite3


def add_queue_indexes(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ops_runner_queue ON operations(project_id,state,kind,created_at,operation_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ops_local_queue ON operations(project_id,state,created_at,operation_id)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS prune_attempt_snapshot AFTER DELETE ON execution_attempts "
        "BEGIN DELETE FROM cas_pins WHERE owner_type='attempt_snapshot' AND owner_id=OLD.claim_token; END"
    )


def add_storage_governance_indexes(conn: sqlite3.Connection) -> None:
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_audit_expiry ON audit_log(created_at,seq)",
        "CREATE INDEX IF NOT EXISTS idx_audit_project_seq ON audit_log(project_id,seq)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_active ON tasks(project_id,state,priority,created_at,task_id)",
        "CREATE INDEX IF NOT EXISTS idx_verification_created ON verification_runs(project_id,created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled,next_run_at)",
        "CREATE TABLE IF NOT EXISTS staging_observations(repo TEXT, ref TEXT, oid TEXT, first_seen REAL,"
        " PRIMARY KEY(repo,ref,oid))",
        "CREATE TABLE IF NOT EXISTS schedule_dispatch(project_id TEXT,schedule_id TEXT,due_at REAL,"
        " kind TEXT NOT NULL,payload_json TEXT NOT NULL, PRIMARY KEY(project_id,schedule_id,due_at))",
    ):
        conn.execute(statement)
    from .test_failures import ensure_test_failures_schema

    ensure_test_failures_schema(conn)
