"""Prove a merge tree outside the branch lock and keep the proof valid through CAS."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess
import threading
import uuid

from . import path_delivery
from ...core.conflict_context import CONFLICT_ERROR_CODES, build_conflict_context
from ...core.contracts import WakeSignal
from ...core.errors import ConflictError, ValidationError
from ...core.schema import check_git_sha
from ...core.verify_policy import VerificationSkipped
from ...executors.workspace import git_diff_paths
from ...pipeline.merge import (
    GitMergeTreeUnsupported, GitRefMissing, MergeConflict, is_commit_ancestor,
    projected_pr_tree, task_delivery_path_changes,
)
from ...providers.github import validate_pr_target
from ...pipeline.verify_dispatch import operation_outcome


def _git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20)
    if result.returncode:
        if args[0] == "rev-parse":
            raise GitRefMissing(f"cannot resolve {args[-1]}")
        raise ValidationError(f"cannot prepare integration commit: {result.stderr.strip()[:256]}")
    return check_git_sha(result.stdout.strip(), "integration object")


def _base(app, spec, payload, pr, repo, branch):
    if pr:
        current = app.github.fetch_pr_snapshot(spec, payload["pr_number"])
        validate_pr_target(current, branch, payload["commit_sha"], payload.get("expected_base_sha"))
        return check_git_sha(current.base_sha, "PR base")
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}")


def conflict_detail(app, spec, payload, base, code, *, conflict_paths=()):
    """Best-effort intervening task context for merge/integration conflict receipts."""
    if code not in CONFLICT_ERROR_CODES or not isinstance(payload, dict):
        return {}
    repo = (spec.config.get("verify") or {}).get("repo_path")
    if not repo or not base or not payload.get("commit_sha"):
        return {}
    try:
        ctx = build_conflict_context(
            app.db,
            spec.project_id,
            repo_path=repo,
            live_base_sha=base,
            candidate_head_sha=payload["commit_sha"],
            exclude_task_id=payload.get("task_id"),
            conflict_paths=conflict_paths,
            secret_tokens=(payload.get("claim_token"),),
        )
    except Exception:
        return {}
    return {"conflict_context": ctx} if ctx else {}


def _stop(payload, base, code, message, *, app=None, spec=None, **detail):
    extra = dict(detail)
    if app is not None and spec is not None and "conflict_context" not in extra:
        extra.update(conflict_detail(app, spec, payload, base, code, conflict_paths=extra.get("conflict_paths") or ()))
    return ("failed", {"delivered": False, "task_id": payload.get("task_id"), "error_code": code,
                       "base_sha": base, "commit_sha": payload["commit_sha"], **extra}, message)


def preview(app, spec, op, pr, observations, *, strategy=None):
    """Return a terminal result only for proven blockers. Never write the author's checkout."""
    payload = op.payload
    if not payload.get("task_id"):
        return None
    base = payload.get("authoritative_base_sha")
    head = payload["commit_sha"]
    configured = (spec.config.get("verify") or {}).get("repo_path")
    if not configured:
        return _stop(payload, base, "git_ref_missing", "no_repo_path_configured")
    repo = Path(configured)
    merge = spec.config.get("merge") or {}
    branch = payload.get("target_branch") or merge.get("target_branch", spec.default_branch)
    strategy = strategy or merge.get("strategy", "squash")
    try:
        base = _base(app, spec, payload, pr, repo, branch)
        if payload.get("expected_base_sha") and base != payload["expected_base_sha"]:
            return _stop(payload, base, "base_branch_moved", "base branch moved", app=app, spec=spec, base_branch_moved=True)
        prev = observations.get("merge_preview", {})
        if prev.get("base_sha") == base and prev["strategy"] == strategy:
            return None
        source = _git(repo, "rev-parse", "--verify", "--end-of-options", head + "^{tree}")
        if strategy == "ff-only" and not is_commit_ancestor(repo, base, head):
            return _stop(payload, base, "requires_rebase", f"cannot fast-forward {branch}: update the candidate", app=app, spec=spec)
        tree = source if strategy == "ff-only" else projected_pr_tree(repo, base, head, strategy)
        paths, added = task_delivery_path_changes(repo, base, tree)
        original = set(payload.get("changed_files", ())) | set(payload.get("delivery_sources", ()))
        if set(paths) - original:
            return _stop(payload, base, "requires_rebase", "merge introduces new paths; update the candidate",
                         app=app, spec=spec, projected_paths=sorted(set(paths) - original)[:64])
        path_delivery.validate(app, spec, op, paths, added)
        observations["merge_preview"] = {
            "base_sha": base, "commit_sha": head, "strategy": strategy, "tree_oid": tree,
            "candidate_tree_oid": source, "path_count": len(paths), "attempt": prev.get("attempt", 0) + 1,
        }
    except MergeConflict as exc:
        return _stop(payload, base, exc.code, str(exc), app=app, spec=spec, conflict_paths=list(exc.paths[:64]),
                     conflict_paths_complete=len(exc.paths) <= 64)
    except (GitRefMissing, GitMergeTreeUnsupported) as exc:
        return _stop(payload, base, exc.code, str(exc))
    except ConflictError as exc:
        return _stop(payload, base, exc.code, str(exc), **getattr(exc, "detail", {}))
    return None


def _verify_mode(payload):
    return "full" if payload.get("mode") == "full" else "targeted"


def _check_result(app, spec, plugin, op, cancel, proof, skip_ci):
    """An extra verification of the integration tree never substitutes for exact-head CI."""
    payload = op.payload
    base, head, tree = proof["base_sha"], proof["commit_sha"], proof["tree_oid"]
    if skip_ci:
        proof["basis"] = "authorized_skip_ci"
        return None
    if tree == proof["candidate_tree_oid"] and base == payload.get("authoritative_base_sha"):
        proof["basis"] = "candidate_tree"
        return None
    repo = Path(spec.config["verify"]["repo_path"])
    # Create only an unreferenced object. Git's ordinary pruning can reclaim
    # it after verification. Its first parent defines the actual change set.
    parents = ["-p", base] + (["-p", head] if proof["strategy"] == "merge" else [])
    # Git timestamps have second resolution. Keep repeated checks distinct so
    # only lanes with declared inputs can be reused, even on the same base.
    candidate = _git(repo, "-c", "user.name=DCP", "-c", "user.email=dcp@localhost",
                     "commit-tree", tree, *parents, "-m", f"Verify integration of {head} on {base}",
                     "-m", f"Attempt {uuid.uuid4().hex}")
    changed = git_diff_paths(repo, f"{base}..{candidate}")
    mode = _verify_mode(payload)
    try:
        plan = app.verifier.build_run_spec(
            spec, plugin, aggregate_key=op.aggregate_key, commit_sha=candidate,
            changed_files=changed, source_repo_path=str(repo), mode=mode,
        )
        if plan.executor not in ("local_sandbox", "docker_host") or plan.commit_sha != candidate:
            return _stop(payload, base, "requires_rebase", "integration tree requires CI on an updated candidate", app=app, spec=spec)
        with app.lifecycle.cancellation(cancel):
            result = app.verifier.execute_spec(
                spec, plan, allow_reuse=mode != "full" and bool(payload.get("allow_reuse", True)),
                cancel_event=cancel, mode=mode, capacity_priority=10,
                task_id=payload.get("task_id"), operation_id=op.operation_id,
                base_sha=base, integration_tree_sha=tree)
    except VerificationSkipped as exc:
        return _stop(payload, base, "integration_check_unavailable", str(exc))
    proof.update(basis="integration_tree", verified_commit=candidate, run_id=result.run_id,
                 verification_mode=mode, verification_status=result.status, plan_digest=plan.plan_digest)
    state, error = operation_outcome(result, cancel)
    if state != "succeeded" or result.commit_sha != candidate:
        _, receipt, _ = _stop(payload, base, "integration_check_failed", error,
                               app=app, spec=spec, verification=result.to_dict())
        return ("failed" if state == "succeeded" else state, receipt, error or "integration commit mismatch")
    return None


_finalizers: dict[tuple[str, str], deque[threading.Event]] = {}
_finalizers_lock = threading.Lock()


@contextmanager
def _finalizer_turn(key: tuple[str, str], cancel: threading.Event):
    """Wake only the next local worker. The branch lock still fences other processes."""
    ready = threading.Event()
    with _finalizers_lock:
        queue = _finalizers.setdefault(key, deque())
        queue.append(ready)
        if len(queue) == 1:
            ready.set()
    try:
        while not ready.is_set() and not cancel.is_set():
            ready.wait(0.05)
        yield ready.is_set()
    finally:
        with _finalizers_lock:
            queue.remove(ready)
            if not queue:
                del _finalizers[key]
            elif ready.is_set():
                queue[0].set()


@contextmanager
def checked_window(app, spec, plugin, op, cancel, observations, lock, branch, repo, strategy, ci):
    """Serialize local finalization through merge, taking the file lock only after CI."""
    payload = op.payload
    with_checks = bool(payload.get("task_id"))
    turn = _finalizer_turn((op.project_id, branch), cancel) if with_checks else nullcontext(True)
    with turn as admitted:
        for _ in range(3):
            if not admitted or cancel.is_set():
                yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                return
            if with_checks:
                failure = preview(app, spec, op, ci.github_pr, observations, strategy=strategy)
                if not failure:
                    failure = _check_result(app, spec, plugin, op, cancel, observations["merge_preview"], ci.use_skip_ci)
                if failure:
                    yield failure
                    return
            with lock(op.project_id, branch, repo or None):
                if cancel.is_set():
                    yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                    return
                if with_checks:
                    live = _base(app, spec, payload, ci.github_pr, repo, branch)
                    if live != observations["merge_preview"]["base_sha"]:
                        continue
                    if app.projects.get(op.project_id).spec != spec:
                        yield _stop(payload, live, "project_policy_changed", "project policy changed during verification")
                        return
                lifecycle = getattr(app, "lifecycle", None)
                if lifecycle is not None and not lifecycle.enter_commit_phase(getattr(op, "claim_token", None)):
                    yield ("cancelled", {"delivered": False}, "requeued_for_maintenance")
                    return
                yield None
                return
        yield _stop(payload, live, "base_branch_moved", "base branch moved repeatedly", base_branch_moved=True)


def assert_verified_tree(repo, merged, proof):
    if proof and _git(repo, "rev-parse", "--verify", merged + "^{tree}") != proof["tree_oid"]:
        raise ConflictError("merged tree differs from integration verification")


def reviewer_paths(payload):
    return {key: payload.get(key) for key in (
        "changed_files", "changed_files_verified", "authoritative_base_sha", "commit_sha",
    )}


def settlement_rule(evaluator, paths, complete, spec, task):
    packet = {**task.to_dict(), "changed_files": list(paths), "changed_files_verified": complete,
              "owned_paths": list(dict.fromkeys((*task.owned_paths, *paths)))}
    rule = evaluator(spec, packet)
    if not complete:
        from ...pipeline.milestone_views import parse_acceptance_rules
        if parse_acceptance_rules(spec.config).human_signoff_paths:
            rule = {**rule, "requires_acceptance": True, "requires_human_signoff": True,
                    "reasons": [*rule.get("reasons", ()), "unverified_delivery_paths"]}
    return rule


def expected_base(payload, observations):
    if "pre_land_degraded_reason" in observations:
        return payload.get("authoritative_base_sha")
    return payload.get("expected_base_sha") or observations.get("merge_preview", {}).get("base_sha")


def base_guard(app, proj, plugin, op, ci, resolve):
    payload = op.payload
    pinned_base = payload.get("authoritative_base_sha")
    expected_base_sha = str(payload.get("expected_base_sha") or "").strip() or None
    is_github_pr_merge = ci.github_pr
    verify_repo_path = (proj.spec.config.get("verify") or {}).get("repo_path")
    cfg_target_branch = proj.spec.config.get("merge", {}).get("target_branch", proj.spec.default_branch)
    owner_target, head = payload.get("owner_target"), payload["commit_sha"]
    if pinned_base and expected_base_sha and expected_base_sha != pinned_base:
        live_head = pinned_base
    else:
        live_head = None
        if expected_base_sha and not is_github_pr_merge:
            live_head = resolve(verify_repo_path, cfg_target_branch)
    if live_head and live_head != expected_base_sha:
        err_msg = (
            f"ConflictError: base branch moved before verify: "
            f"expected {expected_base_sha}, actual {live_head}"
        )
        pre_result = {
            "delivered": False,
            "pre_verify_base_mismatch": True,
            "target_branch": cfg_target_branch,
            "expected_base_sha": expected_base_sha,
            "actual_base_sha": live_head,
        }
        if owner_target:
            app.wakes.enqueue(
                WakeSignal(
                    project_id=proj.spec.project_id,
                    delivery_id=f"wake:{op.aggregate_key}:{head[:12]}:base_moved",
                    aggregate_key=op.aggregate_key,
                    target=str(owner_target),
                    reason="base_branch_moved",
                    head_sha=head,
                    summary=pre_result,
                )
            )
            app.wakes.flush(proj.spec, plugin)
        return "failed", pre_result, err_msg
