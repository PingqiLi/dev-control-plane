---
id: dcp-preserve-claim-invariants
status: active
title: "升级挂起任务保留认领权时保持路径锁与租约过期一致"
plain_summary: "任务升级等待人工裁决期间如果保留了原认领权，检查活跃认领时不能只看常规进行中状态。修改任务路径计划不得误删已有显式占用，租约超时回收时也必须保留未决裁决并同步清空负责人、认领令牌和路径占用。"
mechanism: State-only lease checks overlooked preserved claims on escalated tasks. A path edit could drop a live reservation, while expiry could leave a stale owner and token.
check: Preserve a claim across escalation and edit the plan. Check that explicit leases stay unchanged and plan-based reservations follow the edit. Expire the unfenced claim and verify the decision stays open while ownership and reservations clear.
applies_to_paths:
  - src/dcp/core/tasks/
verified_at: "2026-12-08"
expires_at: "2027-01-07"
evidence_tasks: ["CORE-160"]
owner: "dcp-core"
guard_test: tests/test_lifecycle_core_escalate_consistency.py
code_anchors:
  - src/dcp/core/tasks/fsm.py:is_claim_holding_task
  - src/dcp/core/tasks/board.py:TaskBoard.update_task
  - src/dcp/core/tasks/leases.py:TaskLeasesMixin.expire_task_leases
---
## Context

`claim_task` records the owner, token and applicable reservations in one transaction. Escalation can preserve that claim while a decision is pending, so a check limited to the ordinary lease-holding states missed it.

## Invariant & Verification

For an escalated task, require the snapshot's `preserve_claim` flag to be true and both owner and token to be present. Check the reservation source recorded at claim time. On a parallel claim, a plan edit leaves explicit leases and earlier releases intact. On a claim that reserves the plan, a conflicting edit must roll back with the original leases intact. Expiry releases unfenced reservations and preserves the decision ID. On `complete_task` or requeue for rework, release the paths and clear the claim fields in the same transaction.

`pytest -q tests/test_lifecycle_core_escalate_consistency.py tests/test_parallel_claim_paths.py`
