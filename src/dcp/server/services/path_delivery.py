"""Authorize task delivery from server Git evidence and resume a suspended operation."""
from dataclasses import replace
from pathlib import Path
import subprocess
import time

from ...core.errors import ConflictError, DetailedConflictError, StaleClaimError, ValidationError
from ...core.policy import resolve_path_mode
from ...core.schema import check_git_sha
from ...core.tasks.path_scope import find_paths_outside_owned, path_capabilities, resolve_path_scope_policy
from ...core.tasks.models import get_task_spec_rev
from ...pipeline.merge import GitRefMissing, candidate_delivery_path_changes, projected_pr_tree, task_delivery_path_changes
from ...plugins.protocol import resolve_merge_lock_key


class Deferred(Exception):
    """The current operation attempt has already relinquished its worker."""

    def __init__(self, record):
        self.record = record


def adaptive(config):
    return path_capabilities(config)["automatic_delivery"]


def enforces_identity(config):
    return resolve_path_mode(config) in ("strict", "adaptive")


def require_owner(config, task, claim_token):
    if enforces_identity(config) and (
        task.state not in ("claimed", "verifying") or not claim_token or task.claim_token != claim_token
        or task.claim_lease_until is not None and task.claim_lease_until <= time.time()
    ):
        raise StaleClaimError("task delivery requires an active claim and its matching claim_token")


def preflight(app, spec, task, paths, added):
    try:
        app.tasks.validate_delivery_paths(task.project_id, task.task_id, paths, added_paths=added)
    except DetailedConflictError as exc:
        if not adaptive(spec.config) or exc.detail.get("reason") != "path_lease_conflict":
            raise
        # Waiting cannot turn a policy denial into a grant.
        denied = find_paths_outside_owned(paths, task.planned_paths, added_paths=added,
                                          policy=resolve_path_scope_policy(spec.config))
        if denied:
            raise ConflictError("paths require explicit authorization: " + ", ".join(denied)) from exc


def handle_contention(app, spec, op, paths, added, exc):
    if (op.authority.get("mode") == "declarative_land" and op.payload.get("task_id")
            and adaptive(spec.config) and exc.detail.get("reason") == "path_lease_conflict"):
        # Only called before the first possible external side effect. The engine
        # re-reads the owner, claim, policy, wait budget and all blockers atomically.
        record = app.ops.defer_for_paths(op, paths=paths, added_paths=added)
        raise Deferred(record) from exc
    raise exc


def validate(app, spec, op, paths, added):
    try:
        app.tasks.validate_delivery_paths(op.project_id, op.payload["task_id"], paths, added_paths=added)
    except DetailedConflictError as exc:
        handle_contention(app, spec, op, paths, added, exc)


def prepare(app, spec, plugin, op, task):
    """Reconstruct the exact candidate without trusting the client or mutating its receipt."""
    payload = op.payload
    require_owner(spec.config, task, payload.get("claim_token"))
    if enforces_identity(spec.config) and not payload.get("expected_path_spec_rev"):
        raise StaleClaimError("task revision is not pinned; submit a fresh candidate")
    base, head = payload.get("authoritative_base_sha"), payload["commit_sha"]
    repo = (spec.config.get("verify") or {}).get("repo_path")
    if not base or not repo:
        if (op.result or {}).get("path_wait"):
            raise ConflictError("missing candidate evidence for suspended delivery")
        return op
    if (task.context.get("owner_gen", 0) != payload.get("expected_owner_gen")
            or task.state != payload.get("expected_task_state")
            or payload.get("claim_token") and task.claim_token != payload["claim_token"]):
        raise StaleClaimError("task ownership changed before delivery")
    rev = payload.get("expected_path_spec_rev")
    if rev is not None and get_task_spec_rev(task.context) != rev:
        raise ConflictError("task revision changed after submission")
    waiting = bool((op.result or {}).get("path_wait"))
    # A declarative request is immutable. For older queue rows and retries
    # re-read both trees, separating copy sources from paths actually written.
    if (waiting or adaptive(spec.config) or not payload.get("changed_files_verified")
            or "delivery_sources" not in payload):
        paths, added = candidate_delivery_path_changes(Path(repo), base, head)
        changed = app.workspaces.changed_files_between(op.project_id, Path(repo), base, head)
        if not set(changed).issubset(paths):
            raise ConflictError("candidate diff sources disagree")
        serial, key = resolve_merge_lock_key(plugin.merge, spec, target_branch=payload["target_branch"],
                                            changed_files=tuple(changed))
        if serial and op.lock_key != key:
            raise ConflictError("candidate requires a different serialized resource; resubmit land")
        op = replace(op, payload={**payload, "changed_files": list(changed), "changed_files_verified": True,
                                  "added_files": list(added), "delivery_sources": sorted(set(paths) - set(changed))})
    else:
        paths = (*payload.get("changed_files", ()), *payload["delivery_sources"])
        added = tuple(payload.get("added_files") or ())
    if waiting:
        record = app.ops.recheck_path_wait(op, paths=paths, added_paths=added)
        if record is not None:
            raise Deferred(record)
    validate(app, spec, op, paths, added)
    return op


def protected_catalog_changed(repo, path, base, head, *, task_id, proof, strategy):
    """Compare the protected path to the checked result while the branch lock is held."""
    # A task head may predate independent catalog edits on the target branch.
    # Unbound governance has no preview and is checked directly against its head.
    result = head
    if task_id:
        if (not isinstance(proof, dict) or not proof.get("basis") or proof.get("base_sha") != base
                or proof.get("commit_sha") != head or proof.get("strategy") != strategy):
            raise ValidationError("missing or stale merge preview")
        result = proof.get("tree_oid")
    check_git_sha(result, "catalog diff result")
    try:
        diff = subprocess.run(
            ["git", "-C", str(repo), "diff", "--quiet", "--no-renames", "--ignore-submodules=none",
             base, result, "--", f":(literal){path}"],
            capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError("git diff timed out") from exc
    except OSError as exc:
        raise ValidationError("unable to compute git diff") from exc
    if diff.returncode not in (0, 1):
        raise ValidationError("unable to compute git diff")
    return diff.returncode == 1


def check_unbound(db, spec, paths, governance, base, head):
    from ...core.tasks.unbound_delivery import check_unbound as check
    repo = (spec.config.get("verify") or {}).get("repo_path")
    added = None
    if adaptive(spec.config) and paths and repo and base:
        paths, added = candidate_delivery_path_changes(Path(repo), base, head)
    check(db, spec.project_id, paths, governance=bool(governance), added_paths=added)


def reserve_unbound(db, op, paths, *, added=None, unknown=False):
    from ...core.tasks.unbound_delivery import reserve_unbound as reserve
    reserve(db, op, paths, governance=bool(op.payload.get("catalog_governance")),
            added_paths=added, unknown=unknown)


def reserve_pr(db, op, repo, base, head, strategy, projection=None):
    """Only legacy, unbound PRs can fall back to a repository-wide reservation."""
    paths, added = projection or (None, None)
    if paths is None and repo:
        try:
            tree = projected_pr_tree(Path(repo), base, head, strategy)
            paths, added = task_delivery_path_changes(Path(repo), base, tree)
        except GitRefMissing:
            pass
    reserve_unbound(db, op, paths or (), added=added, unknown=paths is None)
