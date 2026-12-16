---
id: dcp-ac-signoff-hash
status: active
title: "评审快照与人工签收必须对全部两类验收条件计算一致摘要"
plain_summary: "评审冻结验收合同时包含了常规与探索性两类验收条件，人工签收校验时也必须把两类条件一并纳入摘要计算。否则只要任务带有探索性验收条件，即便内容完全未改动也会被误判为条件变更而退回待验收，陷入反复重审循环。"
mechanism: Review hashed both acceptance lists, but approve_accept hashed only acceptance. Unchanged exploratory criteria therefore looked stale at signoff.
check: Use acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance) at both snapshot and signoff. Verify approval succeeds unchanged and returns 409 after editing either list.
applies_to_paths:
  - src/dcp/server/routers/
verified_at: "2026-12-08"
expires_at: "2027-01-07"
evidence_tasks: ["CORE-164"]
owner: "dcp-core"
guard_test: tests/test_lifecycle_tasks_router_consistency.py
code_anchors:
  - src/dcp/server/routers/acceptance.py:AcceptanceRouterMixin._review_inputs
  - src/dcp/server/routers/tasks.py:TasksRouterMixin._settle_task_decision
---
## Context

Review froze an acceptance hash that included exploratory criteria. When an operator approved the same task, the narrower live hash sent it back to review. Repeating review reproduced the mismatch.

## Invariant & Verification

With both lists populated, approve the reviewed task and expect `done`. Repeat with an edit to either list after review and expect `awaiting_acceptance` with the pending signoff cleared.

`pytest -q tests/test_lifecycle_tasks_router_consistency.py::test_signoff_checks_both_kinds_of_acceptance`
