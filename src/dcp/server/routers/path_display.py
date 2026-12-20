"""Read-only path facts for task details. Keep operation and claim credentials in Core."""
from __future__ import annotations

import time

from ...core.path_wait import matches_claim
from ...core.tasks.models import active_delivery_fence, get_task_spec_rev
from ...core.tasks.path_scope import path_capabilities, requires_path_declaration, resolve_path_scope_policy
from ...pipeline.review_paths import landed_evidence


def add_presentation(task, receipt):
    if "mounts" not in receipt:
        return
    task["compound_mounts"] = receipt["mounts"]
    task["compound_source"] = (receipt.get("presentation") or {}).get("source")
    # The latest presentation may no longer contain the opening cards.
    task["compound_history"] = [
        {"id": cid, "source": (exposure.get("presentation") or {}).get("source"),
         "first_at": exposure.get("first_injected_at")}
        for cid, exposure in list((receipt.get("exposures") or {}).items())[:32]
        if isinstance(exposure, dict)
    ]


def _candidate(task, operations, now):
    """Use the newest submission only, including when a prior attempt completes later."""
    candidates = [op for op in operations if op.get("project_id") == task.project_id
                  and op.get("kind") == "deliver" and (op.get("authority") or {}).get("mode") == "declarative_land"
                  and (op.get("payload") or {}).get("task_id") == task.task_id]
    if not candidates:
        return None
    op = max(candidates, key=lambda row: (row["created_at"], row["operation_id"]))
    payload = op["payload"]
    if (op["state"] in ("succeeded", "cancelled") or not matches_claim(task, payload, now)
            or payload.get("expected_path_spec_rev", get_task_spec_rev(task.context)) != get_task_spec_rev(task.context)):
        return None
    return op


def add_path_details(app, task, row, operations, config, leases):
    """Read observations only for the requested task or a small inline board."""
    now = time.time()
    info = {}
    row["path_info"] = info
    caps = path_capabilities(config)
    if caps.get("parallel_paths") and (not task.claim_token or "claim_exclusive_paths" in task.context):
        info["parallel_paths"] = True
        if caps.get("mode") == "adaptive" and caps.get("automatic_delivery") is True:
            policy = resolve_path_scope_policy(config)
            authorized = [p for p in task.owned_paths if requires_path_declaration(p, policy, added=False)]
            auth_set = set(authorized)
            info["authorized_paths"] = authorized
            info["ordinary_plan_paths"] = [p for p in task.owned_paths if p not in auth_set]
    if task.state in ("done", "awaiting_acceptance") or (
        task.state == "escalated" and not task.claim_token and task.context.get("completion_summary")
    ):
        evidence = landed_evidence(task.to_dict())
        if evidence.verified and evidence.paths:
            info["landed"] = {"paths": list(evidence.paths), "commit": evidence.commit_sha}
        elif evidence.status == "partial" and evidence.paths:
            info["partial"] = list(evidence.paths)
        return
    fence = (task.context.get("delivery_fence") if task.context.get("merged_pending_settlement")
             else active_delivery_fence(task.context, now)) or {}
    if fence or (task.claim_token and (task.claim_lease_until is None or task.claim_lease_until > now)):
        held = {l["path_prefix"] for l in leases if l["task_id"] == task.task_id}
        info["exclusive"] = sorted(held.union(fence.get("exclusive_paths", ())))
        shared = set(task.reserved_paths).union(fence.get("shared_paths", ()))
        info["shared"] = sorted(shared.difference(info["exclusive"]))
        if caps["observations"]:
            observed = app.tasks.path_observations(task.project_id, task.task_id, now=now)
            if observed["paths"]:
                info["observed"] = observed["paths"]
                info["added"] = observed["added_paths"]
    if op := _candidate(task, operations, now):
        payload = op["payload"]
        info["delivery"] = op.get("path_progress") or {}
        if (payload.get("changed_files_verified") is True and payload.get("changed_files_complete", True) is True
                and payload.get("authoritative_base_sha") and payload.get("commit_sha")):
            info["candidate"] = {"paths": list(payload.get("changed_files") or ()), "commit": payload.get("commit_sha")}


def delivery_rows(ops):
    """Permit only user-readable evidence, never a raw worker result or suggested shell command."""
    for op in ops:
        if op.get("kind") != "deliver" or (op.get("authority") or {}).get("mode") != "declarative_land":
            continue
        result = op.get("result") or {}
        state, code = op["state"], result.get("error_code")
        wait = result.get("path_wait") or {}
        if state == "queued" and wait.get("status") in ("ready", "waiting"):
            conflict = result.get("path_conflict") or {}
            op["path_progress"] = {"status": wait["status"], "started_at": wait.get("started_at"),
                                   "retries": wait.get("retries"), "path": conflict.get("path"),
                                   "holder": conflict.get("holder_task_id")}
        elif state == "failed" and code in ("merge_conflict", "requires_rebase", "path_wait_timeout"):
            op["path_progress"] = {"status": code, "files": list(result.get("conflict_paths") or ())[:64]}
        elif state == "running" and wait:
            op["path_progress"] = {"status": "retrying"}
    return ops
