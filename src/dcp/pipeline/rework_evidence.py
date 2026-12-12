"""Bounded, read-only reconstruction of deliveries from the authoritative event stores.

Receipts describe the author's context, never execution or acceptance. A missing
timestamp, a truncated history or ambiguous event order cannot prove a first pass.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from dcp.core.db import StateDB
from dcp.core.errors import NotFoundError, ValidationError
from dcp.core.tasks import TaskRecord

DAY = 86400
_REJECTS = {"changes_requested", "rejected", "reject"}


@dataclass(frozen=True)
class Submission:
    commit: str
    submitted: float
    result_at: float
    fingerprint: str
    outcome: str


@dataclass(frozen=True)
class ReworkFact:
    task_id: str
    root: str
    first_submit: float | None
    completed: float | None
    cohort: str
    first_exposure: float | None
    versions: dict[str, str | None]
    rejects: tuple[float, ...]
    submissions: tuple[Submission, ...]
    causes: frozenset[str]
    incomplete: bool
    check_refs: frozenset[str]
    defect_refs: frozenset[str]

    @property
    def first_pass(self) -> bool | None:
        if self.incomplete or self.completed is None or self.first_submit is None:
            return None
        return not self.rejects


def _time(value):
    return value if type(value) in (int, float) and 0 <= value < float("inf") else None


def _refs(review: dict) -> set[str]:
    """Only explicit, stable links count. Location overlap cannot identify a defect."""
    refs = set()
    for item in review.get("findings") or ():
        if not isinstance(item, dict):
            continue
        for key in ("check_ref", "mechanism_id", "confirmed_guard_test"):
            value = item.get(key)
            if isinstance(value, str) and 0 < len(value.strip()) <= 240:
                refs.add(value.strip() if key != "confirmed_guard_test" else "test:" + value.strip())
    return refs


@dataclass
class _History:
    attempts: list[Submission] = field(default_factory=list)
    rejected: dict[tuple[str, str], float] = field(default_factory=dict)
    causes: set[str] = field(default_factory=set)
    defect_refs: set[str] = field(default_factory=set)
    completed: float | None = None
    incomplete: bool = False

    def review(self, review, *, commit="", at=None):
        if not isinstance(review, dict):
            return
        if review.get("infra_retryable") or review.get("infra_reason"):
            self.causes.add("infrastructure")
            return
        if review.get("verdict") not in _REJECTS:
            return
        self.causes.add("review_rejected")
        when = _time(review.get("recorded_at")) or _time(review.get("at")) or at
        if when is None:
            self.incomplete = True
            return
        candidate = review.get("commit_sha") or commit
        fp = review.get("fingerprint") or review.get("review_fingerprint")
        key = (str(candidate), str(fp or ("unindexed", when)))
        self.rejected[key] = min(when, self.rejected.get(key, when))
        self.defect_refs.update(_refs(review))

    def delivery(self, row, payload, result):
        commit = str(payload.get("commit_sha") or "")
        review = result.get("pre_land_review") or {}
        if not isinstance(review, dict):
            review = {}
        self.review(review, commit=commit, at=row["updated_at"])
        error = str(row["error"] or "")
        outcome = row["state"]
        if error.startswith("verification_failed"):
            outcome = "verification"
        elif review.get("infra_reason") or review.get("infra_retryable") or error.startswith(
                ("pre_land_review_unavailable", "pre_land_review_failed", "pre_land_review_uncertain")):
            outcome = "infrastructure"
        elif review.get("verdict") in _REJECTS:
            outcome = "review_rejected"
        elif error == "pre_land_review_rejected":
            outcome = "review_rejected"
            self.incomplete = True
        elif outcome in ("failed", "uncertain", "cancelled"):
            outcome = "unclassified"
        if outcome in ("verification", "infrastructure", "review_rejected", "unclassified"):
            self.causes.add(outcome)
        self.attempts.append(Submission(commit, row["created_at"], row["updated_at"],
                                        str(review.get("fingerprint") or ""), outcome))

    def audit(self, action, diff, at):
        if action == "task.complete":
            self.completed = max(at, self.completed or at)
        elif action == "task.requeue":
            self.causes.add("handoff")
        elif action == "task.update" and {"title", "acceptance", "exploratory_acceptance", "description",
                                          "owned_paths", "depends_on"} & diff.keys():
            self.causes.add("contract_change")
        elif "review" in action and "reject" in action:
            self.review({**diff, "verdict": "reject"}, at=at)


def _read_pages(cursor, page_size, max_pages, visit):
    """Bound both result rows and the number of decoded CAS documents."""
    for _ in range(max_pages):
        rows = cursor.fetchmany(page_size)
        for row in rows:
            visit(row)
        if len(rows) < page_size:
            return False
    return cursor.fetchone() is not None


def _read_history(db, conn, pid, tasks, now, page_size, max_pages):
    history = defaultdict(_History)
    cap = page_size * max_pages + 1
    since = now - 30 * DAY
    incomplete = False

    def operation(row):
        nonlocal incomplete
        if row["kind"] != "deliver":
            return
        try:
            payload = db.unpack_json(row["payload_inline"], row["payload_cas_sha256"]) or {}
            tid = payload.get("task_id") if isinstance(payload, dict) else None
            if not tid and row["aggregate_key"].startswith("task:"):
                tid = row["aggregate_key"][5:]
            if tid not in tasks:
                return
            result = db.unpack_json(row["result_inline"], row["result_cas_sha256"]) or {}
        except (NotFoundError, OSError, ValidationError):
            incomplete = True
            return
        history[tid].delivery(row, payload if isinstance(payload, dict) else {},
                              result if isinstance(result, dict) else {})

    # The first query matches idx_delivery_history. The remaining queues are
    # bounded independently using the project/state index, including active work.
    columns = ("kind,aggregate_key,payload_inline,payload_cas_sha256,result_inline,result_cas_sha256,"
               "created_at,updated_at,state,error")
    cursor = conn.execute(
        f"SELECT {columns} FROM operations WHERE project_id=? AND kind='deliver' "
        "AND state IN ('failed','succeeded') AND updated_at BETWEEN ? AND ? "
        "ORDER BY updated_at DESC,operation_id LIMIT ?", (pid, since, now, cap))
    incomplete |= _read_pages(cursor, page_size, max_pages, operation)
    for state in ("queued", "running", "cancel_requested", "uncertain", "cancelled"):
        cursor = conn.execute(f"SELECT {columns} FROM operations WHERE project_id=? AND state=? LIMIT ?",
                              (pid, state, cap))
        incomplete |= _read_pages(cursor, page_size, max_pages,
                                  lambda r: operation(r) if since <= r["created_at"] <= now else None)

    def audit(row):
        if row["entity_type"] != "task" or row["entity_id"] not in tasks:
            return
        item = history[row["entity_id"]]
        action = row["action"]
        if action not in ("task.complete", "task.update", "task.requeue") and "review" not in action:
            return
        try:
            diff = db.unpack_json(row["diff_inline"], row["diff_cas_sha256"]) or {}
        except (NotFoundError, OSError, ValidationError):
            item.incomplete = True
            return
        item.audit(action, diff if isinstance(diff, dict) else {}, row["created_at"])

    cursor = conn.execute(
        "SELECT entity_type,entity_id,action,created_at,diff_inline,diff_cas_sha256 FROM audit_log "
        "WHERE project_id=? AND created_at BETWEEN ? AND ? ORDER BY created_at DESC,seq DESC LIMIT ?",
        (pid, since, now, cap))
    incomplete |= _read_pages(cursor, page_size, max_pages, audit)
    gap = db.kv_get_in_tx(conn, pid, "compound", "audit_gap_before_seq")
    if gap:
        oldest = conn.execute("SELECT seq FROM audit_log WHERE project_id=? AND created_at>=? "
                              "ORDER BY created_at,seq LIMIT 1", (pid, since)).fetchone()
        incomplete |= oldest is None or gap[1] >= oldest[0]
    return history, incomplete


def _assignment(receipt, first):
    exposures = receipt.get("exposures")
    if exposures is None:
        exposures = {cid: {"first_injected_at": receipt.get("recorded_at")} for cid in receipt.get("card_ids", ())}
    dates = {k: _time(v.get("first_injected_at")) for k, v in exposures.items() if isinstance(v, dict)}
    exposure = min((at for at in dates.values() if at is not None), default=None)
    versions = {k: exposures[k].get("card_version") for k, at in dates.items() if at is not None and at == exposure}
    assignment = receipt.get("first_assignment") or {}
    holdout = assignment.get("holdout", receipt.get("holdout", False))
    at = _time(assignment.get("at", receipt.get("recorded_at"))) if holdout else exposure
    unmatched = _time(receipt.get("first_unmatched_at"))
    cohort = "unknown"
    if first is not None:
        if at is not None and at < first:
            cohort = "holdout" if holdout else "injected"
        elif at != first and unmatched is not None and unmatched < first:
            cohort = "unmatched"
        elif exposure is not None and exposure > first:
            cohort = "late"
    refs = frozenset(v["check_ref"] for k, v in exposures.items()
                     if k in versions and isinstance(v.get("check_ref"), str))
    return cohort, exposure, versions, refs, at is not None and at == first


def read_rework_facts(db: StateDB, pid: str, tasks: dict[str, TaskRecord], receipts: dict, *, now: float,
                      roots: dict | None = None, page_size: int = 500, max_pages: int = 24) -> dict[str, ReworkFact]:
    """Read one project snapshot. No per-task queries and no dependence on task.updated_at."""
    if not 1 <= page_size <= 500 or not 1 <= max_pages <= 32:
        raise ValueError("invalid history page budget")
    tasks = {tid: t for tid, t in tasks.items() if t.project_id == pid}
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        history, incomplete = _read_history(db, conn, pid, tasks, now, page_size, max_pages)
    facts = {}
    for tid, task in tasks.items():
        entry = history[tid]
        ctx = task.context
        for key in ("review_feedback", "last_acceptance_review"):
            entry.review(ctx.get(key))
        unique = {}
        for attempt in sorted(entry.attempts, key=lambda a: (a.submitted, a.commit, a.fingerprint, a.result_at)):
            identity = (attempt.commit, attempt.fingerprint or attempt.submitted, attempt.outcome)
            unique.setdefault(identity, attempt)
        attempts = list(unique.values())
        first = attempts[0].submitted if attempts else None
        completed = entry.completed if task.state == "done" else None
        rejects = tuple(sorted(entry.rejected.values()))
        count = ctx.get("review_reject_count")
        gap = (incomplete or entry.incomplete or first is None or task.created_at < now - 30 * DAY
               or (completed is None and task.state == "done") or (completed is not None and completed < first)
               or (type(count) is int and count > len(rejects))
               or any(at < first or at > now for at in rejects)
               or (_time(ctx.get("first_reject_at")) is not None and ctx["first_reject_at"] < first))
        cohort, exposure, versions, refs, ambiguous = _assignment(receipts.get(tid, {}), first)
        gap |= ambiguous or (completed is not None and any(at > completed for at in rejects))
        root = (roots or {}).get(tid) or ctx.get("root_task_id") or ctx.get("split_from_task_id") or ctx.get("parent_task_id") or tid
        facts[tid] = ReworkFact(tid, root, first, completed, "unknown" if gap else cohort, exposure, versions, rejects,
                                tuple(attempts), frozenset(entry.causes), gap, refs,
                                frozenset(entry.defect_refs))
    return facts
