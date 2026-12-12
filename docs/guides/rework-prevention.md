# Prevent repeat fixes and measure the result

Run the following command from a development checkout with Git, Python and
pytest available. It uses throwaway repositories and databases, actual check
commands and deterministic reviewer responses. It never contacts a project
server, model provider or production repository.

```sh
python3 scripts/rework_replay.py
```

The JSON summary is emitted only after all assertions pass. The two arms use
the same three input trees and contract checks. Two contain known failures,
one omits an environment and the other leaves pending state after recovery.
One tree is clean. Baseline sends the original commit to a fake gate. Prevention
runs the existing explicit precheck before the first land and enables the
independent stage-zero checks during delivery. A failing candidate is repaired
once in either arm. The elapsed time covers checks, delivery and any repair
commit, excluding fixture setup. It varies by host. The separate two-reviewer
scenario measures calls and distinct findings in one round, without assigning
a production accuracy score to a fake reviewer.

Read `candidate_repairs` alongside `formal_resubmissions`. Fewer trips through
review with the same number of edits means earlier detection. A reduction in
author effort still needs project measurements. The boundary observations
cover the two-worktree handoff, late and duplicate messages, invented and real
regression anchors, signoff, late card exposure, repeated decisions and missing
repair-ready timestamps. Unknown intervals are reported separately. No
observed interval includes inferred operator idle time.

## Enable in small steps

| Capability | Default and scope | How to limit or revert |
|---|---|---|
| Author verification plan and candidate preview | The plan is advisory. The preview reads committed trees on request. | Omit the preview to keep the normal delivery path. No preview acknowledges a contract edit. |
| Shared interfaces and handoff | Explicit producer/consumer labels and explicit handoff only. Notifications require opt-in. | Remove obsolete declarations or stop requesting wakes. Preserve genuine dependencies until they are resolved. |
| Goal-scoped selection | Applies when a caller names a scope. | Omit scope only for project-wide work. Set `tasks.impact_scheduling` to false to restore the original ordering. |
| Early deterministic checks | Off until `verify.before_review` lists eligible names. | Remove the list. Full verification and approval remain mandatory under the registered policy. |
| First-round parallelism | `review.pre_land.parallel_first_pass` defaults to false. | Disable to return to the project's ordinary reviewer routing. Preserve existing eligibility, deadlines and quorum. |
| Re-review and diagnosis | Qualifying regression claims are checked against pinned changes. Diagnosis uses an existing independent slot where available. | If a baseline is missing, resolve the evidence gap through review. Never grant an automatic pass. Roll back the release for a defect in these checks. |
| Bounded repair | `review.post_land.bounded_repair` defaults to `off`. Start with `shadow` on the existing budget. | Enable only after comparing dispositions. Return to `off` to keep legacy decisions. A repair grant never authorizes a merge. |
| Compound and flow reports | Existing Compound flags control collection, distillation, author injection and holdout. The flow report is read-only. | Toggle features independently. Keep pending evidence and historical cohort assignments. Manual attributions stay separate. |

See [candidate checks](../concepts/delivery-and-settlement.md), [review](../concepts/acceptance.md),
[bounded repair](../concepts/rework.md), [handoffs](task-resumption.md),
[task selection](taskboard.md), [outcome attribution](compound.md) and
[stage timing](rework-metrics.md).

## Decide whether to expand

1. Record a baseline before switching policies. Compare eligible root task
   families in the same risk, author and scope bands. Fix the exposure group
   before the first submission. Count later card reads as repair interventions.
   Track unfinished families and unavailable evidence.
2. Change one mechanism at a time. Measure author time through first submission,
   failed prechecks, repeated rejections, same-defect recurrence, new regressions,
   median and P90 delivery time, and calls per completed family. Inspect missed
   defects, follow-ups and rollbacks alongside throughput. A short history or
   overlapping uncertainty intervals warrant more observation.
3. Stop the experiment if stale claims work, signoff can be skipped, or known
   blockers disappear. Restore the previous configuration and reproduce the
   failure in isolation before restarting. Never reset decisions or erase audit
   history to change the comparison.
