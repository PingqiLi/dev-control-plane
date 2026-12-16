"""SQLite changes for fenced release requests and owner generation invalidation."""


TASK_MESSAGES_SCHEMA = """(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    target_task_id TEXT,
    target_owner_thread TEXT,
    target_owner_gen INTEGER NOT NULL DEFAULT 0,
    target_harness TEXT,
    from_task_id TEXT,
    from_owner_gen INTEGER,
    from_principal TEXT NOT NULL,
    from_harness TEXT,
    from_thread TEXT,
    requested_paths_json TEXT, release_notified INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL CHECK (kind IN ('note','request','review_request','reply','commitment','reject','path_release_request','paths_released')),
    in_reply_to TEXT,
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL CHECK (length(CAST(body AS BLOB)) <= 16384),
    payload_sha256 TEXT NOT NULL,
    commitment_json TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending','delivered','acked','acknowledged','expired','suppressed')),
    delivery_state TEXT NOT NULL CHECK (delivery_state IN (
        'unclaimed','delivering','wake_enqueued','turn_started','start_unconfirmed',
        'uncertain','failed','hook_only','suppressed'
    )),
    delivery_claim_token TEXT,
    delivery_claimed_by TEXT,
    delivery_lease_until REAL,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    external_ref TEXT,
    last_delivery_error TEXT,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK (target_task_id IS NOT NULL OR (target_owner_thread IS NOT NULL AND target_harness IS NOT NULL))
)"""

# The colon keeps internal senders distinct from API principal slugs.
DEPENDENCY_SENDER = "dcp:dependency"
CONTINUATION_SENDER = "dcp:continuation"

# Unaddressed messages belong to the task inbox across claims. Session-addressed wakes
# additionally require the same owner generation. Terminal tasks accept neither.
LIVE_TASK_TARGET = (
    "EXISTS (SELECT 1 FROM tasks t WHERE t.project_id = task_messages.project_id "
    "AND t.task_id = task_messages.target_task_id AND t.state NOT IN ('done','cancelled') "
    f"AND (task_messages.from_principal != '{DEPENDENCY_SENDER}' OR t.state = 'ready') "
    "AND (task_messages.target_owner_thread IS NULL OR task_messages.target_harness IS NULL OR "
    "COALESCE(json_extract(t.context_json, '$.owner_gen'), 0) = task_messages.target_owner_gen))"
)

_V2_COLUMNS = (
    ("acknowledged_by", "TEXT"), ("acknowledged_at", "REAL"),
    ("from_model", "TEXT"), ("target_model", "TEXT"), ("target_host_id", "TEXT"),
    ("consumer_token", "TEXT"), ("consumer_until", "REAL"),
    ("sender_attested", "INTEGER NOT NULL DEFAULT 0"),
)


_ENDPOINT_COLUMNS = (
    ("runtime_state", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("active_subagents", "INTEGER NOT NULL DEFAULT 0"),
    ("state_updated_at", "REAL"),
    ("waiting_reason", "TEXT"),
)


def _messages_ready(conn):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='idx_coord_endpoint_expiry'").fetchone():
        return False
    columns = {row[1] for row in conn.execute("PRAGMA table_info(task_messages)")}
    return all(name in columns for name, _ in _V2_COLUMNS)


def coordination_v2_ready(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(coord_endpoints)")}
    return all(name in columns for name, _ in _ENDPOINT_COLUMNS) and _messages_ready(conn)


def ensure_coordination_v2_schema(conn):
    """Upgrade under the caller's write transaction, preserving sequence watermarks and indexes."""
    if not _messages_ready(conn):
        _upgrade_messages(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS coord_endpoints (
        project_id TEXT NOT NULL REFERENCES projects(project_id), host_id TEXT NOT NULL,
        harness TEXT NOT NULL, session_id TEXT NOT NULL, model TEXT, family TEXT,
        capabilities_json TEXT NOT NULL, expires_at REAL NOT NULL, updated_at REAL NOT NULL,
        PRIMARY KEY(project_id, harness, session_id))""")
    existing = {row[1] for row in conn.execute("PRAGMA table_info(coord_endpoints)")}
    for name, sql_type in _ENDPOINT_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE coord_endpoints ADD COLUMN {name} {sql_type}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_coord_endpoint_expiry ON coord_endpoints(expires_at)")


def _upgrade_messages(conn):
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'task_messages'").fetchone()[0]
    extended = ddl
    if "'review_request'" not in extended:
        extended = extended.replace("'request'", "'request','review_request'")
    if "'acked'" not in extended:
        extended = extended.replace("'acknowledged'", "'acked','acknowledged'")
    if extended != ddl:
        # SQLite cannot extend a CHECK constraint with ALTER COLUMN.
        indexes = list(conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name = 'task_messages' "
                                    "AND type IN ('index','trigger') AND sql IS NOT NULL"))
        high_water = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'task_messages'").fetchone()
        conn.execute(extended.replace("task_messages", "task_messages_v2", 1))
        conn.execute("INSERT INTO task_messages_v2 SELECT * FROM task_messages")
        conn.execute("DROP TABLE task_messages")
        conn.execute("ALTER TABLE task_messages_v2 RENAME TO task_messages")
        if high_water:
            conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'task_messages'", (high_water[0],))
        for index in indexes:
            conn.execute(index[0])
    existing = {row[1] for row in conn.execute("PRAGMA table_info(task_messages)")}
    for name, sql_type in _V2_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE task_messages ADD COLUMN {name} {sql_type}")
    if "acknowledged_at" not in existing:
        conn.execute("UPDATE task_messages SET state = 'acked', acknowledged_at = updated_at WHERE state = 'acknowledged'")
        conn.execute("UPDATE task_messages SET state = 'pending' WHERE state = 'suppressed' AND delivery_state = 'failed' "
                     f"AND expires_at > unixepoch() AND (target_task_id IS NULL OR {LIVE_TASK_TARGET})")
    conn.execute("DROP INDEX IF EXISTS idx_message_terminal_updated")
    conn.execute("CREATE INDEX idx_message_terminal_updated ON task_messages(updated_at) "
                 "WHERE state IN ('acked','acknowledged','expired','suppressed')")


def install_coordination_fences(conn):
    ensure_coordination_v2_schema(conn)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_message_path_waiter ON task_messages(project_id, target_task_id)
        WHERE kind = 'path_release_request' AND release_notified = 0
    """)
    conn.execute("DROP TRIGGER IF EXISTS task_ready_generation")
    # Fence owner loss in any state, as well as existing ready transitions.
    # Fence old deliveries in the very same UPDATE transaction for all of them.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_owner_generation AFTER UPDATE OF state, owner_thread ON tasks
        WHEN ((OLD.owner_thread IS NOT NULL AND NEW.owner_thread IS NULL) OR
              (NEW.state = 'ready' AND OLD.state != NEW.state AND
               (OLD.state != 'pending' OR json_extract(OLD.context_json, '$.owner_gen') IS NOT NULL))) AND
             COALESCE(json_extract(NEW.context_json, '$.owner_gen'), 0) <=
             COALESCE(json_extract(OLD.context_json, '$.owner_gen'), 0)
        BEGIN
            UPDATE tasks SET context_json = json_set(NEW.context_json, '$.owner_gen',
                COALESCE(json_extract(OLD.context_json, '$.owner_gen'), 0) + 1)
            WHERE project_id = NEW.project_id AND task_id = NEW.task_id;
        END
    """)
    # Some lifecycle transitions release first, then persist a previously loaded context.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_generation_floor AFTER UPDATE OF context_json ON tasks
        WHEN COALESCE(json_extract(NEW.context_json, '$.owner_gen'), 0) <
             COALESCE(json_extract(OLD.context_json, '$.owner_gen'), 0)
        BEGIN
            UPDATE tasks SET context_json = json_set(context_json, '$.owner_gen',
                MAX(json_extract(OLD.context_json, '$.owner_gen'), COALESCE(json_extract(context_json, '$.owner_gen'), 0)))
            WHERE project_id = NEW.project_id AND task_id = NEW.task_id;
        END
    """)


def migrate_harness_names(conn):
    from .harness_policy import ALIASES, BUILTINS

    for spelling, canonical in {**dict(zip(BUILTINS, BUILTINS)), **ALIASES}.items():
        for table, column in (("task_messages", "target_harness"), ("task_messages", "from_harness"),
                              ("resource_leases", "harness")):
            conn.execute(f"UPDATE {table} SET {column} = ? WHERE lower({column}) = ? AND {column} != ?",
                         (canonical, spelling, canonical))
        conn.execute("UPDATE tasks SET context_json = json_set(context_json, '$.last_owner_harness', ?) "
                     "WHERE lower(json_extract(context_json, '$.last_owner_harness')) = ? "
                     "AND json_extract(context_json, '$.last_owner_harness') != ?", (canonical, spelling, canonical))
