"""Tests for infra vs code rework isolation and symmetry checklist task context injection (CORE-24)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.executors.acceptance_reviewer import evaluate_batch_trigger
from dcp.server.app import ControlPlaneApp


def _setup_app(tmp_path: Path) -> ControlPlaneApp:
    db = StateDB(tmp_path / "core24.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    return app


def test_mark_awaiting_acceptance_resets_rework_priority_and_clears_stale_backoff(tmp_path: Path) -> None:
    """Reproduces gh-2278: fresh commit entering awaiting_acceptance MUST reset rework_priority & clear backoff."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="T-2278", title="Stateful pipeline fix", priority=30), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-2278",
        {
            "rework_priority": True,
            "review_reject_count": 2,
            "acceptance_infra_backoff": {
                "retry_count": 3,
                "backoff_sec": 1800,
                "next_review_after": t0 + 1800.0,
                "review_fingerprint": "old-fp",
            },
            "requeued_for_immediate_rereview": True,
        },
        now=t0 + 10.0,
    )

    rec = app.tasks.mark_awaiting_acceptance(
        "demo",
        "T-2278",
        summary={"commit_sha": "a" * 40},
        now=t0 + 20.0,
    )
    assert rec.state == "awaiting_acceptance"
    assert rec.context["rework_priority"] is False
    assert "acceptance_infra_backoff" not in rec.context
    assert "requeued_for_immediate_rereview" not in rec.context
    assert rec.context["review_reject_count"] == 2  # historical reject count preserved

    # Also verify settle_pending_merged_task -> awaiting_acceptance resets rework_priority & stale backoff
    app.tasks.add_task("demo", TaskSpec(task_id="T-settle", title="Pending settlement", priority=30), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-settle",
        {
            "rework_priority": True,
            "acceptance_infra_backoff": {"retry_count": 1, "next_review_after": t0 + 300.0},
        },
        now=t0 + 25.0,
    )
    app.tasks.record_merged_pending_settlement(
        "demo",
        "T-settle",
        {"operation_id": "op-1", "target_state": "awaiting_acceptance", "summary": {"commit_sha": "b" * 40}},
        now=t0 + 30.0,
    )
    res = app.tasks.settle_pending_merged_task("demo", "T-settle", operation_id="op-1", now=t0 + 35.0)
    settled = res["task"]
    assert settled.state == "awaiting_acceptance"
    assert settled.context["rework_priority"] is False
    assert "acceptance_infra_backoff" not in settled.context


def test_requeue_infra_retryable_awaiting_task_stays_in_awaiting_and_clears_backoff(tmp_path: Path) -> None:
    """Requeueing a 0-findings infra_retryable awaiting_acceptance task keeps it in awaiting_acceptance for re-review."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="T-normal", title="Normal P1 task", priority=20), now=t0)
    app.tasks.add_task("demo", TaskSpec(task_id="T-infra", title="Infra 0-findings task", priority=50), now=t0)

    app.tasks.mark_awaiting_acceptance("demo", "T-infra", summary={"commit_sha": "c" * 40}, now=t0 + 10.0)
    # Simulate reviewer infra failure with backoff + stale review_feedback from an earlier round
    app.tasks.update_task_context(
        "demo",
        "T-infra",
        {
            "rework_priority": True,  # even if stale True was present
            "review_feedback": {
                "verdict": "reject",
                "findings": [{"severity": "major", "location": "src/old.py:1", "detail": "old round 1 bug"}],
            },
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": True,
                "findings": [],
                "commit_sha": "c" * 40,
                "summaries": ["[claude] 429 quota exhausted"],
            },
            "acceptance_infra_backoff": {
                "retry_count": 2,
                "backoff_sec": 900,
                "next_review_after": t0 + 5000.0,
            },
        },
        now=t0 + 20.0,
    )

    # Confirm backoff currently blocks batch trigger
    trig_before = evaluate_batch_trigger([app.tasks.get("demo", "T-infra").to_dict()], batch_size=1, now=t0 + 30.0)
    assert trig_before["task_ids"] == []
    assert trig_before["backoff_task_ids"] == ["T-infra"]

    # Calling requeue_task MUST NOT dump T-infra into ready #1; it clears backoff and stays awaiting_acceptance
    requeued = app.tasks.requeue_task("demo", "T-infra", now=t0 + 40.0)
    assert requeued.state == "awaiting_acceptance"
    assert requeued.context["rework_priority"] is False
    assert "acceptance_infra_backoff" not in requeued.context
    assert requeued.context.get("requeued_for_immediate_rereview") is True
    assert any("awaiting_acceptance" in n["note"] for n in requeued.context.get("human_notes", []))

    # T-infra is NOT in ready queue; T-normal remains #1
    nxt = app.tasks.next_ready_tasks("demo", limit=5)
    assert [t.task_id for t in nxt] == ["T-normal"]

    # And T-infra is immediately eligible for acceptance re-review!
    trig_after = evaluate_batch_trigger([requeued.to_dict()], batch_size=1, now=t0 + 45.0)
    assert trig_after["task_ids"] == ["T-infra"]
    assert trig_after["backoff_task_ids"] == []
    assert trig_after["should_trigger"] is True

    # Explicit force_code_rework=True CAN move it to ready, but MUST STILL keep rework_priority=False!
    forced_resp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-infra/requeue",
        raw_body=json.dumps({"note": "manual code rework requested", "force_code_rework": True}).encode(),
    )
    assert forced_resp.status == 200
    forced = app.tasks.get("demo", "T-infra")
    assert forced.state == "ready"
    assert forced.context["rework_priority"] is False
    assert "requeued_for_immediate_rereview" not in forced.context
    # Since rework_priority is False and priority=50 > 20, T-normal still ranks ahead of T-infra!
    nxt_after_force = app.tasks.next_ready_tasks("demo", limit=5)
    assert [t.task_id for t in nxt_after_force] == ["T-normal", "T-infra"]


def test_requeue_needs_human_zero_findings_no_questions_stays_in_awaiting_and_becomes_eligible(tmp_path: Path) -> None:
    """A 0-findings needs_human review without decision_questions or feedback findings stays in awaiting_acceptance."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="T-nh0", title="Empty needs_human", priority=40), now=t0)
    app.tasks.mark_awaiting_acceptance("demo", "T-nh0", summary={"commit_sha": "d" * 40}, now=t0 + 10.0)
    app.tasks.update_task_context(
        "demo",
        "T-nh0",
        {
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": False,
                "findings": [],
                "commit_sha": "d" * 40,
                "summaries": ["Reviewer session crashed"],
            },
            "review_feedback": {"verdict": "needs_human", "findings": []},
        },
        now=t0 + 20.0,
    )

    rec = app.tasks.requeue_task("demo", "T-nh0", now=t0 + 30.0)
    assert rec.state == "awaiting_acceptance"
    assert rec.context["rework_priority"] is False
    assert rec.context["requeued_for_immediate_rereview"] is True
    assert rec.context.get("last_acceptance_review") is None

    trig = evaluate_batch_trigger([rec.to_dict()], batch_size=1, now=t0 + 35.0)
    assert trig["task_ids"] == ["T-nh0"]
    assert trig["unclassified_task_ids"] == []


def test_submit_decision_blocks_rework_priority_for_zero_findings_and_supports_rerun_acceptance(tmp_path: Path) -> None:
    """submit_decision never grants rework_priority=True to 0-findings/infra reviews and supports rerun_acceptance."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0

    # 1. Task with infra_retryable=True & findings=[] escalated -> decision requeue MUST NOT set rework_priority=True
    app.tasks.add_task("demo", TaskSpec(task_id="T-dec-infra", title="Infra escalated", priority=50), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-dec-infra",
        {
            "completion_summary": {"commit_sha": "1" * 40},
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": True,
                "findings": [],
                "commit_sha": "1" * 40,
            },
            "acceptance_infra_backoff": {"retry_count": 2, "next_review_after": t0 + 9999.0},
        },
        now=t0 + 5.0,
    )
    app.tasks.escalate_task("demo", "T-dec-infra", reason="infra failure", now=t0 + 10.0)
    resp1 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-dec-infra/decision",
        raw_body=json.dumps({"action": "requeue", "custom_note": "try again"}).encode(),
    )
    assert resp1.status == 200
    t1 = app.tasks.get("demo", "T-dec-infra")
    assert t1.state == "ready"
    assert t1.context["rework_priority"] is False

    # 2. Task with 0 findings (verdict=reject, findings=[]) -> direct submit_decision also forces rework_priority=False
    app.tasks.add_task("demo", TaskSpec(task_id="T-dec-empty", title="Empty reject", priority=50), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-dec-empty",
        {
            "last_acceptance_review": {
                "verdict": "reject",
                "infra_retryable": False,
                "findings": [],
            }
        },
        now=t0 + 5.0,
    )
    app.tasks.escalate_task("demo", "T-dec-empty", reason="empty findings", now=t0 + 10.0)
    t2 = app.tasks.submit_decision("demo", "T-dec-empty", custom_note="requeue", rework_priority=True, now=t0 + 15.0)
    assert t2.state == "ready"
    assert t2.context["rework_priority"] is False

    # 3. Real code-defect reject (non-empty findings) -> submit_decision DOES grant rework_priority=True
    app.tasks.add_task("demo", TaskSpec(task_id="T-dec-real", title="Real defect reject", priority=50), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-dec-real",
        {
            "last_acceptance_review": {
                "verdict": "reject",
                "infra_retryable": False,
                "findings": [
                    {
                        "severity": "blocker",
                        "location": "src/a.py:42",
                        "detail": "Missing rollback handler",
                    }
                ],
            }
        },
        now=t0 + 5.0,
    )
    app.tasks.escalate_task(
        "demo", "T-dec-real", reason="2 consecutive rejects",
        escalation_kind="rework_arbitration", now=t0 + 10.0,
    )
    resp3 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-dec-real/decision",
        raw_body=json.dumps({"action": "requeue", "custom_note": "fix blocker"}).encode(),
    )
    assert resp3.status == 200
    t3 = app.tasks.get("demo", "T-dec-real")
    assert t3.state == "ready"
    assert t3.context["rework_priority"] is True

    # 4. action="rerun_acceptance" clears backoff, sets rework_priority=False, returns to awaiting_acceptance immediately
    app.tasks.add_task("demo", TaskSpec(task_id="T-rerun", title="Rerun acceptance", priority=50), now=t0)
    app.tasks.mark_awaiting_acceptance("demo", "T-rerun", summary={"commit_sha": "2" * 40}, now=t0 + 5.0)
    app.tasks.update_task_context(
        "demo",
        "T-rerun",
        {
            "rework_priority": True,
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": False,
                "findings": [],
                "commit_sha": "2" * 40,
            },
            "acceptance_infra_backoff": {"retry_count": 3, "next_review_after": t0 + 9999.0},
        },
        now=t0 + 10.0,
    )
    app.tasks.escalate_task("demo", "T-rerun", reason="cli parse error", now=t0 + 12.0)
    resp4 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-rerun/decision",
        raw_body=json.dumps({"action": "rerun_acceptance", "custom_note": "quota restored"}).encode(),
    )
    assert resp4.status == 200
    t4 = app.tasks.get("demo", "T-rerun")
    assert t4.state == "awaiting_acceptance"
    assert t4.context["rework_priority"] is False
    assert "acceptance_infra_backoff" not in t4.context
    assert t4.context.get("requeued_for_immediate_rereview") is True
    assert t4.context.get("last_acceptance_review") is None

    trig4 = evaluate_batch_trigger([t4.to_dict()], batch_size=1, now=t0 + 20.0)
    assert trig4["task_ids"] == ["T-rerun"]
    assert trig4["backoff_task_ids"] == []
    assert trig4["unclassified_task_ids"] == []


@pytest.mark.parametrize("in_rework", [False, True])
def test_requeue_then_keep_current_plan_preserves_rework_priority(tmp_path: Path, in_rework: bool) -> None:
    app = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-stalled", title="Stalled task"))
    if in_rework:
        app.tasks.update_task_context(
            "demo", "T-stalled",
            {
                "rework_priority": True,
                "review_feedback": {"verdict": "reject", "findings": [{"detail": "Missing rollback"}]},
            },
        )

    for action in ("requeue", "keep_current_plan"):
        escalated = app.tasks.escalate_task(
            "demo", "T-stalled", reason="No recent progress"
        )
        assert escalated.context["pre_escalation_snapshot"]["rework_priority"] is in_rework
        resp = app.dispatch(
            "POST", "/v1/projects/demo/tasks/T-stalled/decision",
            raw_body=json.dumps({"action": action, "decision_id": escalated.context["decision_id"]}).encode(),
        )
        assert resp.status == 200
        task = app.tasks.get("demo", "T-stalled")
        assert task.state == "ready"
        assert task.context["rework_priority"] is in_rework


@pytest.mark.parametrize(("source_kind", "old_findings"), [("api", False), ("session", True), ("ui", True)])
def test_non_review_decision_default_requeue_keeps_normal_priority(
    tmp_path: Path, source_kind: str, old_findings: bool,
) -> None:
    app = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-plan", title="Confirm plan"))
    if old_findings:
        app.tasks.update_task_context(
            "demo", "T-plan", {"last_acceptance_review": {"verdict": "reject", "findings": [{"detail": "Old defect"}]}},
        )
    esc = app.tasks.escalate_task(
        "demo", "T-plan", reason="Confirm schedule", escalation_meta={"source_kind": source_kind},
    )
    task = app.tasks.submit_decision("demo", "T-plan", expected_decision_id=esc.context["decision_id"])
    assert task.state == "ready"
    assert task.context["rework_priority"] is False


@pytest.mark.parametrize(("context", "expected"), [
    ({}, False),
    ({"review_feedback": {"findings": []}}, False),
    ({"review_feedback": {"findings": [{"detail": "Missing rollback"}]}}, True),
    ({"locked_rework_findings": [{"detail": "Missing rollback"}]}, True),
    ({"rework_arbitration_meta": {"reject_count": 2}}, True),
])
def test_legacy_decision_without_source_requeues_based_on_review_evidence(tmp_path, context, expected):
    app = _setup_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-legacy", title="Legacy escalation"))
    app.tasks.escalate_task("demo", "T-legacy", reason="Operator decision required")
    app.tasks.update_task_context("demo", "T-legacy", {"escalation_meta": None, **context})
    task = app.tasks.submit_decision("demo", "T-legacy")
    assert task.context["rework_priority"] is expected


def test_next_ready_tasks_defensive_guard_blocks_legacy_infra_rework_priority(tmp_path: Path) -> None:
    """Legacy DB rows with rework_priority=True + infra_retryable=True + findings=[] MUST NOT jump ahead."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0
    app.tasks.add_task("demo", TaskSpec(task_id="T-high", title="Important P0 task", priority=10), now=t0)
    app.tasks.add_task("demo", TaskSpec(task_id="T-legacy-infra", title="Legacy infra row", priority=80), now=t0 + 1.0)
    app.tasks.add_task("demo", TaskSpec(task_id="T-real-rework", title="Genuine rework task", priority=90), now=t0 + 2.0)

    # Simulate legacy DB row directly via update_task_context
    app.tasks.update_task_context(
        "demo",
        "T-legacy-infra",
        {
            "rework_priority": True,
            "last_acceptance_review": {
                "verdict": "needs_human",
                "infra_retryable": True,
                "findings": [],
            },
        },
        now=t0 + 5.0,
    )
    app.tasks.update_task_context(
        "demo",
        "T-real-rework",
        {
            "rework_priority": True,
            "last_acceptance_review": {
                "verdict": "reject",
                "infra_retryable": False,
                "findings": [{"severity": "blocker", "location": "src/core.py:10", "detail": "Real bug"}],
            },
        },
        now=t0 + 5.0,
    )

    ordered = app.tasks.next_ready_tasks("demo", limit=5)
    assert [t.task_id for t in ordered] == ["T-real-rework", "T-high", "T-legacy-infra"]

    # Context packet also reflects effective rework_priority=False for legacy infra row
    ctx_legacy = app.tasks.build_task_context("demo", "T-legacy-infra")
    assert ctx_legacy["rework_priority"] is False
    ctx_real = app.tasks.build_task_context("demo", "T-real-rework")
    assert ctx_real["rework_priority"] is True


def test_build_task_context_rework_guidance_rounds_0_1_2_and_compact_budget(tmp_path: Path) -> None:
    """Verify build_task_context injects symmetry checklist on reject>=1, deep refactor on reject>=2, and stays compact."""
    app = _setup_app(tmp_path)
    t0 = 1_750_000_000.0
    expected_prompt = (
        "禁止只针对字面报错做局部 if 补丁；动手前必须先列出同一状态机/边界的对称情形真值表"
        "（如调入 vs 调出、单缺 vs 全缺、有/无配置源、前序拒绝 vs 后续独立校验），"
        "一次性成套实现并补齐对称回归测试收口。"
    )

    # Round 0: clean task (review_reject_count == 0)
    app.tasks.add_task("demo", TaskSpec(task_id="T-r0", title="Fresh round 0 task"), now=t0)
    ctx0 = app.tasks.build_task_context("demo", "T-r0")
    assert "rework_guidance" not in ctx0
    assert ctx0["requires_deep_refactor"] is False

    # Round 1: review_reject_count == 1
    app.tasks.add_task("demo", TaskSpec(task_id="T-r1", title="First rework task"), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-r1",
        {
            "review_reject_count": 1,
            "rework_priority": True,
            "locked_rework_findings": [
                {
                    "severity": "blocker",
                    "file": "src/dcp/core/tasks/leases.py",
                    "line": 160,
                    "title": "Stale priority leak",
                    "summary": "Rework flag persists across fresh commits",
                    "evidence": "ctx['rework_priority'] never reset",
                }
            ],
            "human_notes": [
                {"at": t0 + 1, "note": "常规状态备注"},
                {"at": t0 + 2, "note": "独立验收打回(#1): [claude] (blocker) src/a.py:42: Missing outflow symmetry"},
            ],
            "last_acceptance_review": {
                "verdict": "reject",
                "infra_retryable": False,
                "summaries": ["[claude] Missing outflow symmetry check"],
                "findings": [
                    {
                        "severity": "blocker",
                        "location": "src/a.py:42",
                        "detail": "Inflow path handled but outflow path misses validation",
                        "evidence_quote": "if direction == 'in': validate()",
                    },
                    {
                        "severity": "major",
                        "file": "src/b.py",
                        "line": "88-95",
                        "title": "Empty config fallback",
                        "summary": "Missing source config raises KeyError",
                        "evidence": "cfg['source']",
                    },
                ],
            },
        },
        now=t0 + 10.0,
    )
    ctx1 = app.tasks.build_task_context("demo", "T-r1")
    assert ctx1["requires_deep_refactor"] is False
    rg1 = ctx1["rework_guidance"]
    assert rg1["review_reject_count"] == 1
    assert rg1["symmetry_checklist_required"] is True
    assert rg1["symmetry_prompt"] == expected_prompt
    assert rg1["requires_deep_refactor"] is False
    assert rg1["recommended_reasoning_tier"] == "standard"
    assert len(rg1["locked_rework_findings"]) == 1
    assert rg1["locked_rework_findings"][0]["file"] == "src/dcp/core/tasks/leases.py"
    assert rg1["locked_rework_findings"][0]["line"] == 160
    assert len(rg1["latest_findings"]) == 2
    f0, f1 = rg1["latest_findings"]
    assert f0["severity"] == "blocker"
    assert f0["file"] == "src/a.py"
    assert f0["line"] == 42
    assert "Inflow path" in f0["summary"]
    assert f0["evidence"] == "if direction == 'in': validate()"
    assert f1["severity"] == "major"
    assert f1["file"] == "src/b.py"
    assert f1["line"] == "88-95"
    assert f1["title"] == "Empty config fallback"
    assert f1["evidence"] == "cfg['source']"
    assert len(rg1["previous_reject_summaries"]) >= 1

    # Round 1 derived from last_acceptance_review.verdict == "reject" even when review_reject_count is absent
    app.tasks.add_task("demo", TaskSpec(task_id="T-r1-derived", title="Derived reject"), now=t0)
    app.tasks.update_task_context(
        "demo",
        "T-r1-derived",
        {
            "last_acceptance_review": {
                "verdict": "reject",
                "findings": [{"severity": "major", "location": "src/x.py:7", "detail": "Edge case broken"}],
                "summaries": ["[codex] Edge case broken"],
            }
        },
        now=t0 + 10.0,
    )
    ctx_derived = app.tasks.build_task_context("demo", "T-r1-derived")
    assert ctx_derived["requires_deep_refactor"] is False
    assert ctx_derived["rework_guidance"]["review_reject_count"] == 1
    assert ctx_derived["rework_guidance"]["symmetry_checklist_required"] is True

    # Round 2+: requires_deep_refactor=True, recommended_reasoning_tier="high", and strict compaction bounds
    app.tasks.add_task("demo", TaskSpec(task_id="T-r2", title="Second+ rework task with huge payload"), now=t0)
    huge_findings = [
        {
            "severity": "blocker",
            "location": f"src/mod_{i}.py:{100 + i}",
            "detail": f"Finding #{i}: " + ("X" * 1500),
            "evidence_quote": "E" * 1000,
        }
        for i in range(25)
    ]
    huge_locked = [f"Locked finding #{i}: " + ("L" * 800) for i in range(18)]
    huge_notes = [
        {"at": t0 + i, "note": f"独立验收打回(#{i}): " + ("S" * 900)}
        for i in range(1, 10)
    ]
    app.tasks.update_task_context(
        "demo",
        "T-r2",
        {
            "review_reject_count": 2,
            "rework_priority": True,
            "locked_rework_findings": huge_locked,
            "human_notes": huge_notes,
            "last_acceptance_review": {
                "verdict": "reject",
                "infra_retryable": False,
                "summaries": [f"Summary {i}: " + ("M" * 600) for i in range(6)],
                "findings": huge_findings,
            },
        },
        now=t0 + 20.0,
    )
    ctx2 = app.tasks.build_task_context("demo", "T-r2")
    assert ctx2["requires_deep_refactor"] is True
    rg2 = ctx2["rework_guidance"]
    assert rg2["review_reject_count"] == 2
    assert rg2["requires_deep_refactor"] is True
    assert rg2["recommended_reasoning_tier"] == "high"
    assert rg2["symmetry_checklist_required"] is True
    assert rg2["symmetry_prompt"] == expected_prompt
    assert len(rg2["latest_findings"]) == 10
    assert len(rg2["locked_rework_findings"]) == 10
    assert len(rg2["previous_reject_summaries"]) == 4
    # Verify total serialized rework_guidance remains strictly bounded despite huge input (~50 KiB raw)
    rg2_serialized = json.dumps(rg2, ensure_ascii=False)
    assert len(rg2_serialized) < 10_000
