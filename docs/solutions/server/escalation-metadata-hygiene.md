---
id: dcp-escalation-metadata-hygiene
status: active
mechanism: A second context write after decision settlement could expose stale arbitration metadata and then erase a newer escalation.
check: Settle approve_and_unblock with extra_context_updates in submit_decision. Verify another writer sees the cleared arbitration metadata immediately and its replacement survives the router response.
applies_to_paths:
  - src/dcp/core/tasks/
  - src/dcp/server/routers/
verified_at: "2026-12-08"
expires_at: "2027-01-07"
evidence_tasks: ["CORE-160", "CORE-164"]
owner: "dcp-core"
guard_test: tests/test_lifecycle_tasks_router_consistency.py
code_anchors:
  - src/dcp/core/tasks/leases.py:TaskLeasesMixin.submit_decision
  - src/dcp/server/routers/tasks.py:TasksRouterMixin._settle_task_decision
  - src/dcp/server/routers/tasks.py:TasksRouterMixin._task_label_write
---
## Context

The router committed a human decision before clearing the previous round's rework metadata. A writer between the two commits could read stale findings or lose its newly recorded arbitration metadata.

## Invariant & Verification

Commit the state, decision history and action-specific context changes together. For `approve_and_unblock`, clear arbitration metadata and locked findings. Raw requeue must reject pending arbitration, patrol decisions and signoff unless explicitly bypassed. Check new review-downgrading labels under the write lock so a concurrent rejection triggers the operator check.

`pytest -q tests/test_lifecycle_tasks_router_consistency.py -k 'decision_settles_context or post_reject_label'`
