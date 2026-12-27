"""Hardened multi-worker engine with lease heartbeat, cancel propagation & crash-proof loops.

Fixes all v2 adversarial findings:
- Dedicated heartbeat thread renews operation leases every `lease_seconds / 3` and propagates
  `cancel_requested` into `cancel_event` (eliminating 120s timeout worker suicides!).
- Separates execution errors from `StaleClaimError` on `finish()` so stale writes never kill workers.
- Runs `expire_leases`, `expire_event_leases`, and periodic `schedules` on a rate-limited coordinator
  tick (every 5s) instead of hammering SQLite 16 times/sec while idle.
- Maps `verify` & `deliver` outcomes faithfully (`passed->succeeded`, `failed->failed`, `uncertain->uncertain`).
- Executes full maintenance cycle: `prune_terminal(cas_max_bytes)` + `gc_mirrors` + `evict_shared_caches`.
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import re
import secrets
import shlex
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core import (
    AuthorizationError,
    ConflictError,
    EventRecord,
    OperationRecord,
    ProjectSpec,
    TaskRecord,
    StaleClaimError,
    UnavailableError,
    ValidationError,
)
from .services import merge_preview, path_delivery
from ..core import continuation_recovery, delivery_supersede, merge_recovery
from ..core.errors import DetailedConflictError
from .services.candidate_precheck import before_review, finish_verification
from .services.scheduled_verify import advance_cursor, unchanged_head
from .maintenance import WorkerMaintenance
from ..core.correlation import request_id
from ..core.contracts import WakeSignal
from ..core.projects import ProjectRegistry, is_patrol_enabled, resolve_git_backup_config
from ..core.tasks import evaluate_task_completion, has_active_delivery_fence, paths_overlap
from ..core.review_policy import candidate_reviewer_config, gated_review_route, review_post_land_cfg, review_pre_land_cfg, with_review_section
from ..core.verify_policy import VerificationSkipped
from ..core.tasks.fsm import PRE_LAND_WAIVER_ACTIONS, waiver_contract_fingerprint, waiver_policy_sha256
from ..core.schema import check_safe_relpath, loads_strict_json, sha256_json
from ..executors import acceptance_batch_policy
from ..executors.acceptance_reviewer import _prior_review_sha, classify_reviewer_error, run_pre_land_candidate_review
from ..executors.workspace import git_diff_paths
from ..pipeline import (
    comment_catalog_governance_on_issues,
    evaluate_gate,
    invalidate_goal_catalog_cache,
    load_project_goal_catalog,
    merge_local_cas,
    PATROL_SCHEDULE_ID,
    reconcile_goal_alignment,
    run_project_patrol,
    sync_project_git_backup,
    sync_task_completion_best_effort,
    validate_catalog_governance_diff,
)
from ..pipeline.compound import load_reviewer_solution_catalog
from ..pipeline.verify_dispatch import operation_outcome
from ..pipeline.goal_catalog import catalog_ref, completion_requirements
from ..pipeline.issue_sync import resolve_github_sync_policy
from ..pipeline.merge import (
    GitMergeTreeUnsupported, GitRefMissing, MergeConflict,
    branch_merge_lock as _branch_merge_lock,
    candidate_delivery_path_changes,
    projected_pr_tree,
    task_delivery_added_paths,
    task_delivery_path_changes,
)
from ..pipeline.milestone_views import evaluate_task_acceptance_rule
from ..plugins.protocol import requires_candidate_validation, validate_post_merge
from ..providers import MergeOutcomeUnknown
from ..providers.github import validate_pr_target
from .maintenance_requeue import requeue_interrupted, track_claim
from .land_recovery import (
    SettledOperation, expire_operation_leases, recover_interrupted_land as _recover_interrupted_land, save_settlement_copy,
)
from .pr_policy import confirm_pr_candidate, record_review_observation, requires_live_review, validate_pr_candidate
from dcp.core.db import PRE_LAND_ATTEMPT, PRE_LAND_QUEUE
from dcp.core.review_policy import _ROUTING_FIELDS
from dcp.pipeline.review_policy import (
    PreLandCI,
    _candidate_route,
    pre_land_config,
    pre_land_repo_path,
    resolve_pre_land_review_profile,
)
from dcp.server.services.acceptance_service import (
    CANDIDATE_FIELDS,
    _candidate_authors,
    _pre_land_fingerprint,
    active_reviewer_cooldowns,
    apply_pre_land_reject,
    candidate_review_report,
    check_pre_land_infra_risk,
    expire_pre_land_job,
    expire_pre_land_leases,
    fail_pre_land_job,
    notify_pre_land_reject,
    pre_land_job_deadline,
    record_reviewer_cooldowns_from_runs,
    settle_unconsumed_pre_land_reject,
    update_pre_land_ref,
)
from dcp.server.services.event_dispatch import (
    EVENT_DISPATCH_AUTH_KEY,
    WEBHOOK_EVENT_DISPATCH_KINDS,
    resolve_event_dispatch_scope,
)
from dcp.server.services.patrol_service import record_patrol_event
from dcp.server.services.task_decisions import submit_decision
from dcp.server.services.task_notifications import notify_uncertain_operation, suppress_task_operator_notifications

if TYPE_CHECKING:
    from .app import ControlPlaneApp

_LOG = logging.getLogger(__name__)
_COMMIT_ISSUE_REF_RE = re.compile(r"(?<![0-9A-Za-z_])#(\d+)(?![0-9])")


def _read_commit_subject(repo_path: Path, commit_sha: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "log", "-1", "--format=%s", commit_sha],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()[:240]
    except Exception:
        pass
    return ""


def _record_recent_commit_on_tasks(
    app: ControlPlaneApp,
    project_id: str,
    *,
    commit_sha: str,
    commit_subject: str,
    explicit_task_id: str | None,
    principal: str | None,
) -> list[str]:
    """Attach landed commit receipt to tasks linked to referenced issues without prematurely closing them."""
    candidate_ids: list[str] = []
    if explicit_task_id:
        candidate_ids.append(explicit_task_id)
    refs = _COMMIT_ISSUE_REF_RE.findall(commit_subject or "")
    if refs:
        for task in app.tasks.list_tasks(project_id):
            if str(task.context.get("issue_number")) in refs and task.task_id not in candidate_ids:
                candidate_ids.append(task.task_id)
    for num in refs:
        tid = f"gh-{int(num)}"
        if tid not in candidate_ids:
            candidate_ids.append(tid)
    if not candidate_ids:
        return []

    linked: list[str] = []
    now_ts = time.time()
    entry = {
        "commit_sha": commit_sha,
        "subject": commit_subject or commit_sha[:12],
        "landed_at": now_ts,
        "principal": principal or "worker",
    }
    for tid in candidate_ids:
        try:
            rec = app.tasks.get(project_id, tid)
        except Exception:
            continue
        existing = rec.context.get("recent_commits")
        commits: list[dict[str, Any]] = [
            c for c in (existing if isinstance(existing, list) else []) if isinstance(c, dict)
        ]
        commits = [c for c in commits if c.get("commit_sha") != commit_sha]
        commits.insert(0, entry)
        try:
            app.tasks.update_task_context(project_id, tid, {"recent_commits": commits[:5]}, now=now_ts)
            linked.append(tid)
        except Exception:
            continue
    return linked

EventHandler = Callable[["ControlPlaneApp", EventRecord], None]
OperationHandler = Callable[["ControlPlaneApp", OperationRecord, threading.Event], tuple[str, Any, str | None]]


@dataclass
class WorkerStats:
    events_processed: int = 0
    events_failed: int = 0
    operations_succeeded: int = 0
    operations_failed: int = 0
    operations_uncertain: int = 0
    operations_cancelled: int = 0
    operations_deferred: int = 0
    stale_claims_ignored: int = 0
    leases_expired: int = 0
    task_leases_expired: int = 0
    prune_runs: int = 0
    staging_refs_pruned: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def inc(self, attr: str, delta: int = 1) -> None:
        with self._lock:
            setattr(self, attr, getattr(self, attr) + delta)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "events_processed": self.events_processed,
                "events_failed": self.events_failed,
                "operations_succeeded": self.operations_succeeded,
                "operations_failed": self.operations_failed,
                "operations_uncertain": self.operations_uncertain,
                "operations_cancelled": self.operations_cancelled,
                "operations_deferred": self.operations_deferred,
                "stale_claims_ignored": self.stale_claims_ignored,
                "leases_expired": self.leases_expired,
                "task_leases_expired": self.task_leases_expired,
                "prune_runs": self.prune_runs,
                "staging_refs_pruned": self.staging_refs_pruned,
            }


def default_event_handler(app: ControlPlaneApp, event: EventRecord, *, acknowledge: bool = False) -> None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    raw_kind = payload.get("dispatch_operation")
    if raw_kind is None:
        if acknowledge:
            app.inbox.complete(event.project_id, event.event_id, event.claim_token or "")
        return
    op_kind, req_scope = resolve_event_dispatch_scope(raw_kind)

    auth_meta = payload.get(EVENT_DISPATCH_AUTH_KEY)
    if event.source == "github_webhook":
        if op_kind not in WEBHOOK_EVENT_DISPATCH_KINDS:
            raise AuthorizationError(
                f"source 'github_webhook' is not authorized to dispatch operation kind '{op_kind}'"
            )
    elif app.auth is not None:
        if (
            not isinstance(auth_meta, dict)
            or auth_meta.get("kind") != op_kind
            or auth_meta.get("scope") != req_scope
            or auth_meta.get("project_id") != event.project_id
            or not isinstance(auth_meta.get("principal"), str)
            or not str(auth_meta.get("principal")).strip()
        ):
            raise AuthorizationError(
                f"event '{event.event_id}' lacks verified '{req_scope}' dispatch authority for kind '{op_kind}'"
            )

    raw_op_payload = payload.get("operation_payload")
    if raw_op_payload is None:
        op_payload: Any = {k: v for k, v in payload.items() if k != EVENT_DISPATCH_AUTH_KEY}
    elif isinstance(raw_op_payload, dict):
        op_payload = {k: v for k, v in raw_op_payload.items() if k != EVENT_DISPATCH_AUTH_KEY}
    else:
        op_payload = raw_op_payload

    authority: dict[str, Any] = {"source": event.source, "event_id": event.event_id}
    if isinstance(auth_meta, dict) and isinstance(auth_meta.get("principal"), str) and auth_meta["principal"].strip():
        authority["principal"] = auth_meta["principal"].strip()
        authority["scope"] = req_scope

    def ack(conn):
        app.inbox.ack_in_tx(conn, event.project_id, event.event_id, event.claim_token, time.time())

    app.ops.submit(
        project_id=event.project_id,
        operation_id=app.inbox.dispatch_id(event, op_kind, op_payload),
        on_submit=ack if acknowledge else None,
        aggregate_key=event.aggregate_key,
        kind=op_kind,
        payload=op_payload,
        authority=authority,
    )


def _resolve_branch_head_sha(repo_path: str | None, branch: str) -> str | None:
    return _resolve_git_ref(repo_path, f"refs/heads/{branch}")


def _resolve_git_ref(repo_path: str | None, ref: str) -> str | None:
    if not repo_path:
        return None
    repo = Path(str(repo_path))
    if not repo.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", ref],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def _candidate_task_packet(app: ControlPlaneApp, task: TaskRecord) -> dict[str, Any] | None:
    """Hydrate the exact text slots observed when fingerprinting the task."""
    packet = task.to_dict()
    packet.pop("claim_token")
    with app.db.read() as conn:
        rows = conn.execute(
            "SELECT task_id, state, title FROM tasks WHERE project_id = ? "
            "AND ? IN (SELECT value FROM json_each(depends_on_json)) ORDER BY priority, created_at LIMIT 5",
            (task.project_id, task.task_id),
        )
        packet["downstream_tasks"] = [dict(row) for row in rows]
    desc_healthy = False
    for slot in ("description", "issue_body"):
        body = app.tasks.read_task_text(task.project_id, task.task_id, slot)
        if body["cas_sha256"] != task.context.get(f"{slot}_cas_sha256"):
            return None  # A concurrent contract edit requires a fresh fingerprint.
        packet[f"{slot}_status"] = body["status"]
        if body["status"] == "missing_cas":
            if slot == "description" or not desc_healthy:
                raise ValidationError(f"missing task {slot} snapshot")
            packet[slot] = ""
            continue
        text = body["text"] or task.context.get(slot, "")
        packet[slot] = text
        if slot == "description" and body["status"] == "complete" and bool(text):
            desc_healthy = True
    return packet


@contextmanager
def _readonly_candidate_checkout(
    app: ControlPlaneApp, project_id: str, repo: Path, head_sha: str,
) -> Iterator[Path]:
    with app.workspaces.ephemeral_checkout(
        project_id=project_id, source_repo=repo, commit_sha=head_sha, use_warm_pool=False,
    ) as ws, readonly_review_tree(ws.source_dir) as root:
        yield root


@contextmanager
def readonly_review_tree(root: Path) -> Iterator[Path]:
    """Make a disposable checkout read-only without following tracked symlinks."""
    directories = []
    try:
        for directory, _, files in root.walk(top_down=False, follow_symlinks=False):
            for name in files:
                path = directory / name
                mode = path.lstat().st_mode
                if stat.S_ISREG(mode):
                    path.chmod(mode & ~0o222)
            mode = directory.stat().st_mode
            directories.append((directory, mode))
            directory.chmod(mode & ~0o222)
        yield root
    finally:
        # Git only needs writable directories to unlink the disposable files.
        for directory, mode in reversed(directories):
            directory.chmod(mode)


class ReviewCancellation(threading.Event):
    """A reviewer may time out without cancelling the parent delivery."""
    def __init__(self, parent: threading.Event, deadline: float):
        super().__init__()
        self.parent = parent
        self.deadline = deadline

    def is_set(self) -> bool:
        return self.parent.is_set() or time.monotonic() >= self.deadline

    def wait(self, timeout: float | None = None) -> bool:
        remaining = max(0.0, self.deadline - time.monotonic())
        self.parent.wait(remaining if timeout is None else min(timeout, remaining))
        return self.is_set()


@contextmanager
def _review_slot(db_dir: Path, pid: str, cfg: dict[str, Any], parent: threading.Event) -> Iterator[threading.Event]:
    """Bound reviewer sessions across worker processes sharing the project DB."""
    limit = cfg.get("max_concurrent_pre_land_reviews", 1)
    timeout = float(cfg.get("timeout_seconds", 300))
    if type(limit) is not int or limit < 1 or not math.isfinite(timeout) or timeout <= 0:
        raise ValidationError("invalid pre-land review concurrency or timeout")
    waiting = ReviewCancellation(parent, time.monotonic() + cfg.get("queue_wait_timeout_seconds", 1800.0))
    slots = db_dir / "pre_land_review_slots" / sha256_json(pid)
    slots.mkdir(parents=True, exist_ok=True)
    while not waiting.is_set():
        for index in range(limit):
            with (slots / str(index)).open("a+b") as slot:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if waiting.is_set():
                    break
                yield ReviewCancellation(parent, time.monotonic() + timeout)
                return
        waiting.wait(0.1)
    raise TimeoutError("waiting for pre-land review capacity")


def _gated_review_route(cfg, op, task):
    return gated_review_route(cfg, op.payload.get("changed_files") or [], task, op.lock_key,
                              verified=op.payload.get("changed_files_verified") is True)


def _review_candidate(cfg, app, op, cancel_event, **kwargs):
    try:
        with _review_slot(app.db.path.parent, op.project_id, cfg, cancel_event) as cancel:
            kwargs.setdefault("solution_catalog_lines", load_reviewer_solution_catalog(kwargs.get("project_config"), kwargs.get("workdir")))
            review = run_pre_land_candidate_review(cancel_event=cancel, **kwargs)
            if cancel.is_set() and review.get("verdict") not in ("reject", "uncertain"):
                raise TimeoutError("pre-land review deadline expired")
            return review
    except subprocess.TimeoutExpired as exc:
        if isinstance(exc.cmd, (list, tuple)) and exc.cmd[0] == "git":
            raise  # The candidate snapshot could not be verified.
        return {"verdict": "error", "infra_reason": "timeout", "error": str(exc)}
    except TimeoutError as exc:
        return {"verdict": "error", "infra_reason": "timeout", "error": str(exc)}
    except RuntimeError as exc:
        category = classify_reviewer_error(str(exc))["category"]
        if category not in ("quota_exhausted", "rate_limited"):
            raise
        return {"verdict": "error", "infra_reason": category, "error": str(exc)}


def _observe_local_shadow(app, spec, op, cfg, packet: dict[str, Any] | Exception, routing, project_config,
                          fingerprint, stop, queued):
    started = None
    calls = 0

    def count_call():
        nonlocal calls
        calls += 1

    payload = op.payload
    try:
        if isinstance(packet, Exception):
            raise packet
        remaining = cfg["queue_wait_timeout_seconds"] - (time.monotonic() - queued)
        if remaining <= 0 or stop.is_set():
            raise TimeoutError("local shadow review cancelled or queue deadline expired")
        with _review_slot(app.db.path.parent, op.project_id,
                          {**cfg, "queue_wait_timeout_seconds": remaining}, stop) as cancel:
            started = time.monotonic()
            packet.update(review_profile=routing["review_profile"], review_profile_spec=routing["review_profile_spec"],
                          **merge_preview.reviewer_paths(payload))
            repo = Path(pre_land_repo_path(spec))
            app.workspaces.ensure_commit(op.project_id, repo, payload["authoritative_base_sha"])
            with _readonly_candidate_checkout(app, op.project_id, repo, payload["commit_sha"]) as workdir:
                review = run_pre_land_candidate_review(
                    task_packet=packet, base_sha=payload["authoritative_base_sha"], head_sha=payload["commit_sha"],
                    candidate_tree_oid=payload["candidate_tree_oid"], workdir=workdir,
                    project_config=project_config, cancel_event=cancel, on_reviewer_call=count_call,
                    solution_catalog_lines=load_reviewer_solution_catalog(project_config, workdir),
                )
                if cancel.is_set() and review.get("verdict") not in ("reject", "uncertain"):
                    review = {**review, "verdict": "error", "error": "local shadow review cancelled or timed out"}
    except Exception as exc:
        review = {"verdict": "error", "error": f"{type(exc).__name__}: {exc}"}
    finished = time.monotonic()
    runs = review.get("reviewer_runs") or []
    report = candidate_review_report(app,
        spec, {**payload, **routing}, review, packet=packet, fingerprint=fingerprint, mode="shadow", executor="local",
        elapsed_s=finished - queued, high_risk=False,
    )
    report.update(queue_wait_seconds=round((started or finished) - queued, 3),
                  duration_seconds=round(finished - (started or finished), 3),
                  reviewer_call_count=calls)

    def publish(conn):
        app.db.pin_cas(conn, "pre_land_review", fingerprint, [report["cas_sha256"]])
        app.db.kv_cas_put_in_tx(conn, op.project_id, "pre_land_review", fingerprint, report)
        if runs:
            record_reviewer_cooldowns_from_runs(app.db, conn, op.project_id, runs, acceptance_batch_policy(project_config),
                                                source="pre_land", now=time.time())
    return publish


def _review_tree_matches(repo: str, payload: dict[str, Any], merged_sha: str) -> bool:
    git = ["git", "-C", repo]
    ancestor = subprocess.run([*git, "merge-base", "--is-ancestor", payload["authoritative_base_sha"],
                               payload["commit_sha"]], capture_output=True, timeout=10)
    tree = subprocess.run([*git, "rev-parse", "--verify", f"{merged_sha}^{{tree}}"],
                          capture_output=True, text=True, timeout=10)
    return ancestor.returncode == 0 and tree.returncode == 0 and tree.stdout.strip() == payload["candidate_tree_oid"]


def _disjoint_merge_tree(repo: str, old_base: str, payload: dict[str, Any], task: TaskRecord) -> str | None:
    """Return the projected tree only for a clean merge across a disjoint base advance."""
    new_base = payload["authoritative_base_sha"]
    git = ["git", "-C", repo]
    try:
        paths = {check_safe_relpath(p) for p in (*(payload.get("changed_files") or ()), *task.owned_paths) if p}
        if not paths:
            return None
        subprocess.run([*git, "merge-base", "--is-ancestor", old_base, new_base],
                       check=True, capture_output=True, timeout=10)
        moved = git_diff_paths(Path(repo), f"{old_base}..{new_base}")
        if any(paths_overlap(path, other) for path in paths for other in moved):
            return None
        merge = subprocess.run([*git, "merge-tree", "--write-tree", new_base, payload["commit_sha"]],
                               check=True, capture_output=True, timeout=10)
        return merge.stdout.partition(b"\n")[0].decode("ascii") or None
    except (OSError, subprocess.SubprocessError, UnicodeError, ValidationError):
        return None


def _disjoint_base_pass(db, spec, task, op):
    payload = op.payload
    new_base = payload["authoritative_base_sha"]
    head = payload["commit_sha"]
    with db.read() as conn:
        candidates = db.reusable_pre_land_pass_candidates(conn, spec.project_id, task.task_id, head, time.time())
    repo = pre_land_repo_path(spec)
    if not candidates or not repo:
        return None
    for prior in candidates:
        old_base = prior.get("authoritative_base_sha")
        if not old_base or old_base == new_base:
            continue
        if _pre_land_fingerprint(spec, task, op, base_sha_override=old_base) != prior.get("fingerprint"):
            continue
        if _disjoint_merge_tree(repo, old_base, payload, task) is not None:
            return prior
    return None


def _enqueue_pre_land_job(db, conn, op, fingerprint, mode, high_risk, packet_sha, now,
                          *, queue_wait_timeout_seconds=1800.0, authors=(), policy_sha=None, prior_review_sha=None,
                          routing=None):
    key = (op.project_id, PRE_LAND_QUEUE, fingerprint)
    entry = db.kv_get_in_tx(conn, *key)
    previous = entry[1] if entry else {}
    # The caller has already checked the verdict cache in this transaction.
    if not previous or previous["status"] in ("failed", "completed"):
        prior_fields = (
            {
                "prior_review_commit_sha": prior_review_sha,
                "prior_review_git_ref": f"refs/dcp/pre-land/{fingerprint[:16]}-prev",
            }
            if prior_review_sha
            else {}
        )
        job = {
            "fingerprint": fingerprint, "project_id": op.project_id, "task_id": op.payload["task_id"],
            **(routing or {}),
            "attempt_id": secrets.token_hex(16), "authors": list(authors), "prior_attempts": previous.get("attempts", 0),
            "review_policy_sha256": policy_sha, "attempts": previous.get("attempts", 0),
            "operation_id": op.operation_id, "mode": mode, "high_risk": high_risk,
            **{k: op.payload[k] for k in CANDIDATE_FIELDS}, "git_ref": f"refs/dcp/pre-land/{fingerprint[:16]}",
            **prior_fields,
            "task_packet_cas_sha256": packet_sha, "status": "pending", "claimed_by": None, "claim_token": None,
            "claimed_principal": None, "lease_until": None, "created_at": now, "updated_at": now,
            "enqueued_at": now, "queue_deadline": now + queue_wait_timeout_seconds,
            "completed_at": None, "error": None,
        }
        db.kv_cas_put_in_tx(conn, *key, job)
        older = conn.execute(
            "SELECT value_inline,value_cas_sha256 FROM pre_land_records WHERE project_id=? AND namespace=? "
            "AND task_id=? AND gated=? AND status='pending' AND (created_at,key)<(?,?)",
            (op.project_id, PRE_LAND_QUEUE, job["task_id"], mode == "gated", now, fingerprint),
        ).fetchall()
        if older:
            spec = ProjectRegistry(db).get(op.project_id, conn=conn).spec
            for row in older:
                fail_pre_land_job(db, conn, spec, db.unpack_json(*row), "superseded_by_newer_candidate", now)
    else:
        job = previous
        promote = mode == "gated" and job["mode"] == "shadow"
        # A retry can join an already claimed review after the original land timed out.
        # Bind settlement to the operation that is now waiting for this verdict.
        new_waiter = mode == "gated" and job.get("operation_id") != op.operation_id
        if promote or new_waiter or "attempt_id" not in job:
            job.setdefault("attempt_id", secrets.token_hex(16))
            if new_waiter:
                job.update(operation_id=op.operation_id, updated_at=now)
            if promote:
                job.update(mode=mode, high_risk=job.get("high_risk") or high_risk, updated_at=now)
            db.kv_cas_put_in_tx(conn, *key, job)
    db.pin_cas(conn, PRE_LAND_QUEUE, fingerprint, [job["task_packet_cas_sha256"]])
    return job


def _remote_review_result(db, conn, cache_key, attempt_id, entry):
    # A later land can already have requeued (or passed) the same candidate.
    attempt = db.kv_get_in_tx(conn, cache_key[0], PRE_LAND_ATTEMPT, attempt_id)
    if attempt:
        return attempt[1]["report"]
    pid, _, fp = cache_key
    if not entry or entry[1].get("attempt_id") != attempt_id or entry[1]["status"] == "failed":
        return None
    if entry[1]["status"] == "completed" and entry[1].get("report"):
        return entry[1]["report"]
    return db.reusable_pre_land_report(conn, pid, fp, time.time())


def _wait_remote_review(db, key, attempt_id, cfg, cancel_event):
    queue_key = (key[0], PRE_LAND_QUEUE, key[2])
    while not cancel_event.is_set():
        with db.read() as conn:
            conn.execute("BEGIN")
            entry = db.kv_get_in_tx(conn, *queue_key)
            report = _remote_review_result(db, conn, key, attempt_id, entry)
            if report:
                return report
        if not entry or entry[1].get("attempt_id") != attempt_id:
            return {"verdict": "error", "error": "remote pre-land review attempt replaced"}
        version, job = entry
        if job["status"] not in ("pending", "claimed"):
            reason = job.get("error") or "remote pre-land review ended without a report"
            review = {"verdict": "error", "error": reason}
            if reason in ("queue_timeout", "execution_timeout", "lease_expired"):
                review["infra_reason"] = "timeout"
            return review
        remaining = pre_land_job_deadline(job, cfg) - time.time()
        if remaining > 0:
            cancel_event.wait(min(remaining, cfg.get("remote_poll_interval_seconds", 1.0)))
            continue
        with db.write() as conn:
            current = db.kv_get_in_tx(conn, *queue_key)
            if current and current[0] == version and current[1].get("attempt_id") == attempt_id:
                spec = ProjectRegistry(db).get(key[0], conn=conn).spec
                expire_pre_land_job(db, conn, spec, current[1], cfg, time.time())
    return None


@contextmanager
def _pre_land_queue_transaction(app, pid, spec, fingerprint, head, prior_head=None):
    """Pin a hydrated remote packet before publishing its claimable queue row."""
    if fingerprint is None:
        with app.db.write() as conn:
            yield conn
        return

    key = (pid, PRE_LAND_QUEUE, fingerprint)
    repo = pre_land_repo_path(spec)
    # Serialize producers of this ref, including cleanup after a failed enqueue.
    # A receiver may finish an older attempt and delete the ref during preparation.
    with _branch_merge_lock(pid, "pre-land-queue", repo):
        try:
            for _ in range(3):
                before = app.db.kv_get(*key)
                update_pre_land_ref(spec, fingerprint, head)
                if prior_head:
                    update_pre_land_ref(spec, fingerprint, prior_head, suffix="-prev")
                with app.db.write() as conn:
                    current = app.db.kv_get_in_tx(conn, *key)
                    if (current and current[0]) != (before and before[0]):
                        continue
                    yield conn
                    return
            raise ConflictError("remote review changed repeatedly during enqueue")
        finally:
            entry = app.db.kv_get(*key)
            if not entry or entry[1]["status"] not in ("pending", "claimed"):
                update_pre_land_ref(spec, fingerprint, head, delete=True)
                if prior_head:
                    update_pre_land_ref(spec, fingerprint, prior_head, delete=True, suffix="-prev")


def _resolve_reachable_prior_sha(spec: ProjectSpec, packet: dict[str, Any], head_sha: str) -> str | None:
    prior_sha = _prior_review_sha(packet)
    if not prior_sha or prior_sha == head_sha or prior_sha.startswith("-"):
        return None
    repo = pre_land_repo_path(spec)
    if not repo or not Path(str(repo)).exists():
        return None
    try:
        probe = subprocess.run(
            ["git", "--git-dir", str(repo), "cat-file", "-e", f"{prior_sha}^{{commit}}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return prior_sha if probe.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _validate_waiver(app, conn, spec, task, op, now):
    waiver = task.context.get("pre_land_waiver")
    if not isinstance(waiver, dict):
        raise ConflictError("missing pre-land waiver")
    audit = conn.execute(
        "SELECT diff_inline,diff_cas_sha256 FROM audit_log WHERE seq=? AND project_id=? AND entity_type='task' "
        "AND entity_id=? AND action='task.pre_land_waiver'", (waiver.get("audit_seq"), op.project_id, task.task_id),
    ).fetchone()
    issued = {k: v for k, v in waiver.items() if k not in ("audit_seq", "consumed_operation_id")}
    if not audit or app.db.unpack_json(*audit) != issued or waiver.get("action") not in PRE_LAND_WAIVER_ACTIONS:
        raise ConflictError("pre-land waiver audit mismatch")
    if waiver.get("consumed_operation_id") not in (None, op.operation_id):
        raise ConflictError("pre-land waiver already consumed")
    if now >= waiver["expires_at"]:
        raise ConflictError("pre-land waiver expired")
    for key, expected in (
        ("expected_commit_sha", op.payload["commit_sha"]), ("expected_base_sha", op.payload["authoritative_base_sha"]),
        ("expected_tree_oid", op.payload["candidate_tree_oid"]), ("contract_fingerprint", waiver_contract_fingerprint(task)),
        ("policy_sha256", waiver_policy_sha256(spec)),
    ):
        if key in waiver and waiver[key] != expected:
            raise ConflictError(f"pre-land waiver {key} mismatch")
    return waiver


def _pre_land_review(
    app: ControlPlaneApp,
    op: OperationRecord,
    cancel_event: threading.Event,
    mode: str,
) -> dict[str, Any]:
    pid, payload = op.project_id, op.payload
    tid = payload["task_id"]
    claim_generation = payload.get("pre_land_claim_generation", sha256_json(payload.get("claim_token")))
    started = time.monotonic()
    reviewed_fingerprint = None
    proven_prior = None
    checked_fingerprint = None
    packet_fingerprint = None
    packet = packet_spec = None
    packet_sha = None
    packet_prior_sha = None
    attempt_id = None
    report = None
    local_runs = None
    notify_task = None
    while True:
        # A single transaction fences cache reads and publishes. Never hold the
        # SQLite writer or the branch lock during workspace setup or LLM work.
        with _pre_land_queue_transaction(
            app, pid, packet_spec, packet_fingerprint, payload["commit_sha"], packet_prior_sha,
        ) as conn:
            task = app.tasks.get(pid, tid, conn=conn)
            now = time.time()
            if (task.state not in ("ready", "claimed", "verifying")
                    or task.state != payload.get("expected_task_state")
                    or int(task.context.get("owner_gen") or 0) != payload.get("expected_owner_gen")
                    or sha256_json(task.claim_token) != claim_generation
                    or (task.claim_lease_until is not None and task.claim_lease_until <= now)):
                raise StaleClaimError(f"task claim changed or expired for {pid}/{tid}")
            active = conn.execute(
                "SELECT state FROM operations WHERE project_id=? AND operation_id=? "
                "AND state IN ('running', 'cancel_requested') "
                "AND claim_token=? AND lease_until>?", (pid, op.operation_id, op.claim_token, now),
            ).fetchone()
            if not active:
                raise StaleClaimError(f"operation claim changed or expired for {op.operation_id}")
            if active["state"] == "cancel_requested":
                cancel_event.set()
            spec = app.projects.get(pid, conn=conn).spec
            cfg = pre_land_config(spec)
            executor = cfg.get("executor", "local")
            if cfg.get("mode") != mode:
                raise ConflictError("pre-land review policy changed")
            if cancel_event.is_set():
                return {}
            profile, profile_spec, _ = _candidate_route(cfg, payload, task)
            routing = {"review_profile": profile, "review_profile_spec": profile_spec,
                       "routing_policy": {k: cfg[k] for k in _ROUTING_FIELDS if k in cfg}}
            ci = PreLandCI.for_candidate(spec, payload)
            allow_auto_split = ci.allows_auto_split(profile)
            if task.context.get("pre_land_waiver") is not None:
                waiver = _validate_waiver(app, conn, spec, task, op, now)
                return {"pre_land_review": {
                    **routing, **waiver, "mode": mode, "verdict": "waived", "would_block": False,
                    "commit_sha": payload["commit_sha"], "fingerprint": _pre_land_fingerprint(spec, task, op),
                }}
            if mode == "gated":
                override = task.context.get("pre_land_split_override")
                if isinstance(override, dict) and override.get("decision_id"):
                    exp_sha = str(override.get("expected_commit_sha") or "").strip()
                    if exp_sha and exp_sha != payload["commit_sha"]:
                        raise ConflictError("pre_land_split_override is bound to a different commit_sha")
                    if task.context.get("pre_land_auto_split_ready") is not None:
                        app.tasks.update_task_context(pid, tid, {"pre_land_auto_split_ready": None}, conn=conn)
                    return {
                        "pre_land_review": {
                            "mode": mode,
                            "verdict": "skipped",
                            **routing, "reason": "operator_split_override",
                            "decision_id": str(override["decision_id"]),
                        },
                        "pre_land_split_plan": {
                            "source": "operator_split_override",
                            "decision_id": str(override["decision_id"]),
                            "findings": list(override.get("findings") or []),
                            "note": str(override.get("note") or "")
                            or f"操作员审批放行（{override['decision_id']}）：满足 CI 条件并经 CAS 合入后将剩余缺陷拆入 P2 follow-up",
                            "reject_count": int(
                                override.get("review_reject_count") or task.context.get("review_reject_count") or 0
                            ),
                            "authorized_by": str(override.get("authorized_by") or "operator"),
                        },
                    }
            fingerprint = _pre_land_fingerprint(spec, task, op)
            ready = task.context.get("pre_land_auto_split_ready")
            if (mode == "gated" and isinstance(ready, dict) and ready.get("commit_sha") == payload["commit_sha"]
                    and ready.get("expected_contract_fp") != fingerprint):
                task = app.tasks.update_task_context(pid, tid, {"pre_land_auto_split_ready": None}, conn=conn, now=now)
            if mode == "gated" and reviewed_fingerprint is not None and fingerprint != reviewed_fingerprint:
                raise ConflictError("candidate contract changed during pre-land review")
            high_risk = False
            if mode == "gated" or profile == "exempt" or cfg.get("parallel_first_pass"):
                skip, high_risk = _gated_review_route(cfg, op, task)
                if skip and (mode == "gated" or profile == "exempt"):
                    return {"pre_land_review": {**routing, "mode": mode, "verdict": "skipped", "reason": skip,
                                                **({"fingerprint": fingerprint} if profile == "exempt" else {})}}
            key = (pid, "pre_land_review", fingerprint)
            existing = app.db.reusable_pre_land_report(conn, pid, fingerprint, now)
            if attempt_id and fingerprint == reviewed_fingerprint:
                entry = app.db.kv_get_in_tx(conn, pid, PRE_LAND_QUEUE, fingerprint)
                report = _remote_review_result(app.db, conn, key, attempt_id, entry) or report
            elif existing:
                report = {**existing, "cached": True}
            elif fingerprint != reviewed_fingerprint:
                report = None
            if report is None and proven_prior is not None:
                # Recheck the source verdict/expiry and the live contract after releasing
                # the writer for the Git proof. An exact concurrent verdict takes priority.
                old_base = proven_prior["authoritative_base_sha"]
                prior_fp = proven_prior["fingerprint"]
                if (fingerprint == checked_fingerprint
                        and app.db.reusable_pre_land_report(conn, pid, prior_fp, now) == proven_prior):
                    report = {**proven_prior, "cached": True, "fingerprint": fingerprint,
                              "authoritative_base_sha": payload["authoritative_base_sha"],
                              "reused_from_base_sha": old_base, "reused_from_fingerprint": prior_fp}
                proven_prior = None
            if report is not None:
                if local_runs is not None and fingerprint == reviewed_fingerprint:
                    record_reviewer_cooldowns_from_runs(
                        app.db, conn, pid, local_runs, acceptance_batch_policy(spec.config), source="pre_land", now=now,
                    )
                if executor == "remote_pull":
                    check_pre_land_infra_risk(app, spec, report, task)
                if executor == "local" or report["verdict"] in ("pass", "reject"):
                    app.db.pin_cas(conn, "pre_land_review", fingerprint, [report["cas_sha256"]])
                    app.db.kv_cas_put_in_tx(conn, *key, report)
                elif not report.get("worker_id"):
                    # Keep delivery-side failures out of the reusable candidate verdict cache.
                    wait_id = sha256_json([pid, fingerprint, op.operation_id, "timeout"])
                    app.db.pin_cas(conn, PRE_LAND_ATTEMPT, wait_id, [report["cas_sha256"]])
                    app.db.kv_cas_put_in_tx(conn, pid, PRE_LAND_ATTEMPT, wait_id, {"report": report})
                result = {"pre_land_review": report}
                if mode == "gated" and report["verdict"] == "reject":
                    if has_active_delivery_fence(task.context, now=now):
                        raise ConflictError("task already fenced for delivery")
                    feedback = task.context.get("review_feedback") or {}
                    if feedback.get("review_fingerprint") != report["fingerprint"]:
                        task = apply_pre_land_reject(app,
                            conn, spec, task, op, report, now, allow_auto_split=allow_auto_split,
                        )
                        feedback = task.context["review_feedback"]
                    result["finding_ids"] = feedback["open_finding_ids"]
                    ready = task.context.get("pre_land_auto_split_ready")
                    if task.state == "escalated":
                        result.update(
                            escalated=True, escalation_kind="rework_arbitration",
                            decision_id=task.context.get("decision_id"),
                            recommended_action=task.context["rework_arbitration_meta"]["recommended_action"],
                        )
                        notify_task = task
                    elif (allow_auto_split and isinstance(ready, dict)
                          and ready.get("commit_sha") == payload["commit_sha"]
                          and ready.get("review_fingerprint") == report["fingerprint"]
                          and ready.get("expected_contract_fp") == _pre_land_fingerprint(spec, task, op)):
                        result["auto_split_after_ci"] = True
                        result["pre_land_split_plan"] = {
                            "source": "auto_split_on_non_blocking_max_rejects",
                            "findings": ready["split_findings"],
                            **{k: ready[k] for k in ("note", "reject_count", "major_count",
                                                     "review_fingerprint", "expected_contract_fp")},
                        }
                    else:
                        if task.state == "verifying":
                            app.tasks.transition_internal(pid, tid, "verifying", "claimed", conn=conn, now=now)
                        notify_task = task
                        result.update(
                            rebuttal_api=f"POST /v1/projects/{pid}/tasks/{tid}/rebuttals",
                            rebuttal_hint="Submit finding_id, commit_sha and evidence for the revised candidate.",
                            verify_command=shlex.join(["dcp", "verify", "--project", pid, "--aggregate", f"task:{tid}",
                                                       "--mode", "precheck", "--commit"]) + ' "$(git rev-parse HEAD)"',
                        )
                break

            job = None
            if executor == "local":
                active_cooldowns = active_reviewer_cooldowns(app.db, pid, conn=conn, now=now)
                project_config = with_review_section(spec.config, post_land={
                    **review_post_land_cfg(spec.config), "cooldown_profiles": sorted(active_cooldowns),
                })
            if executor == "remote_pull" and packet_fingerprint == fingerprint and spec == packet_spec:
                job = _enqueue_pre_land_job(
                    app.db, conn, op, fingerprint, mode, high_risk, packet_sha, now,
                    queue_wait_timeout_seconds=cfg["queue_wait_timeout_seconds"],
                    authors=_candidate_authors(task, op), policy_sha=sha256_json(review_post_land_cfg(candidate_reviewer_config(spec.config))),
                    prior_review_sha=packet_prior_sha, routing=routing,
                )

        if mode == "shadow" and (executor == "local" or job is not None):
            if executor == "local":
                try:
                    packet = _candidate_task_packet(app, task)
                    if packet is None:
                        continue  # Refresh the fingerprint if the text changed during hydration.
                    packet["high_risk"] = high_risk
                except Exception as exc:
                    packet = exc.with_traceback(None)  # Report the snapshot failure through shadow review.
                app.shadow_reviews.submit(pid, fingerprint, cfg, partial(
                    _observe_local_shadow, app, spec, op, cfg, packet, routing, project_config, fingerprint,
                ))
            return {"pre_land_review": {
                **(routing if routing["routing_policy"] else {}),
                "mode": mode, "executor": executor, "verdict": "queued", "would_block": False,
                "findings_count": 0, "cached": False, "queued": True, "fingerprint": fingerprint, "cas_sha256": None,
            }}

        if job is not None:
            packet_fingerprint = None  # The queue now owns the refs for this attempt.
            reviewed_fingerprint = fingerprint
            attempt_id = job["attempt_id"]
            report = _wait_remote_review(app.db, key, attempt_id, cfg, cancel_event)
            if report is None:
                with app.db.write() as conn:
                    entry = app.db.kv_get_in_tx(conn, pid, PRE_LAND_QUEUE, fingerprint)
                    if entry and entry[1]["status"] == "pending" and entry[1].get("attempt_id") == attempt_id:
                        reason = "cancelled" if cancel_event.is_set() else "delivery_timeout"
                        fail_pre_land_job(app.db, conn, spec, entry[1], reason, time.time())
            if cancel_event.is_set():
                return {}
            if report is not None and "cas_sha256" in report:
                continue
            review = report or {"verdict": "error", "infra_reason": "timeout", "error": "remote pre-land review timed out"}
        else:
            if fingerprint != checked_fingerprint and (mode == "gated" or executor == "remote_pull"):
                checked_fingerprint = fingerprint
                proven_prior = _disjoint_base_pass(app.db, spec, task, op)
                if proven_prior is not None:
                    continue
            try:
                packet = _candidate_task_packet(app, task)
                if packet is None:
                    continue
                packet.update(review_profile_spec=profile_spec, review_profile=profile, high_risk=high_risk)
                packet.update(merge_preview.reviewer_paths(payload))
                if executor == "remote_pull":
                    packet_sha = app.db.cas.put_json(packet).sha256
                    packet_spec = spec
                    packet_fingerprint = fingerprint
                    packet_prior_sha = _resolve_reachable_prior_sha(spec, packet, payload["commit_sha"])
                    continue  # Fence the hydrated packet and recheck the cache before enqueue.
                repo = Path(spec.config.get("verify", {}).get("repo_path") or spec.config["goal_catalog"]["repo_path"])
                app.workspaces.ensure_commit(pid, repo, payload["authoritative_base_sha"])
                with _readonly_candidate_checkout(app, pid, repo, payload["commit_sha"]) as workdir:
                    review = _review_candidate(
                        cfg, app, op, cancel_event, task_packet=packet,
                        base_sha=payload["authoritative_base_sha"], head_sha=payload["commit_sha"],
                        candidate_tree_oid=payload["candidate_tree_oid"], workdir=workdir,
                        project_config=project_config,
                    )
            except Exception as exc:
                review = {"verdict": "error", "error": f"{type(exc).__name__}: {exc}", "findings": []}
        report = candidate_review_report(app,
            spec, {**payload, **routing}, review, packet=packet, fingerprint=fingerprint, mode=mode, executor=executor,
            elapsed_s=time.monotonic() - started, high_risk=high_risk,
        )
        if executor == "local":
            local_runs = review.get("reviewer_runs") or []
            check_pre_land_infra_risk(app, spec, report, task)
        reviewed_fingerprint = fingerprint

    if notify_task is not None:
        notify_pre_land_reject(app, spec, notify_task)
    return result


def _validate_pre_land_merge(
    app: ControlPlaneApp, op: OperationRecord, merged_sha: str, repo: str, report: dict[str, Any],
    review_cfg: dict[str, Any], verification_summary: dict[str, Any], owner_receipt: dict[str, Any],
    *, split_plan: dict[str, Any] | None = None, verification=None, pr_base_tree: tuple[str, str] | None = None,
) -> bool:
    payload = op.payload
    pid, tid = op.project_id, payload["task_id"]
    # The caller holds the target branch lock through the subsequent exact-head CAS.
    matches = bool(report.get("fingerprint")) and (
        _resolve_branch_head_sha(repo, payload["target_branch"]) == payload["authoritative_base_sha"]
    )
    proof_task = None
    if pr_base_tree is not None:
        matches = pr_base_tree == (payload["authoritative_base_sha"], payload["candidate_tree_oid"])
    elif matches and report.get("reused_from_base_sha"):
        matches = False
        if report.get("verdict") == "pass":
            proof_task = app.tasks.get(pid, tid)
            tree = _disjoint_merge_tree(repo, report["reused_from_base_sha"], payload, proof_task)
            matches = tree is not None and tree == _resolve_git_ref(repo, f"{merged_sha}^{{tree}}")
    elif matches:
        matches = _review_tree_matches(repo, payload, merged_sha)
    with app.db.write() as conn:
        task = app.tasks.get(pid, tid, conn=conn)
        if proof_task is not None and task.owned_paths != proof_task.owned_paths:
            matches = False
        fence = task.context.get("delivery_fence") or {}
        app.tasks.validate_settlement_owner(task, owner_receipt, require_active=True)
        spec = app.projects.get(pid, conn=conn).spec
        if not PreLandCI.for_candidate(spec, payload).ci_ok(verification):
            raise ConflictError("pre-land CI authorization changed")
        if report.get("verdict") == "waived":
            waiver = _validate_waiver(app, conn, spec, task, op, time.time())
            if not matches or waiver["decision_id"] != report["decision_id"]:
                raise ConflictError("stale pre-land waiver snapshot")
            fence = {**fence, "waiver_decision_id": waiver["decision_id"]}
        elif report.get("verdict") == "skipped" and report.get("reason") == "operator_split_override":
            override = task.context.get("pre_land_split_override")
            if not isinstance(override, dict) or str(override.get("decision_id") or "") != str(report.get("decision_id") or ""):
                raise ConflictError("stale pre-land split override")
            exp_sha = str(override.get("expected_commit_sha") or "").strip()
            if exp_sha and exp_sha != payload["commit_sha"]:
                raise ConflictError("pre_land_split_override commit mismatch")
        elif split_plan and split_plan.get("expected_contract_fp"):
            if _pre_land_fingerprint(spec, task, op) != split_plan["expected_contract_fp"]:
                raise ConflictError("stale pre-land review contract")
        elif report.get("fingerprint"):
            if _pre_land_fingerprint(spec, task, op) != report["fingerprint"]:
                raise ConflictError("stale pre-land review contract")
        elif report["verdict"] == "skipped":
            live_cfg = review_pre_land_cfg(spec.config)
            if live_cfg != review_cfg or not _gated_review_route(live_cfg, op, task)[0]:
                raise ConflictError("pre-land review route changed")
        if not matches and "pre_land_degraded_reason" in verification_summary:
            raise ConflictError("stale pre-land snapshot during degraded delivery")
        # Restart recovery only consumes this receipt after the exact merge intent is proven applied.
        app.tasks.update_task_context(pid, tid, {"delivery_fence": {
            **fence, "validated_merge_sha": merged_sha if pr_base_tree is None else None,
            "verification_summary": verification_summary,
        }}, conn=conn)
    return matches


def _catalog_file_version(path: Path | None) -> tuple[int, int, int, int] | None:
    if path is None:
        return None
    try:
        stat_result = path.stat()
    except FileNotFoundError:
        return None
    return stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns


@contextmanager
def _settlement_transaction(app: ControlPlaneApp, pid: str, tid: str, head: str):
    """Load external catalog evidence, then fence its inputs through the FSM write."""
    for _ in range(3):
        project = app.projects.get(pid)
        task = app.tasks.get(pid, tid)
        spec = project.spec
        config = spec.config.get("goal_catalog") or {}
        inline = isinstance(config.get("inline"), dict)
        catalog_file = config.get("file_path")
        path = Path(catalog_file).expanduser() if isinstance(catalog_file, str) and catalog_file.strip() and not inline else None
        repo = config.get("repo_path") or (spec.config.get("verify") or {}).get("repo_path")
        ref = catalog_ref(spec)
        # Catalog awards and canonical lands share this lock. Hold it through the
        # write so the branch cannot move between loading the catalog and settlement.
        versioned_repo = repo if config.get("repo_relpath") and path is None and not inline else None
        lock = _branch_merge_lock(pid, ref.removeprefix("refs/heads/"), repo) if versioned_repo else nullcontext()
        with lock:
            file_version = _catalog_file_version(path)
            catalog = load_project_goal_catalog(spec)
            if versioned_repo and catalog is not None and _resolve_git_ref(repo, ref) != catalog.source_commit:
                continue
            with app.db.write() as conn:
                if (app.projects.get(pid, conn=conn) != project or app.tasks.get(pid, tid, conn=conn) != task
                        or _catalog_file_version(path) != file_version):
                    continue
                if (task.context.get("delivery_fence") or {}).get("commit_sha") != head:
                    raise StaleClaimError(f"delivery head changed before settling {tid}")
                yield conn, spec, task, catalog
                return
    raise ConflictError("task or catalog changed repeatedly during settlement")


def default_operation_handler(
    app: ControlPlaneApp, op: OperationRecord, cancel_event: threading.Event, *, fast_lane: bool = False,
) -> tuple[str, Any, str | None]:
    """Return `(outcome, result_dict, error_str)` faithfully mapping uncertain/failed/cancelled."""
    observations: dict[str, Any] = {}
    try:
        res = _execute_operation(app, op, cancel_event, observations, fast_lane=fast_lane)
        if isinstance(res, SettledOperation):
            return res
        outcome, result, error = res
    except path_delivery.Deferred as deferred:
        record = deferred.record
        return SettledOperation(record.state, record.result, record.error)
    except Exception as exc:
        interrupted = _recover_interrupted_land(app, op, observations)
        if isinstance(interrupted, SettledOperation):
            return interrupted
        if interrupted is not None:
            outcome, result, error = interrupted
            return outcome, {**result, **observations}, error
        if not observations:
            raise
        # Preserve the same worker error mapping while retaining the observation
        # when a downstream verify, gate or merge raises.
        return "failed", observations, f"{type(exc).__name__}: {exc}"
    if observations:
        result = {**result, **observations}
    return outcome, result, error


def _execute_operation(
    app: ControlPlaneApp, op: OperationRecord, cancel_event: threading.Event, observations: dict[str, Any],
    *, fast_lane: bool = False,
) -> tuple[str, Any, str | None]:
    proj = app.projects.get(op.project_id)
    if op.kind == "patrol":
        if cancel_event.is_set():
            return "cancelled", {"cancelled": True}, "cancelled_by_request"
        if not is_patrol_enabled(proj.spec.config):
            return "succeeded", {"skipped": True, "reason": "patrol_disabled"}, None
        summary = run_project_patrol(app.db, proj.spec)
        try:
            app.schedules.reset_timer(op.project_id, PATROL_SCHEDULE_ID)
        except Exception:
            _LOG.debug("failed to reset patrol schedule timer for %s", op.project_id, exc_info=True)
        return "succeeded", summary, None

    plugin = app.plugins.get(proj.spec.adapter)
    payload = op.payload if isinstance(op.payload, dict) else {}

    if op.kind == "verify":
        raw_commit = str(payload.get("commit_sha") or "").strip()
        if not raw_commit or raw_commit == "HEAD":
            branch = str(
                payload.get("branch")
                or proj.spec.config.get("merge", {}).get("target_branch")
                or proj.spec.default_branch
            )
            resolved = _resolve_branch_head_sha(proj.spec.config.get("verify", {}).get("repo_path"), branch)
            if not resolved:
                return "failed", {"branch": branch}, f"unable_to_resolve_branch_head:{branch}"
            commit_sha = resolved
        else:
            commit_sha = raw_commit

        if skipped := unchanged_head(app.schedules, op, commit_sha):
            return "succeeded", skipped, None

        verify_mode = str(payload.get("mode", "targeted"))
        try:
            res = app.verifier.run_for_project(
                proj.spec,
                plugin,
                aggregate_key=op.aggregate_key,
                commit_sha=commit_sha,
                changed_files=tuple(payload.get("changed_files", ())),
                mode=verify_mode,
                allow_reuse=bool(payload.get("allow_reuse", True)),
                cancel_event=cancel_event,
                task_id=payload.get("task_id"),
                operation_id=op.operation_id,
                base_sha=payload.get("authoritative_base_sha") or payload.get("expected_base_sha"),
                targeted_nodeids=tuple(payload.get("targeted_nodeids") or ()),
                targeted_lane=payload.get("targeted_lane"),
            )
        except VerificationSkipped as exc:
            return "succeeded", {"status": "skipped", "reason": str(exc), "commit_sha": commit_sha}, None
        verify_result = res.to_dict()
        if verify_mode == "precheck":
            verify_result.update(mode=verify_mode, is_authoritative_ci=False)
        outcome, error = operation_outcome(res, cancel_event)
        return outcome, verify_result, error

    if op.kind == "deliver":
        head = str(payload["commit_sha"])
        changed = tuple(payload.get("changed_files", ()))
        skip_att = payload.get("skip_ci_attestation")
        ci = PreLandCI.for_candidate(proj.spec, payload)
        use_skip_ci = ci.use_skip_ci
        if fast_lane and not use_skip_ci:
            demoted = app.ops.demote_fast_lane(op.project_id, op.operation_id, op.claim_token or "")
            return SettledOperation(demoted.state, demoted.result, demoted.error)
        owner_target = payload.get("owner_target")
        pr_number = payload.get("pr_number")
        is_github_pr_merge = ci.github_pr
        cfg_target_branch = str(proj.spec.config.get("merge", {}).get("target_branch", proj.spec.default_branch))
        expected_base_sha = str(payload.get("expected_base_sha") or "").strip() or None
        verify_repo_path = str(proj.spec.config.get("verify", {}).get("repo_path") or "").strip()

        pinned_branch = payload.get("target_branch")
        if pinned_branch and pinned_branch != cfg_target_branch:
            return "failed", {"delivered": False}, "target branch changed after submission"
        pinned_base = payload.get("authoritative_base_sha")
        # B pins review evidence. Only an explicit client base is a merge
        # precondition; concurrent non-conflicting squash lands use the live CAS.
        if stop := merge_preview.base_guard(app, proj, plugin, op, ci, _resolve_branch_head_sha):
            return stop

        review_cfg = review_pre_land_cfg(proj.spec.config)
        review_mode = pre_land_config(proj.spec).get("mode", "off")
        gated = review_mode == "gated"
        if payload.get("pre_land_gated") and not gated:
            return "failed", {"delivered": False}, "pre_land_policy_changed"
        report = {}
        prefix = None
        if payload.get("task_id"):
            live_task = app.tasks.get(op.project_id, payload["task_id"])
            if live_task.context.get("pre_land_waiver"):
                if review_mode not in ("gated", "shadow") or op.authority.get("mode") != "declarative_land":
                    raise ConflictError("pre-land waiver requires a declarative candidate snapshot")
                gated = True
            try:
                op = path_delivery.prepare(app, proj.spec, plugin, op, live_task)
            except StaleClaimError as exc:
                return "failed", {"delivered": False, "ownership_lost": True}, f"task_ownership_lost: {exc}"
            payload = op.payload
            changed = tuple(payload.get("changed_files", ()))
            if stop := merge_preview.preview(app, proj.spec, op, is_github_pr_merge, observations):
                return stop
        if (review_mode in ("gated", "shadow") and payload.get("task_id")
                and op.authority.get("mode") == "declarative_land"):
            if gated and (not pinned_base or "pre_land_claim_generation" not in payload):
                return "failed", {"delivered": False}, "missing_pre_land_snapshot"
            if not use_skip_ci:
                prefix, stop = before_review(app, proj.spec, plugin, op, cancel_event, observations)
                if stop:
                    return stop
            try:
                observations.update(
                    _pre_land_review(
                        app,
                        op,
                        cancel_event,
                        review_mode,
                    )
                )
            except StaleClaimError as exc:
                error = f"task_ownership_lost: {exc}"
                return "failed", {"delivered": False, "ownership_lost": True, "error": error}, error
            except Exception as exc:
                if gated or app.tasks.get(op.project_id, payload["task_id"]).context.get("pre_land_waiver"):
                    return "failed", {"delivered": False}, f"pre_land_review_failed: {exc}"
                _LOG.exception("unable to record shadow review for %s", op.operation_id)
                observations["pre_land_review"] = {
                    "mode": "shadow", "verdict": "error", "would_block": True,
                    "findings_count": 0, "cached": False, "cas_sha256": None, "error": str(exc)[:200],
                }

            if cancel_event.is_set():
                return "cancelled", {"delivered": False}, "cancelled_by_request"
            report = observations["pre_land_review"]
            gated = gated or report["verdict"] == "waived"
            if gated and report["verdict"] not in ("pass", "skipped", "waived"):
                if report["verdict"] == "reject":
                    if "pre_land_split_plan" not in observations:
                        return "failed", {"delivered": False}, "pre_land_review_rejected"
                elif report["verdict"] == "uncertain":
                    return "uncertain", {"delivered": False}, "pre_land_review_uncertain"
                else:
                    if not (report.get("infra_reason") and review_cfg.get("fail_open_on_infra_error") is True
                            and not report["high_risk"] and not is_github_pr_merge
                            and (not use_skip_ci or report.get("review_profile") == "artifact_integrity")):
                        return "failed", {"delivered": False}, "pre_land_review_unavailable"
                    if (_resolve_branch_head_sha(verify_repo_path, pinned_branch) != pinned_base
                            or not _review_tree_matches(verify_repo_path, payload, head)):
                        return "failed", {"delivered": False}, "stale_pre_land_snapshot"
                    observations["pre_land_degraded_reason"] = report["infra_reason"]

        v = None
        if not use_skip_ci:
            try:
                v = finish_verification(app, proj.spec, plugin, op, cancel_event, prefix)
            except VerificationSkipped as exc:
                return "failed", {"delivered": False, "verification": {"status": "skipped", "reason": str(exc)}}, "ci_unsatisfied"
            if cancel_event.is_set():
                return "cancelled", {"verification": v.to_dict()}, "cancelled_by_request"

        review_key = f"pr:{pr_number}" if is_github_pr_merge else op.aggregate_key
        kv = app.db.kv_get(proj.spec.project_id, "review_observations", f"{review_key}:{head}")
        review_input = kv[1] if kv is not None else {}
        decision = evaluate_gate(
            proj.spec,
            plugin,
            aggregate_key=op.aggregate_key,
            head_sha=head,
            changed_files=changed,
            changed_files_verified=payload.get("changed_files_verified") is True,
            verification=v,
            review_input=review_input,
            skip_ci_authorized=use_skip_ci,
        )
        if decision.status != "ready":
            if decision.actionable and owner_target:
                app.wakes.enqueue(
                    WakeSignal(
                        project_id=proj.spec.project_id,
                        delivery_id=f"wake:{op.aggregate_key}:{head[:12]}:{decision.reason}",
                        aggregate_key=op.aggregate_key,
                        target=str(owner_target),
                        reason=decision.reason,
                        head_sha=head,
                        summary=decision.to_dict(),
                    )
                )
                app.wakes.flush(proj.spec, plugin)
            outcome = "uncertain" if decision.status == "uncertain" else "failed"
            return outcome, {"delivered": False, "decision": decision.to_dict()}, decision.reason

        if gated and not ci.ci_ok(v):
            return "failed", {"delivered": False, "decision": decision.to_dict()}, "ci_unsatisfied"

        # Acquire narrow branch merge critical-section mutex ONLY for TOCTOU checks + delivery fencing + atomic CAS merge.
        merge_target_branch = str(decision.merge["target_branch"])
        if (pinned_branch and merge_target_branch != pinned_branch) or (
            is_github_pr_merge and merge_target_branch != cfg_target_branch
        ):
            return "failed", {"delivered": False}, "merge decision changed pinned target branch"
        raw_task_id = payload.get("task_id")
        task_id = str(raw_task_id).strip() if isinstance(raw_task_id, str) and raw_task_id.strip() else None
        expected_ct = str(payload.get("claim_token") or "").strip() or None
        fence_token = None
        owner_receipt = {
            "operation_id": op.operation_id,
            "expected_owner_gen": payload.get("expected_owner_gen"),
            "expected_task_state": payload.get("expected_task_state"),
        }

        def acquire_task_fence(paths: tuple[str, ...], *, added_paths: tuple[str, ...] = ()) -> None:
            nonlocal fence_token
            if owner_receipt["expected_owner_gen"] is None or owner_receipt["expected_task_state"] is None:
                raise StaleClaimError("task-linked land lacks an enqueue-time ownership snapshot")
            try:
                fenced = app.tasks.acquire_delivery_fence(
                    proj.spec.project_id, task_id, operation_id=op.operation_id, commit_sha=head,
                    claim_token=expected_ct, expected_owner_gen=owner_receipt["expected_owner_gen"],
                    expected_task_state=owner_receipt["expected_task_state"], changed_paths=paths,
                    expected_spec_rev=payload.get("expected_path_spec_rev"), operation_claim_token=op.claim_token,
                    added_paths=added_paths, project_config=proj.spec.config, ack_spec_rev=payload.get("ack_spec_rev"),
                )
            except DetailedConflictError as exc:
                path_delivery.handle_contention(app, proj.spec, op, paths, added_paths, exc)
            fence_token = fenced.context["delivery_fence"]["fence_token"]
            owner_receipt["fence_token"] = fence_token

        policy_exempt = (report.get("verdict") == "skipped"
                         and report.get("reason") in ("policy_exempt", "exempt_label")
                         and report.get("review_profile") == "exempt")
        pre_ref_match = False
        landed_paths: tuple[str, ...] | None = None
        verification_summary = {
            "verification_run_id": v.run_id if v is not None else None,
            "ci_mode": "skip_ci_authorized" if use_skip_ci else "verified",
        }
        if observations.get("pre_land_split_plan"):
            verification_summary["pre_land_split_plan"] = observations["pre_land_split_plan"]
        if "pre_land_degraded_reason" in observations:
            verification_summary["pre_land_degraded_reason"] = observations["pre_land_degraded_reason"]

        def _release_fence_best_effort() -> None:
            nonlocal fence_token
            if not fence_token or not task_id:
                return
            try:
                app.tasks.release_delivery_fence(proj.spec.project_id, task_id, operation_id=op.operation_id, fence_token=fence_token)
            except Exception:
                _LOG.warning("failed to release delivery fence for %s/%s (op=%s)", proj.spec.project_id, task_id, op.operation_id, exc_info=True)
            finally:
                fence_token = None

        with merge_preview.checked_window(app, proj.spec, plugin, op, cancel_event, observations,
                                          _branch_merge_lock, merge_target_branch, verify_repo_path,
                                          decision.merge["strategy"], ci) as stop:
            if stop:
                return stop
            proof = observations.get("merge_preview")
            # Mechanical TOCTOU re-check for protected catalog governance lands before mutating target branch.
            # Always recompute authoritative changed files from Git when a protected catalog is configured (fail-closed!).
            gov_att = payload.get("catalog_governance") if isinstance(payload.get("catalog_governance"), dict) else None
            cat_cfg = proj.spec.config.get("goal_catalog")
            cat_relpath = (
                str(cat_cfg.get("repo_relpath") or "").strip().lstrip("/")
                if isinstance(cat_cfg, dict)
                else ""
            )
            require_explicit_cat = bool(isinstance(cat_cfg, dict) and cat_cfg.get("require_explicit_catalog_accept", False))
            cat_repo_str = str(
                (cat_cfg.get("repo_path") if isinstance(cat_cfg, dict) else None)
                or (proj.spec.config.get("verify") or {}).get("repo_path")
                or ""
            ).strip()
            effective_changed = set(changed)
            live_base_for_cat: str | None = None
            if cat_relpath and require_explicit_cat:
                if not cat_repo_str or not Path(cat_repo_str).exists():
                    err_msg = f"catalog governance check failed: repo unavailable to inspect protected '{cat_relpath}'"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                live_base_for_cat = _resolve_branch_head_sha(cat_repo_str, merge_target_branch)
                if not live_base_for_cat:
                    err_msg = f"catalog governance check failed: unable to resolve target branch head for protected '{cat_relpath}'"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                try:
                    diff_proc = subprocess.run(
                        ["git", "-C", cat_repo_str, "diff", "--name-only", f"{live_base_for_cat}..{head}"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                    )
                except subprocess.TimeoutExpired:
                    err_msg = f"catalog governance check failed: git diff timed out for protected '{cat_relpath}'"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                if diff_proc.returncode != 0:
                    err_msg = f"catalog governance check failed: unable to compute git diff for protected '{cat_relpath}'"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                effective_changed = {line.strip().lstrip("/") for line in diff_proc.stdout.splitlines() if line.strip()}
            live_gov_diff: dict[str, Any] | None = None
            if gov_att is not None or (cat_relpath and cat_relpath in effective_changed and require_explicit_cat):
                if task_id:
                    err_msg = "self-grading blocked: catalog governance land cannot carry task_id"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                if require_explicit_cat and (gov_att is None or not str(gov_att.get("reason") or "").strip()):
                    err_msg = "catalog governance reason required for protected goal catalog update"
                    return "failed", {"delivered": False, "error": err_msg}, err_msg
                if cat_repo_str and Path(cat_repo_str).exists() and cat_relpath:
                    cat_repo = Path(cat_repo_str)
                    live_base = live_base_for_cat or _resolve_branch_head_sha(cat_repo_str, merge_target_branch)
                    new_text = app.workspaces.read_file_at_commit(proj.spec.project_id, cat_repo, head, cat_relpath)
                    if new_text is None:
                        err_msg = f"catalog governance blocked: cannot delete protected goal catalog '{cat_relpath}'"
                        return "failed", {"delivered": False, "error": err_msg}, err_msg
                    new_raw = loads_strict_json(new_text, max_bytes=1024 * 1024)
                    old_raw = None
                    if live_base:
                        old_text = app.workspaces.read_file_at_commit(proj.spec.project_id, cat_repo, live_base, cat_relpath)
                        if old_text is not None:
                            old_raw = loads_strict_json(old_text, max_bytes=1024 * 1024)
                    diff_err, live_gov_diff = validate_catalog_governance_diff(old_raw, new_raw)
                    if diff_err is not None:
                        return "failed", {"delivered": False, "error": diff_err}, diff_err

            if task_id:
                try:
                    gh_policy = resolve_github_sync_policy(proj.spec)
                except ValidationError as exc:
                    error = str(exc)
                    return "failed", {"delivered": False, "error": error}, error

            # Execute merge: GitHub PR mode OR local bare-repo CAS mode
            if is_github_pr_merge:
                try:
                    pr = app.github.fetch_pr_snapshot(proj.spec, pr_number)
                    validate_pr_target(pr, merge_target_branch, head, expected_base_sha)
                    if getattr(pr, "merged", False):
                        raise ConflictError("pull request already merged before delivery")
                    if requires_live_review(proj.spec, plugin.review):
                        latest = record_review_observation(app.db, proj.spec, pr_number, pr)
                        verdict = plugin.review.evaluate(proj.spec, aggregate_key=review_key, head_sha=head,
                                                         review_input=latest, now=time.time())
                        if verdict.status != "approved":
                            raise ConflictError(f"live PR review: {verdict.reason}")
                    validate_candidate = requires_candidate_validation(plugin.merge, proj.spec)
                    if task_id or validate_candidate:
                        if not verify_repo_path:
                            raise ConflictError("cannot inspect live trees for PR merge: verify.repo_path required")
                        repo = Path(verify_repo_path)
                        tree = projected_pr_tree(repo, pr.base_sha, head, decision.merge["strategy"])
                        if proof and (proof["base_sha"], proof["tree_oid"]) != (pr.base_sha, tree):
                            raise ConflictError("PR merge projection changed after verification")
                        projected_paths, projected_added = task_delivery_path_changes(repo, pr.base_sha, tree)
                    if validate_candidate:
                        validate_pr_candidate(plugin.merge, proj.spec, repo, pr.base_sha, head, tree,
                                              projected_paths, decision.merge["strategy"])
                    if task_id:
                        acquire_task_fence(projected_paths, added_paths=projected_added)
                        if policy_exempt or report.get("verdict") == "waived" or observations.get("pre_land_split_plan"):
                            _validate_pre_land_merge(
                                app, op, head, verify_repo_path, report, review_cfg, verification_summary, owner_receipt,
                                split_plan=observations.get("pre_land_split_plan"), verification=v,
                                pr_base_tree=(pr.base_sha, tree),
                            )
                    else:
                        path_delivery.reserve_pr(app.db, op, verify_repo_path, pr.base_sha, head,
                                                 decision.merge["strategy"],
                                                 (projected_paths, projected_added) if validate_candidate else None)
                    mres = app.github.merge_pr_exact_sha(
                        proj.spec,
                        pr_number,
                        expected_head_sha=head,
                        strategy=decision.merge["strategy"],
                    )
                except StaleClaimError as exc:
                    _release_fence_best_effort()
                    return "failed", {"delivered": False, "ownership_lost": True}, f"task_ownership_lost: {exc}"
                except path_delivery.Deferred:
                    raise
                except MergeOutcomeUnknown as exc:
                    # The PUT may have reached GitHub. Only observe from here on.
                    try:
                        observed = app.github.fetch_pr_snapshot(proj.spec, pr_number)
                        validate_pr_target(observed, merge_target_branch, head)
                        if not observed.merged or not observed.merge_commit_sha:
                            raise ConflictError("no confirmed PR merge commit")
                        mres = {"merged": True, "sha": observed.merge_commit_sha, "reconciled": True}
                    except Exception as check_error:
                        return "uncertain", {
                            "delivered": False, "task_id": task_id, "decision": decision.to_dict(),
                        }, f"{exc}: {check_error}"
                except ConflictError as exc:
                    _release_fence_best_effort()
                    return "failed", {"delivered": False, "task_id": task_id}, f"ConflictError: {exc}"
                except Exception:
                    _release_fence_best_effort()
                    raise

                # The merge API fences the head but cannot fence the base ref.
                # Keep the task fenced on ambiguous/failed confirmation after the PUT.
                merged_sha = mres.get("sha")
                try:
                    if not merged_sha or not app.github.verify_commit_on_ref(proj.spec, merge_target_branch, merged_sha):
                        raise ConflictError(f"merge commit {merged_sha!r} unconfirmed on refs/heads/{merge_target_branch}")
                    if validate_candidate or proof:
                        actual_tree = _resolve_git_ref(verify_repo_path, f"{merged_sha}^{{tree}}")
                        if actual_tree is None:
                            confirm_pr_candidate(app.github, proj.spec, merged_sha, tree)
                        elif actual_tree != tree:
                            raise ConflictError("merged PR tree differs from the validated candidate")
                except Exception as exc:
                    return "uncertain", {
                        "delivered": False, "task_id": task_id, "target_branch": merge_target_branch, "merge": mres,
                    }, f"PR merge confirmation failed: {exc}"
                merge_info = mres
                if proof:
                    merge_info = {**mres, "old_base_sha": proof["base_sha"]}
                    landed_paths = projected_paths
                exempt_routes = review_cfg.get("exempt_labels") or any(
                    rule["profile"] == "exempt" for rule in review_cfg.get("profile_routing_rules", ())
                )
                if task_id and (exempt_routes or report.get("verdict") == "waived"):
                    actual_base = _resolve_git_ref(verify_repo_path, f"{merged_sha}^1")
                    actual_tree = _resolve_git_ref(verify_repo_path, f"{merged_sha}^{{tree}}")
                    pre_ref_match = actual_base == pinned_base and actual_tree == payload.get("candidate_tree_oid")
                    merge_info = {**merge_info, "old_base_sha": actual_base or proof["base_sha"]}
                    if actual_base == pr.base_sha and actual_tree == tree:
                        landed_paths = projected_paths
                    elif exempt_routes:
                        landed_paths = ()  # An incomplete merged diff cannot authorize an exemption.
                        try:
                            if actual_base and actual_tree and decision.merge["strategy"] != "rebase":
                                landed_paths = task_delivery_path_changes(repo, actual_base, merged_sha)[0]
                            else:
                                # A rebased PR may span multiple commits, or its result may only exist remotely.
                                confirmed = app.github.fetch_pr_snapshot(proj.spec, pr_number)
                                if (confirmed.merged and confirmed.merge_commit_sha == merged_sha
                                        and confirmed.head_sha == head and confirmed.base_branch == merge_target_branch
                                        and confirmed.complete):
                                    landed_paths = tuple(sorted(set(projected_paths).union(confirmed.changed_files)))
                        except (ConflictError, UnavailableError, ValidationError, OSError, subprocess.SubprocessError):
                            _LOG.warning("Unable to verify changed files for merged PR %s", pr_number, exc_info=True)
            else:
                repo_path = proj.spec.config.get("verify", {}).get("repo_path")
                if not repo_path:
                    _release_fence_best_effort()
                    return "failed", {"delivered": False, "decision": decision.to_dict()}, "no_repo_path_configured"

                def validate_before_update(merged_sha: str, paths: tuple[str, ...]) -> dict[str, Any] | None:
                    nonlocal pre_ref_match, landed_paths
                    landed_paths = paths
                    merge_preview.assert_verified_tree(repo_path, merged_sha, proof)
                    validate_post_merge(
                        plugin.merge,
                        proj.spec,
                        merged_commit_sha=merged_sha,
                        changed_files=paths,
                        base_sha=_resolve_git_ref(Path(str(repo_path)), f"refs/heads/{merge_target_branch}"),
                    )
                    added = task_delivery_added_paths(Path(str(repo_path)), f"refs/heads/{merge_target_branch}", merged_sha) if paths else ()
                    if task_id:
                        acquire_task_fence(paths, added_paths=added)
                    else:
                        path_delivery.reserve_unbound(app.db, op, paths, added=added)
                    if gated and report:
                        pre_ref_match = _validate_pre_land_merge(
                            app, op, merged_sha, verify_repo_path, report, review_cfg, verification_summary, owner_receipt,
                            split_plan=observations.get("pre_land_split_plan"), verification=v,
                        )

                    if task_id:
                        return {
                            **owner_receipt, "task_id": task_id, "claim_token": expected_ct,
                            "commit_sha": head, "merged_commit_sha": merged_sha, "target_branch": merge_target_branch,
                            "target_state": "awaiting_acceptance", "sync_github": payload.get("sync_github"),
                            "summary": {**verification_summary, "commit_sha": merged_sha, "source_commit_sha": head, "pr_number": pr_number,
                                        "base_sha": proof["base_sha"], "path_operation_id": op.operation_id,
                                        "changed_files": list(paths[:64]), "changed_files_complete": len(paths) <= 64,
                                        "post_land_review_required": True},
                        }
                    return None

                task_title: str | None = None
                if task_id:
                    try:
                        task_title = app.tasks.get(proj.spec.project_id, task_id).title
                    except Exception:
                        task_title = None

                try:
                    mres_local = merge_local_cas(
                        Path(str(repo_path)),
                        source_commit=head,
                        target_branch=merge_target_branch,
                        expected_base_sha=merge_preview.expected_base(payload, observations),
                        strategy=decision.merge["strategy"],
                        commit_message=payload.get("commit_message"),
                        task_id=task_id,
                        task_title=task_title,
                        db=app.db,
                        project_id=proj.spec.project_id,
                        aggregate_key=op.aggregate_key,
                        intent_id=f"mi:{op.operation_id}",
                        pre_ref_update_validator=validate_before_update,
                        allow_noop=task_id is None,
                        allow_checked_out_branch=bool(proj.spec.config.get("merge", {}).get("allow_checked_out_branch", False)),
                    )
                except (GitMergeTreeUnsupported, GitRefMissing, MergeConflict) as exc:
                    _release_fence_best_effort()
                    cpaths = list(getattr(exc, "paths", ())[:64])
                    extra = merge_preview.conflict_detail(app, proj.spec, payload, merge_preview.expected_base(payload, observations), exc.code, conflict_paths=cpaths)
                    return "failed", {"delivered": False, "task_id": task_id, "error_code": exc.code, **({"conflict_paths": cpaths} if cpaths else {}), **extra}, str(exc)
                except StaleClaimError as exc:
                    _release_fence_best_effort()
                    return "failed", {"delivered": False, "ownership_lost": True, "task_id": task_id}, f"task_ownership_lost: {exc}"
                except ConflictError as exc:
                    _release_fence_best_effort()
                    exc_text = str(exc)
                    if "base branch moved" in exc_text or "atomic update-ref CAS failed" in exc_text:
                        err_msg = f"ConflictError: {exc_text}"
                        return (
                            "failed",
                            {
                                "delivered": False,
                                "base_branch_moved": True,
                                "error": err_msg,
                                "decision": decision.to_dict(),
                            },
                            err_msg,
                        )
                    if task_id:
                        return "failed", {
                            "delivered": False, "task_id": task_id, "error": exc_text,
                        }, f"ConflictError: {exc_text}"
                    raise
                except Exception:
                    # Reconciliation acquires the branch lock after this scope unwinds.
                    with app.db.read() as conn:
                        prepared = conn.execute("SELECT 1 FROM merge_intents WHERE project_id=? AND intent_id=?",
                                                (op.project_id, f"mi:{op.operation_id}")).fetchone()
                    if not prepared:
                        _release_fence_best_effort()
                    raise
                merged_sha = mres_local.new_head_sha
                merge_info = dict(mres_local.__dict__)
                merge_info["commit_subject"] = _read_commit_subject(Path(str(repo_path)), merged_sha)

        # Best-effort non-blocking canonical->remote backup push (never blocks or fails local land).
        if not is_github_pr_merge and merge_info.get("merged"):
            gb_cfg = resolve_git_backup_config(proj.spec)
            if gb_cfg["enabled"] and gb_cfg["push_on_land"]:
                try:
                    app.trigger_git_backup_async(
                        proj.spec.project_id,
                        reason="post_land",
                        force_check=False,
                    )
                except Exception:
                    _LOG.warning(
                        "failed to schedule post-land git backup for %s",
                        proj.spec.project_id,
                        exc_info=True,
                    )

        # Link issue references using the subject, even when the commit message was omitted.
        commit_subject = str(merge_info.get("commit_subject") or payload.get("commit_message") or merged_sha)
        commit_subject = commit_subject.strip().partition("\n")[0][:240] or merged_sha
        merge_info["commit_subject"] = commit_subject
        principal_name = op.authority.get("principal") if isinstance(op.authority, dict) else None
        linked_tasks = _record_recent_commit_on_tasks(
            app,
            proj.spec.project_id,
            commit_sha=merged_sha,
            commit_subject=commit_subject,
            explicit_task_id=task_id,
            principal=str(principal_name) if principal_name else None,
        )
        if linked_tasks:
            merge_info["linked_tasks"] = linked_tasks

        # Optionally transition linked TaskBoard task (hard-coupled to Goal Catalog when configured).
        # NEVER swallow settlement failure as "succeeded": persist `merged_pending_settlement` and return "uncertain"!
        task_completion: dict[str, Any] | None = None
        settlement_status: str | None = None
        settlement_error: str | None = None
        pending_settlement_record: dict[str, Any] | None = None
        promote_after_land = not gated
        if task_id:
            summary_paths = changed if landed_paths is None else landed_paths
            summary_payload = {
                "commit_sha": merged_sha, "source_commit_sha": head, "base_sha": merge_info.get("old_base_sha"), "path_operation_id": op.operation_id,
                "changed_files": list(summary_paths[:64]),
                "changed_files_complete": bool(summary_paths) and len(summary_paths) <= 64 and (
                    landed_paths is not None or payload.get("changed_files_verified") is True
                ),
                "pr_number": pr_number,
                **verification_summary,
            }
            target_state = "awaiting_acceptance"
            settlement_summary: dict[str, Any] = dict(summary_payload)
            unaccepted_ids: list[str] = []
            want_gh_pref = payload.get("sync_github")
            want_gh_sync = gh_policy["enabled"] and (
                want_gh_pref if isinstance(want_gh_pref, bool) else gh_policy["auto_close_on_complete"]
            )
            completed_task_rec = None
            try:
                with _settlement_transaction(app, op.project_id, task_id, head) as (conn, live_spec, task, catalog):
                    live_cfg = review_pre_land_cfg(live_spec.config)
                    gated = gated or live_cfg.get("mode") == "gated"
                    app.tasks.validate_settlement_owner(task, owner_receipt, require_active=True)
                    split_plan = observations.get("pre_land_split_plan")
                    clear = {}
                    if task.context.get("pre_land_auto_split_ready") is not None:
                        clear["pre_land_auto_split_ready"] = None
                    if split_plan is not None and task.context.get("pre_land_split_override") is not None:
                        clear["pre_land_split_override"] = None
                    if clear:
                        app.tasks.update_task_context(op.project_id, task_id, clear, conn=conn)
                    direct_done = False
                    waived = report.get("verdict") == "waived"
                    live_ci = PreLandCI.for_candidate(live_spec, payload)
                    ci_ok = live_ci.ci_ok(v)
                    if split_plan and not ci_ok:
                        raise ConflictError("split CI authorization changed during settlement")
                    landed_exempt = bool(live_cfg.get("exempt_labels") or live_cfg.get("profile_routing_rules")) and (
                        resolve_pre_land_review_profile(pre_land_config(live_spec), landed_paths, task) == "exempt"
                    )
                    if gated and split_plan is None:
                        if waived:
                            waiver = _validate_waiver(app, conn, live_spec, task, op, time.time())
                            authorized = (waiver["action"] == "allow_land_direct"
                                          and task.context["delivery_fence"].get("waiver_decision_id") == waiver["decision_id"])
                        elif policy_exempt:
                            authorized = landed_exempt and (not use_skip_ci or live_ci.skip_direct_done)
                        else:
                            authorized = (report.get("verdict") == "pass"
                                          and live_cfg.get("allow_pre_land_direct_done") is True
                                          and (not use_skip_ci or live_ci.skip_direct_done))
                        # Local CAS records the validated SHA before updating the ref. For a PR
                        # the provider confirms membership first, then we check the actual merge tree.
                        proven_merge = (task.context["delivery_fence"].get("validated_merge_sha") == merged_sha
                                        or (is_github_pr_merge and (waived or policy_exempt)))
                        direct_done = (
                            (waived or live_cfg.get("mode") == "gated") and authorized and ci_ok
                            and (policy_exempt or (pre_ref_match and merge_info.get("old_base_sha") == pinned_base))
                            and proven_merge
                            and report["fingerprint"] == _pre_land_fingerprint(live_spec, task, op)
                        )
                    elif not gated:
                        policy_exempt = landed_exempt
                        direct_done = policy_exempt and ci_ok
                    reviewed_land = gated or policy_exempt
                    if reviewed_land:
                        promote_after_land = False
                    completion = evaluate_task_completion(
                        conn, app.tasks, op.project_id, task_id, source="gated_land" if reviewed_land else "task",
                        candidate_pass=direct_done,
                        resolve=partial(completion_requirements, plugins=app.plugins, gated_land=reviewed_land,
                                        catalog_loader=lambda spec: catalog, rule_evaluator=partial(merge_preview.settlement_rule,
                                            evaluate_task_acceptance_rule, summary_paths, landed_paths is not None)),
                    )
                    if (split_plan and split_plan["source"] == "auto_split_on_non_blocking_max_rejects"
                            and {"requires_human_signoff", "manual_acceptance"}.intersection(completion.blockers)):
                        raise ConflictError("automatic split requires human signoff")
                    unaccepted_ids = completion.requirements.unaccepted
                    require_post_review = ((waived or policy_exempt) and not direct_done) or split_plan is not None
                    if require_post_review and "independent_review" not in completion.blockers:
                        completion.blockers.append("independent_review")
                    if completion.blockers:
                        settlement_summary = {**summary_payload, **completion.summary()}
                        if reviewed_land:
                            settlement_summary["post_land_review_required"] = True
                        t_rec = app.tasks.mark_awaiting_acceptance(
                            proj.spec.project_id,
                            task_id,
                            summary=settlement_summary,
                            expected_claim_token=expected_ct,
                            sync_github_on_complete=want_gh_pref,
                            operation_id=op.operation_id, conn=conn,
                        )
                        task_completion = {
                            "task_id": t_rec.task_id,
                            "state": "awaiting_acceptance",
                            "awaiting_goal_items": unaccepted_ids,
                            "unblocked": [],
                            "github_sync": None,
                        }
                    else:
                        target_state = "done"
                        if gated:
                            settlement_summary.update(
                                accepted_via=("policy_exempt" if policy_exempt else
                                              "operator_waiver" if waived else "pre_land_review"),
                                pre_land_review_fingerprint=report["fingerprint"],
                            )
                        elif policy_exempt:
                            settlement_summary["accepted_via"] = "policy_exempt"
                        t_rec, unblocked = app.tasks.complete_task(
                            proj.spec.project_id,
                            task_id,
                            summary=settlement_summary,
                            actor=str(principal_name or "worker"),
                            expected_claim_token=expected_ct,
                            queue_github_close=(True if want_gh_sync else None),
                            github_sync_explicit=want_gh_pref is True,
                            operation_id=op.operation_id, conn=conn,
                        )
                        completed_task_rec = t_rec
                        task_completion = {
                            "task_id": t_rec.task_id,
                            "state": "done",
                            "unblocked": unblocked,
                            "github_sync": None,
                        }
                settlement_status = "settled"
                split_plan = observations.get("pre_land_split_plan")
                if (
                    split_plan is not None
                    and task_completion is not None
                    and task_completion.get("state") == "awaiting_acceptance"
                    and ci_ok
                ):
                    try:
                        split_receipt = submit_decision(app,
                            op.project_id,
                            task_id,
                            {
                                "note": split_plan["note"],
                                "findings": split_plan["findings"],
                                "automatic_split": split_plan["source"] == "auto_split_on_non_blocking_max_rejects",
                            },
                            authorized_action="accept_and_split_followup",
                            require_operator=lambda: None,
                            actor=str(split_plan.get("authorized_by") or "pre_land_auto_split"),
                        )
                        if not (split_receipt.get("followup_task") or {}).get("task_id"):
                            raise ConflictError("split settlement lacks follow-up task receipt")
                        settled_task = split_receipt.get("task") or {}
                        fup_task = split_receipt.get("followup_task") or {}
                        task_completion = {
                            "task_id": task_id,
                            "state": settled_task.get("state") or "done",
                            "followup_task_id": fup_task.get("task_id"),
                            "split_source": split_plan.get("source"),
                            "unblocked": list(split_receipt.get("unblocked") or []),
                            "github_sync": split_receipt.get("github_sync"),
                        }
                    except Exception as exc:
                        # The parent is already durably awaiting acceptance. Never replay its merge.
                        return "uncertain", {
                            "delivered": True, "task_id": task_id, "merge": merge_info,
                            "task_completion": task_completion, "settlement_status": "split_followup_pending",
                        }, f"split_followup_pending: {exc}"
            except Exception as exc:
                if gated:
                    # Recovery only replays a transition. It cannot certify a still-current review.
                    target_state = "awaiting_acceptance"
                    settlement_summary.pop("accepted_via", None)
                    settlement_summary.pop("pre_land_review_fingerprint", None)
                settlement_status = "merged_pending_settlement"
                settlement_error = f"merged_pending_settlement: {type(exc).__name__}: {exc}"
                pending_settlement_record = {
                    "status": "merged_pending_settlement",
                    **owner_receipt,
                    "task_id": task_id,
                    "commit_sha": head,
                    "merged_commit_sha": merged_sha,
                    "target_branch": merge_target_branch,
                    "target_state": target_state,
                    "claim_token": expected_ct,
                    "summary": settlement_summary,
                    "awaiting_goal_items": unaccepted_ids,
                    "sync_github": want_gh_pref if target_state == "awaiting_acceptance" else want_gh_sync,
                    "github_sync_explicit": want_gh_pref is True,
                    "error": str(exc)[:500],
                    "recorded_at": time.time(),
                }
                task_ctx_persisted = False
                try:
                    app.tasks.record_merged_pending_settlement(
                        proj.spec.project_id,
                        task_id,
                        pending_settlement_record,
                    )
                    task_ctx_persisted = True
                except Exception:
                    _LOG.warning(
                        "failed to persist merged_pending_settlement in task context %s/%s; using KV fallback",
                        proj.spec.project_id,
                        task_id,
                        exc_info=True,
                    )
                kv_persisted = False
                try:
                    save_settlement_copy(app, op, pending_settlement_record)
                    kv_persisted = True
                except Exception:
                    _LOG.warning(
                        "failed to persist merged_pending_settlement in KV for %s/%s",
                        proj.spec.project_id,
                        task_id,
                        exc_info=True,
                    )
                task_completion = {
                    "task_id": task_id,
                    "settlement_status": "merged_pending_settlement",
                    "target_state": target_state,
                    "merged_commit_sha": merged_sha,
                    "persisted_in_task_context": task_ctx_persisted,
                    "persisted_in_kv": kv_persisted,
                    "error": str(exc),
                }

            # Best-effort immediate GitHub close flush AFTER durable task completion already committed.
            if settlement_status == "settled" and completed_task_rec is not None:
                suppress_task_operator_notifications(app, proj.spec.project_id, task_id, reason="deliver_done")
            if settlement_status == "settled" and completed_task_rec is not None and want_gh_sync:
                try:
                    gh_sync = sync_task_completion_best_effort(
                        app.projects,
                        app.tasks,
                        app.github,
                        proj.spec.project_id,
                        task_id,
                        expected_generation=int(completed_task_rec.context.get("completion_gen") or 1),
                    )
                    if task_completion is not None:
                        task_completion["github_sync"] = gh_sync
                except Exception:
                    _LOG.warning(
                        "best-effort github sync after task completion failed for %s/%s",
                        proj.spec.project_id,
                        task_id,
                        exc_info=True,
                    )

        # Reconcile versioned Goal Catalog after landing (e.g., if this commit updated acceptance-catalog.json)
        reconcile_rep: dict[str, Any] | None = None
        try:
            invalidate_goal_catalog_cache()
            if settlement_status != "merged_pending_settlement":
                reconcile_rep = reconcile_goal_alignment(
                    app.projects, app.tasks, proj.spec.project_id, promote_accepted=promote_after_land, plugins=app.plugins,
                )
        except Exception:
            _LOG.debug("goal catalog reconcile skipped after land for %s", proj.spec.project_id, exc_info=True)

        if settlement_status == "merged_pending_settlement":
            if owner_target:
                app.wakes.enqueue(
                    WakeSignal(
                        project_id=proj.spec.project_id,
                        delivery_id=f"merged-pending:{op.aggregate_key}:{merged_sha[:12]}",
                        aggregate_key=op.aggregate_key,
                        target=str(owner_target),
                        reason="merged_pending_settlement",
                        head_sha=merged_sha,
                        summary={
                            "merge": merge_info,
                            "task_id": task_id,
                            "settlement_status": "merged_pending_settlement",
                            "error": settlement_error,
                        },
                    )
                )
                app.wakes.flush(proj.spec, plugin)
            return (
                "uncertain",
                {
                    "delivered": True,
                    "settlement_status": "merged_pending_settlement",
                    "merged_commit_sha": merged_sha,
                    "task_id": task_id,
                    "ci_mode": "skip_ci_authorized" if use_skip_ci else "verified",
                    "skip_ci_attestation": skip_att if use_skip_ci else None,
                    "catalog_governance": None,
                    "merge": merge_info,
                    "decision": decision.to_dict(),
                    "task_completion": task_completion,
                    "pending_settlement": pending_settlement_record,
                },
                settlement_error,
            )

        catalog_gov_result: dict[str, Any] | None = None
        if gov_att is not None:
            gov_reason = str(gov_att.get("reason") or "catalog governance update")
            gov_actor = str(gov_att.get("principal") or principal_name or "local")
            gov_rel = str(gov_att.get("repo_relpath") or cat_relpath or "acceptance-catalog.json")
            gov_diff = live_gov_diff if live_gov_diff is not None else (gov_att.get("diff") or {})
            issue_comments: dict[str, Any] | None = None
            if gov_att.get("comment_affected_issues") and proj.spec.provider == "github":
                issue_comments = comment_catalog_governance_on_issues(
                    proj.spec,
                    app.github,
                    commit_sha=merged_sha,
                    reason=gov_reason,
                    actor=gov_actor,
                    diff_summary=gov_diff,
                )
            audit_id = app.db.append_audit(
                project_id=proj.spec.project_id,
                entity_type="goal_catalog",
                entity_id=gov_rel,
                action="catalog.govern",
                actor=gov_actor,
                reason=gov_reason,
                diff={
                    "commit_sha": merged_sha,
                    "base_sha": merge_info.get("old_base_sha") if isinstance(merge_info, dict) else None,
                    "governance_diff": gov_diff,
                    "reconciled": (reconcile_rep or {}).get("reconciled"),
                    "issue_comments": issue_comments,
                },
            )
            catalog_gov_result = {
                "authorized": True,
                "reason": gov_reason,
                "actor": gov_actor,
                "audit_id": audit_id,
                "diff": gov_diff,
                "reconciled": (reconcile_rep or {}).get("reconciled"),
                "issue_comments": issue_comments,
            }

        if owner_target:
            app.wakes.enqueue(
                WakeSignal(
                    project_id=proj.spec.project_id,
                    delivery_id=f"merged:{op.aggregate_key}:{merged_sha[:12]}",
                    aggregate_key=op.aggregate_key,
                    target=str(owner_target),
                    reason="merged",
                    head_sha=merged_sha,
                    summary={"merge": merge_info, "decision": decision.to_dict()},
                )
            )
            app.wakes.flush(proj.spec, plugin)
        return (
            "succeeded",
            {
                "delivered": True,
                "ci_mode": "skip_ci_authorized" if use_skip_ci else "verified",
                "skip_ci_attestation": skip_att if use_skip_ci else None,
                "catalog_governance": catalog_gov_result,
                "merge": merge_info,
                "decision": decision.to_dict(),
                "task_completion": task_completion,
            },
            None,
        )

    if op.kind == "observe_pr":
        pr_num = int(payload["pr"])
        snap = app.github.fetch_pr_snapshot(proj.spec, pr_num)
        record_review_observation(app.db, proj.spec, pr_num, snap)
        return "succeeded", {"pr": pr_num, "head_sha": snap.head_sha, "changed_count": len(snap.changed_files)}, None

    if op.kind == "flush_wakes":
        return "succeeded", app.wakes.flush(proj.spec, plugin), None

    if op.kind == "git_backup":
        if cancel_event.is_set():
            return "cancelled", {"cancelled": True}, "cancelled_by_request"
        res = sync_project_git_backup(
            app.db,
            proj.spec,
            force_check=bool(payload.get("force_check", True)),
            allow_disabled=bool(payload.get("allow_disabled", False)),
            reason=str(payload.get("reason") or "operation"),
        )
        if res.ok:
            return "succeeded", res.to_dict(), None
        return "failed", res.to_dict(), res.error or res.status

    return "failed", {"kind": op.kind}, f"unsupported_operation_kind:{op.kind}"


class WorkerPool(WorkerMaintenance):
    """Crash-proof concurrent thread pool with automatic lease heartbeats & periodic maintenance."""

    def __init__(
        self,
        app: ControlPlaneApp,
        *,
        concurrency: int = 4,
        poll_interval: float = 0.25,
        lease_seconds: float = 120.0,
        maintenance_tick_seconds: float = 5.0,
        prune_interval_seconds: float = 3600.0,
        event_handler: EventHandler = default_event_handler,
        operation_handler: OperationHandler = default_operation_handler,
    ) -> None:
        self.app = app
        self.concurrency = max(1, min(concurrency, 16))
        self.poll_interval = poll_interval
        self.lease_seconds = max(1.0, lease_seconds)
        self.maintenance_tick_seconds = maintenance_tick_seconds
        self.prune_interval_seconds = prune_interval_seconds
        self.event_handler = event_handler
        self.operation_handler = operation_handler
        self.stats = WorkerStats()
        self._stop = app.lifecycle.stopping
        self._threads: list[threading.Thread] = []
        self._deliveries = {}
        self._delivery_lock = threading.Lock()
        self._last_maint = 0.0
        self._last_prune = time.monotonic()
        self._sync_lock = threading.Lock()
        self._last_github_sync: dict[str, float] = {}
        self._github_sync_in_flight: set[str] = set()
        self._last_git_backup_trigger: dict[str, float] = {}
        self._started_at = time.monotonic()

    def _run_with_heartbeat(self, op: OperationRecord, *, fast_lane: bool = False) -> tuple[str, Any, str | None]:
        with track_claim(self.app.lifecycle, op) as cancel_event:
            rid = op.authority.get("request_id") or op.operation_id
            fields = {"request_id": rid, "operation_id": op.operation_id, "project_id": op.project_id}
            if op.kind == "deliver":
                with self._delivery_lock:
                    self._deliveries[op.claim_token] = (op, cancel_event)
            token = request_id.set(rid)
            try:
                result = self._execute_claim(op, cancel_event, fast_lane=fast_lane)
                _LOG.info("operation finished %s", json.dumps({**fields, "outcome": result[0]}), extra=fields)
                return result
            except Exception:
                _LOG.exception("operation failed", extra=fields)
                raise
            finally:
                request_id.reset(token)
                if op.kind == "deliver":
                    with self._delivery_lock:
                        self._deliveries.pop(op.claim_token, None)

    def _execute_claim(self, op, cancel_event, *, fast_lane: bool = False):
        hb_stop = threading.Event()
        hb_interval = max(0.2, self.lease_seconds / 3.0)

        def _heartbeat() -> None:
            while not hb_stop.wait(hb_interval):
                if self._stop.is_set() and self.app.lifecycle.remaining() == 0:
                    if op.kind != "deliver":
                        cancel_event.set()
                    return
                try:
                    _, cancelled = self.app.ops.renew_lease(
                        op.project_id, op.operation_id, op.claim_token or "", lease_seconds=self.lease_seconds,
                    )
                    if cancelled:
                        cancel_event.set()
                except StaleClaimError:
                    cancel_event.set()
                    return
                except Exception:
                    _LOG.exception("lease heartbeat error for %s/%s", op.project_id, op.operation_id)

        hb_thread = threading.Thread(target=_heartbeat, name=f"hb-{op.operation_id[:12]}", daemon=True)
        hb_thread.start()
        try:
            try:
                if op.kind == "deliver" and self._stop.is_set():
                    completion = ("cancelled", {"delivered": False}, "shutdown_before_execution")
                elif self.operation_handler is default_operation_handler:
                    completion = default_operation_handler(self.app, op, cancel_event, fast_lane=fast_lane)
                else:
                    completion = self.operation_handler(self.app, op, cancel_event)
            except Exception as exc:
                _LOG.exception("operation handler failed", extra={"operation_id": op.operation_id,
                                                                  "request_id": request_id.get()})
                completion = ("failed", None, f"{type(exc).__name__}: {exc}")
            if not isinstance(completion, SettledOperation):
                if queued := requeue_interrupted(self.app, op):
                    return queued
                self._finish_operation(op, *completion)
            return completion
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)

    def _finish_operation(self, op, outcome, result, error):
        notify = None

        def settle_unconsumed_reject(conn):
            nonlocal notify
            notify = settle_unconsumed_pre_land_reject(self.app, conn, op)

        on_finish = None
        if op.kind == "verify" and outcome == "succeeded":
            on_finish = partial(advance_cursor, schedules=self.app.schedules, op=op,
                                result=result, mode=op.payload.get("mode", "targeted"))
        if op.kind == "deliver" and isinstance(op.payload, dict) and op.payload.get("pre_land_gated"):
            review = result.get("pre_land_review", {}) if isinstance(result, dict) else {}
            remote_timeout = review.get("executor") == "remote_pull" and review.get("infra_reason") == "timeout"
            if remote_timeout or outcome == "cancelled":
                on_finish = settle_unconsumed_reject
        if recovery := merge_recovery.recovery_for(op, outcome, result):
            result = {**result, "recovery": recovery}
            on_finish = self.app.coordination.merge_notice_callback(op, recovery, on_finish)
        elif cont := continuation_recovery.recovery_for_operation(op, outcome, result, error):
            on_finish = self.app.coordination.continuation_notice_callback(op, cont, on_finish)
        self.app.ops.finish(
            op.project_id, op.operation_id, op.claim_token or "",
            outcome=outcome, result=result, error=error, on_finish=delivery_supersede.guard_finish(op, on_finish),
        )
        if notify:
            notify_pre_land_reject(self.app, *notify)

    def run_once(self, worker_id: str = "worker-once", *, run_maintenance: bool = True, project_id: str | None = None,
                 operation_id: str | None = None, lightweight_only: bool = False) -> bool:
        did_work = False
        if run_maintenance:
            self._expire_worker_leases()
            self.app.inbox.expire_event_leases()
            expired_tasks = self.app.tasks.expire_task_leases()
            if expired_tasks:
                self.stats.inc("task_leases_expired", len(expired_tasks))
            self.app.tasks.unblock_due_tasks()
            self._maintain_operator_notifications()
            self.app.coordination.sweep_idle_owned_tasks()

        if self._stop.is_set():
            return False
        ev = None if (operation_id or lightweight_only) else self.app.inbox.claim_next()
        if ev is not None:
            did_work = True
            try:
                if self.event_handler is default_event_handler:
                    default_event_handler(self.app, ev, acknowledge=True)
                else:
                    self.event_handler(self.app, ev)
                    self.app.inbox.complete(ev.project_id, ev.event_id, ev.claim_token or "")
                self.stats.inc("events_processed")
            except StaleClaimError:
                self.stats.inc("stale_claims_ignored")
            except Exception as exc:
                try:
                    self.app.inbox.fail(ev.project_id, ev.event_id, ev.claim_token or "", str(exc))
                except StaleClaimError:
                    self.stats.inc("stale_claims_ignored")
                self.stats.inc("events_failed")

        if self._stop.is_set():
            return did_work
        op = self.app.ops.claim_next(worker_id=worker_id, lease_seconds=self.lease_seconds, project_id=project_id,
                                     operation_id=operation_id, lightweight_only=lightweight_only)
        if op is not None:
            did_work = True
            try:
                outcome, result, err = self._run_with_heartbeat(op, fast_lane=lightweight_only)
                if outcome == "uncertain":
                    notify_uncertain_operation(self.app, op, result=result, error=err)
                landed = op.kind == "deliver" and outcome == "succeeded" and (result or {}).get("delivered") is True
                if landed or (outcome == "failed" and op.kind in ("verify", "deliver")):
                    try:
                        record_patrol_event(self.app, op.project_id, reason="deliver_landed" if landed else f"{op.kind}_failed")
                    except Exception:
                        _LOG.debug("event patrol trigger skipped for %s", op.project_id, exc_info=True)
                stat_key = {"succeeded": "operations_succeeded", "failed": "operations_failed",
                            "uncertain": "operations_uncertain", "cancelled": "operations_cancelled",
                            "queued": "operations_deferred"}[outcome]
                self.stats.inc(stat_key)
            except StaleClaimError:
                # Never re-call finish() or kill the worker thread on a stale claim!
                self.stats.inc("stale_claims_ignored")
        return did_work

    def _loop(self, worker_id: str, *, lightweight_only: bool = False) -> None:
        while not self._stop.is_set():
            try:
                did_work = self.run_once(worker_id=worker_id, run_maintenance=False, lightweight_only=lightweight_only)
                if not did_work:
                    self._stop.wait(self.poll_interval)
            except Exception:
                _LOG.exception("unexpected error in %s loop; backing off", worker_id)
                self._stop.wait(1.0)

    def start(self) -> None:
        if self._stop.is_set() or self._threads:
            return
        maintenance = threading.Thread(target=self._maintenance_loop, name="dcp-maintenance", daemon=True)
        maintenance.start()
        self._threads.append(maintenance)
        self.app.shadow_reviews.start()
        specs = [(f"worker-{i}", f"dcp-worker-{i}", False) for i in range(self.concurrency)]
        if self.concurrency >= 2:
            specs.append(("fast-lane-0", "dcp-fast-lane", True))
        for worker_id, thread_name, light in specs:
            t = threading.Thread(target=self._loop, args=(worker_id,), kwargs={"lightweight_only": light},
                                 name=thread_name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 10.0) -> None:
        self.app.lifecycle.begin(timeout)
        self.app.lifecycle.drain(self.app, self)

    def join(self, timeout):
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))
        self._threads = [t for t in self._threads if t.is_alive()]
        # Direct run_once callers have no pool thread to join.
        self.app.lifecycle.wait(max(0.0, deadline - time.monotonic()))
        with self._delivery_lock:
            unfinished = list(self._deliveries.values())
        self._interrupt_deliveries(unfinished)

    def _interrupt_deliveries(self, unfinished):
        for op, cancel in unfinished:
            try:
                if requeue_interrupted(self.app, op):
                    continue
                settled = self.app.ops.finish(
                    op.project_id, op.operation_id, op.claim_token, outcome="uncertain", error="shutdown_deadline_expired",
                )
                notify_uncertain_operation(self.app, settled, error=settled.error)
            except StaleClaimError:
                pass
            except Exception:
                _LOG.warning(
                    "failed to interrupt in-flight delivery %s/%s during shutdown",
                    op.project_id, op.operation_id, exc_info=True,
                )
            finally:
                cancel.set()
