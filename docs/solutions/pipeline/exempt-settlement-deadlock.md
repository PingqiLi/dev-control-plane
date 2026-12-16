---
id: dcp-exempt-settlement-deadlock
status: active
title: "防止免审交付在待验收与批量评审过滤之间陷入死锁"
plain_summary: "符合免审条件的纯非代码改动在所有门禁通过后应直接按免审策略完成，避免滞留在待验收队列中无人处理。如果此类任务因其他原因已进入待验收状态，自动挑单应继续跳过它，但运维显式指定并强制评审时必须允许其正常进入批次完成结算。"
mechanism: Land could leave policy-exempt work in awaiting_acceptance while batch review filtered out that same task, even when an operator explicitly requested it.
check: Land a qualifying non-code change and verify policy_exempt completion when all gates pass. For an exempt task still awaiting review, verify an explicit forced batch includes its ID while automatic selection skips it.
applies_to_paths:
  - src/dcp/server/worker.py
  - src/dcp/server/routers/
  - src/dcp/cli/
verified_at: "2026-12-08"
expires_at: "2027-01-07"
evidence_tasks: ["PIPE-161", "PIPE-162"]
owner: "dcp-core"
guard_test: tests/test_lifecycle_review_parity_consistency.py
code_anchors:
  - src/dcp/server/worker.py:_execute_operation
  - src/dcp/server/routers/acceptance.py:resolve_landed_review_profile
  - src/dcp/cli/acceptance.py:_run_single_acceptance_batch
---
## Context

An unrelated base advance could leave an exempt delivery awaiting a review that skipped exempt tasks. Manual acceptance also leaves work in that state intentionally. PIPE-162 taught Patrol to exclude those manual waits from stall alerts.

## Invariant & Verification

Recheck the exemption against the actual landed paths and live completion requirements. A qualifying delivery records `accepted_via=policy_exempt`. A rename into code requires review, and manual acceptance or signoff still blocks direct completion. For an exempt task left awaiting review, exercise the explicit `--tasks <id> --force` path.

`pytest -q tests/test_lifecycle_review_parity_consistency.py -k 'exempt or exemption or rename'`
