"""Tests for PIPE-23: Re-review Scope Lock prompt injection, high-round anti-divergence verdict merger, and CLI passthrough."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.acceptance import run_acceptance_review_batch
from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.executors.acceptance_reviewer import (
    BATCH_VERDICT_SCHEMA,
    ReviewerProfile,
    run_per_task_reviewers_parallel,
    _has_blocking_reject,
    finding_fingerprint,
    build_batch_acceptance_prompt,
    extract_task_rereview_meta,
    merge_batch_verdicts,
)
from dcp.server import ControlPlaneApp


def _make_reviewer_run(
    *,
    profile_id: str,
    model: str,
    task_id: str,
    verdict: str,
    summary: str = "summary",
    findings: list[dict[str, Any]] | None = None,
    questions: list[dict[str, Any]] | None = None,
    proposals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "profile": {"id": profile_id, "cli": "agy", "model": model, "effort": "high"},
        "elapsed_s": 4.2,
        "payload": {
            "results": [
                {
                    "task_id": task_id,
                    "verdict": verdict,
                    "summary": summary,
                    "findings": findings or [],
                    "questions": questions or [],
                }
            ],
            "out_of_scope_proposals": proposals or [],
        },
    }


def _finding(
    *,
    severity: str = "major",
    confidence: float = 0.9,
    location: str = "src/service.py:42",
    evidence_quote: str = "return None",
    detail: str = "Synthetic edge case under rare synthetic combo",
    scope: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "severity": severity,
        "confidence": confidence,
        "location": location,
        "evidence_quote": evidence_quote,
        "detail": detail,
    }
    if scope is not None:
        item["scope"] = scope
    return item


# ---------------------------------------------------------------------------
# 1. Schema & metadata extraction
# ---------------------------------------------------------------------------


def test_batch_verdict_schema_supports_strict_scope_enum_and_parser_stays_backward_compatible() -> None:
    finding_schema = BATCH_VERDICT_SCHEMA["properties"]["results"]["items"]["properties"]["findings"]["items"]
    assert "scope" in finding_schema["properties"]
    assert finding_schema["properties"]["scope"]["enum"] == [
        "core_ac",
        "previous_finding",
        "direct_regression",
        "edge_case",
        "data_integrity",
    ]
    # Strict schema compliance: every property in additionalProperties=False object is listed in required
    assert set(finding_schema["required"]) == set(finding_schema["properties"].keys())

    # Existing Python parser continues accepting findings WITHOUT `scope`
    runs = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-legacy",
            verdict="reject",
            findings=[_finding(severity="blocker", detail="Legacy finding without scope")],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-legacy",
            verdict="pass",
        ),
    ]
    merged = merge_batch_verdicts(runs, task_ids=["T-legacy"])
    res = merged["results"]["T-legacy"]
    assert res["verdict"] == "reject"
    assert res["blocker_count"] == 1
    assert res["major_count"] == 0
    assert "scope" not in res["findings"][0]


def test_extract_task_rereview_meta_fallbacks_after_infra_error() -> None:
    # When last_acceptance_review was overwritten by an infra retry with empty findings,
    # previous_findings still falls back cleanly to review_feedback.findings.
    pkt = {
        "task_id": "T-1",
        "context": {
            "review_reject_count": 2,
            "last_acceptance_review": {"verdict": "needs_human", "infra_retryable": True, "findings": []},
            "review_feedback": {
                "verdict": "reject",
                "findings": [
                    {"severity": "major", "location": "src/auth.py:18", "detail": "Token expiry not checked"},
                ],
            },
            "locked_rework_findings": [
                "Verify src/auth.py:18 checks token expiry",
                {"severity": "blocker", "location": "src/auth.py:30", "detail": "Refresh token rotation missing"},
            ],
        },
    }
    meta = extract_task_rereview_meta(pkt)
    assert meta["review_reject_count"] == 2
    assert len(meta["previous_findings"]) == 1
    assert meta["previous_findings"][0]["path"] == "src/auth.py"
    assert len(meta["locked_rework_findings"]) == 2
    assert meta["locked_rework_findings"][0]["detail"] == "Verify src/auth.py:18 checks token expiry"
    assert meta["locked_rework_findings"][1]["severity"] == "blocker"
    assert meta["locked_rework_findings"][1]["path"] == "src/auth.py"


# ---------------------------------------------------------------------------
# 2. Prompt injection across review_reject_count = 0 / 1 / 2+ & locked_rework_findings
# ---------------------------------------------------------------------------


def test_prompt_round_0_has_no_rereview_scope_lock_noise() -> None:
    pkt = {
        "task_id": "T-0",
        "title": "Initial feature delivery",
        "acceptance": ["Endpoint returns 200"],
        "owned_paths": ["src/api.py"],
        "context": {"review_reject_count": 0},
    }
    prompt = build_batch_acceptance_prompt("demo", [pkt])
    assert "Re-review Scope Lock Protocol" not in prompt
    assert "LOCKED CHECKLIST" not in prompt
    assert "STRICT SCOPE LOCK" not in prompt


def test_prompt_round_1_injects_previous_findings_and_anti_creep_rules() -> None:
    prior_findings = [
        {
            "severity": "major",
            "location": f"src/mod_{i}.py:{10 + i}",
            "detail": f"Prior defect #{i} in request validation",
        }
        for i in range(10)
    ]
    pkt = {
        "task_id": "T-1",
        "title": "Rework round 1",
        "acceptance": ["Reject invalid payload with 400"],
        "owned_paths": ["src/mod_0.py"],
        "context": {
            "review_reject_count": 1,
            "last_acceptance_review": {"verdict": "reject", "findings": prior_findings},
        },
    }
    prompt = build_batch_acceptance_prompt("demo", [pkt])
    assert "Re-review Scope Lock Protocol" in prompt
    assert "第 1 次复审" in prompt
    assert "previous_findings" in prompt
    assert "Prior defect #0" in prompt
    assert "Prior defect #7" in prompt
    # Concisely capped at 8 items
    assert "Prior defect #8" not in prompt
    assert "TRUNCATED: 2 additional prior findings omitted" in prompt
    assert "Anti-Scope-Creep Boundary" in prompt
    assert "out_of_scope_proposals" in prompt
    assert '"core_ac"' in prompt
    assert '"previous_finding"' in prompt
    assert '"direct_regression"' in prompt
    assert '"edge_case"' in prompt
    # Round 1 without locked_rework_findings does not claim STRICT SCOPE LOCK
    assert "STRICT SCOPE LOCK" not in prompt


def test_prompt_round_2_and_locked_checklist_injects_strict_scope_lock() -> None:
    pkt_round2 = {
        "task_id": "T-2",
        "title": "Rework round 2",
        "acceptance": ["Core AC-1 satisfied"],
        "owned_paths": ["src/engine.py"],
        "context": {
            "review_reject_count": 2,
            "last_acceptance_review": {
                "verdict": "reject",
                "findings": [
                    {"severity": "major", "location": "src/engine.py:88", "detail": "Old round-2 finding"},
                ],
            },
        },
    }
    prompt_r2 = build_batch_acceptance_prompt("demo", [pkt_round2])
    assert "Re-review Scope Lock Protocol" in prompt_r2
    assert "第 2 次复审" in prompt_r2
    assert "STRICT SCOPE LOCK" in prompt_r2
    assert "Old round-2 finding" in prompt_r2
    assert "out_of_scope_proposals" in prompt_r2

    # When locked_rework_findings is present, prompt prefers it as LOCKED CHECKLIST even at round 0/1
    pkt_locked = {
        "task_id": "T-locked",
        "title": "Locked checklist rework",
        "acceptance": ["Core AC-1 satisfied"],
        "owned_paths": ["src/engine.py"],
        "context": {
            "review_reject_count": 1,
            "last_acceptance_review": {
                "verdict": "reject",
                "findings": [
                    {"severity": "major", "location": "src/noise.py:9", "detail": "Unselected noisy finding"},
                ],
            },
            "locked_rework_findings": [
                {"severity": "blocker", "location": "src/engine.py:42", "detail": "Fix division by zero"},
                "Add regression test for zero denominator",
            ],
        },
    }
    prompt_locked = build_batch_acceptance_prompt("demo", [pkt_locked])
    assert "Re-review Scope Lock Protocol" in prompt_locked
    assert "**LOCKED CHECKLIST**" in prompt_locked
    assert "STRICT SCOPE LOCK" in prompt_locked
    assert "Fix division by zero" in prompt_locked
    assert "Add regression test for zero denominator" in prompt_locked
    # Locked checklist supersedes raw prior findings to keep reviewer strictly scoped
    assert "Unselected noisy finding" not in prompt_locked

    # Compact sibling context must NOT include scope lock boilerplate
    sibling = {
        "task_id": "T-sib",
        "title": "Sibling",
        "acceptance": ["OK"],
        "context": {"review_reject_count": 3, "locked_rework_findings": ["Locked item"]},
    }
    prompt_with_sib = build_batch_acceptance_prompt(
        "demo",
        [{"task_id": "T-clean", "title": "Clean round 0", "acceptance": ["OK"]}],
        batch_context_packets=[sibling],
    )
    assert "Re-review Scope Lock Protocol" not in prompt_with_sib


# ---------------------------------------------------------------------------
# 3. merge_batch_verdicts high-round anti-divergence & backward compatibility
# ---------------------------------------------------------------------------


def test_merger_round_0_and_round_1_preserve_single_reviewer_major_reject() -> None:
    runs = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-compat",
            verdict="reject",
            findings=[_finding(severity="major", scope="edge_case", location="src/edge.py:12")],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-compat",
            verdict="pass",
        ),
    ]
    for meta in (None, {"T-compat": {"review_reject_count": 0}}, {"T-compat": {"review_reject_count": 1}}):
        merged = merge_batch_verdicts(runs, task_ids=["T-compat"], task_review_meta=meta)
        res = merged["results"]["T-compat"]
        assert res["verdict"] == "reject"
        assert res["scope_lock_active"] is False
        assert res["scope_lock_downgraded_findings"] == []
        assert res["blocker_count"] == 0
        assert res["major_count"] == 1
        assert merged["out_of_scope_proposals"] == []


@pytest.mark.parametrize(
    "task_meta",
    [
        {"review_reject_count": 2},
        {"review_reject_count": 0, "locked_rework_findings": [{"location": "src/core.py:10", "detail": "Fix core"}]},
    ],
)
def test_merger_high_round_downgrades_single_reviewer_non_core_major_to_proposal_and_passes(
    task_meta: dict[str, Any],
) -> None:
    runs = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-loop",
            verdict="reject",
            summary="Found one edge case",
            findings=[
                _finding(
                    severity="major",
                    confidence=0.88,
                    location="src/obscure_combo.py:77",
                    evidence_quote="if a and b and c:",
                    detail="Synthetic 3-way corner combination returns cached fallback",
                    scope="edge_case",
                )
            ],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-loop",
            verdict="pass",
            summary="All prior findings closed and core AC verified",
        ),
    ]
    merged = merge_batch_verdicts(runs, task_ids=["T-loop"], task_review_meta={"T-loop": task_meta})
    res = merged["results"]["T-loop"]

    assert res["verdict"] == "pass"
    assert res["scope_lock_active"] is True
    assert res["blocker_count"] == 0
    assert res["major_count"] == 0
    assert res["findings"] == []
    assert len(res["scope_lock_downgraded_findings"]) == 1
    assert res["scope_lock_downgraded_findings"][0]["location"] == "src/obscure_combo.py:77"
    assert any("高轮次范围锁定降级" in s for s in res["summaries"])

    # Zero signal lost: downgraded finding is preserved cleanly in out_of_scope_proposals as P2
    assert len(merged["out_of_scope_proposals"]) == 1
    prop = merged["out_of_scope_proposals"][0]
    assert prop["severity"] == "P2"
    assert prop["file"] == "src/obscure_combo.py"
    assert prop["location"] == "src/obscure_combo.py:77"
    assert "if a and b and c:" in prop["evidence_quote"]
    assert "Synthetic 3-way corner combination" in prop["detail"]
    assert "T-loop" in prop["title"]


def test_merger_high_round_downgrades_untagged_single_reviewer_major_not_matching_locked() -> None:
    runs = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-untagged",
            verdict="reject",
            findings=[
                _finding(
                    severity="major",
                    location="src/unrelated.py:15",
                    detail="Minor edge handling on unrelated helper",
                    scope=None,
                )
            ],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-untagged",
            verdict="pass",
        ),
    ]
    merged = merge_batch_verdicts(
        runs,
        task_ids=["T-untagged"],
        task_review_meta={"T-untagged": {"review_reject_count": 3}},
    )
    res = merged["results"]["T-untagged"]
    assert res["verdict"] == "pass"
    assert len(res["scope_lock_downgraded_findings"]) == 1
    assert len(merged["out_of_scope_proposals"]) == 1


@pytest.mark.parametrize(("changes", "blocks", "expected_verdict"), [
    ({"finding_id": "locked-1", "detail": "Same defect, moved during repair"}, True, "reject"),
    ({"detail": "  Race ON   release ", "location": "./src/service.py:90"}, True, "reject"),
    ({"finding_id": "different", "detail": "Race on release"}, False, "pass"),
    ({"scope": "previous_finding"}, False, "pass"),
    ({"scope": "core_ac"}, False, "pass"),
    ({"scope": "direct_regression"}, False, "pass"),
    ({"scope": "direct_regression", "regression_cause": "The new early return skips release()."}, True, "reject"),
    ({"scope": "direct_regression", "regression_cause": "The changed return skips release().",
      "evidence_quote": ""}, False, "pass"),
    ({"scope": "core_ac", "severity": "blocker"}, True, "reject"),
    ({"scope": "data_integrity", "severity": "blocker"}, True, "reject"),
    ({"scope": "data_integrity", "severity": "blocker", "evidence_quote": ""}, False, "needs_human"),
])
def test_first_rejection_lock_applies_same_veto_in_escalating_and_merger(changes, blocks, expected_verdict):
    pkt = {"task_id": "T", "review_reject_count": 1, "locked_rework_findings": [
        {"finding_id": "locked-1", "location": "src/service.py:8", "detail": "Race on release"},
        {"detail": "src/service.py is mentioned only in the description"},
    ]}
    finding = {**_finding(), **changes}
    run = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject", findings=[finding])
    assert _has_blocking_reject(run["payload"]["results"], pkt, 0.75) is blocks
    merged = merge_batch_verdicts([run], task_ids=["T"], task_review_meta={"T": pkt})
    assert merged["results"]["T"]["verdict"] == expected_verdict
    assert (merged["results"]["T"]["verdict"] == "reject") is blocks
    assert len(merged["out_of_scope_proposals"]) == (1 if expected_verdict == "pass" else 0)
    prompt = build_batch_acceptance_prompt("demo", [pkt])
    assert all(word in prompt for word in ("STRICT SCOPE LOCK", "exact finding_id", "regression_cause", "data_integrity"))


@pytest.mark.parametrize("confidence", [None, True, "not measured", float("nan"), float("inf"), 2, -1, 0.749])
def test_missing_or_invalid_confidence_cannot_veto(confidence):
    finding = _finding()
    if confidence is None:
        finding.pop("confidence")
    else:
        finding["confidence"] = confidence
    run = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject", findings=[finding])
    assert not _has_blocking_reject(run["payload"]["results"], {}, 0.75)
    assert merge_batch_verdicts([run], task_ids=["T"])["results"]["T"]["verdict"] == "needs_human"


def test_two_reviewers_same_file_requires_same_locked_defect():
    locked = {"location": "src/db.py:10", "detail": "Overwrite stale row"}
    def run(reviewer, detail):
        return _make_reviewer_run(profile_id=reviewer, model="m", task_id="T", verdict="reject",
                                  findings=[_finding(location="./src/db.py:12", detail=detail)])
    meta = {"T": {"locked_rework_findings": [locked]}}
    a = run("a", "Reader timeout")
    b = run("b", "Writer timeout")
    result = merge_batch_verdicts([a, b], task_ids=["T"], task_review_meta=meta)
    assert result["results"]["T"]["verdict"] == "pass"
    assert len(result["out_of_scope_proposals"]) == 2
    matched = merge_batch_verdicts([run("a", locked["detail"]), run("b", locked["detail"])],
                                   task_ids=["T"], task_review_meta=meta)["results"]["T"]
    assert matched["verdict"] == "reject"
    assert matched["blocking_finding_ids"] == [finding_fingerprint(locked)]


@pytest.mark.parametrize("in_context", [True, False])
def test_rereview_prompt_binds_only_delta_and_current_rebuttals(in_context):
    head, base = "a" * 40, "b" * 40
    pkt = {"task_id": "T", "commit_sha": head, "locked_rework_findings": [
        {"finding_id": "F-1", "detail": "lost update", "location": "db.py:5"}],
        "context": {"review_feedback": {"commit_sha": base}, "last_acceptance_review": {"infra_retryable": True}},
        "rereview_delta_diff": "DELTA HUNK" + "x" * 7000, "bounded_diff": "FULL HUNK"}
    (pkt["context"] if in_context else pkt)["rework_rebuttals"] = [
        {"finding_id": "F-1", "commit_sha": head, "evidence": "CURRENT PROOF"},
        {"finding_id": "F-1", "commit_sha": base, "evidence": "STALE PROOF"},
        {"finding_id": "other", "commit_sha": head, "evidence": "UNRELATED PROOF"},
    ]
    prompt = build_batch_acceptance_prompt("demo", [pkt])
    assert prompt.index("DELTA HUNK") < prompt.index("lost update") < prompt.index("CURRENT PROOF")
    assert "FULL HUNK" not in prompt
    assert "STALE PROOF" not in prompt and "UNRELATED PROOF" not in prompt
    assert "[TRUNCATED]" in prompt and f"git diff {base}..{head} -- <path>" in prompt
    assert "closed / reproducible / insufficient_evidence" in prompt


def test_merger_high_round_mixed_findings_and_arbitration_edge_cases() -> None:
    # 1. Mixed findings (1 core_ac blocker + 1 edge_case major): rejects on core_ac, downgrades edge_case to P2
    runs_mixed = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-mix",
            verdict="reject",
            findings=[
                _finding(severity="blocker", location="src/core.py:5", detail="AC-1 missing", scope="core_ac"),
                _finding(severity="major", location="src/edge.py:99", detail="Rare edge combo", scope="edge_case"),
            ],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-mix",
            verdict="pass",
        ),
    ]
    m_mix = merge_batch_verdicts(
        runs_mixed,
        task_ids=["T-mix"],
        task_review_meta={"T-mix": {"review_reject_count": 2}},
    )
    res_mix = m_mix["results"]["T-mix"]
    assert res_mix["verdict"] == "reject"
    assert res_mix["blocker_count"] == 1
    assert res_mix["major_count"] == 0
    assert len(res_mix["findings"]) == 1
    assert len(res_mix["scope_lock_downgraded_findings"]) == 1
    assert len(m_mix["out_of_scope_proposals"]) == 1

    # 2. Single-reviewer uncorroborated non-core blocker while other passes -> P2 report
    runs_single_blocker = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-sb",
            verdict="reject",
            findings=[_finding(severity="blocker", location="src/other.py:9", detail="Uncorroborated claim")],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-sb",
            verdict="pass",
        ),
    ]
    m_sb = merge_batch_verdicts(
        runs_single_blocker,
        task_ids=["T-sb"],
        task_review_meta={"T-sb": {"review_reject_count": 3}},
    )
    assert m_sb["results"]["T-sb"]["verdict"] == "pass"
    assert m_sb["results"]["T-sb"]["blocker_count"] == 0

    # 3. Single valid reviewer (degraded mode) with core_ac blocker -> still rejects
    runs_degraded_core = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-deg",
            verdict="reject",
            findings=[_finding(severity="blocker", location="src/core.py:8", detail="Core AC failed", scope="core_ac")],
        ),
        {"ok": False, "profile": {"id": "gemini_neon_high"}, "error": "quota exhausted", "payload": None},
    ]
    m_deg = merge_batch_verdicts(
        runs_degraded_core,
        task_ids=["T-deg"],
        task_review_meta={"T-deg": {"review_reject_count": 2}},
    )
    assert m_deg["results"]["T-deg"]["verdict"] == "reject"

    # 4. Both reviewers emit only edge_case major -> P2 report
    runs_both_edge = [
        _make_reviewer_run(
            profile_id="claude_opus_high",
            model="claude-opus-5-5-high",
            task_id="T-be",
            verdict="reject",
            findings=[_finding(severity="major", location="src/e1.py:1", detail="Edge 1", scope="edge_case")],
        ),
        _make_reviewer_run(
            profile_id="gemini_neon_high",
            model="gemini-4-neon-high",
            task_id="T-be",
            verdict="reject",
            findings=[_finding(severity="major", location="src/e2.py:2", detail="Edge 2", scope="edge_case")],
        ),
    ]
    m_be = merge_batch_verdicts(
        runs_both_edge,
        task_ids=["T-be"],
        task_review_meta={"T-be": {"review_reject_count": 2}},
    )
    assert m_be["results"]["T-be"]["verdict"] == "pass"
    assert len(m_be["out_of_scope_proposals"]) == 2


# ---------------------------------------------------------------------------
# 4. CLI passthrough (`run_acceptance_review_batch`)
# ---------------------------------------------------------------------------


def test_cli_review_batch_passes_rereview_meta_to_prompt_and_merger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="local",
            repository_id="demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"review": {"post_land": {"batch_size": 1, "max_wait_hours": 6.0}}},
        )
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-rerev",
            title="High-round rework task",
            acceptance=("Core AC-1 must pass",),
            description="Ensure core AC works cleanly.",
            owned_paths=("src/core.py",),
        ),
    )
    app.tasks.mark_awaiting_acceptance("demo", "T-rerev", summary={"commit_sha": "a" * 40})
    app.tasks.update_task_context(
        "demo",
        "T-rerev",
        {
            "review_reject_count": 2,
            "locked_rework_findings": [
                {"severity": "blocker", "location": "src/core.py:12", "detail": "Close null deref"},
            ],
            "review_feedback": {
                "verdict": "reject",
                "findings": [
                    {"severity": "major", "location": "src/core.py:12", "detail": "Null deref"},
                ],
            },
        },
    )

    client = _LocalAppClient(app)
    captured_packets: list[dict[str, Any]] = []
    captured_prompts: list[str] = []

    def fake_run_reviewers(profiles, *, project_id, task_packets, workdir, **kwargs):
        captured_packets.extend(task_packets)
        captured_prompts.append(build_batch_acceptance_prompt(project_id, task_packets))
        return [
            _make_reviewer_run(
                profile_id="claude_opus_high",
                model="claude-opus-5-5-high",
                task_id="T-rerev",
                verdict="reject",
                findings=[
                    _finding(
                        severity="major",
                        location="src/edge_case.py:90",
                        detail="Synthetic corner combo outside core AC",
                        scope="edge_case",
                    )
                ],
            ),
            _make_reviewer_run(
                profile_id="gemini_neon_high",
                model="gemini-4-neon-high",
                task_id="T-rerev",
                verdict="pass",
                summary="Locked checklist item closed",
            ),
        ]

    monkeypatch.setattr("dcp.cli.acceptance.run_per_task_reviewers_parallel", fake_run_reviewers)

    args = argparse.Namespace(
        force=True,
        tasks="T-rerev",
        max_tasks=None,
        workdir=tmp_path,
        skip_commit_check=True,
        reviewers="claude_opus_high,gemini_neon_high",
        dry_run=True,
        no_auto_award=False,
    )
    out: list[Any] = []
    rc = run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=out.append)
    assert rc == 0
    assert len(captured_packets) == 1
    pkt = captured_packets[0]
    assert pkt["review_reject_count"] == 2
    assert len(pkt["locked_rework_findings"]) == 1
    assert len(pkt["previous_findings"]) == 1

    # Prompt built from CLI-assembled packet includes Re-review Scope Lock & LOCKED CHECKLIST
    assert "**LOCKED CHECKLIST**" in captured_prompts[0]
    assert "Close null deref" in captured_prompts[0]
    assert "第 2 次复审" in captured_prompts[0]

    # CLI merged verdict applies high-round scope lock -> downgrades edge_case major and passes!
    payload = out[-1]
    assert payload["task_review_meta"]["T-rerev"]["review_reject_count"] == 2
    res = payload["merged"]["results"]["T-rerev"]
    assert res["verdict"] == "pass"
    assert res["scope_lock_active"] is True
    assert len(res["scope_lock_downgraded_findings"]) == 1
    assert len(payload["merged"]["out_of_scope_proposals"]) == 1


@pytest.mark.parametrize(("status", "verdict", "retry"), [
    ("closed", "pass", False), ("insufficient_evidence", "needs_human", True), ("reproducible", "reject", False),
])
def test_veto_and_settlement_respect_structured_disposition(status, verdict, retry):
    f = {**_finding(detail="old failure"), "finding_id": "old-id"}
    pkt = {"task_id": "T", "locked_rework_version": 1, "locked_rework_findings": [f]}
    run = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject", findings=[f])
    result = run["payload"]["results"][0]
    result["locked_finding_statuses"] = [{"finding_id": "old-id", "status": status, "evidence": "checked at head"}]
    assert _has_blocking_reject([result], pkt, 0.75) == (verdict == "reject")
    merged = merge_batch_verdicts([run], task_ids=["T"], task_review_meta={"T": pkt})["results"]["T"]
    assert merged["verdict"] == verdict
    assert merged["infra_retryable"] is retry
    assert merged["locked_finding_statuses"][0]["status"] == status


def test_runner_uses_rejected_commit_for_delta_after_infra_failure(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    history = []
    for i, filename in enumerate(("base", "in-first-repair", "in-latest-repair"), 1):
        history.append(f"commit refs/heads/main\ncommitter Test <test@example.org> {i} +0000\n"
                       f"data 1\n{i}\nM 100644 inline {filename}\ndata 2\nx\n\n")
    subprocess.run(["git", "-C", str(tmp_path), "fast-import", "--quiet"], text=True, input="".join(history), check=True)
    head, base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "main", "main~2"],
                                         text=True).splitlines()
    prompts = []
    def review(profile, *, prompt, workdir):
        prompts.append(prompt)
        return _make_reviewer_run(profile_id=profile.profile_id, model="m", task_id="T", verdict="pass")
    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", review)
    run_per_task_reviewers_parallel(
        [ReviewerProfile("r", "agy", "m", "high")], project_id="demo", workdir=tmp_path, precompute_diff_max_chars=6000,
        task_packets=[{"task_id": "T", "commit_sha": head, "review_reject_count": 1, "context": {
            "last_acceptance_review": {"commit_sha": head, "infra_retryable": True},
            "review_feedback": {"commit_sha": base, "verdict": "reject"},
        }}],
    )
    prompt = prompts[0]
    assert "diff --git a/in-first-repair" in prompt and "diff --git a/in-latest-repair" in prompt
    assert prompt.index("Re-review delta diff") < prompt.index("Commit diff stat")
    assert f"git diff {base}..{head} -- <path>" in prompt


def test_scope_lock_preserves_eligible_finding_on_needs_human_and_prompt_states_threshold():
    frozen = {**_finding(detail="Unverified external data gap"), "finding_id": "F-frozen-1", "confidence": 0.85}
    pkt = {"task_id": "T-nh", "locked_rework_version": 1, "locked_rework_findings": [frozen]}
    run_nh = _make_reviewer_run(
        profile_id="claude_opus_high",
        model="claude-opus-5-5-high",
        task_id="T-nh",
        verdict="needs_human",
        findings=[frozen],
    )
    res_nh = run_nh["payload"]["results"][0]
    res_nh["locked_finding_statuses"] = [
        {"finding_id": "F-frozen-1", "status": "reproducible", "evidence": "Gap still unverified in receipt"}
    ]
    res_nh["questions"] = [
        {
            "id": "gap-policy",
            "question": "Accept the gap or block for paid vendor data?",
            "multi_select": False,
            "options": [
                {"label": "Accept gap", "detail": "Keep excluded", "recommended": True},
                {"label": "Block", "detail": "Wait for vendor", "recommended": False},
            ],
        }
    ]
    run_pass = _make_reviewer_run(
        profile_id="gemini_neon_high",
        model="gemini-4-neon-high",
        task_id="T-nh",
        verdict="pass",
        findings=[],
    )
    run_pass["payload"]["results"][0]["locked_finding_statuses"] = [
        {"finding_id": "F-frozen-1", "status": "closed", "evidence": "Audit note added"}
    ]

    merged = merge_batch_verdicts([run_nh, run_pass], task_ids=["T-nh"], task_review_meta={"T-nh": pkt})
    res = merged["results"]["T-nh"]
    assert res["verdict"] == "needs_human"
    assert len(res["findings"]) == 1 and res["findings"][0]["finding_id"] == "F-frozen-1"
    assert res["scope_lock_downgraded_findings"] == []
    assert merged["out_of_scope_proposals"] == []
    assert len(res["questions"]) == 1

    prompt = build_batch_acceptance_prompt("demo", [pkt], min_reject_confidence=0.8)
    assert ">= 0.80" in prompt


def test_goalpost_moving_and_deep_lock_guardrails() -> None:
    frozen = {
        "finding_id": "F-frozen-a",
        "severity": "major",
        "location": "src/bridge.py:59",
        "detail": "Chunked read timeout exceeded",
    }
    meta = {
        "T-gp": {
            "review_reject_count": 2,
            "lock_rework_rounds": 1,
            "locked_rework_version": 2,
            "locked_rework_findings": [frozen],
        }
    }
    # 1. Cross-file goalpost moving reusing frozen finding_id + stale core_ac blocker in deep lock -> both downgraded!
    run = _make_reviewer_run(
        profile_id="codex_astra_high",
        model="gpt-6.2-astra",
        task_id="T-gp",
        verdict="reject",
        findings=[
            {
                **_finding(
                    severity="major",
                    location="src/other_module.py:115",
                    detail="Reused old ID on a completely different file",
                    scope="previous_finding",
                ),
                "finding_id": "F-frozen-a",
            },
            _finding(
                severity="blocker",
                location="src/legacy.py:937",
                detail="Newly invented core_ac scenario on untouched legacy code",
                scope="core_ac",
            ),
        ],
    )
    run["payload"]["results"][0]["locked_finding_statuses"] = [
        {"finding_id": "F-frozen-a", "status": "closed", "evidence": "Chunked read test verified"}
    ]
    merged = merge_batch_verdicts([run], task_ids=["T-gp"], task_review_meta=meta)
    res = merged["results"]["T-gp"]
    assert res["verdict"] == "pass"
    assert len(res["scope_lock_downgraded_findings"]) == 2
    assert len(merged["out_of_scope_proposals"]) == 2

    # 2. A true data_integrity blocker STILL vetoes even under deep lock!
    run_di = _make_reviewer_run(
        profile_id="codex_astra_high",
        model="gpt-6.2-astra",
        task_id="T-gp",
        verdict="reject",
        findings=[
            _finding(
                severity="blocker",
                location="src/store.py:88",
                detail="Corrupts committed ledger rows on retry",
                scope="data_integrity",
            )
        ],
    )
    run_di["payload"]["results"][0]["locked_finding_statuses"] = [
        {"finding_id": "F-frozen-a", "status": "closed", "evidence": "Chunked read test verified"}
    ]
    merged_di = merge_batch_verdicts([run_di], task_ids=["T-gp"], task_review_meta=meta)
    assert merged_di["results"]["T-gp"]["verdict"] == "reject"

    # 3. Prompt explicitly warns against goalpost moving and states deep lock rules.
    prompt = build_batch_acceptance_prompt(
        "demo",
        [{"task_id": "T-gp", "title": "Deep lock", "acceptance": ["AC1"], "context": meta["T-gp"]}],
    )
    assert "NO GOALPOST MOVING" in prompt
    assert "DEEP LOCKED CHECKLIST" in prompt


def test_extract_task_rereview_meta_prefers_fresher_review_feedback() -> None:
    pkt = {
        "task_id": "T-fresh",
        "context": {
            "review_reject_count": 4,
            "lock_rework_rounds": 1,
            "last_acceptance_review": {
                "at": 100.0,
                "verdict": "reject",
                "commit_sha": "1" * 40,
                "findings": [{"severity": "blocker", "location": "src/old.py:1", "detail": "Stale round 2 finding"}],
            },
            "review_feedback": {
                "at": 200.0,
                "verdict": "reject",
                "commit_sha": "2" * 40,
                "findings": [{"severity": "major", "location": "src/new.py:9", "detail": "Fresh round 4 finding"}],
            },
        },
    }
    meta = extract_task_rereview_meta(pkt)
    assert meta["lock_rework_rounds"] == 1
    assert len(meta["previous_findings"]) == 1
    assert meta["previous_findings"][0]["path"] == "src/new.py"
    assert "Fresh round 4 finding" in meta["previous_findings"][0]["detail"]


def test_pre_land_candidate_review_computes_rereview_delta_diff(tmp_path: Path, monkeypatch) -> None:
    from dcp.executors.acceptance_reviewer import run_pre_land_candidate_review

    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@e.org"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "commit.gpgsign", "false"], check=True)

    (tmp_path / "app.py").write_text("base = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()

    (tmp_path / "app.py").write_text("base = 1\nround1 = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "round1"], check=True)
    prev_sha = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()

    (tmp_path / "app.py").write_text("base = 1\nround1 = 2\nround2_fix = 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "round2"], check=True)
    head = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    tree_oid = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD^{tree}"], text=True).strip()

    prompts: list[str] = []

    def fake_review(profile, *, prompt, workdir):
        prompts.append(prompt)
        run = _make_reviewer_run(profile_id=profile.profile_id, model=profile.model, task_id="T-pre", verdict="pass")
        run["profile"] = profile.to_dict()
        run["prompt_sha256"] = "a" * 16
        run["payload"]["results"][0]["locked_finding_statuses"] = []
        return run

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_review)
    pkt = {
        "project_id": "demo",
        "task_id": "T-pre",
        "title": "Pre-land rework delta test",
        "acceptance": ["Fix bug"],
        "context": {
            "review_reject_count": 1,
            "review_feedback": {"verdict": "reject", "commit_sha": prev_sha, "findings": []},
        },
    }
    review = run_pre_land_candidate_review(
        task_packet=pkt,
        base_sha=base,
        head_sha=head,
        candidate_tree_oid=tree_oid,
        workdir=tmp_path,
        project_config={"review": {"post_land": {"default_reviewers": ["claude_opus_high"], "auto_route_by_author": False}}},
    )
    assert review["verdict"] == "pass"
    assert prompts and "Re-review delta diff" in prompts[0]
    assert "+round2_fix = 3" in prompts[0]
    assert f"git diff {prev_sha}..{head} -- <path>" in prompts[0]



@pytest.mark.parametrize("round_fields", [{"review_reject_count": 1}, {"review_reject_count": 2}, {"lock_rework_rounds": 1}])
def test_structured_delta_veto_requires_causal_anchor_in_all_rounds(round_fields):
    packet = {
        "task_id": "T", **round_fields, "prior_review_sha": "b" * 40, "locked_rework_version": 1,
        "locked_rework_findings": [{"finding_id": "F", "location": "api.py:8", "detail": "Null input"}],
    }
    failure = {
        **_finding(scope="direct_regression", location="store.py:12", detail="New handler writes unvalidated input"),
        "finding_id": "", "regression_cause": "api.py:8 now dispatches requests to the formerly unused writer",
    }
    for changes, expected in [
        ({}, True), ({"evidence_quote": ""}, False), ({"location": ""}, False),
        ({"regression_cause": "unrelated existing bug"}, False), ({"finding_id": "F"}, False),
        ({"finding_id": "F", "location": "api.py:8"}, False),
    ]:
        report = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject",
                                    findings=[{**failure, **changes}])
        item = report["payload"]["results"][0]
        item["locked_finding_statuses"] = [{"finding_id": "F", "status": "closed", "evidence": "validated at entry"}]
        assert _has_blocking_reject([item], packet, .75) == expected
        merged = merge_batch_verdicts([report], task_ids=["T"], task_review_meta={"T": packet},
                                      scope_lock_single_reviewer_downgrade=True)
        assert merged["results"]["T"]["verdict"] == ("reject" if expected else "pass")


@pytest.mark.parametrize("rejects", [0, 1, 2])
def test_artifact_minors_never_accumulate_or_create_proposals(rejects):
    packet = {"task_id": "T", "context": {"review_profile": "artifact_integrity"}, "review_reject_count": rejects}
    if rejects:
        packet["locked_rework_findings"] = [{"finding_id": "F", "detail": "Missing evidence"}]
    findings = [_finding(severity="minor", detail=f"Optional formatting row {n}") for n in range(10)]
    run = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject", findings=findings)
    run["payload"]["results"][0]["locked_finding_statuses"] = [
        {"finding_id": "F", "status": "closed", "evidence": "evidence attached"},
    ] if rejects else []
    merged = merge_batch_verdicts([run], task_ids=["T"], task_review_meta={"T": packet})
    assert merged["results"]["T"]["verdict"] == "pass"
    assert len(merged["results"]["T"]["findings"]) == len(findings)
    assert merged["out_of_scope_proposals"] == []


def test_core_conclusion_exception_and_closed_ids_across_rounds():
    f = {**_finding(severity="blocker", scope="core_ac"), "finding_id": "", "regression_cause": ""}
    report = _make_reviewer_run(profile_id="r", model="m", task_id="T", verdict="reject", findings=[f])
    item = report["payload"]["results"][0]
    item["locked_finding_statuses"] = [{"finding_id": "open", "status": "closed", "evidence": "checked total"}]
    packet = {"task_id": "T", "locked_rework_findings": [{"finding_id": "open", "detail": "Missing total"}],
              "review_profile": "artifact_integrity", "review_reject_count": 1, "prior_review_sha": "b" * 40}
    assert not _has_blocking_reject([item], packet, .75)
    packet["lock_rework_rounds"] = 1
    assert _has_blocking_reject([item], packet, .75)
    packet["context"] = {"last_acceptance_review": {"locked_finding_statuses": [
        {"finding_id": "retired", "status": "closed", "evidence": "checked at previous head"}]}}
    f["finding_id"] = "retired"
    assert not _has_blocking_reject([item], packet, .75)
