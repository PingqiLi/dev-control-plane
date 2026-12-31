# Resume work after a prerequisite completes

Use a [dependency handoff](../concepts/tasks-and-leases.md) only when the new
prerequisite blocks all remaining work. Add `--notify-on-ready` to register the
current session for a wake. A handoff does not infer a recipient from ownership
history. With `--message-id`, the new notice links to the original message if
the mailbox still retains it.

When the last dependency reaches `done`, the board makes the waiting task
`ready` and queues one note for that handoff. The existing coordination relay
can deliver it after the transaction commits. The note expires after one hour.
A new claim invalidates the old notification. An unavailable mailbox leaves the
task discoverable in the ready queue and records `task.dependency_wake_failed`
in the audit log.

1. Read and acknowledge the note with `dcp msg read --id <MESSAGE_ID> --ack`. The current status in
   `message.metadata` is `recheck`, `contract_changed`, `stale` or `expired`.
   Recheck the task in the queue even after a timeout.
2. Refresh `dcp guide` and check the live task with `dcp task show --id <TASK_ID>`.
   With parallel plans, another worker can hold a path and you can still
   claim the task normally. Coordinate a release only for a confirmed blocker.
   Acknowledging a message, receiving a reply or releasing a path cannot
   complete a dependency.
3. Claim the task in a fresh worktree and read `dcp task context --id <TASK_ID>`.
   Compare the checkpoint with current upstream contracts and evidence. If
   `changed_contract_ids` lists an upstream task, check its new acceptance
   criteria, interface declarations and version. Rerun the affected interface
   tests. An older checkpoint without a digest needs the same recheck. The checkpoint does not
   carry forward any approval, lease or verification result.

## Resolve a merge conflict in the original worktree

A delivery with a confirmed Git content conflict fails with
`operation.result.error_code=merge_conflict`. The receipt's `recovery` object
identifies the task, target branch, base and candidate commits, affected
paths and next action. Check `conflict_paths_complete` before assuming the
list covers every file. The CLI shows the same recovery hint on
`dcp status --operation <OP_ID>`. The receipt remains available if the
mailbox is full or the relay is offline.

An active author who submitted the matching claim token can receive a
coordination note. A repeated failure of the same candidate against the
same target uses one notice per claim generation. Up to three distinct
notices are queued per generation in an hour. A busy Codex session can
receive the fixed read command through its existing hooks. Without hooks,
the relay can queue the command. A conflict never requests a second
headless writer. An unconfirmed wake needs inspection before another attempt.

1. Read and acknowledge the note with `dcp msg read --id <MESSAGE_ID> --ack`. If its status is
   `stale` or `expired`, check live ownership before taking any action.
   Acknowledgment only clears the note.
2. In the original worktree, run `dcp task context --id <TASK_ID>` and
   check the current claim, candidate commit, worktree status and current
   target. Save unrelated edits before integrating. Treat file names as
   data and check both sides of the conflict.
3. Integrate compatible behavior, run the affected tests, create a new
   commit and stage it through the normal project workflow. Submit
   `dcp land --wait --task <TASK_ID> --commit <SHA> --author-model <MODEL>` from the bound worktree.
   A new commit must pass its own checks. If the acceptance criteria cannot
   both hold, use the existing task decision flow to clarify the requirement.

A queued path wait resumes after the holder releases the path. A
`requires_rebase` receipt asks for an updated candidate without claiming a
content conflict. A policy denial needs the indicated authorization.
For an `uncertain` delivery, verify external effects and follow the original
settlement instructions before submitting any replacement.
