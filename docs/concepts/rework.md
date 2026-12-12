# One additional repair attempt

The default review policy keeps the existing rejection limit, convergence and authorized split behavior. A project can evaluate a stricter retry rule for both pre-land and post-land code review. Begin by observing decisions under the existing budget.

```toml
[review.post_land]
bounded_repair = "shadow"
```

Allowed values are `off` (default), `shadow`, and `enabled`. Shadow records what the rule would do and leaves the legacy action unchanged. It does not debit the shared allowance. The rule needs a positive `auto_converge_extra_rounds` budget. Raising that number while observing also changes the legacy behavior. Keep the current number during observation. A zero budget yields `no_extra_round`.

To use the rule, set `bounded_repair = "enabled"` and `auto_converge_extra_rounds = 1`. At the rejection limit, an additional attempt requires a different candidate under the same recorded scope and acceptance contract. The prior rejection must carry a scope snapshot. New projects can wait for the first observed rejection to provide that baseline.

- The reviewer must explicitly close at least one previously tracked finding with evidence, and reproduce the smaller remaining checklist.
- If the entire previous list closes, a new major regression can qualify only with verified Git evidence and matching reports from two distinct configured models outside the author family.
- Required signoff, authorization or integrity risks, protected paths, blockers, an unknown scope, or an unresolved review question prevent the extra attempt.

A grant is shared by the root task and its split follow-ups. The decision and consumption commit together. Replays, edits, reassignments and a larger numeric budget do not create a second grant. Pre-land review retains a valid claim. Post-land review returns work to the normal claim queue. A released token cannot be reused. CI, candidate checks, approval and split requirements still apply.

Inspect `review_feedback.rework_decision.repair` for the root, mode, eligibility, reason, grant, remaining allowance and next action. When a previously available legacy retry becomes ineligible under the stricter rule, the task goes to arbitration. An exhausted retry cannot authorize an otherwise forbidden split.
