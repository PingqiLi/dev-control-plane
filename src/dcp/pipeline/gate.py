"""Unified readiness gate combining verification, review, and merge policy."""

from __future__ import annotations

import time
from inspect import Parameter, signature
from typing import Any

from ..core.projects import ProjectSpec
from ..plugins.protocol import ProjectPlugin
from .contracts import GateDecision, VerificationResult


def evaluate_gate(
    spec: ProjectSpec,
    plugin: ProjectPlugin,
    *,
    aggregate_key: str,
    head_sha: str,
    changed_files: tuple[str, ...],
    verification: VerificationResult | None,
    review_input: dict[str, Any],
    changed_files_verified: bool = True,
    merged: bool = False,
    skip_ci_authorized: bool = False,
    now: float | None = None,
) -> GateDecision:
    ts = time.time() if now is None else now
    review = plugin.review.evaluate(
        spec,
        aggregate_key=aggregate_key,
        head_sha=head_sha,
        review_input=review_input,
        now=ts,
    )
    plan_merge = plugin.merge.plan_merge
    # Entry-point plugins built against the earlier protocol lack the optional diff evidence.
    parameters = signature(plan_merge).parameters
    evidence = {}
    if "changed_files_verified" in parameters or any(p.kind == Parameter.VAR_KEYWORD for p in parameters.values()):
        evidence["changed_files_verified"] = changed_files_verified
    merge_plan = plan_merge(
        spec,
        aggregate_key=aggregate_key,
        head_sha=head_sha,
        changed_files=changed_files,
        verification=verification,
        review=review,
        skip_ci_authorized=skip_ci_authorized,
        **evidence,
    )

    if merged:
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="merged",
            reason="already_merged",
            actionable=False,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if not merge_plan.allowed and merge_plan.owner_action_required:
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="owner_action",
            reason=f"merge_blocked:{merge_plan.reason}",
            actionable=True,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    # Conservative priority order: uncertain > failed CI / blocked review (owner_action) > waiting > ready
    if (verification is not None and verification.status == "uncertain") or review.status == "uncertain":
        reason = (
            f"verification_uncertain:{verification.error or 'unknown'}"
            if (verification is not None and verification.status == "uncertain")
            else f"review_uncertain:{review.reason}"
        )
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="uncertain",
            reason=reason,
            actionable=True,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if verification is not None and verification.status == "failed":
        failed_steps = [s.name for s in verification.steps if not s.passed]
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="owner_action",
            reason=f"verification_failed:{','.join(failed_steps) or 'step'}",
            actionable=True,
            verification=verification.to_dict(),
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if review.status == "blocked":
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="owner_action",
            reason=f"review_blocked:{review.reason}",
            actionable=True,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if not skip_ci_authorized and (verification is None or verification.status != "passed"):
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="waiting",
            reason="verification_pending",
            actionable=False,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if review.status == "waiting":
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="waiting",
            reason=f"review_waiting:{review.reason}",
            actionable=False,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    if not merge_plan.allowed:
        return GateDecision(
            project_id=spec.project_id,
            aggregate_key=aggregate_key,
            head_sha=head_sha,
            status="owner_action" if merge_plan.requires_rechain else "waiting",
            reason=f"merge_blocked:{merge_plan.reason}",
            actionable=merge_plan.requires_rechain,
            verification=verification.to_dict() if verification else None,
            review=review.to_dict(),
            merge=merge_plan.to_dict(),
            observed_at=ts,
        )

    return GateDecision(
        project_id=spec.project_id,
        aggregate_key=aggregate_key,
        head_sha=head_sha,
        status="ready",
        reason="ready_with_authorized_skip_ci" if skip_ci_authorized else "all_gates_passed",
        actionable=False,
        verification=verification.to_dict() if verification else None,
        review=review.to_dict(),
        merge=merge_plan.to_dict(),
        observed_at=ts,
    )
