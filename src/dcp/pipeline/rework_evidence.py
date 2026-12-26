"""Bounded, read-only reconstruction of deliveries from the authoritative event stores.

Receipts describe the author's context, never execution or acceptance. A missing
timestamp, a truncated history or ambiguous event order cannot prove a first pass.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import json
import re

from dcp.core.db import PRE_LAND_QUEUE, StateDB
from dcp.core.errors import NotFoundError, ValidationError
from dcp.core.schema import loads_strict_json
from dcp.core.tasks import TaskRecord

DAY = 86400
_REJECTS = {"changes_requested", "rejected", "reject"}
# A colon cannot occur in a configured principal slug. Historical free-form
# notes cannot gain provenance through their body or a later permission change.
DEFECT_ACTOR_PREFIX = "defect-operator:"


def defect_binding(text):
    """Parse one compact observation. References are identifiers, never commands."""
    if not isinstance(text, str) or len(text) > 512:
        return None
    try:
        obj = loads_strict_json(text)
    except (ValidationError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or not all(isinstance(v, str) for v in obj.values()):
        return None
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", obj.get("commit_sha", "")):
        return None
    if not re.fullmatch(r"[\w.-]{1,128}", obj.get("finding_id", "")):
        return None
    fields = set(obj) - {"commit_sha", "finding_id"}
    if fields == {"check_ref"} and re.fullmatch(r"risk-[0-9a-f]{20}", obj["check_ref"]):
        return obj
    if (fields == {"guard_test", "card_version"} and re.fullmatch(r"[0-9a-f]{64}", obj["card_version"])
            and re.fullmatch(r"[\w][\w./-]{0,200}", obj["guard_test"])
            and not set(obj["guard_test"].split("/")).intersection({"", ".", ".."})):
        return obj
    return None


def parent_task_id(task: TaskRecord) -> str:
    for key in ("root_task_id", "split_from_task_id", "parent_task_id"):
        value = task.context.get(key)
        if isinstance(value, str) and value:
            return value
    return task.task_id


def task_family_roots(tasks: dict[str, TaskRecord]) -> dict[str, str]:
    roots: dict[str, str] = {}
    for task_id in tasks:
        chain: dict[str, int] = {}
        root = task_id
        while root in tasks and root not in roots:
            if root in chain:
                root = min(list(chain)[chain[root]:])
                break
            chain[root] = len(chain)
            parent = parent_task_id(tasks[root])
            if parent == root:
                break
            root = parent
        root = roots.get(root, root)
        roots.update(dict.fromkeys(chain, root))
    return roots


@dataclass(frozen=True)
class Submission:
    commit: str
    submitted: float
    result_at: float
    fingerprint: str
    outcome: str
    state: str = ""
    ci_mode: str | None = None
    has_local_checks: bool = False


@dataclass
class FlowEvidence:
    """Optional, sanitized phase observations for explicit progress requests."""
    escalations: dict[str, float] = field(default_factory=dict)
    decisions: dict[str, float] = field(default_factory=dict)
    ready: list[tuple[float, dict]] = field(default_factory=list)
    expansions: set[float] = field(default_factory=set)
    verified: set[str] = field(default_factory=set)
    reasons: set[str] = field(default_factory=set)
    queues: dict[str, tuple[float, float, float | None]] = field(default_factory=dict)

    def audit(self, action, diff, at):
        decision = diff.get("decision_id")
        if action == "task.update" and isinstance(change := diff.get("owned_paths"), dict):
            before, after = change.get("before"), change.get("after")
            if isinstance(before, list) and isinstance(after, list) and any(path not in before for path in after):
                self.expansions.add(at)
        elif isinstance(decision, str) and decision:
            if action == "task.escalate" and diff.get("escalation_kind") == "rework_arbitration":
                self.escalations[decision] = min(self.escalations.get(decision, at), at)
            elif action == "task.decision":
                self.decisions[decision] = min(self.decisions.get(decision, at), at)
        elif action == "task.note" and diff.get("kind") == "repair_ready" and not diff.get("cas_sha256"):
            text = diff.get("summary")
            if not isinstance(text, str) or len(text) > 512:
                return
            try:
                binding = json.loads(text)
            except (ValueError, RecursionError):
                return
            if not isinstance(binding, dict) or not binding or set(binding) - {"decision_id", "round", "commit_sha"}:
                return
            if all((type(value) is int and value > 0) if key == "round" else (isinstance(value, str) and value)
                   for key, value in binding.items()):
                self.ready.append((at, binding))

    def review(self, review):
        decision = review.get("rework_decision")
        if isinstance(decision, dict) and isinstance(decision.get("reason"), str):
            self.reasons.add(decision["reason"])
        for check in review.get("delta_evidence") or ():
            if (isinstance(check, dict) and check.get("status") == "verified" and check.get("reason") == "changed_hunk"
                    and isinstance(check.get("finding_id"), str) and check["finding_id"]):
                self.verified.add(check["finding_id"])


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
    flow: FlowEvidence | None = None
    manual_refs: frozenset[tuple[str, str]] = frozenset()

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
    flow: FlowEvidence | None = None
    rejected_findings: dict[tuple[str, str], float] = field(default_factory=dict)
    manual_refs: set[tuple[str, str]] = field(default_factory=set)

    def review(self, review, *, commit="", at=None):
        if not isinstance(review, dict):
            return
        if review.get("infra_retryable") or review.get("infra_reason"):
            self.causes.add("infrastructure")
            return
        if review.get("verdict") not in _REJECTS:
            return
        self.causes.add("review_rejected")
        if self.flow is not None:
            self.flow.review(review)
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
        if (error == "pre_land_review_rejected" and outcome == "failed" and review.get("mode") == "gated"
                and review.get("verdict") == "reject" and review.get("commit_sha") == commit):
            for fid in result.get("finding_ids") or ():
                if isinstance(fid, str):
                    key = (commit, fid)
                    self.rejected_findings[key] = min(row["updated_at"], self.rejected_findings.get(key, row["updated_at"]))
        if error.startswith("verification_failed"):
            outcome = "verification"
        elif review.get("verdict") == "needs_human" and review.get("delta_evidence"):
            outcome = "unclassified"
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
        attestation = result.get("skip_ci_attestation")
        checks = attestation.get("local_checks") if isinstance(attestation, dict) else None
        self.attempts.append(Submission(
            commit, row["created_at"], row["updated_at"], str(review.get("fingerprint") or ""), outcome,
            row["state"], result.get("ci_mode"), isinstance(checks, list) and bool(checks),
        ))

    def classify(self, diff, at):
        if diff.get("kind") != "defect_ref" or diff.get("cas_sha256"):
            return
        note = defect_binding(diff.get("summary"))
        if not note:
            return
        rejected = self.rejected_findings.get((note["commit_sha"], note["finding_id"]))
        if rejected is not None and rejected < at:
            self.manual_refs.add((note.get("check_ref") or "test:" + note["guard_test"], note.get("card_version", "")))

    def audit(self, action, diff, at):
        if self.flow is not None:
            self.flow.audit(action, diff, at)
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


def _read_history(db, conn, pid, tasks, now, page_size, max_pages, include_flow):
    history = defaultdict(lambda: _History(flow=FlowEvidence() if include_flow else None))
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
        phase = include_flow and action in ("task.note", "task.escalate", "task.decision")
        manual = action == "task.note" and row["actor"].startswith(DEFECT_ACTOR_PREFIX)
        if not manual and not phase and action not in ("task.complete", "task.update", "task.requeue") and "review" not in action:
            return
        try:
            diff = db.unpack_json(row["diff_inline"], row["diff_cas_sha256"]) or {}
        except (NotFoundError, OSError, ValidationError):
            item.incomplete = True
            return
        if manual and isinstance(diff, dict) and diff.get("actor") == row["actor"]:
            item.classify(diff, row["created_at"])
        item.audit(action, diff if isinstance(diff, dict) else {}, row["created_at"])

    cursor = conn.execute(
        "SELECT entity_type,entity_id,action,actor,created_at,diff_inline,diff_cas_sha256 FROM audit_log "
        "WHERE project_id=? AND created_at BETWEEN ? AND ? ORDER BY created_at DESC,seq DESC LIMIT ?",
        (pid, since, now, cap))
    incomplete |= _read_pages(cursor, page_size, max_pages, audit)
    if include_flow:
        def queue(row):
            tid = row["task_id"]
            if tid not in tasks:
                return
            try:
                job = db.unpack_json(row["value_inline"], row["value_cas_sha256"])
            except (NotFoundError, OSError, ValidationError):
                return
            if not isinstance(job, dict):
                return
            enqueued, claimed, finished = (_time(job.get(field)) for field in ("enqueued_at", "claimed_at", "completed_at"))
            if enqueued is not None and claimed is not None and enqueued <= claimed <= now:
                history[tid].flow.queues[row["fingerprint"]] = (enqueued, claimed, finished if finished and finished <= now else None)

        cursor = conn.execute(
            "SELECT task_id,fingerprint,value_inline,value_cas_sha256 FROM pre_land_records "
            "WHERE project_id=? AND namespace=? AND created_at BETWEEN ? AND ? ORDER BY created_at DESC,key LIMIT ?",
            (pid, PRE_LAND_QUEUE, since, now, cap))
        _read_pages(cursor, page_size, max_pages, queue)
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
    # Count all checks seen before submission, including a later path expansion.
    # A late-only or unorderable first display remains diagnostic, never preventive.
    versions = {k: exposures[k].get("card_version") for k, at in dates.items()
                if at is not None and (at == exposure or (first is not None and at < first))}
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
                      roots: dict | None = None, page_size: int = 500, max_pages: int = 24, include_flow: bool = False) -> dict[str, ReworkFact]:
    """Read one project snapshot. No per-task queries and no dependence on task.updated_at."""
    if not 1 <= page_size <= 500 or not 1 <= max_pages <= 32:
        raise ValueError("invalid history page budget")
    tasks = {tid: t for tid, t in tasks.items() if t.project_id == pid}
    if roots is None:
        roots = task_family_roots(tasks)
    with db.read() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        history, incomplete = _read_history(db, conn, pid, tasks, now, page_size, max_pages, include_flow)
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
        root = roots.get(tid, tid)
        facts[tid] = ReworkFact(tid, root, first, completed, "unknown" if gap else cohort, exposure, versions, rejects,
                                tuple(attempts), frozenset(entry.causes), gap, refs,
                                frozenset(entry.defect_refs), entry.flow, frozenset(entry.manual_refs))
    return facts
