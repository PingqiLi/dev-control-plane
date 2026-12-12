"""Atomically surrender a claim when newly discovered prerequisites block all further work."""
import time

from ...core.coordination import _normalize_target_thread
from ...core.dependency_notifications import contract_snapshot
from ...core.errors import ConflictError, StaleClaimError, ValidationError
from ...core.schema import check_exact_keys, check_git_sha, check_positive_int, check_text, require
from ...core.tasks import GITHUB_SYNCED_TASK_FIELDS, normalize_depends_on
from ...core.tasks.models import (
    RESUME_STEPS, get_claim_spec_rev, get_task_spec_rev, has_active_delivery_fence,
)
from .task_workflow import parse_strict_bool, transaction_tasks


def _resume_point(conn, task, wait, now):
    """Only persist explicit, bounded checkpoint fields. Never persist the request or a claim token."""
    check_exact_keys(wait, {"claim_token", "expected_spec_rev", "task_ids", "resume_step"}, "dependency_wait",
                     optional={"message_id", "commit_sha", "notify_on_ready"})
    token = check_text(wait["claim_token"], "claim_token", allow_whitespace=False)
    rev = check_positive_int(wait["expected_spec_rev"], "expected_spec_rev")
    if (task.state != "claimed" or task.claim_token != token
            or (task.claim_lease_until is not None and task.claim_lease_until <= now)):
        raise StaleClaimError("hard prerequisites require the active claim")
    if get_task_spec_rev(task.context) != rev or get_claim_spec_rev(task.context) != rev:
        raise ConflictError("task spec changed; read and acknowledge the latest revision before handing off")
    if fence := has_active_delivery_fence(task.context, now=now):
        raise ConflictError(f"cannot hand off during {fence}")
    require(wait["resume_step"] in RESUME_STEPS, "invalid resume_step")
    point = {"resume_step": wait["resume_step"], "recorded_at": now}
    if "commit_sha" in wait:
        point["commit_sha"] = check_git_sha(wait["commit_sha"], "commit_sha")
    if "message_id" in wait:
        mid = check_text(wait["message_id"], "message_id")
        gen = int(task.context.get("owner_gen") or 0)
        match = conn.execute(
            "SELECT 1 FROM task_messages WHERE project_id=? AND message_id=? AND expires_at>? AND "
            "((target_task_id=? AND target_owner_gen=?) OR (from_task_id=? AND from_owner_gen=?))",
            (task.project_id, mid, now, task.task_id, gen, task.task_id, gen),
        ).fetchone()
        require(bool(match) and token not in mid, "message_id must reference live correspondence for this claim")
        point["message_id"] = mid
    if parse_strict_bool(wait, "notify_on_ready", False):
        harness = task.context["last_owner_harness"]
        thread = _normalize_target_thread(task.owner_thread, harness)
        require(token not in thread, "invalid notification address")
        point["notify"] = {"thread": thread, "harness": harness}
    return point


def discover_dependencies(app, pid, tid, body, *, actor):
    """Compose existing TaskBoard transitions in one write, then let normal PATCH handle mirror sync."""
    check_exact_keys(body, {"dependency_wait"}, "dependency handoff", optional={"reason", "sync_github"})
    wait = body["dependency_wait"]
    with app.db.write() as conn:
        now = time.time()
        board = transaction_tasks(app, conn)
        task = board.get(pid, tid)
        point = _resume_point(conn, task, wait, now)
        reason = body.get("reason") or "New prerequisite blocks the current task"
        require(task.claim_token not in reason, "reason must not contain a claim token")
        additions = normalize_depends_on(wait["task_ids"], self_task_id=tid)
        require(bool(additions), "wait-for requires at least one prerequisite")
        project = app.projects.get(pid, conn=conn)
        updated, diff, audit_id = board.update_task(
            pid, tid, depends_on=(*task.depends_on, *additions), reason=reason, actor=actor, now=now,
            track_github_drift_fields=GITHUB_SYNCED_TASK_FIELDS if project.spec.provider == "github" else None,
        )
        # update_task resolves legacy aliases, rejects cycles and increments the live spec revision.
        new_ids = [d for d in updated.depends_on if d not in task.depends_on]
        require(bool(new_ids), "no new prerequisite to register")
        upstream = [board.get(pid, dep) for dep in new_ids]
        if any(dep.state == "cancelled" for dep in upstream):
            raise ValidationError("cancelled tasks cannot be added as hard prerequisites")
        released = board.requeue_task(pid, tid, expected_claim_token=task.claim_token, reset_failures=False,
                                     actor="dependency_discovered", now=now)
        point.update(spec_rev=get_task_spec_rev(released.context), owner_gen=released.context["owner_gen"],
                     prerequisites={dep.task_id: get_task_spec_rev(dep.context) for dep in upstream})
        if "notify" in point:
            snapshot = contract_snapshot(conn, pid, [tid, *new_ids])
            point["contract_hashes"] = {key: digest for key, (_, digest) in snapshot.items()}
        rec = board.update_task_context(pid, tid, {"dependency_resume": point}, now=now)
        app.db.append_audit(project_id=pid, entity_type="task", entity_id=tid, actor=actor, now=now, conn=conn,
                            action="task.dependency_discovered", reason=reason, diff=point)
        return rec, diff, audit_id
