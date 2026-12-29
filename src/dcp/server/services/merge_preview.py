"""Prove a merge tree outside the branch lock and keep the proof valid through CAS."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import os
from pathlib import Path, PurePosixPath
import subprocess
import threading
import uuid

from . import elastic_candidate, path_delivery
from ...core.conflict_context import CONFLICT_ERROR_CODES, build_conflict_context
from ...core.contracts import CheckCommand, RunSpec, StepResult, WakeSignal
from ...core.errors import ConflictError, ValidationError
from ...core.schema import check_git_sha
from ...core.verify_policy import VerificationSkipped
from ...executors.workspace import git_diff_paths
from ...pipeline.merge import (
    GitMergeTreeUnsupported, GitRefMissing, MergeConflict, is_commit_ancestor,
    projected_pr_tree, task_delivery_path_changes,
)
from ...pipeline.verify_dispatch import operation_outcome
from ...plugins.protocol import collect_plugin_global_triggers, preview_wiring
from ...providers.github import validate_pr_target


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
        wiring = preview_wiring(app.plugins.get(spec.adapter), spec, base_sha=base, head_sha=tree,
                                changed_files=paths, projected=True)
        if wiring and wiring["status"] == "failed":
            return _stop(payload, base, "wiring_check_failed", "Python wiring guard failed before verification",
                         wiring_guard=wiring, wiring_check_failed=True)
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


_DEFAULT_GLOBAL_TRIGGER_FILENAMES: frozenset[str] = frozenset(
    {
        "conftest.py",
        "pyproject.toml",
        "uv.lock",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        "tox.ini",
        "poetry.lock",
        "requirements.txt",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.toml",
        "Cargo.lock",
        "go.mod",
        "go.sum",
    }
)
_DEFAULT_GLOBAL_TRIGGER_DIRS: frozenset[str] = frozenset({"migrations"})


def _verify_mode(payload):
    return "full" if payload.get("mode") == "full" else "targeted"


def _git_diff_tree_paths(repo: Path, left_tree: str, right_tree: str) -> tuple[str, ...]:
    if left_tree == right_tree:
        return ()
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff-tree", "-r", "--no-renames", "--name-only", "-z", left_tree, right_tree],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise ValidationError(f"git diff-tree failed: {os.fsdecode(proc.stderr)[:256]}")
    return tuple(sorted(os.fsdecode(path) for path in proc.stdout.split(b"\0") if path))


def _collect_global_triggers(spec, plugin=None) -> tuple[str, ...]:
    cfg = spec.config if isinstance(getattr(spec, "config", None), dict) else {}
    verify_cfg = cfg.get("verify") if isinstance(cfg.get("verify"), dict) else {}
    merge_cfg = cfg.get("merge") if isinstance(cfg.get("merge"), dict) else {}
    triggers: list[str] = list(collect_plugin_global_triggers(plugin, spec)) if plugin is not None else []
    for source, keys in (
        (
            verify_cfg,
            (
                "full_triggers",
                "migration_prefixes",
                "migration_extra_prefixes",
                "schema_trigger_paths",
                "full_governance_prefixes",
            ),
        ),
        (
            merge_cfg,
            (
                "migration_prefixes",
                "frozen_migration_prefixes",
                "global_triggers",
            ),
        ),
    ):
        for key in keys:
            raw = source.get(key)
            if isinstance(raw, str):
                if raw.strip():
                    triggers.append(raw.strip())
            elif isinstance(raw, (list, tuple, set, frozenset)):
                for item in raw:
                    text = str(item).strip()
                    if text:
                        triggers.append(text)
    return tuple(dict.fromkeys(triggers))


def _hits_global_trigger(changed_path: str, configured_triggers: tuple[str, ...]) -> bool:
    norm = changed_path.strip("/")
    if not norm:
        return True
    parts = PurePosixPath(norm).parts
    if parts[-1] in _DEFAULT_GLOBAL_TRIGGER_FILENAMES:
        return True
    if any(seg in _DEFAULT_GLOBAL_TRIGGER_DIRS for seg in parts[:-1]) or parts[0] in _DEFAULT_GLOBAL_TRIGGER_DIRS:
        return True
    for raw in configured_triggers:
        stripped = raw.strip()
        trig = stripped.strip("/")
        if not trig:
            continue
        if "/" not in stripped and trig in parts:
            return True
        if norm == trig or norm.startswith(trig + "/"):
            return True
    return False


def _path_overlaps_input(changed_path: str, input_path: str) -> bool:
    changed = changed_path.strip("/")
    inp = input_path.strip("/")
    if inp in ("", "."):
        return True
    if not changed:
        return True
    return changed == inp or changed.startswith(inp + "/") or inp.startswith(changed + "/")


@dataclass(frozen=True)
class _PassedTree:
    """Private to one checked_window invocation. Never accept it from the operation payload."""
    base: str
    tree: str
    plan: RunSpec
    run_id: str


@dataclass
class _Checks:
    complete: bool = False
    steps: dict[str, tuple[StepResult, str, str]] = field(default_factory=dict)
    overlap: tuple[CheckCommand, ...] = ()
    integration: tuple[str, RunSpec] | None = None
    failure: tuple | None = None
    passed_tree: _PassedTree | None = None

    def run(self, app, spec, plugin, op, cancel, proof, *, retain=False):
        if self.failure or self.complete:
            return self.failure
        kwargs = {"preverified_steps": self.steps} if self.steps else {}
        if self.integration:
            kwargs["integration"] = self.integration
        if retain:
            kwargs["checks"] = self
        return _run_integration_check(app, spec, plugin, op, cancel, proof, **kwargs)


def _evaluate_disjoint_merge(app, spec, plugin, op, proof, candidate=None, previous=None):
    """Match the actual candidate run to coverage selected on the projected tree."""
    integration = None

    def _reject(reason: str):
        proof["disjoint_reason"] = reason
        return _Checks(integration=integration)

    payload = op.payload
    mode = _verify_mode(payload)
    if mode == "full":
        return _reject("full_mode")
    if not payload.get("allow_reuse", True):
        return _reject("reuse_disabled")
    if proof.get("strategy") == "ff-only":
        return _reject("ff_only")
    try:
        auth_base = check_git_sha(payload.get("authoritative_base_sha"), "authoritative_base_sha")
    except ValidationError:
        return _reject("no_authoritative_base")
    repo_str = (spec.config.get("verify") or {}).get("repo_path")
    verifier = getattr(app, "verifier", None)
    if not repo_str or verifier is None or plugin is None:
        return _reject("verifier_unavailable")

    repo = Path(repo_str)
    base, head, tree = proof["base_sha"], proof["commit_sha"], proof["tree_oid"]
    cand_tree = proof["candidate_tree_oid"]
    verified, snapshot = candidate or (None, None)
    if not verified or not snapshot or not snapshot.plan or verified.status != "passed":
        return _reject("candidate_not_passed")
    candidate_plan = snapshot.plan
    if (
        candidate_plan.executor not in ("local_sandbox", "docker_host")
        or candidate_plan.project_id != spec.project_id or candidate_plan.aggregate_key != op.aggregate_key
        or candidate_plan.commit_sha != head or verified.commit_sha != head
        or verified.project_id != spec.project_id or verified.aggregate_key != op.aggregate_key
        or verified.executor != candidate_plan.executor or not candidate_plan.commands
    ):
        return _reject("unsupported_plan")
    candidate_digest = candidate_plan.plan_digest
    try:
        candidate_result = verifier.latest_for_commit(
            spec.project_id, commit_sha=head, plan_digest=candidate_digest,
        )
    except Exception:
        return _reject("candidate_lookup_error")
    if candidate_result and candidate_result.status != "passed":
        # A newer negative or pending attempt supersedes this exact-head pass.
        # Running the synthetic merge commit cannot restore exact-head CI.
        return _Checks(failure=_stop(payload, base, "ci_unsatisfied", "candidate verification superseded",
                                    verification=candidate_result.to_dict()))
    if not candidate_result or candidate_result.run_id != verified.run_id:
        return _reject("candidate_not_passed")
    if candidate_result.evidence_cas_sha256 and not app.db.cas.exists(candidate_result.evidence_cas_sha256):
        return _reject("missing_candidate_evidence")
    # A successful integration that lost the final base race already covered
    # earlier global triggers. Revalidate its immutable evidence before comparing
    # the new base AND the new projected tree against that exact pair.
    source_plan, source_result = candidate_plan, candidate_result
    if previous:
        prior = previous.plan
        try:
            latest = verifier.latest_for_commit(
                spec.project_id, commit_sha=prior.commit_sha, plan_digest=prior.plan_digest,
            )
        except Exception:
            return _reject("integration_lookup_error")
        if (not latest or latest.status != "passed" or latest.run_id != previous.run_id
                or latest.commit_sha != prior.commit_sha or latest.aggregate_key != op.aggregate_key
                or not latest.evidence_cas_sha256 or not app.db.cas.exists(latest.evidence_cas_sha256)):
            return _reject("integration_evidence_unavailable")
        source_plan, source_result = prior, latest
        auth_base, cand_tree = previous.base, previous.tree
        proof["previous_integration_run_id"] = latest.run_id
    passed_steps = {step.name: step for step in source_result.steps if step.passed and not step.stop_reason}
    if len(passed_steps) != len(source_result.steps):
        return _reject("incomplete_source")

    try:
        tree_diff = _git_diff_tree_paths(repo, cand_tree, tree)
        base_diff = git_diff_paths(repo, f"{auth_base}..{base}") if auth_base != base else ()
    except Exception:
        return _reject("diff_error")

    main_changed = tuple(sorted(set(tree_diff) | set(base_diff)))
    configured_triggers = _collect_global_triggers(spec, plugin)
    for path in main_changed:
        if _hits_global_trigger(path, configured_triggers):
            return _reject(f"global_trigger:{path}")

    try:
        integration = _integration_plan(app, spec, plugin, op, proof, planning=snapshot.for_projection(source_result))
    except VerificationSkipped as exc:
        return _Checks(failure=_stop(payload, base, "integration_check_unavailable", str(exc)))
    commit, plan = integration
    if plan.commit_sha != commit or plan.aggregate_key != op.aggregate_key:
        return _reject("unsupported_plan")
    # Compare every plan-wide execution setting using the canonical digest.
    # The commit and individual commands are checked separately.
    comparable = replace(plan, commit_sha=source_plan.commit_sha, commands=source_plan.commands)
    if comparable.plan_digest != source_plan.plan_digest:
        return _reject("environment_changed")
    original = {cmd.name: cmd for cmd in source_plan.commands}
    preverified_steps, overlap = {}, []
    for cmd in plan.commands:
        step, digest = passed_steps.get(cmd.name), cmd.cmd_digest
        if cmd.name not in original or original[cmd.name].cmd_digest != digest:
            reason = "changed_command"
        elif not step or step.argv != cmd.argv or any(
            ref and not app.db.cas.exists(ref)
            for ref in (step.stdout_cas_sha256, step.stderr_cas_sha256, step.test_events_cas_sha256)
        ):
            reason = "missing_evidence"
        elif not cmd.input_paths:
            reason = "empty_inputs"
        elif any(inp.strip("/") in ("", ".") for inp in cmd.input_paths):
            reason = "wildcard_input"
        elif any(_path_overlaps_input(path, inp) for path in main_changed for inp in cmd.input_paths):
            reason = "overlap"
        else:
            preverified_steps[cmd.name] = (step, digest, source_result.run_id)
            continue
        if not overlap:
            first_reason = f"{reason}:{cmd.name}"
        overlap.append(cmd)

    if not preverified_steps:
        return _reject(first_reason)
    if overlap:
        names = [cmd.name for cmd in overlap]
        proof.update(
            disjoint_reason=f"partial_disjoint:overlap={','.join(names)}",
            disjoint_reused_lanes=sorted(preverified_steps),
            disjoint_overlap_lanes=names,
            reused_from_run_id=source_result.run_id,
            disjoint_base_files_count=len(main_changed),
        )
        return _Checks(steps=preverified_steps, overlap=tuple(overlap), integration=integration)

    proof.update(
        basis="disjoint_merge",
        disjoint_reason="disjoint_ok",
        reused_from_run_id=source_result.run_id,
        verification_mode=mode,
        verification_status="passed",
        plan_digest=source_plan.plan_digest,
        disjoint_base_files_count=len(main_changed),
    )
    return _Checks(complete=True)


def _try_disjoint_merge_reuse(app, spec, plugin, op, proof, candidate=None) -> bool:
    return _evaluate_disjoint_merge(app, spec, plugin, op, proof, candidate).complete


def _try_fast_proof(app, spec, plugin, op, proof, skip_ci) -> bool:
    if skip_ci:
        proof["basis"] = "authorized_skip_ci"
        return True
    if proof["tree_oid"] == proof["candidate_tree_oid"] and proof["base_sha"] == op.payload.get("authoritative_base_sha"):
        proof["basis"] = "candidate_tree"
        return True
    return False


def _evaluate_preview(app, spec, plugin, op, proof, skip_ci, candidate=None, previous=None):
    if _try_fast_proof(app, spec, plugin, op, proof, skip_ci):
        return _Checks(complete=True)
    return _evaluate_disjoint_merge(app, spec, plugin, op, proof, candidate, previous)


def _integration_plan(app, spec, plugin, op, proof, *, planning=None):
    base, head, tree = proof["base_sha"], proof["commit_sha"], proof["tree_oid"]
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
    return candidate, app.verifier.build_run_spec(
        spec, plugin, aggregate_key=op.aggregate_key, commit_sha=candidate,
        changed_files=changed, source_repo_path=str(repo), mode=_verify_mode(op.payload),
        planning=planning,
    )


def _run_integration_check(app, spec, plugin, op, cancel, proof, *, preverified_steps=None, integration=None, checks=None):
    """Verify the same integration plan that established lane eligibility."""
    payload = op.payload
    base, tree = proof["base_sha"], proof["tree_oid"]
    mode = _verify_mode(payload)
    try:
        candidate, plan = integration or _integration_plan(app, spec, plugin, op, proof)
        if (plan.executor not in ("local_sandbox", "docker_host") or plan.commit_sha != candidate
                or plan.project_id != spec.project_id or plan.aggregate_key != op.aggregate_key):
            return _stop(payload, base, "requires_rebase", "integration tree requires CI on an updated candidate", app=app, spec=spec)
        options = dict(
            operation_id=op.operation_id, mode=mode, allow_reuse=mode != "full" and bool(payload.get("allow_reuse", True)),
            task_id=payload.get("task_id"), base_sha=base, integration_tree_sha=tree,
        )
        with app.lifecycle.cancellation(cancel):
            result = None
            if mode == "targeted" and plan.executor == "docker_host" and not preverified_steps:
                result = elastic_candidate.try_plan(app, spec, plan, cancel, **options)
            if result is None:
                result = app.verifier.execute_spec(
                    spec, plan, cancel_event=cancel, capacity_priority=10,
                    preverified_steps=preverified_steps or {}, **options,
                )
    except VerificationSkipped as exc:
        return _stop(payload, base, "integration_check_unavailable", str(exc))
    proof.update(basis="integration_tree", verified_commit=candidate, run_id=result.run_id,
                 verification_mode=mode, verification_status=result.status, plan_digest=plan.plan_digest)
    state, error = operation_outcome(result, cancel)
    if state != "succeeded" or result.commit_sha != candidate:
        _, receipt, _ = _stop(payload, base, "integration_check_failed", error,
                               app=app, spec=spec, verification=result.to_dict())
        return ("failed" if state == "succeeded" else state, receipt, error or "integration commit mismatch")
    if checks is not None and options["allow_reuse"]:
        checks.passed_tree = _PassedTree(base, tree, plan, result.run_id)
    return None


def _check_result(app, spec, plugin, op, cancel, proof, skip_ci):
    """An extra verification of the integration tree never substitutes for exact-head CI."""
    checks = _evaluate_preview(app, spec, plugin, op, proof, skip_ci)
    return checks.run(app, spec, plugin, op, cancel, proof)


_DEFAULT_CHECK_RESULT = _check_result


_finalizers: dict[tuple[str, str], deque[threading.Event]] = {}
_finalizers_lock = threading.Lock()
_rechecks: dict[tuple[str, str], deque[threading.Event]] = {}
_rechecks_lock = threading.Lock()


@contextmanager
def _turn_queue(
    registry: dict[tuple[str, str], deque[threading.Event]],
    lock: threading.Lock,
    key: tuple[str, str],
    cancel: threading.Event,
):
    """FIFO cancel-aware per-key turn queue."""
    ready = threading.Event()
    with lock:
        queue = registry.setdefault(key, deque())
        queue.append(ready)
        if len(queue) == 1:
            ready.set()
    try:
        while not ready.is_set() and not cancel.is_set():
            ready.wait(0.05)
        yield ready.is_set()
    finally:
        with lock:
            queue.remove(ready)
            if not queue:
                del registry[key]
            elif ready.is_set():
                queue[0].set()


@contextmanager
def _finalizer_turn(key: tuple[str, str], cancel: threading.Event):
    """Wake only the next local worker. The branch lock still fences other processes."""
    with _turn_queue(_finalizers, _finalizers_lock, key, cancel) as admitted:
        yield admitted


@contextmanager
def _recheck_turn(key: tuple[str, str], cancel: threading.Event):
    """Serialize heavy integration rechecks per target without blocking fast-path lands."""
    with _turn_queue(_rechecks, _rechecks_lock, key, cancel) as admitted:
        yield admitted


def _validate_commit_window(app, spec, op, cancel, observations, branch, repo, ci, with_checks):
    """Validate live base, policy stability, and maintenance commit fence under the branch lock."""
    live = None
    if cancel.is_set():
        return live, False, ("cancelled", {"delivered": False}, "cancelled_by_request")
    if with_checks:
        live = _base(app, spec, op.payload, ci.github_pr, repo, branch)
        if live != observations["merge_preview"]["base_sha"]:
            return live, True, None
        if app.projects.get(op.project_id).spec != spec:
            return live, False, _stop(
                op.payload, live, "project_policy_changed", "project policy changed during verification"
            )
    lifecycle = getattr(app, "lifecycle", None)
    if lifecycle is not None and not lifecycle.enter_commit_phase(getattr(op, "claim_token", None)):
        return live, False, ("cancelled", {"delivered": False}, "requeued_for_maintenance")
    return live, False, None


@contextmanager
def checked_window(app, spec, plugin, op, cancel, observations, lock, branch, repo, strategy, ci, *, candidate=None):
    """Serialize local finalization through merge, isolating heavy rechecks in `_recheck_turn`.

    Lock order is strictly `_recheck_turn -> _finalizer_turn -> branch_lock`. Fast-path lands
    (`candidate_tree`, `disjoint_merge`, `authorized_skip_ci`) never acquire `_recheck_turn`,
    so they bypass any in-flight slow integration check without head-of-line blocking.
    """
    payload = op.payload
    with_checks = bool(payload.get("task_id"))
    key = (op.project_id, branch)
    live = None
    attempts_remaining = 3
    previous = None

    while attempts_remaining > 0:
        if cancel.is_set():
            yield ("cancelled", {"delivered": False}, "cancelled_by_request")
            return
        need_recheck = False
        checked_proof = None
        checked_sig = None
        turn = _finalizer_turn(key, cancel) if with_checks else nullcontext(True)
        with turn as admitted:
            if not admitted or cancel.is_set():
                yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                return
            if with_checks:
                failure = preview(app, spec, op, ci.github_pr, observations, strategy=strategy)
                if failure:
                    yield failure
                    return
                proof = observations["merge_preview"]
                if _check_result is _DEFAULT_CHECK_RESULT:
                    if not _try_fast_proof(app, spec, plugin, op, proof, ci.use_skip_ci):
                        need_recheck = True
                        checked_proof = proof
                        checked_sig = (proof.get("base_sha"), proof.get("tree_oid"))
                else:
                    failure = _check_result(app, spec, plugin, op, cancel, proof, ci.use_skip_ci)
                    if failure:
                        yield failure
                        return
            if not need_recheck:
                with lock(op.project_id, branch, repo or None):
                    live, retry, stop = _validate_commit_window(
                        app, spec, op, cancel, observations, branch, repo, ci, with_checks
                    )
                    if stop is not None:
                        yield stop
                        return
                    if retry:
                        attempts_remaining -= 1
                        continue
                    yield None
                    return

        # Tree discovery and command selection can be expensive. Keep both
        # outside the finalizer queue and fence this preview again before CAS.
        checks = _evaluate_disjoint_merge(app, spec, plugin, op, proof, candidate, previous)
        if checks.failure:
            yield checks.failure
            return
        lightweight = checks.complete or (bool(checks.steps) and all(
            not cmd.effective_services() and cmd.timeout_seconds <= 300 for cmd in checks.overlap
        ))
        recheck = nullcontext(True) if lightweight else _recheck_turn(key, cancel)
        with recheck as recheck_admitted:
            if not recheck_admitted or cancel.is_set():
                yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                return
            while attempts_remaining > 0:
                if cancel.is_set():
                    yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                    return
                if not lightweight:
                    failure = preview(app, spec, op, ci.github_pr, observations, strategy=strategy)
                    if failure:
                        yield failure
                        return
                    proof = observations["merge_preview"]
                    proof_sig = (proof.get("base_sha"), proof.get("tree_oid"))
                    if proof is not checked_proof or proof_sig != checked_sig:
                        checks = _evaluate_preview(app, spec, plugin, op, proof, ci.use_skip_ci, candidate, previous)
                        checked_proof = proof
                        checked_sig = proof_sig
                failure = checks.run(app, spec, plugin, op, cancel, proof, retain=candidate is not None)
                if failure:
                    yield failure
                    return
                if cancel.is_set():
                    yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                    return
                with _finalizer_turn(key, cancel) as admitted:
                    if not admitted or cancel.is_set():
                        yield ("cancelled", {"delivered": False}, "cancelled_by_request")
                        return
                    with lock(op.project_id, branch, repo or None):
                        live, retry, stop = _validate_commit_window(
                            app, spec, op, cancel, observations, branch, repo, ci, with_checks=True
                        )
                        if stop is not None:
                            yield stop
                            return
                        if retry:
                            if checks.passed_tree:
                                previous = checks.passed_tree
                            attempts_remaining -= 1
                            if lightweight:
                                break  # Reclassify against the new base before choosing a queue.
                            continue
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
