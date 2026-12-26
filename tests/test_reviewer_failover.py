"""Comprehensive tests for PIPE-26: in-batch automatic reviewer infra failover."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.acceptance import run_acceptance_review_batch
from dcp.cli.client import _LocalAppClient
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.executors.acceptance_reviewer import (
    ReviewerProfile,
    acceptance_batch_policy,
    classify_reviewer_error,
    is_reviewer_infra_error,
    merge_batch_verdicts,
    resolve_effective_expected_reviewers,
    run_batch_reviewers_parallel,
    run_per_task_reviewers_parallel,
    select_failover_candidates,
)
from dcp.server import ControlPlaneApp


def _ok_run(
    profile: ReviewerProfile,
    task_id: str,
    *,
    verdict: str = "pass",
    summary: str = "已验证通过",
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "profile": profile.to_dict(),
        "prompt_sha256": f"sha-{profile.profile_id}",
        "elapsed_s": 0.4,
        "error": None,
        "error_info": None,
        "payload": {
            "results": [
                {
                    "task_id": task_id,
                    "verdict": verdict,
                    "summary": summary,
                    "findings": findings or [],
                    "questions": [],
                }
            ],
            "out_of_scope_proposals": [],
        },
    }


def _err_run(profile: ReviewerProfile, raw_error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "profile": profile.to_dict(),
        "prompt_sha256": f"sha-{profile.profile_id}",
        "elapsed_s": 0.2,
        "error": raw_error,
        "error_info": classify_reviewer_error(raw_error),
        "payload": None,
    }


def _extract_task_id_from_prompt(prompt: str) -> str:
    under_review = prompt.split("<tasks_under_review>\n", 1)[1].split("\n</tasks_under_review>", 1)[0]
    marker = "### Task `"
    start = under_review.index(marker) + len(marker)
    end = under_review.index("`", start)
    return under_review[start:end]


def _profiles_four() -> dict[str, ReviewerProfile]:
    return {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
        "claude_sonnet_high": ReviewerProfile("claude_sonnet_high", "agy", "claude-sonnet-5-5-high", "high", family="claude"),
    }


# ---------------------------------------------------------------------------
# 1. Error classification & candidate selection (cross-family, degraded, disabled)
# ---------------------------------------------------------------------------


def test_error_classification_and_infra_failover_predicate() -> None:
    prof = ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude")

    for raw_err, expected_cat in (
        ('AGY_ERROR {"code":429,"status":"RESOURCE_EXHAUSTED","message":"quota_exhausted"}', "quota_exhausted"),
        ("HTTP 429 Too Many Requests", "rate_limited"),
        ("empty_session: failed to allocate conversation", "session_start_failed"),
        ("timeout after 630s", "timeout"),
        ("cli_unavailable: binary not found", "cli_unavailable"),
    ):
        info = classify_reviewer_error(raw_err)
        assert info["category"] == expected_cat
        assert is_reviewer_infra_error(_err_run(prof, raw_err)) is True

    # Valid pass or code reject is NEVER an infra error
    assert is_reviewer_infra_error(_ok_run(prof, "T-1", verdict="pass")) is False
    assert is_reviewer_infra_error(_ok_run(prof, "T-1", verdict="reject")) is False
    # Non-retryable invalid JSON output is not auto-failover infra error
    assert is_reviewer_infra_error(_err_run(prof, "invalid JSON verdict: bad syntax")) is False


def test_select_failover_candidates_prefers_cross_family_and_respects_disabled_and_degraded() -> None:
    all_profs = _profiles_four()

    # Author is gpt; claude_opus_high + gemini_neon_high already tried.
    # Remaining: codex_astra_high (gpt == author) and claude_sonnet_high (claude != author).
    # Priority 1 MUST pick claude_sonnet_high first (non-author), then codex_astra_high (degraded_same_family=True).
    cands = select_failover_candidates(
        ["claude_opus_high"],
        ["claude_opus_high", "gemini_neon_high"],
        available_profiles=all_profs,
        author_families=("gpt",),
    )
    assert [c["profile_id"] for c in cands] == ["claude_sonnet_high", "codex_astra_high"]
    assert cands[0]["degraded_same_family"] is False
    assert cands[1]["degraded_same_family"] is True

    # When allow_same_family_failover=False, author-family candidate is excluded
    strict_cands = select_failover_candidates(
        ["claude_opus_high"],
        ["claude_opus_high", "gemini_neon_high"],
        available_profiles=all_profs,
        author_families=("gpt",),
        allow_same_family_failover=False,
    )
    assert [c["profile_id"] for c in strict_cands] == ["claude_sonnet_high"]
    assert strict_cands[0]["degraded_same_family"] is False

    # Disabled profiles are NEVER picked even if they are the only remaining option
    disabled_cands = select_failover_candidates(
        ["claude_opus_high"],
        ["claude_opus_high", "gemini_neon_high"],
        available_profiles=all_profs,
        disabled_profiles=("claude_sonnet_high", "codex_astra_high"),
        author_families=("gpt",),
    )
    assert disabled_cands == []


# ---------------------------------------------------------------------------
# 2. run_batch_reviewers_parallel: 1-of-2 and 2-of-2 failover, caps, quorum
# ---------------------------------------------------------------------------


def test_batch_failover_single_quota_recovers_full_pass_and_reject_quorum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _profiles_four()
    invoked: list[str] = []

    def fake_run_pass(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "RESOURCE_EXHAUSTED: individual quota reached")
        return _ok_run(profile, "T-1", verdict="pass", summary=f"{profile.profile_id} verified")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_pass)

    runs = run_batch_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        prompt="audit T-1",
        workdir=tmp_path,
        standby_profiles=profs,
        author_families=("gpt",),
    )
    # Cross-family standby `claude_sonnet_high` is preferred over same-family `codex_astra_high`!
    assert invoked == ["claude_opus_high", "gemini_neon_high", "claude_sonnet_high"]
    assert len(runs) == 3
    rep = runs[2]
    assert rep["failover_for"] == "claude_opus_high"
    assert rep["degraded_same_family"] is False
    assert len(rep["failover_events"]) == 1
    assert rep["failover_events"][0]["succeeded"] is True

    # Strict 2/2 quorum (`allow_partial_pass=False`, `min_valid_reviewers=2`) MUST PASS without requiring 3/3!
    merged = merge_batch_verdicts(
        runs,
        task_ids=["T-1"],
        allow_partial_pass=False,
        min_valid_reviewers=2,
    )
    res = merged["results"]["T-1"]
    assert res["verdict"] == "pass"
    assert res["degraded_pass"] is False
    assert res["degraded_same_family"] is False
    assert len(res["reviewer_verdicts"]) == 2
    assert len(res["failover_events"]) == 1
    assert len(res["infra_errors"]) == 1
    assert res["infra_errors"][0]["category"] == "quota_exhausted"

    # Also verify grounded REJECT from failover replacement participates in quorum and vetoes pass!
    invoked.clear()

    def fake_run_reject(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "HTTP 429 Too Many Requests")
        if profile.profile_id == "claude_sonnet_high":
            return _ok_run(
                profile,
                "T-1",
                verdict="reject",
                summary="发现阻断缺陷",
                findings=[
                    {
                        "severity": "blocker",
                        "confidence": 0.95,
                        "location": "src/service.py:42",
                        "evidence_quote": "return None",
                        "detail": "空返回值导致运行时崩溃",
                        "scope": "core_ac",
                    }
                ],
            )
        return _ok_run(profile, "T-1", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_reject)
    runs_rej = run_batch_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        prompt="audit T-1",
        workdir=tmp_path,
        standby_profiles=profs,
        author_families=("gpt",),
    )
    merged_rej = merge_batch_verdicts(runs_rej, task_ids=["T-1"])
    res_rej = merged_rej["results"]["T-1"]
    assert res_rej["verdict"] == "reject"
    assert res_rej["blocker_count"] == 1
    assert len(res_rej["failover_events"]) == 1


def test_batch_failover_dual_infra_failure_bounded_by_max_failover_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profs = _profiles_four()
    profs["gemini_pro_alt"] = ReviewerProfile("gemini_pro_alt", "agy", "gemini-4-pro-high", "high", family="gemini")
    invoked: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "quota_exhausted")
        if profile.profile_id == "gemini_neon_high":
            return _err_run(profile, "empty_session: missing conversation id")
        return _ok_run(profile, "T-dual", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    # With max_failover_attempts=2, both failed slots are replaced in-batch (preferring cross-family first!)
    runs = run_batch_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        prompt="audit T-dual",
        workdir=tmp_path,
        standby_profiles=profs,
        author_families=("gpt",),
        max_failover_attempts=2,
    )
    assert len(invoked) == 4
    assert invoked[2:] == ["claude_sonnet_high", "gemini_pro_alt"]
    merged = merge_batch_verdicts(runs, task_ids=["T-dual"], allow_partial_pass=False, min_valid_reviewers=2)
    res = merged["results"]["T-dual"]
    assert res["verdict"] == "pass"
    assert res["degraded_pass"] is False
    assert res["degraded_same_family"] is False
    assert len(res["failover_events"]) == 2
    assert {e["category"] for e in res["infra_errors"]} == {"quota_exhausted", "session_start_failed"}

    # With max_failover_attempts=1 and cascading standby failures, NEVER exceeds 1 failover launch!
    invoked.clear()

    def fake_all_fail(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked.append(profile.profile_id)
        return _err_run(profile, "quota_exhausted")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_all_fail)
    runs_capped = run_batch_reviewers_parallel(
        [profs["claude_opus_high"], profs["gemini_neon_high"]],
        prompt="audit T-dual",
        workdir=tmp_path,
        standby_profiles=profs,
        author_families=("gpt",),
        max_failover_attempts=1,
    )
    # 2 initial + strictly 1 failover = 3 total invocations (never infinite!)
    assert len(invoked) == 3
    assert len(runs_capped) == 3


def test_same_family_degraded_failover_and_policy_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }
    invoked: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "Individual quota reached")
        return _ok_run(profile, "T-deg", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    # Default allow_same_family_failover=True -> falls back to codex_astra_high with degraded_same_family=True
    runs = run_batch_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
        prompt="audit T-deg",
        workdir=tmp_path,
        standby_profiles=three_profs,
        author_families=("gpt",),
        allow_same_family_failover=True,
    )
    assert invoked == ["claude_opus_high", "gemini_neon_high", "codex_astra_high"]
    assert runs[2]["degraded_same_family"] is True

    merged = merge_batch_verdicts(runs, task_ids=["T-deg"], allow_partial_pass=False, min_valid_reviewers=2)
    res = merged["results"]["T-deg"]
    assert res["verdict"] == "pass"
    assert res["degraded_pass"] is False
    assert res["degraded_same_family"] is True
    assert res["failover_events"][0]["degraded_same_family"] is True
    assert any("degraded_same_family" in s for s in res["summaries"])

    # When allow_same_family_failover=False -> refuses to launch same-family codex_astra_high
    invoked.clear()
    runs_no_deg = run_batch_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
        prompt="audit T-deg",
        workdir=tmp_path,
        standby_profiles=three_profs,
        author_families=("gpt",),
        allow_same_family_failover=False,
    )
    assert invoked == ["claude_opus_high", "gemini_neon_high"]
    assert len(runs_no_deg) == 2
    merged_no_deg = merge_batch_verdicts(runs_no_deg, task_ids=["T-deg"], allow_partial_pass=False, min_valid_reviewers=2)
    assert merged_no_deg["results"]["T-deg"]["verdict"] == "needs_human"
    assert merged_no_deg["results"]["T-deg"]["infra_retryable"] is True


def test_all_profiles_infra_failure_yields_clean_infra_retryable_needs_human_zero_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }

    def fake_all_infra(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "RESOURCE_EXHAUSTED: quota reached")
        if profile.profile_id == "gemini_neon_high":
            return _err_run(profile, "failed to start conversation: empty_session")
        return _err_run(profile, "timeout after 630s")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_all_infra)

    runs = run_batch_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
        prompt="audit T-all-fail",
        workdir=tmp_path,
        standby_profiles=three_profs,
        author_families=("gpt",),
        max_failover_attempts=2,
    )
    assert len(runs) == 3  # 2 initial + 1 remaining standby (never retries same profile)
    merged = merge_batch_verdicts(runs, task_ids=["T-all-fail"])
    res = merged["results"]["T-all-fail"]
    assert res["verdict"] == "needs_human"
    assert res["infra_retryable"] is True
    assert res["findings"] == []
    assert res["degraded_same_family"] is False
    assert {e["category"] for e in res["infra_errors"]} == {"quota_exhausted", "session_start_failed", "timeout"}

    # Primary retryable quota + standby cli_unavailable MUST STILL remain infra_retryable=True
    def fake_standby_unavailable(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        if profile.profile_id == "codex_astra_high":
            return _err_run(profile, "cli launch failed: FileNotFoundError: codex")
        return _err_run(profile, "HTTP 429 Too Many Requests")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_standby_unavailable)
    runs_unavail = run_batch_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
        prompt="audit T-unavail",
        workdir=tmp_path,
        standby_profiles=three_profs,
        author_families=("gpt",),
    )
    merged_unavail = merge_batch_verdicts(runs_unavail, task_ids=["T-unavail"])
    assert merged_unavail["results"]["T-unavail"]["verdict"] == "needs_human"
    assert merged_unavail["results"]["T-unavail"]["infra_retryable"] is True
    assert merged_unavail["results"]["T-unavail"]["findings"] == []


# ---------------------------------------------------------------------------
# 3. Per-task heterogeneous multi-task isolation & code reject non-failover
# ---------------------------------------------------------------------------


def test_per_task_failover_isolates_degraded_flag_and_never_triggers_on_code_reject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }
    invocations: list[tuple[str, str]] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tid = _extract_task_id_from_prompt(prompt)
        invocations.append((tid, profile.profile_id))
        if tid == "T-gpt" and profile.profile_id == "claude_opus_high":
            return _err_run(profile, "HTTP 429 rate limit exceeded")
        if tid == "T-rej" and profile.profile_id == "gemini_neon_high":
            return _ok_run(
                profile,
                tid,
                verdict="reject",
                summary="逻辑错误",
                findings=[
                    {
                        "severity": "blocker",
                        "confidence": 0.92,
                        "location": "src/a.py:10",
                        "evidence_quote": "x = 0",
                        "detail": "缺少边界校验",
                        "scope": "core_ac",
                    }
                ],
            )
        return _ok_run(profile, tid, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    packets = [
        {"task_id": "T-gpt", "title": "GPT task", "acceptance": ["A"], "author_family": "gpt"},
        {"task_id": "T-claude", "title": "Claude task", "acceptance": ["B"], "author_family": "claude"},
        {"task_id": "T-rej", "title": "Rejected task", "acceptance": ["C"], "author_family": "gpt"},
    ]
    profiles_by_task = {
        "T-gpt": [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
        "T-claude": [three_profs["gemini_neon_high"], three_profs["codex_astra_high"]],
        "T-rej": [three_profs["claude_opus_high"], three_profs["gemini_neon_high"]],
    }
    expected_by_task = {tid: [p.profile_id for p in plist] for tid, plist in profiles_by_task.items()}

    runs = run_per_task_reviewers_parallel(
        list(three_profs.values()),
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
        profiles_by_task=profiles_by_task,
        available_profiles=three_profs,
        author_families_by_task={"T-gpt": "gpt", "T-claude": "claude", "T-rej": "gpt"},
    )

    # T-gpt failed over claude -> codex; T-claude & T-rej did NOT trigger failover!
    assert ("T-gpt", "codex_astra_high") in invocations
    assert ("T-rej", "codex_astra_high") not in invocations

    eff_expected = resolve_effective_expected_reviewers(expected_by_task, runs)
    assert eff_expected == {
        "T-gpt": ["codex_astra_high", "gemini_neon_high"],
        "T-claude": ["gemini_neon_high", "codex_astra_high"],
        "T-rej": ["claude_opus_high", "gemini_neon_high"],
    }

    merged = merge_batch_verdicts(
        runs,
        task_ids=["T-gpt", "T-claude", "T-rej"],
        allow_partial_pass=False,
        min_valid_reviewers=2,
        expected_reviewers_by_task=eff_expected,
    )
    # T-gpt recovered via same-family degraded failover -> full 2/2 pass with degraded_same_family=True
    r_gpt = merged["results"]["T-gpt"]
    assert r_gpt["verdict"] == "pass"
    assert r_gpt["degraded_pass"] is False
    assert r_gpt["degraded_same_family"] is True
    assert len(r_gpt["failover_events"]) == 1
    assert r_gpt["infra_errors"][0]["category"] == "rate_limited"

    # T-claude ran codex_astra_high as primary (NOT failover) -> zero cross-task contamination!
    r_claude = merged["results"]["T-claude"]
    assert r_claude["verdict"] == "pass"
    assert r_claude["degraded_same_family"] is False
    assert r_claude["failover_events"] == []
    assert r_claude["infra_errors"] == []

    # T-rej had a valid code reject -> settled as reject with zero failover
    r_rej = merged["results"]["T-rej"]
    assert r_rej["verdict"] == "reject"
    assert r_rej["failover_events"] == []


# ---------------------------------------------------------------------------
# 4. CLI `run_acceptance_review_batch` + server `/apply-verdicts` integration
# ---------------------------------------------------------------------------


def _setup_cli_app(tmp_path: Path, *, extra_acc: dict[str, Any] | None = None) -> ControlPlaneApp:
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
            config={
                "review": {"post_land": {
                    "batch_size": 1,
                    "max_wait_hours": 6.0,
                    "allow_partial_pass": False,
                    "min_valid_reviewers": 2,
                    **(extra_acc or {}),
                }}
            },
        )
    )
    return app


def _add_awaiting_task(app: ControlPlaneApp, task_id: str, *, author_model: str = "gpt-6.2") -> None:
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id=task_id,
            title=f"Task {task_id}",
            acceptance=("AC-1",),
            description=f"Spec for {task_id}",
        ),
    )
    app.tasks.update_task_context("demo", task_id, {"author_model": author_model})
    app.tasks.mark_awaiting_acceptance("demo", task_id, summary={"commit_sha": "a" * 40})


def _cli_args(workdir: Path, *, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        force=True,
        tasks=None,
        max_tasks=None,
        workdir=workdir,
        skip_commit_check=True,
        reviewers=None,
        dry_run=dry_run,
        no_auto_award=False,
    )


def test_cli_review_batch_failover_end_to_end_settles_done_and_respects_disabled_and_all_fail_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scenario A: 1 of 2 auto-routed reviewers hits quota -> in-batch failover to 3rd profile -> strict 2/2 settles DONE!
    app_ok = _setup_cli_app(tmp_path / "ok")
    _add_awaiting_task(app_ok, "T-fo-ok", author_model="gpt-6.2")
    client_ok = _LocalAppClient(app_ok)

    called_ok: list[str] = []

    def fake_ok(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        called_ok.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "RESOURCE_EXHAUSTED: individual quota reached")
        return _ok_run(profile, "T-fo-ok", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_ok)

    out_ok: list[Any] = []
    rc_ok = run_acceptance_review_batch(
        project_id="demo",
        args=_cli_args(tmp_path),
        client=client_ok,
        emit=out_ok.append,
    )
    assert rc_ok == 0
    assert called_ok == ["claude_opus_high", "gemini_neon_high", "codex_astra_high"]
    settled_ok = out_ok[-1]
    assert settled_ok["ok"] is True
    assert settled_ok["summary"]["settlements"]["T-fo-ok"]["action"] == "accepted"
    assert settled_ok["merged"]["results"]["T-fo-ok"]["verdict"] == "pass"
    assert settled_ok["merged"]["results"]["T-fo-ok"]["degraded_pass"] is False
    assert settled_ok["merged"]["results"]["T-fo-ok"]["degraded_same_family"] is True
    assert len(settled_ok["merged"]["results"]["T-fo-ok"]["failover_events"]) == 1
    assert app_ok.tasks.get("demo", "T-fo-ok").state == "done"

    # Scenario B: disabled_reviewers=["codex_astra_high"] -> NEVER picks codex_astra_high as standby!
    app_dis = _setup_cli_app(
        tmp_path / "disabled",
        extra_acc={"disabled_reviewers": ["codex_astra_high"], "allow_partial_pass": False, "min_valid_reviewers": 2},
    )
    _add_awaiting_task(app_dis, "T-fo-dis", author_model="gpt-6.2")
    client_dis = _LocalAppClient(app_dis)

    called_dis: list[str] = []

    def fake_dis(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        called_dis.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "RESOURCE_EXHAUSTED: individual quota reached")
        return _ok_run(profile, "T-fo-dis", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_dis)
    out_dis: list[Any] = []
    rc_dis = run_acceptance_review_batch(
        project_id="demo",
        args=_cli_args(tmp_path),
        client=client_dis,
        emit=out_dis.append,
    )
    assert rc_dis == 0
    assert "codex_astra_high" not in called_dis
    assert called_dis == ["claude_opus_high", "gemini_neon_high"]
    # Strict 2/2 with 1/2 quota error defers for infra retry (stays awaiting_acceptance)
    assert out_dis[-1]["summary"]["settlements"]["T-fo-dis"]["action"] == "deferred_infra_retry"
    assert app_dis.tasks.get("demo", "T-fo-dis").state == "awaiting_acceptance"

    # Scenario C: ALL 3 profiles fail with quota/empty_session/timeout -> clean infra_retryable backoff, NEVER reject/ready!
    app_all = _setup_cli_app(tmp_path / "allfail")
    _add_awaiting_task(app_all, "T-fo-all", author_model="gpt-6.2")
    client_all = _LocalAppClient(app_all)

    called_all: list[str] = []

    def fake_all(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        called_all.append(profile.profile_id)
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "HTTP 429 Too Many Requests")
        if profile.profile_id == "gemini_neon_high":
            return _err_run(profile, "empty_session: empty conversation id")
        return _err_run(profile, "timeout after 630s")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_all)
    out_all: list[Any] = []
    rc_all = run_acceptance_review_batch(
        project_id="demo",
        args=_cli_args(tmp_path),
        client=client_all,
        emit=out_all.append,
    )
    assert rc_all == 0
    assert called_all == ["claude_opus_high", "gemini_neon_high", "codex_astra_high"]
    s_all = out_all[-1]["summary"]["settlements"]["T-fo-all"]
    assert s_all["action"] == "deferred_infra_retry"
    assert s_all["infra_retryable"] is True
    assert out_all[-1]["merged"]["results"]["T-fo-all"]["findings"] == []
    t_all = app_all.tasks.get("demo", "T-fo-all")
    assert t_all.state == "awaiting_acceptance"
    assert not t_all.context.get("rework_priority")
    assert isinstance(t_all.context.get("acceptance_infra_backoff"), dict)

    # Scenario D: dry_run surfaces updated `effective_reviewers` in routing output
    app_dry = _setup_cli_app(tmp_path / "dry")
    _add_awaiting_task(app_dry, "T-fo-dry", author_model="gpt-6.2")
    client_dry = _LocalAppClient(app_dry)

    def fake_dry(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "timeout after 630s")
        return _ok_run(profile, "T-fo-dry", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_dry)
    out_dry: list[Any] = []
    rc_dry = run_acceptance_review_batch(
        project_id="demo",
        args=_cli_args(tmp_path, dry_run=True),
        client=client_dry,
        emit=out_dry.append,
    )
    assert rc_dry == 0
    assert out_dry[-1]["dry_run"] is True
    assert out_dry[-1]["routing"]["T-fo-dry"]["effective_reviewers"] == ["codex_astra_high", "gemini_neon_high"]
    assert out_dry[-1]["merged"]["results"]["T-fo-dry"]["verdict"] == "pass"


def test_acceptance_batch_policy_exposes_failover_controls() -> None:
    pol_default = acceptance_batch_policy({})
    assert pol_default["enable_failover"] is True
    assert pol_default["allow_same_family_failover"] is True
    assert pol_default["max_failover_attempts"] is None
    assert pol_default["fallback_reviewers"] == []

    pol_custom = acceptance_batch_policy(
        {
            "review": {"post_land": {
                "enable_failover": False,
                "allow_same_family_failover": False,
                "max_failover_attempts": 1,
                "fallback_reviewers": ["codex_astra_high", "nonexistent_profile"],
            }}
        }
    )
    assert pol_custom["enable_failover"] is False
    assert pol_custom["allow_same_family_failover"] is False
    assert pol_custom["max_failover_attempts"] == 1
    assert pol_custom["fallback_reviewers"] == ["codex_astra_high"]


def test_all_heterogeneous_quota_exhausted_falls_back_to_same_family_across_batches_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all heterogeneous models exhaust quota, batch 1 fails over to same-family and batch 2 routes directly."""
    app = _setup_cli_app(
        tmp_path / "app",
        extra_acc={
            "allow_partial_pass": True,
            "min_valid_reviewers": 1,
            "quota_cooldown_sec": 1800,
        },
    )
    _add_awaiting_task(app, "T-q1", author_model="gpt-6.2")
    client = _LocalAppClient(app)
    ckpt_dir = tmp_path / "ckpts"

    called: list[tuple[str, str]] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tid = _extract_task_id_from_prompt(prompt)
        called.append((tid, profile.profile_id))
        if profile.profile_id in ("claude_opus_high", "gemini_neon_high"):
            return _err_run(profile, "Third-party quota reached. RESOURCE_EXHAUSTED (code 429)")
        return _ok_run(profile, tid, verdict="pass", summary="同质模型兜底验证通过")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    # Batch 1: both heterogeneous reviewers hit quota -> immediate in-batch failover to same-family codex -> DONE!
    args_1 = _cli_args(tmp_path)
    args_1.checkpoint_dir = ckpt_dir
    out_1: list[Any] = []
    rc_1 = run_acceptance_review_batch(project_id="demo", args=args_1, client=client, emit=out_1.append)
    assert rc_1 == 0
    assert sorted(pid for _, pid in called) == ["claude_opus_high", "codex_astra_high", "gemini_neon_high"]
    assert out_1[-1]["summary"]["settlements"]["T-q1"]["action"] == "accepted"
    res_1 = out_1[-1]["merged"]["results"]["T-q1"]
    assert res_1["verdict"] == "pass"
    assert res_1["degraded_pass"] is True
    assert res_1["degraded_same_family"] is True
    t1 = app.tasks.get("demo", "T-q1")
    assert t1.state == "done"
    assert t1.context["last_acceptance_review"]["degraded_same_family"] is True
    assert len(t1.context["last_acceptance_review"]["failover_events"]) >= 1

    # Batch 2: heterogeneous reviewers are now in cooldown -> routes DIRECTLY to same-family codex without calling cooling models!
    called.clear()
    _add_awaiting_task(app, "T-q2", author_model="gpt-6.2")
    args_2 = _cli_args(tmp_path)
    args_2.checkpoint_dir = ckpt_dir
    out_2: list[Any] = []
    rc_2 = run_acceptance_review_batch(project_id="demo", args=args_2, client=client, emit=out_2.append)
    assert rc_2 == 0
    assert called == [("T-q2", "codex_astra_high")]
    assert out_2[-1]["routing"]["T-q2"]["reviewers"] == ["codex_astra_high"]
    assert out_2[-1]["routing"]["T-q2"]["degraded_same_family"] is True
    assert out_2[-1]["summary"]["settlements"]["T-q2"]["action"] == "accepted"
    res_2 = out_2[-1]["merged"]["results"]["T-q2"]
    assert res_2["verdict"] == "pass"
    assert res_2["degraded_same_family"] is True
    assert any("同质模型" in s for s in res_2["summaries"])
    t2 = app.tasks.get("demo", "T-q2")
    assert t2.state == "done"
    assert t2.context["last_acceptance_review"]["degraded_same_family"] is True


def test_disabled_heterogeneous_reviewers_fallback_to_same_family_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_cli_app(
        tmp_path / "dis_het",
        extra_acc={
            "allow_partial_pass": True,
            "min_valid_reviewers": 1,
            "disabled_reviewers": ["claude_opus_high", "gemini_neon_high"],
        },
    )
    _add_awaiting_task(app, "T-dis-het", author_model="gpt-6.2")
    client = _LocalAppClient(app)
    called: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        called.append(profile.profile_id)
        return _ok_run(profile, "T-dis-het", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
    out: list[Any] = []
    rc = run_acceptance_review_batch(project_id="demo", args=_cli_args(tmp_path), client=client, emit=out.append)
    assert rc == 0
    assert called == ["codex_astra_high"]
    assert out[-1]["summary"]["settlements"]["T-dis-het"]["action"] == "accepted"
    assert out[-1]["merged"]["results"]["T-dis-het"]["degraded_same_family"] is True
    assert app.tasks.get("demo", "T-dis-het").state == "done"


def test_large_batch_cascading_quota_failover_not_truncated_by_old_16_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """10 tasks cascading claude -> gemini -> codex require 20 failover attempts and must all succeed."""
    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        tid = _extract_task_id_from_prompt(prompt)
        if profile.profile_id in ("claude_opus_high", "gemini_neon_high"):
            return _err_run(profile, "HTTP 429 rate_limit_exceeded")
        return _ok_run(profile, tid, verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)

    packets = [
        {"task_id": f"T-{i}", "title": f"Task {i}", "acceptance": ["A"], "author_family": "gpt"}
        for i in range(1, 11)
    ]
    profiles_by_task = {f"T-{i}": [three_profs["claude_opus_high"]] for i in range(1, 11)}
    runs = run_per_task_reviewers_parallel(
        [three_profs["claude_opus_high"]],
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
        profiles_by_task=profiles_by_task,
        available_profiles=three_profs,
        author_families_by_task={f"T-{i}": "gpt" for i in range(1, 11)},
    )
    eff_expected = resolve_effective_expected_reviewers(
        {f"T-{i}": ["claude_opus_high"] for i in range(1, 11)},
        runs,
    )
    merged = merge_batch_verdicts(
        runs,
        task_ids=[f"T-{i}" for i in range(1, 11)],
        allow_partial_pass=True,
        min_valid_reviewers=1,
        expected_reviewers_by_task=eff_expected,
    )
    for i in range(1, 11):
        res = merged["results"][f"T-{i}"]
        assert res["verdict"] == "pass"
        assert res["degraded_same_family"] is True


def test_cli_hidden_quota_errors_in_long_stderr_or_zero_exit_json_trigger_failover(
    tmp_path: Path,
) -> None:
    import sys

    from dcp.executors.acceptance_reviewer import _run_reviewer_profile_impl, infer_task_author_family
    from dcp.harnesses.builtins import compose
    from dcp.harnesses.registry import HarnessRegistry

    # Exercise the real subprocess boundary, without consulting local harness settings or PATH.
    fake = tmp_path / "fake-agy"
    fake.write_text(
        f"#!{sys.executable}\n"
        + """
import sys
if sys.argv[-1].startswith("noisy"):
    sys.stderr.write("warning: noisy banner\\n" * 40)
    print('{"error":"Third-party quota reached. Resets in 12h"}')
    sys.exit(1)
print('{"status":"RESOURCE_EXHAUSTED","message":"You have hit your usage limit"}')
""",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    registry = HarnessRegistry(load_builtins=False)
    registry.register(compose("antigravity", {"binary": str(fake)}))
    prof = ReviewerProfile(
        "claude_opus_high", "agy", "claude-opus-5-5-high", "high",
        family="claude", binary=str(fake), registry=registry,
    )
    for prompt, marker in (
        ("noisy stderr with nonzero exit", "noisy banner"),
        ("quota envelope with zero exit", "RESOURCE_EXHAUSTED"),
    ):
        result = _run_reviewer_profile_impl(prof, prompt=prompt, workdir=tmp_path)
        assert result["ok"] is False and marker in result["error"]
        assert result["error_info"]["category"] == "quota_exhausted"
        assert is_reviewer_infra_error(result) is True

    # 3. Auth/model/overloaded patterns classify as infra failover eligible
    for raw_err, expected_cat in (
        ("HTTP 401 unauthorized: token expired", "cli_unavailable"),
        ("model_not_found: unknown model", "cli_unavailable"),
        ("overloaded_error: high demand", "rate_limited"),
        ("You've hit your limit for today", "quota_exhausted"),
    ):
        info = classify_reviewer_error(raw_err)
        assert info["category"] == expected_cat
        assert is_reviewer_infra_error(_err_run(prof, raw_err)) is True

    # 4. infer_task_author_family recognizes context.last_owner_harness
    fam, src = infer_task_author_family({"context": {"last_owner_harness": "antigravity"}})
    assert fam == "gemini"
    assert src == "inferred_from:context.last_owner_harness"
    fam2, _ = infer_task_author_family({"context": {"last_owner_harness": "claude-code"}})
    assert fam2 == "claude"
    fam3, _ = infer_task_author_family({"context": {"last_owner_harness": "codex"}})
    assert fam3 == "gpt"


def test_strict_quorum_cooldown_and_non_autoroute_fallback_to_same_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dcp.executors.acceptance_reviewer import select_reviewers_for_task

    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }
    strict_policy = {"allow_partial_pass": False, "min_valid_reviewers": 2, "allow_same_family_failover": True}
    routed = select_reviewers_for_task(
        {"task_id": "T-strict", "title": "Strict"},
        "gpt",
        three_profs,
        policy=strict_policy,
        cooldown_profiles={"claude_opus_high"},
    )
    assert [p.profile_id for p in routed] == ["gemini_neon_high", "codex_astra_high"]

    # auto_route_by_author=False with disabled default reviewers still falls back to healthy standby (same-family)
    app = _setup_cli_app(
        tmp_path / "non_auto",
        extra_acc={
            "auto_route_by_author": False,
            "allow_partial_pass": True,
            "min_valid_reviewers": 1,
            "default_reviewers": ["claude_opus_high", "gemini_neon_high"],
            "disabled_reviewers": ["claude_opus_high", "gemini_neon_high"],
        },
    )
    _add_awaiting_task(app, "T-na", author_model="gpt-6.2")
    client = _LocalAppClient(app)
    called: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        called.append(profile.profile_id)
        return _ok_run(profile, "T-na", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
    out: list[Any] = []
    rc = run_acceptance_review_batch(project_id="demo", args=_cli_args(tmp_path), client=client, emit=out.append)
    assert rc == 0
    assert called == ["codex_astra_high"]
    assert out[-1]["summary"]["settlements"]["T-na"]["action"] == "accepted"
    assert out[-1]["merged"]["results"]["T-na"]["degraded_same_family"] is True
    assert app.tasks.get("demo", "T-na").state == "done"


@pytest.mark.parametrize("execution_mode", ["parallel", "escalating"])
def test_abc_heterogeneous_mutual_review_and_same_family_last_resort_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execution_mode: str,
) -> None:
    """Verify exact A(gemini)/B(gpt)/C(claude) matrix under default partial-pass policy:
    - C healthy: A dev -> B+C; B dev -> A+C.
    - C exhausted (A & B healthy): A dev -> B only (never pulls same-family A); B dev -> A only (never pulls B).
    - A & C exhausted: B dev -> falls back to B (same-family); A dev -> B (heterogeneous).
    - B & C exhausted: A dev -> falls back to A (same-family); B dev -> A (heterogeneous).
    """
    A_ID = "gemini_neon_high"
    B_ID = "codex_astra_high"
    C_ID = "claude_opus_high"

    def _run_scenario(
        name: str,
        *,
        author_model: str,
        exhausted: set[str],
        ckpt_dir: Path | None = None,
    ) -> tuple[list[str], dict[str, Any], ControlPlaneApp]:
        app = _setup_cli_app(
            tmp_path / f"{execution_mode}_{name}",
            extra_acc={
                "allow_partial_pass": True,
                "min_valid_reviewers": 1,
                "execution_mode": execution_mode,
                "quota_cooldown_sec": 1800,
            },
        )
        tid = f"T-{name}"
        _add_awaiting_task(app, tid, author_model=author_model)
        client = _LocalAppClient(app)
        invoked: list[str] = []

        def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
            invoked.append(profile.profile_id)
            if profile.profile_id in exhausted:
                return _err_run(profile, "RESOURCE_EXHAUSTED: quota reached")
            return _ok_run(profile, tid, verdict="pass")

        monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
        args = _cli_args(tmp_path)
        if ckpt_dir is not None:
            args.checkpoint_dir = ckpt_dir
        out: list[Any] = []
        rc = run_acceptance_review_batch(project_id="demo", args=args, client=client, emit=out.append)
        assert rc == 0
        assert app.tasks.get("demo", tid).state == "done"
        return invoked, out[-1], app

    # 1. C healthy: A dev -> B + C; B dev -> A + C
    inv, res, _ = _run_scenario("c_ok_a_dev", author_model="gemini-4-neon", exhausted=set())
    assert set(inv) == {B_ID, C_ID}
    assert res["merged"]["results"]["T-c_ok_a_dev"]["degraded_same_family"] is False

    inv, res, _ = _run_scenario("c_ok_b_dev", author_model="gpt-6.2", exhausted=set())
    assert set(inv) == {A_ID, C_ID}
    assert res["merged"]["results"]["T-c_ok_b_dev"]["degraded_same_family"] is False

    # 2. C exhausted (A & B healthy): mutual heterogeneous review ONLY — NEVER pull same-family!
    inv, res, _ = _run_scenario("c_out_a_dev", author_model="gemini-4-neon", exhausted={C_ID})
    assert set(inv) == {C_ID, B_ID}
    assert A_ID not in inv
    assert res["merged"]["results"]["T-c_out_a_dev"]["verdict"] == "pass"
    assert res["merged"]["results"]["T-c_out_a_dev"]["degraded_same_family"] is False
    assert list(res["merged"]["results"]["T-c_out_a_dev"]["reviewer_verdicts"].keys()) == [
        "codex_astra_high (gpt-6.2-astra:high)"
    ]

    inv, res, _ = _run_scenario("c_out_b_dev", author_model="gpt-6.2", exhausted={C_ID})
    assert set(inv) == {C_ID, A_ID}
    assert B_ID not in inv
    assert res["merged"]["results"]["T-c_out_b_dev"]["verdict"] == "pass"
    assert res["merged"]["results"]["T-c_out_b_dev"]["degraded_same_family"] is False
    assert list(res["merged"]["results"]["T-c_out_b_dev"]["reviewer_verdicts"].keys()) == [
        "gemini_neon_high (gemini-4-neon-high:high)"
    ]

    # 2b. With C already in cooldown store: A dev routes directly to [B], B dev routes directly to [A] (0 calls to C or same-family)
    shared_ckpt = tmp_path / f"{execution_mode}_shared_c_cooldown"
    inv1, _, _ = _run_scenario("c_cool_seed", author_model="gemini-4-neon", exhausted={C_ID}, ckpt_dir=shared_ckpt)
    assert C_ID in inv1 and A_ID not in inv1
    inv2, res2, _ = _run_scenario("c_cool_a_dev", author_model="gemini-4-neon", exhausted={C_ID}, ckpt_dir=shared_ckpt)
    assert inv2 == [B_ID]
    assert res2["merged"]["results"]["T-c_cool_a_dev"]["degraded_same_family"] is False
    inv3, res3, _ = _run_scenario("c_cool_b_dev", author_model="gpt-6.2", exhausted={C_ID}, ckpt_dir=shared_ckpt)
    assert inv3 == [A_ID]
    assert res3["merged"]["results"]["T-c_cool_b_dev"]["degraded_same_family"] is False

    # 3. A & C exhausted: B dev -> falls back to same-family B; A dev -> reviewed by heterogeneous B
    inv, res, _ = _run_scenario("ac_out_b_dev", author_model="gpt-6.2", exhausted={A_ID, C_ID})
    assert set(inv) == {C_ID, A_ID, B_ID}
    assert res["merged"]["results"]["T-ac_out_b_dev"]["degraded_same_family"] is True

    inv, res, _ = _run_scenario("ac_out_a_dev", author_model="gemini-4-neon", exhausted={A_ID, C_ID})
    assert set(inv) == {C_ID, B_ID}
    assert A_ID not in inv
    assert res["merged"]["results"]["T-ac_out_a_dev"]["degraded_same_family"] is False

    # 4. B & C exhausted: A dev -> falls back to same-family A; B dev -> reviewed by heterogeneous A
    inv, res, _ = _run_scenario("bc_out_a_dev", author_model="gemini-4-neon", exhausted={B_ID, C_ID})
    assert set(inv) == {C_ID, B_ID, A_ID}
    assert res["merged"]["results"]["T-bc_out_a_dev"]["degraded_same_family"] is True

    inv, res, _ = _run_scenario("bc_out_b_dev", author_model="gpt-6.2", exhausted={B_ID, C_ID})
    assert set(inv) == {C_ID, A_ID}
    assert B_ID not in inv
    assert res["merged"]["results"]["T-bc_out_b_dev"]["degraded_same_family"] is False


def test_gpt_62_astra_custom_review_prompt_injection_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dcp.executors import (
        DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS,
        build_batch_acceptance_prompt,
        infer_task_author_model,
        resolve_author_model_review_prompt,
    )

    # Core ships zero hardcoded model-stereotype prompt crutches; projects opt in declaratively.
    assert DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS == {}

    # Explicit author_model & codex harness inference
    m1, s1 = infer_task_author_model({"context": {"author_model": "gpt-6.2-astra"}})
    assert m1 == "gpt-6.2-astra" and s1 == "explicit:context.author_model"
    m2, s2 = infer_task_author_model({"context": {"last_owner_harness": "codex"}})
    assert m2 == "gpt-6.2-astra" and s2 == "inferred_from:codex_harness"
    m3, _ = infer_task_author_model({"context": {"last_owner_harness": "antigravity"}})
    assert m3 is None
    m4, _ = infer_task_author_model({"context": {"author_model": "gpt-5"}})
    assert m4 == "gpt-5"
    assert resolve_author_model_review_prompt("gpt-6.2-astra", DEFAULT_AUTHOR_MODEL_REVIEW_PROMPTS) == (None, None)

    # Cohort prompt injects NO model-specific focus by default, and isolates project-configured prompts per model
    pkt_astra = {"task_id": "T-astra", "title": "Astra task", "context": {"author_model": "gpt-6.2-astra"}}
    pkt_gem = {"task_id": "T-gem", "title": "Gemini task", "context": {"author_model": "gemini-4-neon"}}
    prompt_default = build_batch_acceptance_prompt("demo", [pkt_astra, pkt_gem])
    assert "Author-model review focus" not in prompt_default

    prompt = build_batch_acceptance_prompt(
        "demo",
        [pkt_astra, pkt_gem],
        author_model_review_prompts={"gpt-6.2-astra": "PROJECT ASTRA FOCUS"},
    )
    astra_sec, gem_sec = prompt.split("### Task `T-gem`:")
    assert "Author-model review focus (`gpt-6.2-astra`)" in astra_sec
    assert "PROJECT ASTRA FOCUS" in astra_sec
    assert "Author-model review focus" not in gem_sec

    # Policy override and opt-out
    pol_override = acceptance_batch_policy(
        {"review": {"post_land": {"author_model_review_prompts": {"gpt-6.2-astra": "CUSTOM CHECK", "gemini-4-neon": "GEM CHECK"}}}}
    )
    assert pol_override["author_model_review_prompts"]["gpt-6.2-astra"] == "CUSTOM CHECK"
    assert pol_override["author_model_review_prompts"]["gemini-4-neon"] == "GEM CHECK"
    pol_disable = acceptance_batch_policy(
        {"review": {"post_land": {"author_model_review_prompts": {"gpt-6.2-astra": ""}}}}
    )
    assert "gpt-6.2-astra" not in pol_disable["author_model_review_prompts"]

    # End-to-end CLI review passes project-configured custom prompt to actual reviewer for matching task
    app = _setup_cli_app(
        tmp_path / "astra_cli",
        extra_acc={
            "allow_partial_pass": True,
            "min_valid_reviewers": 1,
            "author_model_review_prompts": {"gpt-6.2-astra": "PROJECT ASTRA CHECK"},
        },
    )
    _add_awaiting_task(app, "T-astra-e2e", author_model="gpt-6.2-astra")
    client = _LocalAppClient(app)
    seen_prompts: list[str] = []

    def fake_run(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        seen_prompts.append(prompt)
        return _ok_run(profile, "T-astra-e2e", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run)
    out: list[Any] = []
    rc = run_acceptance_review_batch(project_id="demo", args=_cli_args(tmp_path), client=client, emit=out.append)
    assert rc == 0
    assert seen_prompts and all("PROJECT ASTRA CHECK" in p for p in seen_prompts)
    assert out[-1]["routing"]["T-astra-e2e"]["author_model"] == "gpt-6.2-astra"


def test_dynamic_quota_cooldown_escalating_order_and_rework_fast_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dcp.executors import ReviewerCooldownStore, evaluate_batch_trigger, parse_quota_reset_seconds

    # 1. Dynamic quota reset parsing
    assert parse_quota_reset_seconds("Third-party quota reached. Resets in 57h12m15s.", default_ttl_sec=1800, max_ttl_sec=43200) == 43200.0
    assert parse_quota_reset_seconds("Quota exceeded. Resets in 2h 30m.", default_ttl_sec=1800, max_ttl_sec=43200) == 9000.0
    assert parse_quota_reset_seconds("Resets in 5m", default_ttl_sec=1800, max_ttl_sec=43200) == 1800.0
    assert parse_quota_reset_seconds("generic quota exhausted", default_ttl_sec=1800, max_ttl_sec=43200) == 1800.0

    # End-to-end cooldown recording uses parsed reset TTL
    three_profs = {
        "claude_opus_high": ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high", family="claude"),
        "gemini_neon_high": ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high", family="gemini"),
        "codex_astra_high": ReviewerProfile("codex_astra_high", "codex", "gpt-6.2-astra", "high", family="gpt"),
    }
    store = ReviewerCooldownStore(tmp_path / "cd", ttl_sec=1800)

    def fake_quota(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        if profile.profile_id == "claude_opus_high":
            return _err_run(profile, "Third-party quota reached. Resets in 3h10m.")
        return _ok_run(profile, "T-cd", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_quota)
    run_per_task_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["codex_astra_high"]],
        project_id="demo",
        task_packets=[{"task_id": "T-cd", "title": "CD", "author_family": "gemini"}],
        workdir=tmp_path,
        available_profiles=three_profs,
        author_families_by_task={"T-cd": "gemini"},
        cooldown_store=store,
        cooldown_ttl_sec=1800,
        cooldown_max_ttl_sec=43200,
        allow_partial_pass=True,
        min_valid_reviewers=1,
    )
    active = store.active_cooldowns()
    assert "claude_opus_high" in active
    assert 11300 <= active["claude_opus_high"]["remaining_sec"] <= 11410

    # 2. escalating_preferred_order starts fastest reviewer first and short-circuits on reject
    invoked_order: list[str] = []

    def fake_esc(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        invoked_order.append(profile.profile_id)
        if profile.profile_id == "codex_astra_high":
            return _ok_run(
                profile,
                "T-esc",
                verdict="reject",
                findings=[
                    {
                        "severity": "blocker",
                        "confidence": 0.95,
                        "location": "src/x.py:10",
                        "evidence_quote": "pass",
                        "detail": "missing guard",
                        "scope": "core_ac",
                    }
                ],
            )
        return _ok_run(profile, "T-esc", verdict="pass")

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_esc)
    run_per_task_reviewers_parallel(
        [three_profs["claude_opus_high"], three_profs["codex_astra_high"]],
        project_id="demo",
        task_packets=[{"task_id": "T-esc", "title": "Esc", "author_family": "gemini"}],
        workdir=tmp_path,
        execution_mode="escalating",
        escalating_preferred_order=["codex_astra_high", "claude_opus_high", "gemini_neon_high"],
    )
    assert invoked_order == ["codex_astra_high"]

    # 3. rework_max_wait_hours triggers rework tasks rapidly while normal tasks keep normal batch wait
    now_ts = 1_000_000.0
    normal_task = {"task_id": "T-norm", "context": {"awaiting_acceptance_since": now_ts - 1200}}
    rework_task = {
        "task_id": "T-rework",
        "context": {"awaiting_acceptance_since": now_ts - 1200, "rework_priority": True, "review_reject_count": 1},
    }
    trig_norm = evaluate_batch_trigger(
        [normal_task], batch_size=10, max_wait_hours=1.5, rework_max_wait_hours=0.25, now=now_ts
    )
    assert trig_norm["should_trigger"] is False
    trig_rework = evaluate_batch_trigger(
        [normal_task, rework_task], batch_size=10, max_wait_hours=1.5, rework_max_wait_hours=0.25, now=now_ts
    )
    assert trig_rework["should_trigger"] is True
    assert "返工" in trig_rework["reason"]

    # 4. 5-minute max_wait_hours (~0.0833h) is respected by acceptance_batch_policy and triggers accurately
    pol_5m = acceptance_batch_policy({"review": {"post_land": {"max_wait_hours": 5 / 60}}})
    assert pol_5m["max_wait_hours"] == pytest.approx(5 / 60, abs=1e-4)
    pol_floor = acceptance_batch_policy({"review": {"post_land": {"max_wait_hours": 0.01}}})
    assert pol_floor["max_wait_hours"] == pytest.approx(0.05)
    t_4m = {"task_id": "T-4m", "context": {"awaiting_acceptance_since": now_ts - 240}}
    t_5m = {"task_id": "T-5m", "context": {"awaiting_acceptance_since": now_ts - 301}}
    assert evaluate_batch_trigger([t_4m], batch_size=10, max_wait_hours=pol_5m["max_wait_hours"], now=now_ts)["should_trigger"] is False
    trig_5m = evaluate_batch_trigger([t_5m], batch_size=10, max_wait_hours=pol_5m["max_wait_hours"], now=now_ts)
    assert trig_5m["should_trigger"] is True
    assert "5 分钟" in trig_5m["reason"]
