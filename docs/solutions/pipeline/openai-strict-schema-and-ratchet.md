---
id: dcp-openai-strict-schema-and-ratchet
status: active
mechanism: Codex can reject the output schema before distillation starts, even when the local validator accepts the example report.
check: Inspect every nested object in the schema sent to Codex. Put every property in required, set additionalProperties to false, and use ["string", "null"] for nullable text. Enforce regex lookahead and maxItems constraints in the local validator.
applies_to_paths:
  - src/dcp/pipeline/compound/
  - src/dcp/executors/
  - src/dcp/harnesses/
verified_at: "2026-12-09"
evidence_tasks: ["CORE-171"]
owner: "dcp-core"
guard_test: tests/test_compound_core_and_cadence.py
code_anchors:
  - src/dcp/pipeline/compound/cadence.py:_object_schema
  - src/dcp/pipeline/compound/cadence.py:_check_report_field
  - src/dcp/harnesses/headless.py:CodexReviewerHarness.prepare_invocation
---
CORE-171 fixed the schema passed to `codex exec --output-schema`. A nullable field still needs a key in the generated report. Keep lookahead-based `pattern` and `maxItems` out of the wire schema. Exercise path validation and array limits separately with invalid reports.

`pytest -q tests/test_compound_core_and_cadence.py -k 'strict_structured_output or report_schema_types'`
