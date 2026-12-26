"""Verify a delivery against Git and settle its task and operation in one transaction."""

from __future__ import annotations

import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Any

from ...core import ConflictError, NotFoundError, ProjectSpec, StaleClaimError
from ...core.db import INLINE_THRESHOLD_BYTES
from ...core.engine import OperationRecord
from ...core.schema import canonical_text, check_branch_name, check_git_sha
from ...executors.workspace import validate_local_repo_path
from ...pipeline.goal_catalog import CatalogSnapshot
from ...pipeline.merge import _resolve_repo_target_head, branch_merge_lock, is_commit_ancestor, prepared_merge_is_applied


class _StageResult(Exception):
    """The transaction determined a cold receipt that must be staged outside the writer."""

    def __init__(self, result):
        self.result = result


class DeliveryService:
    def __init__(self, app):
        self.db = app.db
        self.projects = app.projects
        self.tasks = app.tasks
        self.ops = app.ops
        self.workspaces = app.workspaces
        self.plugins = app.plugins

    @contextmanager
    def verified_merge(self, op: OperationRecord, intent: Row, spec: ProjectSpec):
        if (intent["state"] not in ("pending", "merged") and
                not (intent["state"] == "uncertain" and intent["settlement_cas_sha256"])):
            raise ConflictError("delivery has no applied merge intent")
        branch = check_branch_name(intent["target_branch"])
        source = check_git_sha(intent["source_commit"], "source_commit")
        expected_base = op.payload.get("expected_base_sha")
        if (intent["aggregate_key"] != op.aggregate_key or source != op.payload.get("commit_sha")
                or branch != op.payload.get("target_branch", branch)
                or (expected_base is not None and intent["expected_base_sha"] != expected_base)):
            raise ConflictError("merge intent does not match the delivery operation")

        path = spec.config.get("verify", {}).get("repo_path")
        if not path:
            raise ConflictError("cannot verify merge without a configured repository")
        repo = validate_local_repo_path(Path(path), allowed_roots=self.workspaces.allowed_repo_roots)
        with branch_merge_lock(op.project_id, branch, str(repo)):
            _, live_head = _resolve_repo_target_head([repo], branch)
            if not live_head:
                raise ConflictError(f"cannot verify refs/heads/{branch}")
            if intent["state"] != "merged":
                if not prepared_merge_is_applied(repo, intent, live_head):
                    raise ConflictError(f"applied merge commit cannot be verified on refs/heads/{branch}")
                merged = intent["expected_result_sha"]
            else:
                merged = check_git_sha(intent["resulting_head_sha"], "resulting_head_sha")
                if intent["expected_result_sha"] and intent["expected_result_sha"] != merged:
                    raise ConflictError("merge intent result differs from its prepared commit")
                try:
                    if not is_commit_ancestor(repo, merged, live_head):
                        raise ConflictError(f"applied merge commit cannot be verified on refs/heads/{branch}")
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise ConflictError(f"cannot verify merge commit on refs/heads/{branch}") from exc
            yield merged

    def restore_merge_settlement(self, conn, op, task, intent, merged):
        """Publish the prepared task receipt only after verifying the Git side effect."""
        if intent["settlement_cas_sha256"]:
            pending = self.db.cas.get_json(intent["settlement_cas_sha256"])
        else:
            # Pre-upgrade intents still have the original enqueue snapshot and task fence.
            fence = task.context.get("delivery_fence") or {}
            pending = {
                "operation_id": op.operation_id, "task_id": task.task_id,
                "expected_owner_gen": op.payload.get("expected_owner_gen"),
                "expected_task_state": op.payload.get("expected_task_state"),
                "claim_token": op.payload.get("claim_token"), "fence_token": fence.get("fence_token"),
                "commit_sha": intent["source_commit"], "target_branch": intent["target_branch"],
                "merged_commit_sha": merged, "target_state": "awaiting_acceptance",
                "summary": {**(fence.get("verification_summary") or {}), "commit_sha": merged, "source_commit_sha": intent["source_commit"],
                            "post_land_review_required": True}, "sync_github": op.payload.get("sync_github"),
            }
        self.tasks.validate_settlement_owner(task, pending, strict=True)
        pending = {**pending, "status": "merged_pending_settlement"}
        self.tasks.update_task_context(op.project_id, task.task_id, {"merged_pending_settlement": pending}, conn=conn)
        return pending

    def resolve_delivery(
        self, conn: Connection, op: OperationRecord, outcome: str, intent: Row | None,
        merged: str | None, snapshot: CatalogSnapshot | None,
    ) -> dict[str, Any]:
        pid, op_id = op.project_id, op.operation_id
        if not isinstance(op.payload, dict):
            raise ConflictError("missing persisted delivery payload")
        tid = op.payload.get("task_id")
        result = op.result if isinstance(op.result, dict) else {}
        if ((result.get("task_id") is not None and tid != result["task_id"])
                or (not tid and result.get("settlement_status") == "merged_pending_settlement")):
            raise ConflictError("pending delivery has no matching task in its operation payload")
        task = self.tasks.get(pid, tid, conn=conn) if tid else None
        pending = self.tasks.pending_merged_settlement(conn, task, op_id) if task else None
        settled = task is not None and task.context.get("last_settled_operation_id") == op_id
        if outcome != "succeeded":
            merge = result.get("merge")
            if (pending is not None or settled or result.get("delivered") or result.get("merged_commit_sha")
                    or (isinstance(merge, dict) and merge.get("merged"))
                    or result.get("settlement_status") == "merged_pending_settlement"
                    or (intent is not None and intent["state"] != "failed")):
                raise ConflictError(f"cannot resolve delivery as {outcome} with an applied or unresolved merge")
            return {}

        if intent is None:
            raise ConflictError("delivery has no persisted merge intent")
        assert merged is not None
        verified: dict[str, Any] = {
            "intent_id": intent["intent_id"], "merged_commit_sha": merged, "target_branch": intent["target_branch"],
        }
        if task is not None:
            assert snapshot is not None
            if pending is None and not settled and result.get("settlement_status") != "merged_pending_settlement":
                pending = self.restore_merge_settlement(conn, op, task, intent, merged)
            if pending is None:
                if not settled:
                    raise ConflictError(f"no persisted merged_pending_settlement record for {tid}")
                summary = task.context.get("completion_summary") or {}
                if not isinstance(summary, dict) or summary.get("commit_sha") != merged:
                    raise ConflictError("settled task does not match the verified merge")
            else:
                if (pending.get("task_id") != tid or pending.get("commit_sha") != intent["source_commit"]
                        or pending.get("merged_commit_sha") != merged
                        or pending.get("target_branch") != intent["target_branch"]):
                    raise ConflictError("pending settlement does not match the verified merge")
                ownership_fields = ("expected_owner_gen", "expected_task_state", "claim_token")
                if any(pending.get(k) != op.payload.get(k) for k in ownership_fields):
                    raise StaleClaimError("pending settlement does not match the delivery ownership snapshot")
            settlement = self.tasks.settle_pending_merged_task(
                pid, tid, operation_id=op_id, strict=True, conn=conn,
                completion_resolver=snapshot.resolver(self.plugins),
            )
            verified["task_settlement"] = {k: v for k, v in settlement.items() if k != "task"}
        if intent["state"] != "merged":
            conn.execute(
                "UPDATE merge_intents SET state = 'merged', resulting_head_sha = ?, error = NULL, updated_at = ? "
                "WHERE project_id = ? AND intent_id = ?", (merged, time.time(), pid, intent["intent_id"]),
            )
        return verified

    @contextmanager
    def resolution_transaction(self, pid, op_id, version, outcome, *, worker_claim, evidence, staged_result):
        intent_sql = "SELECT * FROM merge_intents WHERE project_id = ? AND intent_id = ?"
        intent_key = (pid, f"mi:{op_id}")

        def check_version(op):
            if worker_claim is not None:
                if op.state not in ("running", "cancel_requested") or op.claim_token != worker_claim:
                    raise StaleClaimError(f"worker claim changed during recovery for {pid}/{op_id}")
                return
            if op.state != "uncertain" or op.version != version:
                raise ConflictError(f"cannot resolve {pid}/{op_id}: not uncertain or version mismatch")

        def operation_row(conn):
            row = conn.execute(
                "SELECT * FROM operations WHERE project_id = ? AND operation_id = ?", (pid, op_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"operation not found: {pid}/{op_id}")
            return row

        for _ in range(3):
            with self.db.read() as conn:
                row = operation_row(conn)
                op = self.ops.row_to_op(row)
            check_version(op)
            if outcome != "succeeded" or op.kind != "deliver":
                with self.db.packed_write(evidence) as (conn, packed):
                    if operation_row(conn) != row:
                        continue
                    intent = conn.execute(intent_sql, intent_key).fetchone() if op.kind == "deliver" else None
                    yield conn, op, intent, None, None, packed
                    return

            if not isinstance(op.payload, dict):
                raise ConflictError("missing persisted delivery payload")
            project = self.projects.get(pid)
            with self.db.read() as conn:
                intent = conn.execute(intent_sql, intent_key).fetchone()
            if intent is None:
                raise ConflictError("delivery has no persisted merge intent")
            # Keep the target branch pinned from Git verification through the database CAS.
            with self.verified_merge(op, intent, project.spec) as merged:
                snapshot = CatalogSnapshot.load(project) if op.payload.get("task_id") else None
                with self.db.packed_write(staged_result) as (conn, packed):
                    if operation_row(conn) != row:
                        continue
                    live_project = self.projects.get(pid, conn=conn)
                    if (live_project != project or (snapshot and not snapshot.matches(live_project))
                            or conn.execute(intent_sql, intent_key).fetchone() != intent):
                        continue
                    yield conn, op, intent, merged, snapshot, packed
                    return
        raise ConflictError("project, catalog or merge intent changed repeatedly during resolution")

    def resolve_uncertain_operation(self, pid, op_id, version, outcome, evidence, *, worker_claim=None):
        """Publish all receipts under either a live worker claim or an operator's uncertain-version fence."""
        staged_result = None
        large_evidence = len(canonical_text(evidence)) > INLINE_THRESHOLD_BYTES
        for _ in range(3):
            try:
                with self.resolution_transaction(pid, op_id, version, outcome, worker_claim=worker_claim,
                                                 evidence=evidence, staged_result=staged_result) as resolution:
                    conn, op, intent, merged, snapshot, packed = resolution
                    verified = self.resolve_delivery(conn, op, outcome, intent, merged, snapshot) if op.kind == "deliver" else {}
                    result = evidence
                    if verified:
                        result = {**evidence, **verified} if worker_claim is not None else {"evidence": evidence, **verified}
                        if result != staged_result:
                            # The exact task receipt (including unblocked dependents) is known only
                            # after settlement. Roll back before staging it, then recheck all fences.
                            inline = None if large_evidence else canonical_text(result)
                            if inline is None or len(inline) > INLINE_THRESHOLD_BYTES:
                                raise _StageResult(result)
                            packed = inline, None
                    return self._finish_resolution(conn, op, outcome, version, worker_claim, packed, result, verified)
            except _StageResult as retry:
                staged_result = retry.result
        raise ConflictError("delivery receipt changed repeatedly during resolution")

    def _finish_resolution(self, conn, op, outcome, version, worker_claim, packed, result, verified):
        pid, op_id = op.project_id, op.operation_id
        ts = time.time()
        if worker_claim is None:
            resolved = self.ops.resolve_uncertain_in_tx(
                conn, pid, op_id, expected_version=version, outcome=outcome, packed_result=packed, now=ts,
                loaded_content=(op.payload, result),
            )
        else:
            resolved = self.ops.finish_in_tx(
                conn, pid, op_id, worker_claim, outcome=outcome, packed_result=packed, now=ts,
                loaded_content=(op.payload, result),
            )
        settlement = verified.get("task_settlement")
        done_task = settlement["task_id"] if settlement and settlement["state"] == "done" else None
        conn.execute(
            "UPDATE operator_notifications SET state = 'suppressed', last_error = ?, updated_at = ? "
            "WHERE project_id = ? AND state = 'pending' AND (dedupe_key = ? OR task_id = ?)",
            (f"op_resolved:{outcome}", ts, pid, f"uncertain_operation:{op_id}", done_task),
        )
        response = {"operation": resolved.to_dict()}
        if settlement:
            response["task_settlement"] = settlement
        return response
