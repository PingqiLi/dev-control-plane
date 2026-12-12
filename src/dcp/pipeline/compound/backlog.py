"""Bounded observations and a transactional overflow for the Compound proposal window."""
from __future__ import annotations

from collections import defaultdict
import re

from .checks import safe_guard_path

_HOT_LIMIT = 20
_OVERFLOW = "compound.pending_fifo"
_ARCHIVE = "compound.archived_proposals"


def archived(db, conn, pid, proposal_id):
    return db.kv_get_in_tx(conn, pid, _ARCHIVE, proposal_id) is not None


def balance_proposals(db, conn, pid, state, ts):
    """Keep the oldest pending entries hot. Advance the FIFO with the owning CAS write."""
    items = state["pending_proposals"]
    remaining = state.get("pending_overflow_count", 0)
    if not remaining and len(items) <= _HOT_LIMIT:
        return
    pending = [p for p in items if p["status"] == "pending"]
    serial = state.get("proposal_serial", 0)
    for proposal in pending[_HOT_LIMIT:]:
        serial += 1
        packed = (None, db.cas.put_json(proposal).sha256)
        db.put_packed_kv_in_tx(conn, pid, _OVERFLOW, f"{serial:020d}", packed, expected_version=0, now=ts)
        remaining += 1
    slots = max(0, _HOT_LIMIT - len(pending))
    promoted = []
    if remaining and slots:
        rows = conn.execute("SELECT key,value_inline,value_cas_sha256 FROM kv_state "
                            "WHERE project_id=? AND namespace=? ORDER BY key LIMIT ?", (pid, _OVERFLOW, slots)).fetchall()
        promoted = [db.unpack_json(row[1], row[2]) for row in rows]
        conn.executemany("DELETE FROM kv_state WHERE project_id=? AND namespace=? AND key=?",
                         [(pid, _OVERFLOW, row[0]) for row in rows])
        remaining -= len(rows)
    # Preserve original display order when retaining recent terminal history.
    keep = {p["proposal_id"] for p in pending[:_HOT_LIMIT]}
    slots -= len(promoted)
    if slots:
        closed = [p for p in items if p["status"] != "pending"]
        keep.update(p["proposal_id"] for p in closed[-slots:])
    for proposal in items:
        if proposal["proposal_id"] not in keep:
            db.kv_cas_put_in_tx(conn, pid, _ARCHIVE, proposal["proposal_id"], True, now=ts)
    state.update(pending_proposals=[p for p in items if p["proposal_id"] in keep] + promoted,
                 pending_overflow_count=remaining, proposal_serial=serial)


def _example(tid, finding):
    key = finding.get("check_ref") or finding.get("mechanism_id")
    if not isinstance(key, str) or not re.fullmatch(r"[\w:-]{1,128}", key):
        key = None
    guard = finding.get("confirmed_guard_test")
    if not isinstance(guard, str) or len(guard) > 200 or not safe_guard_path(guard):
        guard = None
    location = str(finding.get("location") or "")
    path = location.partition(":")[0]
    trigger = finding.get("trigger") or finding.get("regression_cause")
    return {"task_id": tid, "mechanism_id": key or ("test:" + guard if guard else None),
            "trigger": trigger.strip()[:200] or None if isinstance(trigger, str) else None,
            "entrypoint": location[:180] if safe_guard_path(path) else None,
            "guard_test": guard, "fix_commit": None}


def retain_examples(pending, prior, tasks):
    """Carry the failure through a later pass, bounded independently for each family."""
    for root, family in pending.items():
        if not family.get("has_rejection"):
            continue
        observed = {}
        for tid in family["task_ids"]:
            ctx = tasks[tid].context
            for source in ("review_feedback", "last_acceptance_review"):
                review = ctx.get(source)
                if not isinstance(review, dict) or review.get("verdict") not in ("reject", "rejected", "changes_requested"):
                    continue
                if review.get("infra_retryable"):
                    continue
                for finding in (review.get("findings") or [])[:4]:
                    if isinstance(finding, dict):
                        example = _example(tid, finding)
                        observed.setdefault((tid, example["mechanism_id"]), example)
        for example in prior.get(root, {}).get("examples", []):
            if example["task_id"] in family["task_ids"]:
                observed.setdefault((example["task_id"], example["mechanism_id"]), dict(example))
        for example in observed.values():
            task = tasks[example["task_id"]]
            commit = (task.context.get("completion_summary") or {}).get("commit_sha")
            if task.state == "done" and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40,64}", commit):
                example["fix_commit"] = commit
        if observed:
            family["examples"] = list(observed.values())[:4]


def evidence_dossier(cases, pending):
    """Only expose members frozen into this dossier. Never infer a mechanism from a path."""
    examples = {}
    groups = defaultdict(set)
    for case in cases:
        root = case["root_task_id"]
        if not case.get("has_rejection"):
            continue
        shown = set(case["task_ids"])
        samples = [item for item in pending[root].get("examples", []) if item["task_id"] in shown]
        examples[root] = samples or [_example(case["task_ids"][0], {})]
        for sample in samples:
            if sample["mechanism_id"] and sample["trigger"]:
                groups[sample["mechanism_id"]].add(root)
    return {"failure_examples": examples,
            "recurrences": [{"mechanism_id": key, "roots": sorted(roots)}
                            for key, roots in sorted(groups.items()) if len(roots) > 1]}


def recurring_roots(pending):
    """Repeated mechanisms should share a small dossier even when the first case is old."""
    by_key = defaultdict(set)
    for root, family in pending.items():
        for example in family.get("examples", ()):
            if example["mechanism_id"] and example["trigger"]:
                by_key[example["mechanism_id"]].add(root)
    return {root for roots in by_key.values() if len(roots) > 1 for root in roots}


def merge_evidence(candidates, proposal, frozen_keys):
    """Enrich a pending item only when every cited task confirms one shared mechanism."""
    shared = None
    for tid in proposal["evidence_tasks"]:
        observed = set(frozen_keys.get(tid, ()))
        shared = observed if shared is None else shared.intersection(observed)
    if not shared or len(shared) != 1:
        return proposal
    key = next(iter(shared))
    for current in candidates:
        if (current.get("evidence_mechanism_id") == key and current["kind"] == proposal["kind"]
                and current.get("status", "pending") == "pending"):
            current["evidence_tasks"] = list(dict.fromkeys([*current["evidence_tasks"], *proposal["evidence_tasks"]]))[:32]
            return current
    return {**proposal, "evidence_mechanism_id": key}
