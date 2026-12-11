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
