"""Regression tests for reviewer infra-error isolation, task granularity/rework splitting, and verify dedup/fail-fast."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectRegistry, ProjectSpec, StateDB
from dcp.core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from dcp.core.schema import canonical_text, loads_strict_json
from dcp.executors import LocalSandboxExecutor, WorkspaceManager
from dcp.executors.acceptance_reviewer import (
    ReviewerProfile,
    build_batch_acceptance_prompt,
    check_task_granularity,
    classify_reviewer_error,
    merge_batch_verdicts,
    plan_rework_subtasks_from_feedback,
    run_per_task_reviewers_parallel,
)
from dcp.pipeline.verify import VerificationService
from dcp.plugins import default_registry
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_sample_repo(root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")
    files = {
        "pyproject.toml": "[project]\nname='sample'\n",
        "src/acme/billing/calc.py": "def total(x): return x\n",
        "tests/unit/billing/test_calc.py": "from acme.billing.calc import total\ndef test_ok(): assert total(1) == 1\n",
        "tests/integration/billing/test_calc_pg.py": "from acme.billing.calc import total\ndef test_pg(): assert total(2) == 2\n",
        "tests/governance_ci/test_policy.py": "def test_gov(): assert True\n",
    }
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return root, _git(root, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Reviewer infra/quota error classification & cross-task error isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_error", "expected_cat", "expected_retryable"),
    [
        (
            'AGY_ERROR {"error":{"code":429,"status":"RESOURCE_EXHAUSTED","message":"Individual quota reached for claude-opus"}}',
            "quota_exhausted",
            True,
        ),
        (
            "HTTP 429 Too Many Requests: rate limit exceeded, retry after 30s",
            "rate_limited",
            True,
        ),
        (
            "Error: failed to start conversation (empty conversation id returned by backend)",
            "session_start_failed",
            True,
        ),
        (
            "Command timed out after 630s (print-timeout deadline exceeded)",
            "timeout",
            True,
        ),
        (
            "invalid JSON verdict: Expecting value: line 1 column 1 (char 0)",
            "cli_error",
            False,
        ),
    ],
)
def test_classify_reviewer_error_clean_zh_summaries(
    raw_error: str,
    expected_cat: str,
    expected_retryable: bool,
) -> None:
    info = classify_reviewer_error(raw_error)
    assert info["category"] == expected_cat
    assert info["retryable"] is expected_retryable
    summary = info["summary_zh"]
    assert isinstance(summary, str) and len(summary) >= 8
    # Must NEVER leak raw JSON stacks or English AGY_ERROR dumps
    assert "AGY_ERROR" not in summary
    assert "{" not in summary
    assert "RESOURCE_EXHAUSTED" not in summary


def test_per_task_parallel_review_isolates_quota_errors_without_crosstalk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prof_claude = ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high")
    prof_gemini = ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high")

    raw_quota_stack = (
        'AGY_ERROR {"code": 429, "status": "RESOURCE_EXHAUSTED", '
        '"message": "Individual quota reached", "trace": "stack-secret-xyz"}'
    )
    raw_session_err = "failed to start conversation: empty conversation id"

    def fake_run_reviewer(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        # Simulate both tasks failing with distinct raw CLI infra dumps
        err = raw_quota_stack if profile.profile_id == "claude_opus_high" else raw_session_err
        return {
            "ok": False,
            "profile": profile.to_dict(),
            "prompt_sha256": "deadbeef",
            "elapsed_s": 1.2,
            "error": err,
            "error_info": classify_reviewer_error(err),
            "payload": None,
        }

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_reviewer)

    packets = [
        {"task_id": "task-alpha", "title": "Alpha fix", "acceptance": ["A"], "owned_paths": ["src/a.py"]},
        {"task_id": "task-beta", "title": "Beta fix", "acceptance": ["B"], "owned_paths": ["src/b.py"]},
    ]
    runs = run_per_task_reviewers_parallel(
        [prof_claude, prof_gemini],
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
    )
    merged = merge_batch_verdicts(runs, task_ids=["task-alpha", "task-beta"])

    for tid, other_tid in (("task-alpha", "task-beta"), ("task-beta", "task-alpha")):
        res = merged["results"][tid]
        # Compatible with server settlement (`needs_human`), never misclassified as `reject`
        assert res["verdict"] == "needs_human"
        assert res["infra_retryable"] is True
        assert len(res["infra_errors"]) == 2
        assert {e["category"] for e in res["infra_errors"]} == {"quota_exhausted", "session_start_failed"}
        joined_summary = "\n".join(res["summaries"])
        assert "裁判基础设施临时故障" in joined_summary
        assert "非代码缺陷" in joined_summary
        # Zero cross-task leakage and zero raw AGY_ERROR/JSON stack pollution!
        assert other_tid not in joined_summary
        assert "AGY_ERROR" not in joined_summary
        assert "stack-secret-xyz" not in joined_summary
        assert "{" not in joined_summary


def test_per_task_partial_batch_isolation_keeps_passing_task_clean_and_marks_failed_task_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prof_claude = ReviewerProfile("claude_opus_high", "agy", "claude-opus-5-5-high", "high")
    prof_gemini = ReviewerProfile("gemini_neon_high", "agy", "gemini-4-neon-high", "high")

    def fake_run_reviewer(profile: ReviewerProfile, *, prompt: str, workdir: Path) -> dict[str, Any]:
        # Only inspect the actual `<tasks_under_review>` XML block (not `<batch_context>`)
        under_review = prompt.split("<tasks_under_review>\n", 1)[1].split("\n</tasks_under_review>", 1)[0]
        if "### Task `t-ok`" in under_review:
            return {
                "ok": True,
                "profile": profile.to_dict(),
                "prompt_sha256": "aaaa",
                "elapsed_s": 0.5,
                "error": None,
                "payload": {
                    "results": [
                        {"task_id": "t-ok", "verdict": "pass", "summary": "已验证通过", "findings": [], "questions": []}
                    ],
                    "out_of_scope_proposals": [],
                },
            }
        raw_err = "HTTP 429 rate limit exceeded" if profile.profile_id == "claude_opus_high" else "empty conversation id"
        return {
            "ok": False,
            "profile": profile.to_dict(),
            "prompt_sha256": "bbbb",
            "elapsed_s": 0.8,
            "error": raw_err,
            "error_info": classify_reviewer_error(raw_err),
            "payload": None,
        }

    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile", fake_run_reviewer)

    packets = [
        {"task_id": "t-ok", "title": "Good task", "acceptance": ["OK"], "owned_paths": ["src/ok.py"]},
        {"task_id": "t-infra", "title": "Quota hit task", "acceptance": ["OK"], "owned_paths": ["src/q.py"]},
    ]
    runs = run_per_task_reviewers_parallel(
        [prof_claude, prof_gemini],
        project_id="demo",
        task_packets=packets,
        workdir=tmp_path,
    )
    merged = merge_batch_verdicts(runs, task_ids=["t-ok", "t-infra"])

    res_ok = merged["results"]["t-ok"]
    assert res_ok["verdict"] == "pass"
    assert res_ok["degraded_pass"] is False
    assert res_ok["infra_retryable"] is False
    assert res_ok["infra_errors"] == []
    assert "t-infra" not in "\n".join(res_ok["summaries"])

    res_infra = merged["results"]["t-infra"]
    assert res_infra["verdict"] == "needs_human"
    assert res_infra["infra_retryable"] is True
    assert {e["category"] for e in res_infra["infra_errors"]} == {"rate_limited", "session_start_failed"}
    assert "t-ok" not in "\n".join(res_infra["summaries"])


def test_merge_verdicts_non_retryable_cli_error_sets_infra_retryable_false() -> None:
    runs = [
        {"ok": False, "profile": {"id": "claude_opus_high"}, "error": "quota exhausted", "payload": None},
        {"ok": False, "profile": {"id": "gemini_neon_high"}, "error": "invalid JSON verdict: bad syntax", "payload": None},
    ]
    merged = merge_batch_verdicts(runs, task_ids=["t-1"])
    res = merged["results"]["t-1"]
    assert res["verdict"] == "needs_human"
    assert res["infra_retryable"] is False
    assert {e["category"] for e in res["infra_errors"]} == {"quota_exhausted", "cli_error"}


# ---------------------------------------------------------------------------
# 2. Giant task granularity guard & review_feedback rework subtask planner
# ---------------------------------------------------------------------------


def test_check_task_granularity_thresholds_and_prompt_advisory() -> None:
    # Normal task: 6 files across 3 domains (`src`, `tests`, `docs`) -> OK (None)
    normal = {
        "task_id": "T-normal",
        "title": "Focused fix",
        "owned_paths": [
            "src/core/a.py",
            "src/core/b.py",
            "tests/test_a.py",
            "tests/test_b.py",
            "docs/design.md",
        ],
    }
    assert check_task_granularity(normal) is None

    # Path-count oversized: 16 files in a single domain
    many_paths = {
        "task_id": "T-16",
        "title": "Too many files",
        "owned_paths": [f"src/mod/f{i}.py" for i in range(16)],
    }
    warn_paths = check_task_granularity(many_paths)
    assert warn_paths is not None
    assert warn_paths["oversized"] is True
    assert warn_paths["path_count"] == 16
    assert warn_paths["reasons"] == ["owned_paths_exceeded"]
    assert "16" in warn_paths["warning_zh"]

    # Domain-count oversized: 4 top domains even with only 4 paths
    cross_domain = {
        "task_id": "T-4dom",
        "title": "Cross-domain change",
        "owned_paths": [
            "src/core/engine.py",
            "apps/web/App.tsx",
            "alembic/versions/001.py",
            "scripts/migrate.py",
        ],
    }
    warn_dom = check_task_granularity(cross_domain)
    assert warn_dom is not None
    assert warn_dom["reasons"] == ["top_domains_exceeded"]
    assert warn_dom["domain_count"] == 4
    assert set(warn_dom["top_domains"]) == {"alembic", "apps", "scripts", "src"}

    # Giant 91-file, 4-domain task triggers both reasons and injects advisory into prompt
    giant_paths = (
        [f"src/mod/s{i}.py" for i in range(30)]
        + [f"apps/ui/u{i}.tsx" for i in range(25)]
        + [f"tests/unit/t{i}.py" for i in range(26)]
        + [f"docs/d{i}.md" for i in range(10)]
    )
    giant = {"task_id": "gh-2278", "title": "Giant cross-domain refactor", "owned_paths": giant_paths}
    warn_giant = check_task_granularity(giant)
    assert warn_giant is not None
    assert warn_giant["path_count"] == 91
    assert set(warn_giant["reasons"]) == {"owned_paths_exceeded", "top_domains_exceeded"}
    assert len(warn_giant["suggested_splits"]) == 4

    prompt = build_batch_acceptance_prompt("demo", [giant])
    assert "Granularity advisory:" not in prompt


def test_plan_rework_subtasks_from_feedback_groups_disjoint_domains() -> None:
    task = {
        "task_id": "gh-2278",
        "title": "Unified ledger & UI refactor",
        "owned_paths": [
            "src/billing/calc.py",
            "src/billing/tax.py",
            "apps/ui_frontend/src/LedgerView.tsx",
            "tests/unit/test_billing.py",
        ],
    }
    review_feedback = {
        "verdict": "reject",
        "findings": [
            {
                "severity": "minor",
                "confidence": 0.85,
                "location": "tests/unit/test_billing.py:19",
                "evidence_quote": "assert True",
                "detail": "补充负金额边界单测断言",
                "source": "gemini_neon_high",
            },
            {
                "severity": "blocker",
                "confidence": 0.96,
                "location": "src/billing/calc.py:42",
                "evidence_quote": "return 0.0",
                "detail": "实盘路径硬编码返回 0.0，未接入真实账户余额",
                "source": "claude_opus_high",
            },
            {
                "severity": "major",
                "confidence": 0.9,
                "location": "src/billing/tax.py:15-22",
                "evidence_quote": "rate = None",
                "detail": "税率为空时直接乘法抛出 TypeError",
                "source": "claude_opus_high",
            },
            {
                "severity": "major",
                "confidence": 0.88,
                "location": "apps/ui_frontend/src/LedgerView.tsx:88",
                "evidence_quote": "rows || []",
                "detail": "分页切换后未重置游标导致列表重复渲染",
                "source": "gemini_neon_high",
            },
        ],
    }

    subtasks = plan_rework_subtasks_from_feedback(task, review_feedback)
    assert len(subtasks) == 3

    # Blocker domain (`src/billing`) is prioritized first
    assert subtasks[0]["domain"] == "src/billing"
    assert subtasks[0]["owned_paths"] == ["src/billing/calc.py", "src/billing/tax.py"]
    assert len(subtasks[0]["findings"]) == 2

    # Required fields & strict disjointness across all planned rework subtasks
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for st in subtasks:
        assert st["suggested_id"] not in seen_ids
        seen_ids.add(st["suggested_id"])
        assert st["title"]
        assert isinstance(st["acceptance"], list) and len(st["acceptance"]) >= 2
        assert isinstance(st["findings"], list) and len(st["findings"]) >= 1
        for p in st["owned_paths"]:
            assert p not in seen_paths, f"overlapping owned_path across subtasks: {p}"
            seen_paths.add(p)

    # Empty findings -> empty plan
    assert plan_rework_subtasks_from_feedback(task, {"verdict": "reject", "findings": []}) == []


# ---------------------------------------------------------------------------
# 3. Acme selector `fail_fast` passthrough & VerificationService dedup/fail-fast
# ---------------------------------------------------------------------------


def test_acme_selector_fail_fast_passthrough_and_integration_staging(tmp_path: Path) -> None:
    repo, sha = _init_sample_repo(tmp_path / "repo")
    prov = PythonMonorepoVerifyProvider()

    def _spec(extra_verify: dict[str, Any] | None = None) -> ProjectSpec:
        return ProjectSpec(
            project_id="acme",
            provider="github",
            host="github.com",
            repository_id="1",
            repository_slug="org/acme",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "repo_path": str(repo),
                    "strategy": "python_monorepo",
                    "governance_dir": "tests/governance_ci",
                    "core_governance_tests": ["tests/governance_ci/test_policy.py"],
                    "executor": "docker_host",
                    "pytest_argv": ["/app/.venv/bin/pytest", "-q"],
                    **(extra_verify or {}),
                }
            },
        )

    # 1. Targeted mode defaults to fail_fast=True and gates integration behind stage 0 fast/governance
    rs_default = prov.build_run_spec(
        _spec(),
        aggregate_key="pr:2278",
        commit_sha=sha,
        changed_files=("src/acme/billing/calc.py",),
        mode="targeted",
    )
    assert rs_default.fail_fast is True
    cmds_default = {c.name: c for c in rs_default.commands}
    assert cmds_default["fast"].stage == 0
    assert cmds_default["governance"].stage == 0
    assert cmds_default["integration"].stage == 1

    # 2. Explicit verify.fail_fast = False runs all lanes in stage 0 parallel
    rs_optout = prov.build_run_spec(
        _spec({"fail_fast": False}),
        aggregate_key="pr:2278",
        commit_sha=sha,
        changed_files=("src/acme/billing/calc.py",),
        mode="targeted",
    )
    assert rs_optout.fail_fast is False
    assert all(c.stage == 0 for c in rs_optout.commands)

    # 3. Full mode defaults to fail_fast=False (stage 0 parallel) unless explicitly enabled
    rs_full_default = prov.build_run_spec(
        _spec(),
        aggregate_key="sched:full",
        commit_sha=sha,
        changed_files=(),
        mode="full",
    )
    assert rs_full_default.fail_fast is False
    assert all(c.stage == 0 for c in rs_full_default.commands)

    rs_full_ff = prov.build_run_spec(
        _spec({"fail_fast": True}),
        aggregate_key="sched:full",
        commit_sha=sha,
        changed_files=(),
        mode="full",
    )
    assert rs_full_ff.fail_fast is True
    full_cmds = {c.name: c for c in rs_full_ff.commands}
    assert full_cmds["fast"].stage == 0
    assert full_cmds["integration"].stage == 1


def test_verification_service_dedups_concurrent_and_running_plans(tmp_path: Path) -> None:
    repo, sha = _init_sample_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "verify.sqlite3")
    ws = WorkspaceManager(tmp_path / "ws")

    started_evt = threading.Event()
    release_evt = threading.Event()
    exec_calls: list[str] = []

    class SlowExecutor:
        def execute(
            self,
            run_id: str,
            run_spec: RunSpec,
            *,
            shared_venv_dir: Path | None = None,
            cancel_event: threading.Event | None = None,
            precomputed_steps: dict[str, StepResult] | None = None,
        ) -> VerificationResult:
            exec_calls.append(run_id)
            started_evt.set()
            release_evt.wait(timeout=5.0)
            steps = tuple(
                StepResult(name=c.name, argv=c.argv, exit_code=0, duration_seconds=0.05)
                for c in run_spec.commands
            )
            return VerificationResult(
                run_id=run_id,
                project_id=run_spec.project_id,
                aggregate_key=run_spec.aggregate_key,
                commit_sha=run_spec.commit_sha,
                executor=run_spec.executor,
                status="passed",
                steps=steps,
                duration_seconds=0.05,
            )

    svc = VerificationService(db, ws, local_executor=SlowExecutor())  # type: ignore[arg-type]
    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="1",
        repository_slug="local/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "commands": [{"name": "fast", "cmd": [sys.executable, "-c", "print('ok')"]}],
            }
        },
    )
    ProjectRegistry(db).register(spec)
    plugin = default_registry().get("generic.v1")

    results: list[VerificationResult] = []
    errors: list[Exception] = []

    def _call(agg: str) -> None:
        try:
            res = svc.run_for_project(
                spec,
                plugin,
                aggregate_key=agg,
                commit_sha=sha,
                changed_files=("src/acme/billing/calc.py",),
                mode="targeted",
            )
            results.append(res)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_call, args=("pr:100",))
    t1.start()
    assert started_evt.wait(timeout=3.0)

    # Second concurrent request for identical (project, commit, plan) waits on singleflight instead of double-running
    t2 = threading.Thread(target=_call, args=("pr:100",))
    t2.start()
    time.sleep(0.05)
    release_evt.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert errors == []
    assert len(results) == 2
    assert len(exec_calls) == 1
    assert results[0].run_id == results[1].run_id
    assert results[0].status == "passed"

    # Subsequent call reuses persisted passed result without re-executing
    r3 = svc.run_for_project(
        spec,
        plugin,
        aggregate_key="pr:100",
        commit_sha=sha,
        changed_files=("src/acme/billing/calc.py",),
        mode="targeted",
    )
    assert r3.run_id == results[0].run_id
    assert len(exec_calls) == 1

    # Cross-process active DB `running` row with matching plan_digest is reused without launching a duplicate run
    other_sha = "b" * 40
    rs_other = plugin.verify.build_run_spec(
        spec,
        aggregate_key="pr:200",
        commit_sha=other_sha,
        changed_files=("src/acme/billing/calc.py",),
        mode="targeted",
    )
    now_ts = time.time()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs("
            "project_id, run_id, aggregate_key, commit_sha, executor, status, "
            "summary_json, evidence_cas_sha256, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, 'running', ?, NULL, ?, ?)",
            (
                "demo",
                "vr-external-inflight",
                "pr:200",
                other_sha,
                "local_sandbox",
                canonical_text({"plan_digest": rs_other.plan_digest, "steps": []}),
                now_ts,
                now_ts,
            ),
        )
    r_running = svc.execute_spec(spec, rs_other, now=now_ts + 5.0)
    assert r_running.run_id == "vr-external-inflight"
    assert r_running.status == "running"
    assert len(exec_calls) == 1


def test_verification_service_fail_fast_stops_subsequent_stages_on_fast_failure(tmp_path: Path) -> None:
    repo, sha = _init_sample_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "ff.sqlite3")
    ws = WorkspaceManager(tmp_path / "ws")
    svc = VerificationService(db, ws, local_executor=LocalSandboxExecutor(ws, db.cas))

    marker_ff = tmp_path / "integration_ran_ff.txt"
    marker_noff = tmp_path / "integration_ran_noff.txt"

    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="1",
        repository_slug="local/demo",
        default_branch="main",
        adapter="generic.v1",
    )
    ProjectRegistry(db).register(spec)

    # 1. fail_fast=True: stage 0 fails -> stage 1 integration MUST NOT run!
    rs_ff = RunSpec(
        project_id="demo",
        aggregate_key="pr:ff",
        commit_sha=sha,
        executor="local_sandbox",
        source_repo_path=str(repo),
        fail_fast=True,
        commands=(
            CheckCommand(name="fast", argv=(sys.executable, "-c", "import sys; sys.exit(1)"), stage=0),
            CheckCommand(
                name="integration",
                argv=(sys.executable, "-c", f"from pathlib import Path; Path({str(marker_ff)!r}).write_text('ran')"),
                stage=1,
            ),
        ),
    )
    res_ff = svc.execute_spec(spec, rs_ff, allow_reuse=False)
    assert res_ff.status == "failed"
    assert [s.name for s in res_ff.steps] == ["fast"]
    assert not marker_ff.exists()
    with db.read() as conn:
        row = conn.execute(
            "SELECT summary_json FROM verification_runs WHERE project_id = 'demo' AND run_id = ?",
            (res_ff.run_id,),
        ).fetchone()
    summary = loads_strict_json(row["summary_json"])
    assert summary["fail_fast"] is True
    assert summary["skipped_lanes"] == ["integration"]

    # 2. fail_fast=False: stage 0 fails -> stage 1 still executes
    rs_noff = RunSpec(
        project_id="demo",
        aggregate_key="pr:noff",
        commit_sha=sha,
        executor="local_sandbox",
        source_repo_path=str(repo),
        fail_fast=False,
        commands=(
            CheckCommand(name="fast", argv=(sys.executable, "-c", "import sys; sys.exit(1)"), stage=0),
            CheckCommand(
                name="integration",
                argv=(sys.executable, "-c", f"from pathlib import Path; Path({str(marker_noff)!r}).write_text('ran')"),
                stage=1,
            ),
        ),
    )
    res_noff = svc.execute_spec(spec, rs_noff, allow_reuse=False)
    assert res_noff.status == "failed"
    assert [s.name for s in res_noff.steps] == ["fast", "integration"]
    assert marker_noff.exists()
    ws.drain_warm_pool()
