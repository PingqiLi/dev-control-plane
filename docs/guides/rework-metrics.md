# Rework timing and quality

Run `dcp task progress` in the project and inspect `rework_metrics.flow_7d`. The same projection is available from the project progress API. The `all_time` and `last_7d` counters are task-level summaries. The additional historical reads run only for an explicit progress request.

## Distinguish review and delivery

- `reviewed_tasks` requires an observed review verdict or rejection evidence. `reviewed_first_pass_rate` is a percentage and is null when nothing was reviewed. `completed_without_review` counts completed tasks lacking that evidence. The legacy `first_pass_rate` measures absence of recorded rejections among tasks with commits or rejections.
- `flow_7d.delivery` tracks tasks first submitted during the last seven days. `first_attempt_success_rate` is a fraction over first attempts with a success or failure, including authorized exceptions. `incomplete_tasks` counts excluded histories. `verified`, `authorized_skips` and `unknown_ci_mode` classify successful submissions. `skips_without_local_checks` counts exceptions that have no local check entries.
- The default retention policy keeps successes for 14 days and failures for 30. Compare like time windows. Workflow status and the most recent observed test outcome are separate in `dcp failures list --format markdown`.

## Record when the fix is ready

An author who has a tested fix waiting for an arbitration decision can record the observation using the current decision ID.

```sh
dcp task note --id T-1 --kind repair_ready --text '{"decision_id":"dec-0123456789ab"}'
```

Use a JSON object with one or more of `decision_id`, `round` (positive rejection number), and `commit_sha` (the rejected candidate). All supplied fields must match. Keep the note within 512 characters. The observation uses the server's audit timestamp. A note cannot change review permissions, release a task, authorize a retry or approve a candidate.

The first matching observation within an escalation and its associated decision starts the reported waiting interval. Repeated notes, stale decision IDs and mismatched rounds do not add samples. Without a matching observation the report includes the full escalation interval and increments `missing_ready`. The interval can include development, testing or offline time. The shorter interval is author-reported and still does not measure operator activity.

## Interpret the projection

- A root task and its linked split tasks form a single family. The window includes families completed in the last seven days and submitted work still in flight, using up to 30 days of bounded history. Completion comes from the task completion audit record. Subsequent notes do not move the window.
- The family denominator includes in-flight work. `first_rejected` counts families with at least one observed review rejection. `multiple_rejects` requires two or more. `expanded_after_reject` requires a newly added path after that task's first rejection. `verified_regression` requires a server-verified changed hunk. Repeated arbitration requires distinct decision IDs.
- `causes` records overlapping family counts for review defects, verification failures, infrastructure, handoffs, contract changes and unclassified outcomes. A handoff alone contributes no review rejection. `decision_reasons` counts retained disposition reasons once per task per reason.
- Each interval reports its own valid sample count and linearly interpolated P50 and P90 in seconds. Durations ending at completion use fully observed families. Phase durations count observed review attempts or decisions. Missing endpoints yield no sample and empty distributions return null. Intervals may overlap and cannot be summed as saved time.
- `incomplete_families` flags limited evidence such as pruned records or truncated pages. Interpret the rates as observed data, especially when the sample note indicates fewer than 15 completed families. The response contains only aggregates. Review prose, note bodies, task identifiers and ownership credentials stay out of the projection.

## Record an operator's defect classification

An authenticated project operator with both `tasks:write` and `projects:write` may record a task note with `--kind defect_ref`. This is optional. Ordinary notes and local unauthenticated notes cannot attest an operator classification.

Set `--text` to one JSON object, at most 512 characters, containing the rejected candidate's full `commit_sha`, a `finding_id` from its failed gated delivery receipt's `finding_ids`, and either the author's original `check_ref` or both `guard_test` and `card_version`. Use the task ID that received that rejection. Replace the example IDs and hashes with values from the task.

```sh
dcp task note --id T-1 --kind defect_ref --text '{"commit_sha":"0123456789abcdef0123456789abcdef01234567","finding_id":"F-abcdef0123456789","check_ref":"risk-0123456789abcdef0123"}'
```

The write records a note. Collection separately checks the original task, project, candidate, finding, timestamp and pre-submission exposure. A guard also needs a matching card revision and test path. Unknown history, early observations, incorrect bindings and superseded guard references do not count. Repeated annotations count at most once per family.

Read `roi_summary.prevention.cohorts.injected.manual_same_defect` in `dcp compound status` after collection. This number reports operator attribution separately. It does not increase automatic recurrence counts, resolve unknown automatic evidence, alter the review, or authorize delivery.
