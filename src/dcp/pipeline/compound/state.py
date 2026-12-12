"""Project-scoped Compound state, evidence batches and injection receipts."""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from dcp.core.db import DatabaseBusyError, StateDB
from dcp.core.schema import sha256_json
from dcp.core.tasks import NON_TERMINAL_TASK_STATES, TERMINAL_TASK_STATES, TaskRecord

COMPOUND_KV_NAMESPACE = "compound"
COMPOUND_KV_KEY = "current"
COMPOUND_TELEMETRY_KV_KEY = "telemetry"
RUN_RECEIPTS = "compound.run_receipts"
COMPOUND_SCHEMA_VERSION = 1
_ARCHIVED_RECEIPTS = "compound.archived_receipts"
_CONTEXT_ARCHIVE = "compound.context_fingerprints"
_HOT_CONTEXT_LIMIT = 512


def compute_proposal_id(proposal: dict[str, Any]) -> str:
    fields = [proposal.get(key) for key in ("kind", "title", "target_paths", "mechanism")]
    return f"prop-{sha256_json(fields)[:10]}"


def load_compound_telemetry(db: StateDB, project_id: str) -> dict[str, Any]:
    row = db.kv_get(project_id, COMPOUND_KV_NAMESPACE, COMPOUND_TELEMETRY_KV_KEY)
    return row[1] if row else {"receipts": {}}


def _indexed_values(db: StateDB, pid: str, namespace: str, keys: set) -> dict:
    if not keys:
        return {}
    with db.read() as conn:
        rows = conn.execute(
            "SELECT key,value_inline,value_cas_sha256 FROM kv_state WHERE project_id=? AND namespace=? "
            "AND key IN (SELECT value FROM json_each(?))", (pid, namespace, json.dumps(sorted(keys))),
        )
        return {row["key"]: db.unpack_json(row["value_inline"], row["value_cas_sha256"]) for row in rows}


def load_task_receipts(db: StateDB, project_id: str, task_ids: Iterable[str]) -> dict:
    """Resolve the requested receipts even after they leave the bounded hot index."""
    wanted = set(task_ids)
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        hot = load_compound_telemetry(db, project_id)["receipts"]
        result = {tid: hot[tid] for tid in wanted.intersection(hot)}
        result.update(_indexed_values(db, project_id, _ARCHIVED_RECEIPTS, wanted.difference(hot)))
    return result


def archived_context_fingerprints(db: StateDB, pid: str, missing: set) -> dict:
    return _indexed_values(db, pid, _CONTEXT_ARCHIVE, missing)


def save_collection(db: StateDB, pid: str, version: int, state: dict, tasks: dict, archived: dict, ts: float) -> None:
    fingerprints = state["context_signal_fingerprints"]
    overflow = {}
    if len(fingerprints) > _HOT_CONTEXT_LIMIT:
        ordered = sorted(fingerprints, key=lambda tid: (tasks[tid].updated_at if tid in tasks else float("-inf"), tid))
        overflow = {tid: fingerprints.pop(tid) for tid in ordered[:-_HOT_CONTEXT_LIMIT]}
    packed = db.pack_json(state)
    with db.write() as conn:
        db.put_packed_kv_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, COMPOUND_KV_KEY, packed, expected_version=version, now=ts)
        # Eviction must not turn an unchanged task signal into new evidence on the next collect.
        for tid, entry in overflow.items():
            if archived.get(tid) != entry:
                db.kv_cas_put_in_tx(conn, pid, _CONTEXT_ARCHIVE, tid, entry, now=ts)
        removed = archived.keys() - overflow.keys()
        if removed:
            conn.execute("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key IN "
                         "(SELECT value FROM json_each(?))", (pid, _CONTEXT_ARCHIVE, json.dumps(sorted(removed))))


def card_exposures(receipt: dict) -> dict:
    if "exposures" in receipt:
        return dict(receipt["exposures"])
    return {cid: {"first_injected_at": receipt["recorded_at"], "card_version": None}
            for cid in receipt.get("card_ids", ())}


def record_compound_injection_receipt(
    db: StateDB, project_id: str, task_id: str, *, card_ids: Sequence[str],
    holdout: bool = False, now: float | None = None, card_versions: dict | None = None,
    mounts: Sequence[dict] = (), session: dict | None = None, presentation: dict | None = None,
    expected_receipt: dict | None = None, validate: Callable | None = None,
) -> bool:
    ts = time.time() if now is None else now
    ids = sorted(set(card_ids))
    try:
        with db.write() as conn:
            row = db.kv_get_in_tx(conn, project_id, COMPOUND_KV_NAMESPACE, COMPOUND_TELEMETRY_KV_KEY)
            receipts = row[1]["receipts"] if row else {}
            previous = receipts.get(task_id)
            if previous is None:
                archived = db.kv_get_in_tx(conn, project_id, _ARCHIVED_RECEIPTS, task_id)
                previous = archived[1] if archived else {}
            # Git reads and matching happen outside this transaction. Debit only
            # the exact claim, observation and budget used for that projection.
            if expected_receipt is not None and previous != expected_receipt:
                return False
            if validate is not None and not validate(conn):
                return False
            exposures = card_exposures(previous)
            refs = {m.get("id"): m["check_ref"] for m in mounts
                    if isinstance(m, dict) and isinstance(m.get("check_ref"), str)}
            current = {"card_ids": ids, "holdout": holdout, "exposures": exposures, "mounts": list(mounts)}
            if session is not None:
                current["session"] = session
            elif "session" in previous:
                current["session"] = previous["session"]
            if presentation and ids:
                current["presentation"] = presentation
            # Keep assignment independent from the latest presentation. For an
            # injected first read the immutable exposure already records its time.
            if previous.get("first_assignment"):
                current["first_assignment"] = previous["first_assignment"]
            elif previous.get("holdout") and not exposures:
                current["first_assignment"] = {"at": previous.get("recorded_at"), "holdout": True}
            elif holdout and not exposures:
                current["first_assignment"] = {"at": ts, "holdout": True}
            elif exposures and holdout:
                current["first_assignment"] = {"holdout": False}
            if "first_unmatched_at" in previous or (not holdout and not ids):
                current["first_unmatched_at"] = previous.get("first_unmatched_at", ts)
            for cid in ids:
                exposure = {"first_injected_at": ts, "card_version": (card_versions or {}).get(cid)}
                if cid in refs:
                    exposure["check_ref"] = refs[cid]
                if presentation:
                    exposure["presentation"] = presentation
                exposures.setdefault(cid, exposure)
            if previous and all(previous.get(k) == v for k, v in current.items()):
                return False
            receipts[task_id] = {**current, "recorded_at": ts}
            if len(receipts) > 400:
                recent = sorted(receipts, key=lambda tid: (receipts[tid]["recorded_at"], tid == task_id, tid))
                for tid in recent[:-400]:
                    db.kv_cas_put_in_tx(conn, project_id, _ARCHIVED_RECEIPTS, tid, receipts.pop(tid), now=ts)
            db.kv_cas_put_in_tx(conn, project_id, COMPOUND_KV_NAMESPACE, COMPOUND_TELEMETRY_KV_KEY,
                                {"receipts": receipts}, now=ts)
    except DatabaseBusyError:
        return False
    return True


def load_compound_state(db: StateDB, project_id: str) -> tuple[int, dict[str, Any]]:
    default = {
        "schema_version": COMPOUND_SCHEMA_VERSION, "cursor_audit_seq": 0,
        "first_seen_at": None, "last_collect_at": None, "last_fast_run_at": None, "last_slow_run_at": None,
        "fast_run_timestamps": [], "pending_evidence": {}, "distilled_family_ids": [], "coverage_gaps": [],
        "done_task_ids_since_fast": [], "done_task_ids_since_slow": [], "velocity": {}, "kpis": {},
        "card_health": {}, "recent_runs": [], "pending_proposals": [], "card_drift": {}, "roi_summary": {},
        "last_curate_task_id": None, "last_curate_at": None, "adopted_proposal_ids": [], "dismissed_proposal_ids": [],
    }
    version, stored = db.kv_get(project_id, COMPOUND_KV_NAMESPACE, COMPOUND_KV_KEY) or (0, {})
    state = default | stored
    # Give older proposal entries stable identities the first time they are read.
    proposals = {}
    for item in state["pending_proposals"]:
        pid = item.get("proposal_id") or compute_proposal_id(item)
        proposals[pid] = {"status": "pending", "adopted_task_id": None, "dismissed_reason": None,
                          **item, "proposal_id": pid}
    state["pending_proposals"] = list(proposals.values())
    return version, state


def freeze_batch(db: StateDB, pid: str, digest: str, manifest: dict) -> None:
    """Keep several outstanding prompts per project. Expired prompts fail closed."""
    with db.write() as conn:
        if db.kv_get_in_tx(conn, pid, RUN_RECEIPTS, digest):
            return
        row = db.kv_get_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, "batches")
        batches = row[1] if row else []
        if batches and batches[-1]["digest"] == digest:
            return
        for index, item in enumerate(batches):
            if item["digest"] == digest:
                batches.append(batches.pop(index))
                break
        else:
            batches.append({"digest": digest, **manifest})
        db.kv_cas_put_in_tx(conn, pid, COMPOUND_KV_NAMESPACE, "batches",
                            batches[-64:])


def _governance(task: TaskRecord) -> bool:
    return (task.context.get("compound_governance") is True
            or "compound:governance" in (task.context.get("labels") or ()))


def _is_open_governance(task: TaskRecord) -> bool:
    return task.state not in TERMINAL_TASK_STATES and _governance(task)


def _open_governance(tasks: Iterable[TaskRecord]) -> int:
    return sum(_is_open_governance(t) for t in tasks)


def active_task_rows(conn, pid: str):
    return conn.execute("SELECT * FROM tasks WHERE project_id=? AND state IN (SELECT value FROM json_each(?))",
                        (pid, json.dumps(sorted(NON_TERMINAL_TASK_STATES))))


def open_governance_count(db: StateDB, pid: str) -> int:
    with db.read() as conn:
        return _open_governance(TaskRecord.from_row(row) for row in active_task_rows(conn, pid))
