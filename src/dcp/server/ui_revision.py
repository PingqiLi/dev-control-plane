"""Transaction-local invalidation of the browser's project board snapshot."""

import os

from ..core.db import StateDB


def _changed(columns: str) -> str:
    return " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns.split())


def _revision_triggers() -> dict[str, str]:
    definitions = {"board_revision_projects_insert": """CREATE TRIGGER board_revision_projects_insert
        AFTER INSERT ON projects BEGIN
            INSERT OR IGNORE INTO kv_state(project_id, namespace, key, updated_at)
            VALUES(NEW.project_id, 'ui', 'board_revision', 0);
        END"""}

    def trigger(table: str, event: str, condition: str = "1", timing: str = "AFTER") -> None:
        row = "OLD" if event == "DELETE" else "NEW"
        name = f"board_revision_{table}_{event.lower()}"
        definitions[name] = f"""CREATE TRIGGER {name} {timing} {event} ON {table}
            WHEN {condition} BEGIN
                UPDATE kv_state SET version = version + 1 WHERE project_id = {row}.project_id
                AND namespace = 'ui' AND key = 'board_revision';
            END"""

    trigger("projects", "UPDATE", _changed("config_json state repository_slug adapter"))
    for table, columns in {
        "tasks": "title priority state depends_on_json owned_paths_json acceptance_json owner_thread "
                 "pr_aggregate failure_count max_auto_retries escalation_reason blocked_reason defer_until "
                 "claim_token local_number",
        "operations": "kind state result_inline result_cas_sha256 error cancel_requested worker_id attempts "
                      "payload_inline payload_cas_sha256 aggregate_key lock_key available_at",
        "verification_runs": "status summary_json evidence_cas_sha256 owner_id boot_epoch",
        "path_leases": "owner_thread path_prefix task_id acquired_at",
        "resource_leases": "holder_task_id grant_token owner_thread owner_gen fence_epoch mode guarantee expires_at",
        "patrol_action_receipts": "",
        "operator_notifications": "",
    }.items():
        changed = _changed(columns) if columns else "1"
        if table == "tasks":
            changed += (" OR json_remove(OLD.context_json,'$.last_heartbeat_at') "
                        "IS NOT json_remove(NEW.context_json,'$.last_heartbeat_at')")
        elif table == "operations":
            changed = f"(OLD.kind != 'patrol' OR NEW.kind != 'patrol') AND ({changed})"
        for event in ("INSERT", "UPDATE", "DELETE"):
            condition = changed if event == "UPDATE" else "1"
            if table == "operations" and event != "UPDATE":
                row = "OLD" if event == "DELETE" else "NEW"
                condition = f"{row}.kind != 'patrol' AND ({condition})"
            trigger(table, event, condition)

    # Queue renewals use INSERT OR REPLACE. Inspect the old indexed row before SQLite replaces it.
    preland = "status task_id operation_id commit_sha gated visible_review would_block evidence_sha256"
    same = " AND ".join(f"{c} IS NEW.{c}" for c in preland.split())
    trigger("pre_land_records", "INSERT",
            "NEW.namespace != 'pre_land_review_queue' OR NOT EXISTS (SELECT 1 FROM pre_land_records "
            f"WHERE project_id=NEW.project_id AND namespace=NEW.namespace AND key=NEW.key AND {same})",
            timing="BEFORE")
    trigger("pre_land_records", "UPDATE", _changed(preland))
    trigger("pre_land_records", "DELETE")

    for event in ("INSERT", "UPDATE", "DELETE"):
        row = "OLD" if event == "DELETE" else "NEW"
        watched = (f"({row}.namespace IN ('goal_catalog','github_progress','acceptance_review','acceptance_settlement','compound','task.path_observations') "
                   f"OR ({row}.namespace='patrol' AND {row}.key!='event_seq'))")
        if event == "UPDATE":
            watched += """ AND (NEW.namespace!='acceptance_review' OR NEW.key!='in_progress'
                OR NEW.value_cas_sha256 IS NOT OLD.value_cas_sha256
                OR json_remove(NEW.value_inline,'$.updated_at','$.expires_at','$.heartbeat_at')
                IS NOT json_remove(OLD.value_inline,'$.updated_at','$.expires_at','$.heartbeat_at'))"""
        trigger("kv_state", event, watched)
    return definitions


def install_board_revisions(db: StateDB) -> bool:
    """Repair missing/replaced triggers after migrations, retaining existing revision counters."""
    desired = _revision_triggers()
    read_triggers = "SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND name GLOB 'board_revision_*'"
    with db.read() as conn:
        if dict(conn.execute(read_triggers)) == desired:
            return True
        if conn.execute("PRAGMA query_only").fetchone()[0] or not os.access(db.path, os.W_OK):
            return False
    with db.write() as conn:
        installed = dict(conn.execute(read_triggers))
        if installed == desired:  # another server finished installation while we waited
            return True
        for obsolete in installed.keys() - desired.keys():
            quoted = obsolete.replace('"', '""')
            conn.execute(f'DROP TRIGGER "{quoted}"')
        for name, ddl in desired.items():
            if installed.get(name) != ddl:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                conn.execute(ddl)
        conn.execute("INSERT OR IGNORE INTO kv_state(project_id, namespace, key, updated_at) "
                     "SELECT project_id, 'ui', 'board_revision', 0 FROM projects")
        if installed:
            conn.execute("UPDATE kv_state SET version=version+1 WHERE namespace='ui' AND key='board_revision'")
    return True
