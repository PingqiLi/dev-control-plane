# From a ready task to a delivery receipt

> **Configuring coding agents (Codex, Claude Code, Antigravity, Cursor, Gemini CLI)?** Grab the copy-paste `AGENTS.md` / `CLAUDE.md` template and harness matrix in [Connect coding agents](../getting-started/agent-setup.md).

## Select and claim

Run the live project guide first. It lists the allowed category labels, task authority, acceptance rules and project-specific commands. A human can use the first recipe; an agent supplies its harness and actual `--author-model` on claim and land (see the [harness identity matrix](../getting-started/agent-setup.md#2-harness-identity-and-owner-matrix)).

```sh
dcp guide
dcp task next --limit 1
dcp task claim --id <TASK_ID> --harness human --worktree
```

Confirm `claim_bound` before proceeding. Change into the returned `worktree_path`, then read `dcp task context --id <TASK_ID>` inside that worktree to load acceptance criteria, optional reference `paths`, `global_conventions`, DAG `upstream_dependencies` and `downstream_dependents`, any injected `compound_lessons` and `compound_mount.catalog`, active `delivery_conflict` contracts, and the land checklist. (Do not run `dcp task context --id <TASK_ID> --bind` in your primary checkout; `--worktree` already binds the new worktree.)

Each worker claims its own task in a separate worktree. Independent top-level DAG tasks can start together without artificial file splitting (`dcp task orchestrate` and `dcp task next` automatically elevate upstream prerequisites of high-priority gates/goals). If the live guide permits parallel plans, use the ordinary claim above even when two tasks touch the same file, shared interface, or refactor. That overlap alone needs no extra reservation, plan edit or wait. If parallel submissions collide on `dcp land` (text conflict or combined integration check failure), DCP attaches the intervening tasks' contracts (`conflict_context` / `delivery_conflict`) so the submitting author can reconcile both sides' requirements in the original worktree and land both changes cleanly. The current claim receipt identifies any actual reservations. When resuming an existing claim, refresh the guide and task context before relying on a saved instruction.

The CLI keeps the claim credential in the worktree binding and omits it from normal receipts. Run the following commands from that worktree. Refresh a long-running claim with `dcp task heartbeat --id <TASK_ID>`. For a claimed task use `--bound` on `task block`, `task escalate`, `task requeue`, `task complete` and `task cancel`. If the binding fails, verify the original claim and worktree before proceeding. Heartbeat, acknowledgement, path release and land use the matching binding automatically. Reserve explicit credentials for trusted automation. [Coordination](coordination.md)

## Coordinate path changes

Read the project policy in `dcp guide`. A task can start with an empty plan.
Strict projects require declared changes, read-only projects reject code
delivery, and legacy projects keep their listed exceptions. On adaptive
projects, follow the live guide's automatic delivery setting. Until that
setting is enabled, reporting a path alone does not authorize a change.

When supported, the CLI checks the bound worktree at author context and
heartbeat calls. It compares local changes against the locally available
target and includes non-ignored untracked files. At land it considers only
the submitted commit. A report includes normalized paths and claim metadata,
never file contents. The CLI skips incomplete reports and leaves previous
observations intact. No edit hook or per-file command is required.

A heartbeat can return a conflict. Only an explicit author response or a
pre-submission advisory can present additional experience-card checks.
Read `path_advisory` for any new checks and warnings. A report can be stale.
At land the server checks the actual Git changes against the current target,
project rules and active reservations. Follow the receipt if it identifies
a blocking holder. Protected changes still need authorization. Coordinate
scarce external services through [resource leases](coordination.md).
[Path evidence](path-coordination.md)

## Stage and land

Commit and test the scoped change inside the task worktree. In a bound worktree created from a local `dcp init` checkout, `dcp land --wait` reads the claim and stages `HEAD` at the local canonical authority (`dcp-local`). For a remote canonical Git repository, push the candidate to a task-specific staging ref first (for example, if its configured remote is `canonical` and the task is `T-1`):

```sh
git push canonical HEAD:refs/staging/T-1
git ls-remote canonical refs/staging/T-1
```

Confirm that SHA matches the candidate. Use the live guide's delivery command, including `--pr <PR_NUMBER>` for `github_pr` delivery. A `local_main` submission with explicit identifiers is:

```sh
dcp land --wait --commit <SHA> --task <TASK_ID> --author-model <MODEL>
```

HTTP 202 means queued. Wait for `operation.state` to reach `succeeded` and check `task_completion.state`. For `awaiting_acceptance`, the independent reviewer takes over. After a wait timeout, run the receipt's `follow_up_command`. For an `uncertain` write, check the authoritative ref or provider and [settle the original operation](../concepts/delivery-and-settlement.md#resolve-an-uncertain-write).

After a local `dcp init` delivery lands on `dcp-local/<DEFAULT_BRANCH>` (using `default_branch` and `project_id` from the `dcp init` receipt), sync your primary checkout and clean up eligible worktrees:

```sh
git pull --ff-only dcp-local <DEFAULT_BRANCH>
dcp worktree gc --project <PROJECT_ID> --apply
```

Project-scoped `dcp worktree gc --project <PROJECT_ID> --apply` leaves other registered mirrors untouched and prunes clean, eligible worktrees. Successful `dcp land` records the exact landed commit SHA in the worktree's Git admin directory (`dcp-landed.json`), so clean squash-merged worktrees are automatically recognized and pruned after a short grace window (default 10 minutes, configurable via `DCP_WORKTREE_LANDED_GRACE_SECONDS`) without waiting for commit-ancestry or stale-commit thresholds; any new commit or uncommitted edit revokes eligibility.

## Handle a scope change or external blocker

If a requirement needs an operator decision, escalate with the actual question and concrete options. The operator reads the current context and submits the selected answer using its decision and question IDs. After a spec change, read the revised scope and criteria, then acknowledge the current revision:

```sh
dcp task escalate --bound --id <TASK_ID> --reason "Export format is unspecified" --question "Which format should the exporter write?" --option "CSV::apply_guidance_and_requeue" --option "JSON::apply_guidance_and_requeue"
dcp task decision --id <TASK_ID> --decision-id <DECISION_ID> --answer '{"question_id":"<QUESTION_ID>","option_id":"<OPTION_ID>"}'
dcp task ack --id <TASK_ID> --rev <REV>
```

If an external dependency is not ready, park or block the task so its claim and any explicit leases are released cleanly:

```sh
dcp task block --bound --id <TASK_ID> --reason "Waiting for upstream schema migration"
```

## Check a candidate before review

At claim time, map each hard acceptance criterion to an observable result.
Reference declared paths and check names in backticks. Trace the real entry
point, reproduce the failure, and cover recovery in every affected environment.
After committing, compare the candidate to a freshly fetched target revision.

```sh
dcp project explain --task <TASK_ID> --base <BASE_SHA> --commit HEAD --json
```

This command uses the local committed trees, including both names of a
rename. It requests a read-only selection from Core. It does not stage code,
acknowledge edits, record a lesson exposure or run commands. Check the
`unmapped_paths`, `missing_mappings`, `interface_drift` and `checks_from_cards`
fields. A new caller can make an old failure newly reachable. Confirm the
affected interface with its owner and rerun the shared test. If the target
diverged, integrate it before previewing again. The output includes a separate
precheck command for use once the candidate is available on the server.
Selection and earlier passing checks cannot prove coverage of this candidate.


For projects that enforce Python wiring at merge, inspect
`land_checklist.wiring` after pushing the candidate. Its `base` and `head`
name the selected revisions. A failed check lists the new modules without
production references or the calls with forbidden empty arguments. If Core
cannot read the objects, the result is `unavailable`. The worker checks the
projected merge tree before launching verification. A `wiring_check_failed`
receipt identifies the affected paths under `wiring_guard`. Check the real
caller in that tree before submitting a correction. The final merge still
runs its own checks.

### Respond to a preview or delivery result

The candidate checklist includes `path_advisory` when Core supports it.
`outside_declared_scope` remains available for diagnostics. Ordinary adaptive
changes need no manual lock adjustment. Check any new tests, card references
or interface warnings. If a declaration is required, confirm the plan with
the task owner. Protected files still require project authorization. When
the server lacks path details, check the current project guide. Only Land
checks the authoritative Git changes and active reservations.

| Result | Next action |
| --- | --- |
| Path wait or client timeout | Track the same operation with `dcp status --project <PROJECT_ID> --operation <OP_ID>`. Do not submit a duplicate. |
| Target branch advanced | Wait for the server recheck. If the receipt requests a rebase, update the branch in the original worktree. |
| Merge conflict | The current author reconciles both changes, tests the result and submits a new commit. |
| Reproducible review finding | Check the current claim and frozen checklist. Reproduce the issue, repair it and rerun the affected checks before resubmitting. |
| Infrastructure failure | Diagnose the failing service first. Retry within budget after recovery. Stop identical retries without new evidence and leave a resume point. |
| Uncertain result | Confirm the external effect before reconciling the original receipt. Do not replay the write. |
| Incompatible requirements or missing authority | Request a decision with evidence and options. Keep existing arbitration and mandatory human signoff intact. |

A repeated error alone does not require an operator decision. Other ready tasks can proceed independently.
