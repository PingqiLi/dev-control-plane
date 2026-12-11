# Tasks, dependencies and leases

A task contains an outcome, acceptance criteria, dependencies and repository-relative owned paths. A task enters the ready queue once its dependencies are satisfied. Claim checks the current graph and active reservations transactionally, so two workers can safely select the same next task and only one acquires its claim.

```text
pending ── prerequisites complete ──► ready ── claim ──► claimed
                                       ▲                   │
                                       │                verifying
                                       │                   ├──► done
                                       │                   └──► awaiting_acceptance ──► done
                                       ├── unblock ── blocked
                                       └── requeue after decision ── escalated
Cancellation ends eligible work in cancelled.
```

Overlapping exclusive paths conflict, including parent and child paths. Projects can configure shared paths under `tasks.shared_non_exclusive_paths`. Compatible shared claims can coexist, while an exclusive reservation still conflicts. Protected paths remain exclusive. `delivery_scope` records the permitted scope and `reserved_paths` shows what the owner currently holds. A holder can surrender a reservation early so another task can proceed.

`owner_gen` identifies an ownership generation. The claim token fences updates by stale owners. Changes to the contract bump `spec_rev`. Read the updated task context and acknowledge that revision before delivery. On ambiguity, escalate with the current claim. An operator chooses an option against the active decision ID, then the board resumes, requeues or settles according to the decision. [Commands and receipts](../guides/worker-workflow.md)
