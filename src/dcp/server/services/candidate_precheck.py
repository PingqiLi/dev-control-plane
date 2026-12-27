"""Run a configured prefix of the immutable verification plan before paid review."""
from __future__ import annotations

import shlex

from ...core.verify_policy import VerificationSkipped
from ...pipeline.verification_planning import PlanningSnapshot
from ...pipeline.verify_dispatch import operation_outcome
from .elastic_candidate import try_candidate


def before_review(app, spec, plugin, op, cancel, observations):
    """Return a private continuation or a terminal receipt, never an approval."""
    payload = op.payload
    names = (spec.config.get("verify") or {}).get("before_review")
    if not names or not payload.get("authoritative_base_sha") or not payload.get("changed_files_verified"):
        return None, None
    if cancel.is_set():
        return None, ("cancelled", {"delivered": False}, "cancelled_by_request")
    head, base = payload["commit_sha"], payload["authoritative_base_sha"]
    try:
        with app.lifecycle.cancellation(cancel):
            prefix = app.verifier.start_review_checks(
                spec, plugin, aggregate_key=op.aggregate_key, commit_sha=head,
                changed_files=tuple(payload["changed_files"]), names=names, cancel_event=cancel,
                mode="full" if payload.get("mode") == "full" else "targeted",
                allow_reuse=bool(payload.get("allow_reuse", True)), base=base,
            )
    except VerificationSkipped:
        return None, None  # Ordinary verification still owns the skip policy.
    if prefix is None:
        return None, None
    result = prefix.result
    outcome, error = operation_outcome(result, cancel)
    failures = [s for s in result.steps if not s.passed]
    failed = [s for s in failures if 0 < s.exit_code < 126 and not (
        s.timed_out or s.oom_killed or s.cancelled or s.stop_reason)]
    classification = "passed" if outcome == "succeeded" else "infrastructure"
    if failed and outcome == "failed":
        classification = "check_failed"
        error = "verification_failed:" + ",".join(s.name for s in failed)
    if outcome == "cancelled":
        classification = "cancelled"
    observations["candidate_precheck"] = {
        "classification": classification, "base": base, "head": head, "run_id": result.run_id,
        "plan_digest": prefix.plan_digest, "checks": [s.name for s in result.steps],
        "failed": [{"name": s.name, "exit_code": s.exit_code, "tail_excerpt": s.tail_excerpt[-512:],
                    "stdout": s.stdout_cas_sha256, "stderr": s.stderr_cas_sha256} for s in failures[:8]],
        "verify_command": shlex.join(["dcp", "verify", "--project", spec.project_id,
                                     "--aggregate", op.aggregate_key, "--commit", head, "--base", base, "--no-reuse"]),
    }
    if outcome != "succeeded":
        return None, (outcome, {"delivered": False, "verification": result.to_dict()}, error)
    return prefix, None


def finish_verification(app, spec, plugin, op, cancel, prefix):
    payload = op.payload
    planning = PlanningSnapshot()
    with app.lifecycle.cancellation(cancel):
        if prefix is None:
            remote = try_candidate(app, spec, plugin, op, cancel, planning=planning)
            if remote is not None:
                return remote, planning
        result = app.verifier.run_for_project(
            spec, plugin, aggregate_key=op.aggregate_key, commit_sha=payload["commit_sha"],
            changed_files=tuple(payload.get("changed_files", ())),
            mode="full" if payload.get("mode") == "full" else "targeted",
            allow_reuse=bool(payload.get("allow_reuse", True)), cancel_event=cancel, operation_id=op.operation_id,
            planning=planning, base_sha=payload.get("authoritative_base_sha"),
            **({"review_prefix": prefix, "base": payload["authoritative_base_sha"]} if prefix else {}),
        )
        return result, planning
