"""Bound each retention transaction independently of the historical backlog."""

BATCH_SIZE = 1000


def delete_batch(conn, table, predicate, params):
    return conn.execute(
        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {predicate} LIMIT ?)",
        (*params, BATCH_SIZE),
    ).rowcount


def prune_operations(db, cutoff, failed_cutoff):
    with db.write() as conn:
        conn.execute("CREATE TEMP TABLE settling_ops(project_id,operation_id, PRIMARY KEY(project_id,operation_id))")
        conn.executemany("INSERT OR IGNORE INTO settling_ops VALUES (?,?)",
                         ((pid, oid) for pid, _, oid, _ in db._pending_settlements(conn) if oid))
        old_ops = conn.execute(
            "SELECT project_id,operation_id FROM operations WHERE "
            "((state IN ('succeeded','cancelled') AND updated_at<?) OR (state='failed' AND updated_at<?)) "
            "AND (project_id,operation_id) NOT IN (SELECT * FROM settling_ops) LIMIT ?",
            (cutoff, failed_cutoff, BATCH_SIZE),
        ).fetchall()
        attempts = conn.executemany(
            "DELETE FROM execution_attempts WHERE project_id=? AND operation_id=?", old_ops,
        ).rowcount
        conn.executemany("DELETE FROM operations WHERE project_id=? AND operation_id=?", old_ops)
        intents = delete_batch(
            conn, "merge_intents",
            "((state='merged' AND updated_at<?) OR (state='failed' AND updated_at<?)) "
            "AND (project_id,intent_id) NOT IN (SELECT project_id,'mi:' || operation_id FROM operations "
            "WHERE state IN ('queued','running','cancel_requested','uncertain') UNION ALL "
            "SELECT project_id,'mi:' || operation_id FROM settling_ops)", (cutoff, failed_cutoff),
        )
        conn.execute("DROP TABLE temp.settling_ops")
        return {"pruned_operations": len(old_ops), "pruned_attempts": attempts, "pruned_merge_intents": intents}


def prune_audit(db, cutoff):
    with db.read() as conn:
        conn.execute("BEGIN")
        expired = conn.execute(
            "SELECT seq,project_id FROM audit_log WHERE created_at<? ORDER BY created_at,seq LIMIT ?",
            (cutoff, BATCH_SIZE),
        ).fetchall()
        if not expired:
            return 0
        cursors = {}
        for pid in {row[1] for row in expired}:
            version, state = db.kv_get_in_tx(conn, pid, "compound", "current") or (0, {})
            state = state if isinstance(state, dict) else {}
            cursor = min((state[k] for k in ("cursor_audit_seq", "audit_cursor", "last_audit_seq")
                          if isinstance(state.get(k), int)), default=0)
            cursors[pid] = version, cursor
    with db.write() as conn:
        high_watermarks = {}
        for seq, pid in expired:
            high_watermarks[pid] = max(high_watermarks.get(pid, 0), seq)
        for pid, seq in high_watermarks.items():
            version, cursor = cursors[pid]
            current = conn.execute("SELECT version FROM kv_state WHERE project_id=? "
                                   "AND namespace='compound' AND key='current'", (pid,)).fetchone()
            # A reset between the snapshot and this transaction must still be visible.
            if seq > cursor or version != (current[0] if current else 0):
                prior = db.kv_get_in_tx(conn, pid, "compound", "audit_gap_before_seq")
                db.kv_cas_put_in_tx(conn, pid, "compound", "audit_gap_before_seq",
                                    max(seq, prior[1] if prior else 0))
        return conn.executemany("DELETE FROM audit_log WHERE seq=?", ((row[0],) for row in expired)).rowcount


def prune_history(db, current, cutoff, failed_cutoff, min_grace_seconds):
    results = prune_operations(db, cutoff, failed_cutoff)
    results["pruned_audit_logs"] = prune_audit(db, failed_cutoff)
    with db.write() as conn:
        old_runs = conn.execute(
            "SELECT project_id,run_id FROM verification_runs WHERE "
            "(status='passed' AND updated_at<?) OR (status='failed' AND updated_at<?) LIMIT ?",
            (cutoff, failed_cutoff, BATCH_SIZE),
        ).fetchall()
        conn.executemany("DELETE FROM cas_pins WHERE owner_type='verification_run' AND owner_id=?",
                         ((f"{pid}:{rid}",) for pid, rid in old_runs))
        conn.executemany("DELETE FROM verification_runs WHERE project_id=? AND run_id=?", old_runs)
        results["pruned_verification_runs"] = len(old_runs)
        db.prune_resource_epochs(conn, failed_cutoff, current)
        # Older databases acquire the endpoint table on first coordination use.
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='coord_endpoints'").fetchone():
            results["pruned_coord_endpoints"] = delete_batch(conn, "coord_endpoints", "expires_at<=?", (current,))
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='subagent_dispatches'").fetchone():
            from .dispatch_queue import prune_dispatches

            results["pruned_subagent_dispatches"] = prune_dispatches(conn, current, BATCH_SIZE)
    for label, table, predicate, params in (
        ("publication_pins", "cas_pins", "owner_type='publication' AND created_at<?", (current - 3600,)),
        ("task_messages", "task_messages", "(state IN ('acked','acknowledged','expired','suppressed') AND updated_at<? "
         "AND (kind!='path_release_request' OR release_notified=1 OR expires_at<=?)) OR expires_at<?",
         (cutoff, current, current - min_grace_seconds)),
        ("resource_leases", "resource_leases", "expires_at<?", (current,)),
        ("events", "events", "(state IN ('succeeded','coalesced') AND updated_at<?) OR (state='failed' AND updated_at<?)",
         (cutoff, failed_cutoff)),
        ("event_dedup", "event_dedup", "created_at<? AND (event_id!=target_event_id OR NOT EXISTS (SELECT 1 FROM events e "
         "WHERE e.project_id=event_dedup.project_id AND e.event_id=event_dedup.target_event_id))", (cutoff,)),
        ("wakes", "wake_outbox", "(state='delivered' AND updated_at<?) OR (state='failed' AND updated_at<?)",
         (cutoff, failed_cutoff)),
        ("operator_notifications", "operator_notifications", "(state IN ('submitted','suppressed') AND updated_at<?) "
         "OR (state='failed' AND updated_at<?)", (cutoff, failed_cutoff)),
        ("lane_cache", "lane_cache", "created_at<?", (failed_cutoff,)),
        ("patrol_receipts", "patrol_action_receipts", "updated_at<?", (failed_cutoff,)),
    ):
        with db.write() as conn:
            results["pruned_" + label] = delete_batch(conn, table, predicate, params)
    return results
