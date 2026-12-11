"""Generic strict single-generation review gate.

Enforces project-agnostic review safety invariants:
- Exactly ONE review generation across heads and restarts (duplicate generation blocks unless released).
- Optional mode respects explicit head-scoped waivers or skip-review requests only when configured.
- Settlement grace window (default 60s) prevents premature green verdicts.
- Unresolved findings with configured blocking severities block merge even in optional mode.
- Descendant repair commits must prove ancestry from the reviewed head.
"""

from __future__ import annotations

import math
from typing import Any

from ..core.review_policy import BLOCKING_SEVERITIES, review_cfg, review_severity
from ..core.contracts import ReviewFinding, ReviewVerdict
from ..core.projects import ProjectSpec


def effective_review_mode(spec, gate):
    default = "strict" if isinstance(gate, StrictSingleGenReviewGate) else "optional"
    return str(review_cfg(spec.config).get("mode", default)).strip().lower()


class StrictSingleGenReviewGate:
    """Strict single-generation review gate with settlement window and lineage verification."""

    def evaluate(
        self,
        spec: ProjectSpec,
        *,
        aggregate_key: str,
        head_sha: str,
        review_input: dict[str, Any],
        now: float,
    ) -> ReviewVerdict:
        rcfg = review_cfg(spec.config)
        settlement_seconds = float(rcfg.get("settlement_window_seconds", 60.0))
        blocking = rcfg.get("blocking_severities", BLOCKING_SEVERITIES)
        review_mode = effective_review_mode(spec, self)
        allow_optional = rcfg.get("optional_review") is True or review_mode == "optional"

        # Incomplete provider observation -> fail closed as uncertain.
        if review_input.get("observation_incomplete"):
            return ReviewVerdict(status="uncertain", reason="review_observation_incomplete")

        # Always evaluate any reported findings first — unresolved findings block even in optional mode.
        raw_findings = list(review_input.get("findings", []))
        findings: list[ReviewFinding] = []
        unresolved_counts: dict[str, int] = {}
        for idx, row in enumerate(raw_findings):
            sev = review_severity(row.get("severity"))
            f = ReviewFinding(
                finding_id=str(row.get("id", f"f-{idx}")),
                severity=sev,
                resolved=row.get("resolved") is True,
                summary=str(row.get("summary", "")),
                path=row.get("path"),
            )
            findings.append(f)
            if not f.resolved and sev in blocking:
                unresolved_counts[sev] = unresolved_counts.get(sev, 0) + 1

        # Explicit scoped waiver (e.g., authorized skip-review for exact head)
        waiver = review_input.get("waiver")
        if (
            allow_optional
            and not unresolved_counts
            and isinstance(waiver, dict)
            and waiver.get("head_sha") == head_sha
            and waiver.get("authorized") is True
        ):
            return ReviewVerdict(status="approved", reason="scoped_review_waiver_authorized")

        generations = list(review_input.get("generations", []))
        gen_count = len(generations)
        if gen_count == 0:
            if unresolved_counts:
                return ReviewVerdict(
                    status="blocked",
                    reason="unresolved_blocking_findings",
                    generation_count=0,
                    unresolved_counts=unresolved_counts,
                    findings=tuple(f for f in findings if not f.resolved),
                )
            if review_mode == "optional":
                return ReviewVerdict(status="approved", reason="optional_review_clear", generation_count=0)
            if allow_optional and review_input.get("skip_review_requested") is True:
                return ReviewVerdict(status="approved", reason="optional_review_skipped", generation_count=0)
            return ReviewVerdict(status="waiting", reason="awaiting_initial_review_generation", generation_count=0)

        if gen_count > 1:
            if review_input.get("duplicate_released") is not True:
                return ReviewVerdict(
                    status="blocked",
                    reason="duplicate_review_generation_detected",
                    generation_count=gen_count,
                )

        latest_gen = generations[-1]
        if latest_gen.get("state") == "DISMISSED":
            return ReviewVerdict(status="blocked", reason="review_generation_dismissed", generation_count=gen_count)
        terminal_at = latest_gen.get("terminal_at")
        if terminal_at is None:
            return ReviewVerdict(
                status="waiting",
                reason="review_generation_in_progress",
                generation_count=gen_count,
            )

        # Settlement grace window after terminal comment
        if type(terminal_at) not in (int, float) or not math.isfinite(terminal_at):
            return ReviewVerdict(status="uncertain", reason="invalid_review_generation_timestamp")
        settle_deadline = terminal_at + settlement_seconds
        if now < settle_deadline:
            return ReviewVerdict(
                status="waiting",
                reason="review_settlement_window",
                generation_count=gen_count,
                next_check_at=settle_deadline,
            )

        # Verify head coverage or strict descendant lineage
        reviewed_head = latest_gen.get("head_sha")
        descendant_proven = review_input.get("descendant_of_reviewed_head") is True
        if reviewed_head != head_sha and not descendant_proven:
            return ReviewVerdict(
                status="blocked",
                reason="head_not_descendant_of_reviewed_head",
                generation_count=gen_count,
            )

        if unresolved_counts:
            return ReviewVerdict(
                status="blocked",
                reason="unresolved_blocking_findings",
                generation_count=gen_count,
                unresolved_counts=unresolved_counts,
                findings=tuple(f for f in findings if not f.resolved),
            )

        return ReviewVerdict(
            status="approved",
            reason="single_generation_settled_clean",
            generation_count=gen_count,
            findings=tuple(findings),
        )


__all__ = [
    "BLOCKING_SEVERITIES",
    "StrictSingleGenReviewGate",
]
