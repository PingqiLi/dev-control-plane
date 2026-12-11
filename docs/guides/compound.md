# Turn repeated failures into solution cards

Git-versioned solution cards are stable. Automatic distillation and governance are beta. A card describes a failure mechanism, a reproducible check and the paths where it applies. Its owner, evidence tasks and code anchors let a reviewer test whether the advice still holds. [Card guide and index](../extending/solution-cards.md)

1. Inspect current flags and cadence with `dcp compound status` (check the `effective` flags for `collect` and `distill`). Compound features start disabled on a new project, so enable collection and distillation first:
   ```sh
   dcp compound status
   dcp compound toggle --enable --collect on --distill on
   ```
2. Collect evidence from settled work with `dcp compound collect`, then re-run `dcp compound status` to inspect collected cases, trigger readiness, and pending proposals.
3. Preview a batch with `dcp compound distill --dry-run`. Distillation requires an enabled read-only reviewer profile (from `compound.reviewer_profile`, `review.post_land` defaults, or `--profile <NAME>` backed by a local reviewer executable or declared headless harness). When cadence thresholds have not been met, distillation returns a skipped receipt with `reason: "not_due"` (or `fast_not_due` / `slow_not_due` for an explicit `--mode`); pass `--force` to preview or run immediately. Without `--dry-run`, distillation records proposals on Core so you can inspect the proposed `plain_summary`, `mechanism`, and `check`.
4. Adopt a reviewed proposal with `dcp compound adopt --proposal <PROPOSAL_ID>`. Adoption creates governance work. A worker implements and lands the card or guard test through the normal workflow.
5. Inspect matches with `dcp compound cards --paths src/dcp/core/tasks/`. Enabled injection (`--inject-author on` or `--inject-review on`) uses narrow path matches and a size budget to present relevant checks to authors or reviewers.
6. Compare later outcomes with the configured holdout before attributing a change to injection. Exposure counts alone do not establish causal ROI. Check for sparse samples, broken anchors and expired cards when deciding whether to revise a lesson.
