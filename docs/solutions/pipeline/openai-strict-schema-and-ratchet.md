---
id: dcp-openai-strict-schema-and-ratchet
status: active
title: "保持外部模型结构化输出模式严格合规并由本地兜底校验"
plain_summary: "发送给外部代码代理的结构化输出约束必须保证每层对象都将全部属性列为必填、禁止未声明字段，并为可空文本显式声明空值联合类型。前瞻正则与数组条数上限等不被模型接口支持的规则应交由本地校验器兜底执行，避免蒸馏尚未开始就被拒收。"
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
