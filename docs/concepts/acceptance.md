# Review and acceptance

A hard `--ac` defines a condition the delivery must meet. Put an open investigation or follow-up question in `--exploratory-ac` so reviewers can report what they found without silently converting a question into a release gate.

| Policy | Decision |
| --- | --- |
| `[review]` | Merge review policy such as approval requirements or strict single-generation review. |
| `[review.pre_land]` | `off`, `shadow` (observe asynchronously) or `gated` (candidate verdict participates in the gate). |
| `[review.post_land]` | Independent batch review of a settled candidate and its task snapshot, reviewer routing and goal settlement. |
| `[review.signoff]` | Human decisions for matching paths, labels or acceptance rules. |

Code, executable files and high-impact inputs route to `code_strict`. Qualified non-code changes can use `artifact_integrity`, which focuses on whether the artifact satisfies its contract. Policy exemption requires matching evidence that the change qualifies. A waiver is an explicit, scoped operator decision tied to a candidate and contract. A change to the contract can invalidate it.

After land, inspect the task and acceptance queue. An independent reviewer checks the commit, scope, criteria and evidence. Human signoff may still be pending. Only award catalog nodes after independent verification.

```sh
dcp acceptance status
dcp acceptance review-batch
dcp acceptance award --nodes <NODE_CODE_1>,<NODE_CODE_2> --evidence "Independent review report and verified results"
```

## Split the first review of high-risk code

Set `parallel_first_pass = true` in `[review.pre_land]` to try complementary reviews of high-risk `code_strict` candidates. The switch defaults to false. Use the existing production input or high-impact path rules to identify risk. Ordinary changes, non-code profiles and later rounds keep their usual routing. Shadow mode can collect observations without gating delivery.

The first selected reviewer traces hard criteria through real entrypoints. The second probes counterexamples, consumers and recovery after failures. Each reviewer can still report any eligible defect. Both slots stay active after an early rejection, subject to the same worker limit, cooldowns, cancellation and deadline. A replacement inherits the original focus. A sole eligible reviewer covers both areas under the usual quorum rules.

Inspect the stored review evidence under `first_pass` for slot roles, calls, elapsed times and degraded coverage. The enclosing report records total elapsed time. Identical finding IDs share one checklist entry with all sources, and `reviewer_runs` retains the individual evidence. Compare distinct first-round findings, calls, elapsed time and subsequent rejections on comparable tasks before opting in widely.
