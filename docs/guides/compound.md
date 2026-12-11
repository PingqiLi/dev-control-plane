# Turn repeated failures into solution cards

Git-versioned solution cards are stable. Automatic distillation and governance are beta. A card describes a failure mechanism, a reproducible check and the paths where it applies. Its owner, evidence tasks and code anchors let a reviewer test whether the advice still holds. [Card guide and index](../extending/solution-cards.md)

1. Collect evidence from settled work with `dcp compound collect`. Inspect `dcp compound status` for cases and pending proposals.
2. Preview a batch with `dcp compound distill --dry-run`. With a configured reviewer, run distillation to generate proposals and inspect the proposed mechanism and check.
3. Adopt a reviewed proposal with `dcp compound adopt --proposal <PROPOSAL_ID>`. Adoption creates governance work. A worker implements and lands the card or guard test through the normal workflow.
4. Inspect matches with `dcp compound cards --paths src/dcp/core/tasks/`. Enabled injection uses narrow path matches and a size budget to present relevant checks to authors or reviewers.
5. Compare later outcomes with the configured holdout before attributing a change to injection. Exposure counts alone do not establish causal ROI. Check for sparse samples, broken anchors and expired cards when deciding whether to revise a lesson.
