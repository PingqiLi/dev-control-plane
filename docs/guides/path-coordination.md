# Choose paths for each stage of a task

A task can start without a path list. Supply `--paths` when the intended files or
directories are known. Refer to an entry point in a hard acceptance criterion
using backticks, for example “Reject empty input in `src/import.py`.” This gives
the developer a useful check to consider even when the task has no declared
paths. It does not add a lease, grant permission to change a file, or prove a
test ran. Follow the active project's delivery policy in `dcp guide`.

| Question | Evidence to read | Missing or incomplete evidence |
|---|---|---|
| Which work can start together? | Dependencies, project policy and any requested leases. With parallel plans, overlapping plans do not block selection or claim. | Never infer a repository-wide reservation from an empty plan |
| Which checks or lessons might help at the start? | Specific entry points confirmed at the target commit, plus the other planned paths | Keep explicit plans, including planned new files. Leave unresolved references unknown |
| Which checks might a candidate need? | Only that candidate's path list, optionally identified by its base and commit | A preview is advisory. Discard a stale preview when either revision changes |
| What governs review and delivery? | The independently established Git change, current claim, other active reservations and project rules | Recompute incomplete evidence before considering an exemption |
| What did an author see and what actually shipped? | Presentation receipts for lessons and the actual before/after target commits for delivered paths | A historical plan can support simulation. It cannot establish either fact |

## When two tasks plan the same file

Read `dcp guide --json` and the current `dcp task context --id <TASK_ID>`.
When `path_capabilities.parallel_paths` is true for new claims,
two authors can both plan `src/registry.py`, claim different tasks and work in
separate worktrees. The plan still informs checks and experience cards.
A path in a plan acquires no lease, even when it names a directory or a new file.
Use the ordinary claim even for shared interfaces and refactors. Changing a
plan does not change an explicit lease. Check a pre-existing claim's receipt
for reservations retained through a policy change.

At land, DCP checks actual writes against current reservations and tries the
merge against the latest target. Compatible edits can proceed after verification.
For a content conflict or combined integration check failure, DCP attaches the
intervening tasks' contracts (`conflict_context` / `delivery_conflict`) to the
receipt, conflict notice, and `dcp task context --id <TASK_ID>` so the submitting author can
reconcile both tasks' requirements in the original worktree, retest and submit
a new commit (or escalate genuine requirement contradictions). DCP never picks
one version automatically when Git reports a conflict.

If an actual write encounters an exclusive reservation, follow the original
operation. When a release needs coordination, use the current receipt's
holder and path. The queued delivery rechecks the change after release.
Protected changes still require authorization. [Coordination and recovery](coordination.md)
· [Project path policy](../reference/configuration.md#task-path-coordination)

## Read the evidence

The read-only helpers in `dcp.core.tasks.path_inputs` distinguish a task's
`planned_paths`, its current `reserved_paths`, a particular `candidate_paths`
projection, and the `delivered_paths` in a completion receipt. The plan comes
from the existing task record. Older release receipts can put the remaining
paths in `owned_paths`, so their preserved `delivery_scope` takes precedence.
Releasing the last path leaves the plan intact. An explicit plan edit still
uses the normal audited update and acknowledgment flow.

`dcp.pipeline.path_evidence.opening_paths` resolves at most 64 unique literal
file candidates from hard criteria against one target commit. References
are repository-relative, such as `src/file.py`, `bin/run` or `README.md`.
Commands, bare words, untracked files, symbolic links, directories and
exploratory text do not create inferred entries. A confirmed file takes
precedence over a planned ancestor for suggestions. Other planned files stay
visible. A recommendation leaves any existing reservation unchanged. With no accessible
repository, use the existing plan and keep the unresolved suggestions advisory.

Each projection carries a source, a status and available version information.
The serialized format is version 1. An explicit empty list is distinct from
a missing observation. A partial list may help explain a change but cannot
exclude risk. A stale identity requires a fresh read. A complete preview still
has `verified=false`. Git references supplied by a client only identify its
preview. They confer no authority.

Older summaries can end at 64 paths without stating whether more followed.
A shorter legacy list also lacks verified provenance. Manual completion may
supply a summary, so even an explicit completeness flag needs independently
trusted settlement evidence. Use `git_delivery_paths` with the actual old and
new target commits to recover the complete change, including copy and rename
sources. For a fast-forward containing multiple commits, using only the last
commit's parent would drop earlier changes. If the old target is unavailable,
keep the limitation visible and do not grant an exemption from the summary.
