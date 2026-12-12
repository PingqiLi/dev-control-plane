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

1. Read the note with `dcp msg read --id <MESSAGE_ID>`. The current status in
   `message.metadata` is `recheck`, `contract_changed`, `stale` or `expired`.
   Recheck the task in the queue even after a timeout.
2. Check the live task with `dcp task show --id <TASK_ID>`. If another worker
   holds a needed path, coordinate a release before claiming. Acknowledging a
   message, receiving a reply or releasing a path cannot complete a dependency.
3. Claim the task in a fresh worktree and read `dcp task context --id <TASK_ID>`.
   Compare the checkpoint with current upstream contracts and evidence. If
   `changed_contract_ids` lists an upstream task, check its new acceptance
   criteria, interface declarations and version. Rerun the affected interface
   tests. An older checkpoint without a digest needs the same recheck. The checkpoint does not
   carry forward any approval, lease or verification result.
