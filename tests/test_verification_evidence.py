"""The compact CLI and UI preserve verification provenance without copying logs."""

import pytest

from dcp.cli.failures_cli import _render_cases_markdown
from dcp.cli.output_views import compact_operation_summary
from dcp.core.errors import ValidationError
from dcp.core.verification_evidence import local_checks
from dcp.server.ui.common import _humanize_op_stage
from dcp.server.ui.delivery import _op_detail
from dcp.server.ui_protocol import _operation


@pytest.mark.parametrize(("result", "expected", "label"), [
    ({"status": "skipped"}, "skipped", "已跳过"),
    ({"skipped": True, "reason": "head_unchanged"}, "skipped", "已跳过"),
    ({"status": "passed", "is_authoritative_ci": False, "mode": "precheck"}, "precheck", "预检通过"),
    ({"status": "passed", "mode": "targeted_rerun"}, "targeted_rerun", "定向复测通过"),
    ({"status": "passed", "reused_from_run_id": "vr-1"}, "reused", "复用通过"),
    ({"status": "passed", "steps": [{"cached": True}, {"cached": False}]}, "partial_reuse", "验证通过"),
    ({"status": "passed"}, "verified", "验证通过"),
    ({}, "unknown", "验证已结束"),
])
def test_verify_success_is_not_necessarily_authoritative(result, expected, label):
    op = {"kind": "verify", "state": "succeeded", "result": result}
    summary = _operation(op)["result"]
    assert summary["verification_kind"] == compact_operation_summary(op)["verification_kind"] == expected
    badge, _ = _humanize_op_stage("verify", "succeeded", verification_kind=summary["verification_kind"])
    assert badge == label


@pytest.mark.parametrize("reported", [True, False])
def test_exception_count_keeps_operator_evidence_out_of_ui(reported):
    checks = [{"command": "local-only", "result": "passed"}] if reported else []
    op = {"kind": "deliver", "state": "succeeded", "result": {
        "ci_mode": "skip_ci_authorized", "skip_ci_attestation": {
            "local_checks": checks, "prior_verify": {"status": "timed_out"},
        },
    }}
    projected = _operation(op)
    assert "local-only" not in str(projected)
    assert compact_operation_summary(op)["local_check_count"] == len(checks)
    assert ("申报本地检查 1 项" if reported else "未附本地检查记录") in _op_detail(projected)


@pytest.mark.parametrize("invalid", [
    "pytest", [None], [{"command": "pytest"}], [{"command": "pytest", "result": ""}],
    [{"command": "pytest", "result": "passed", "commit_sha": "b"*40}],
])
def test_local_check_evidence_must_describe_this_commit(invalid):
    with pytest.raises(ValidationError):
        local_checks(invalid, "a"*40)


def test_case_workflow_status_and_latest_observation_are_both_visible():
    md = _render_cases_markdown("demo", [
        {"case_id": "case", "status": "open", "last_outcome": "passed", "nodeid": "test_x",
         "phase": "call", "occurrence_count": 1, "recurrence_count": 0}
    ])
    assert "`open` | `passed`" in md


def test_compact_receipts_distinguish_previous_wait_from_current_admission():
    verification = {"status": "passed", "run_id": "vr-1", "steps": [
        {"cached": True, "queue_wait_seconds": 905},
        {"name": "unit", "queue_wait_seconds": 21},
    ]}
    op = {"kind": "deliver", "result": {"decision": {"verification": verification}}}
    assert _operation(op)["result"]["max_queue_wait_seconds"] == 21
    verification.update(reused_from_run_id="vr-1", reuse_reason="exact_plan")
    compact = compact_operation_summary(op)
    assert compact["reused_from_run_id"] == "vr-1" and compact["reuse_reason"] == "exact_plan"
    assert "max_queue_wait_seconds" not in compact
