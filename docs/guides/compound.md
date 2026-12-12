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

## Interpret prevention and repair results

After collection, read `roi_summary.prevention` in `dcp compound status`. The author dashboard and the distillation dossier use the same stored evaluation. The older top-level task activity counters remain available for compatibility. Only the family evaluation supports a comparison.

- The observation window covers the preceding 30 days of first submissions in UTC. The first submitted member assigns the family. A split or reread cannot add a second sample. The injected and holdout groups are compared separately from unmatched tasks. Missing, truncated or ambiguously ordered history is reported as unknown.
- First rejection rate counts families with any recorded review rejection divided by all observed families in the group, including unfinished work. First-pass rate uses completed families. Infrastructure retries and handoffs are not review defects. Resubmissions count new candidate commits within each task. The repair view reports families first exposed after submission and how many were rejected again after exposure.
- Recurrence is measured among rejected families with comparable evidence. The finding must explicitly link a mechanism ID or check reference, or confirm the same guard test as the injected card revision. Only the exact card version can supply a missing reference. Similar paths alone provide no attribution. The unidentifiable fraction is disclosed separately.
- The comparison uses the injected minus holdout first-pass rates and a 95% Newcombe interval from two independent Wilson score bounds. With fewer than 15 completed families per group, it reports insufficient samples. Otherwise the entire interval must lie above +2 or below −2 percentage points to indicate improvement or regression. Overlapping the band is inconclusive. This observational summary cannot automatically retire cards or relax acceptance checks.

## Interpret domain-aware matches

An optional [domain map](domain-map.md) lets the matcher distinguish services sharing a directory. A direct code anchor or explicit file takes precedence. The matcher checks each inherited directory match against that file's domain. Cross-domain evidence remains eligible. A sibling that extends a complete module name in the same mapped subdirectory can appear in extra references. For example, a check for export.py can be suggested on export_queue.py. An unrelated file in that folder receives no suggestion. Domain membership alone cannot trigger a check. Match details include the basis and paths.

Directory and total card counts are descriptive. Routine review still runs on schedule, on volume, or when aging, broken or invalid cards or pending work warrant it. Compare mechanisms and verification checks before adding a card. For a unique equivalent pair, adoption targets the existing file so the worker can extend its evidence. Keep independent risks on the same code separate.

## Distinguish suggestions, previews and actual presentations

An opening packet uses the task's planned files and concrete entry points
that hard acceptance criteria name and the target tree confirms. A verified
file supersedes its broad planned ancestor for matching. A task without
planned files can therefore receive a useful check. Changing a reservation
does not change its subject. See [path evidence](path-coordination.md).

For a candidate, match the current change set alone. Previewing an empty
change set clears candidate suggestions. The candidate view, full diagnostics
and `compound cards --paths` are read-only simulations. A simulation with an
old plan and today's catalog cannot reconstruct a past author packet.

Only an active author's opening response or explicit display of additional
checks may record presentation. An uncommitted observation needs the same
claim, current revision and exact reported paths. Merely observing files,
renewing a lease or looking at the board cannot create an exposure. An
incremental response omits previously shown checks and consumes the remaining
card and byte budget for that claim. A holdout receives no incremental cards.
The first presentation of each card retains its timestamp, card version,
matching source and available mapping digest. These records show which
suggestions the service supplied. They cannot prove that a test ran or that
the author followed the advice.

The prevention calculation includes distinct checks first shown strictly
before the first submission. A later correction cannot improve the original
prevention result. For completed distillation cases, `path_basis=delivery`
identifies a verified settlement and an abbreviated sample of shipped files.
The historical plan stays separate. A missing settlement or an unresolved
truncated diff produces `path_basis=unknown`. For an unfinished case, the legacy
`owned_paths` field without a delivery basis is only a plan.
