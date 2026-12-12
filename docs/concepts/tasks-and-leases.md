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

## Hand off work when you discover a hard prerequisite

If a newly discovered task blocks all remaining work, save your changes in a
commit reachable by the next worker. From the current claim, read the live
contract and use the acknowledged revision. For example, a worker on B at
revision 3 can add C as a prerequisite and relinquish B in one operation.

```sh
dcp task context --id B
dcp task update --id B --wait-for C --claim-token "$TOKEN" --expected-spec-rev 3 --resume-step test --reason "C supplies the missing schema"
```

Repeat `--wait-for` to add several prerequisites. Existing dependencies remain
intact. The handoff releases the claim and reserved paths, keeping the worklog
and failure budget. Use `--resume-step implement|test|verify|land` and optionally
`--resume-commit <SHA>` to identify a checkpoint. `--message-id` links a live
message associated with this claim. `--notify-on-ready` explicitly registers
the current session as a return address. Keep secrets out of the audit reason.

The task returns to the ready queue when every prerequisite is done. This can
happen immediately. A cancelled prerequisite, an acknowledgement or a timeout
cannot satisfy the dependency. A replay with an old token returns a conflict.
Read the current task to confirm the outcome before retrying. On a new claim,
inspect `dependency_resume` in the author context, check the current upstream
contracts and verify the actual state before resuming.

For partial coordination, use peer messages or split out independently
deliverable work. For post-merge runtime evidence, use `dcp task evidence-wait --id B --reason "Waiting for runtime checks" --commit <SHA>`.
