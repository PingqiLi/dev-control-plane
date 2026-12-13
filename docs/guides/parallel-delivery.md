# Verify parallel delivery

Run this rehearsal in a development checkout with Python 3.12+ and Git with
`merge-tree --write-tree`. It creates an isolated Git remote and worktrees, a
temporary SQLite database and a loopback HTTP server. It uses the repository's
CLI, worker, Git checks and merge code. There is no dependency on a registered
production project, editor plug-in, hosted review service or model.

```sh
PYTHONPATH=src python3 scripts/parallel_delivery_smoke.py
PYTHONPATH=src python3 scripts/parallel_delivery_smoke.py --parallel-plans
PYTHONPATH=src python3 -m pytest -q tests/test_parallel_plans_e2e.py
PYTHONPATH=src python3 -m pytest -q tests/test_parallel_delivery_e2e.py tests/test_parallel_land_lifecycle.py tests/test_parallel_merge_preview.py
PYTHONPATH=src python3 -m pytest -q tests/test_compound_domain_e2e.py tests/test_compound_path_changes.py tests/test_path_observation.py tests/test_lean_path_context.py
PYTHONPATH=src python3 -m pytest -q tests/test_adaptive_delivery_identity.py tests/test_uncertain_path_hold.py tests/test_unbound_delivery.py tests/test_path_wait_cycles.py
```

## Plans and explicit leases

The `--parallel-plans` run enables `tasks.parallel_paths` in an adaptive
project with no shared-path exceptions. Both authors name the same existing
file in their plans. They claim separate tasks in their own worktrees and submit against
the same base. The second delivery checks the combined tree on the updated
branch and keeps both edits. No path lease or author message is needed for
the clean merge. The same-line and new-file collisions also start with
identical plans and exercise recovery by the second author.

In a separate case the disposable project's policy permits an explicit
reservation for a particular file. An author reserves it outside its plan.
Another author can claim a task that names that file. Its delivery waits
without starting CI, then resumes once after restart and release. The
fixture releases the explicit reservation through the reopened server.
The author command counter covers CLI calls from the disposable worktrees. The
original run without the flag covers projects that still reserve planned
paths at claim time, including a circular wait.

## What the rehearsal proves

The report is emitted only after the checks complete. Compare the operation
receipts and the final Git contents. Timing is diagnostic and varies by machine.

| Scenario | Expected outcome |
| --- | --- |
| Two authors edit a registry on the same line | The second submission stops before CI and targets the original author. A fixture plays that author's resolution and resubmits under the same claim. Both formats survive. |
| Unplanned additions | Ten modules, one standalone test and one existing caller land together. The original empty plan is unchanged. No path management command or task revision acknowledgement is needed. |
| Circular wait | Two authors hold different files and both change non-overlapping lines in both files. No CI runs while blocked. Reopening the state store and starting a fresh worker completes both operations once. |
| Same new filename | Conflicting additions are preserved in their own worktrees until the second author integrates both changes. |
| Stricter configuration | An unplanned write stops in strict mode. The task survives and can be re-evaluated after policy is restored in the isolated project. |
| Incompatible changes in different files | Each individual version passes. The combined result fails its check and the target remains on the last good version. |

The fixture resolution is deliberately deterministic. The service never
chooses one side of a business conflict on the author's behalf. The tests
also cover interrupted delivery, cancellation, duplicate notifications,
false credentials, post-verification revisions and uncertain remote writes.

## Compare a project's knowledge cards

Freeze one repository revision, mapping digest and card tree. Match the saved
plans of a fixed cohort with the preview API. Where complete history exists,
reconstruct the initial plan and hard acceptance references independently.
Compare these with the verified submitted paths and then the actual published
changes. Count direct checks separately from optional recommendations.
Investigate both new and missing matches. Report unavailable evidence and
the number of comparable pairs. Do not substitute final files for initial
facts or record a preview as an author exposure.

Monitor the count of messages per conflict and checks consumed while waiting.
Use an active claim in a disposable project to exercise author presentation,
and confirm the first exposure timestamp survives refresh. Keep fixture data
and any live credentials out of the source tree.

## Rollout checks

1. Rehearse with a legacy project and with opt-in automatic coordination.
   Confirm `dcp guide` agrees with the running service's capabilities.
2. Verify existing plugins, pre-land and post-land review, the independently
   packaged UI, and old and new clients. Inspect a waiting task on small and
   large screens. Release its path, watch the retry, and confirm the published
   revision and files appear without altering the editable plan.
3. Keep the previous service version and a verified backup. Follow the normal
   release procedure only in an authorized deployment window. A code merge
   alone does not activate a project's policy.
4. Stop an affected rollout on an unauthorized write, missing review, stale
   candidate, lost change or duplicate settlement. Restore the previous
   project policy and reconcile unresolved operations before any retry.
   Preserve accepted Git changes and pending records throughout rollback.

See [path evidence](path-coordination.md), [worker coordination](coordination.md)
and [project settings](../reference/configuration.md).
