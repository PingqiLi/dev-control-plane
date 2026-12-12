# Delivery and settlement

DCP uses CAS in two contexts. **Content-addressable storage** maps a payload digest to stored bytes, including verification evidence. **Compare-and-swap** updates a Git ref only when its current value matches the expected head. A digest identifies evidence, while a successful ref update records a branch transition.

1. Make the candidate commit visible in the authoritative Git repository. Local init checkouts can stage automatically. Remote workers push a staging ref and retain the SHA.
2. Submit delivery with the task and current claim. The adapter builds a RunSpec for the exact candidate. Workers capture verification results and apply the configured review and merge gates.
3. On local delivery the merge records the old base and advances the target with a conditional ref update. A conflicting base prevents the stale update. Read the receipt for the target head and operation outcome.
4. Read `task_completion.state`. A successful operation can leave the task in `awaiting_acceptance`. Dependents advance when the task reaches `done`.

## Resolve an uncertain write

Read the operation identified by the original receipt. If a wait times out, its `follow_up_command` points to the same attempt.

```sh
dcp status --project <PROJECT_ID> --operation <OP_ID>
```

Inspect the authoritative ref, merge intent or external provider's receipt for this candidate. Record what changed, its SHA and the evidence location. If the outcome is still ambiguous, leave it uncertain. Once verified, settle against the version from the latest status. Substitute the actual verified outcome and evidence:

```sh
dcp recover resolve --project <PROJECT_ID> --operation <OP_ID> --version <VER> --outcome <verified-outcome> --evidence '{"verification":"<evidence>"}'
```

A version conflict means another caller updated the operation. Refresh before making a new decision. [Operator recovery](../operations/upgrades-and-recovery.md)

## Fail a deterministic check before calling a reviewer

By default the candidate preview is advisory and the delivery order is unchanged.
A project with pre-land review can move independent, lightweight stage-zero
checks forward by listing their existing names in `verify.before_review`.

```toml
[verify]
before_review = ["contract"]
commands = [
  { name = "contract", cmd = ["pytest", "tests/test_contract.py"], stage = 0 },
  { name = "suite", cmd = ["pytest"], stage = 1 },
]
```

Choose self-contained checks that leave no files or services needed by later
steps. A separate checkout can run the remainder. Only checks already selected
for the actual change are eligible. Service-backed checks, broad suites and
external workflow executors keep their ordinary verification path. Path misses
and authorized CI skips do not call the early check. Disabling local preflight
does not change server selection.

A failed check stops before review. The operation's `candidate_precheck`
identifies the candidate, base, run, failing check, bounded log and reproduction
command. Timeout or unavailable tooling is a verification problem and does not
increase the review rejection count. Success continues through review and the
remaining checks. Only the same in-flight delivery can carry successful steps
across review, with a matching base, commit and full plan. An independently
requested precheck can never satisfy CI. Remove the list to restore the original
order.
