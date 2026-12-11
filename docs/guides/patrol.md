# Find the current bottleneck

Enable `[patrol]` with `enabled = true` in the project manifest. Patrol Option A evaluates the current board (T+0) with deterministic rules and zero LLM calls. An operator can inspect blockers such as stuck acceptance and unresolved decisions while the evidence is current.

```sh
dcp patrol run
dcp patrol status
```

Open the corresponding finding on the bottleneck board. Check the affected task and evidence, then use the offered unblock or decision action when its condition is met. Some findings require work outside DCP before an action is appropriate. For patterns that recur across tasks, use [Compound](compound.md) to collect and review historical evidence.
