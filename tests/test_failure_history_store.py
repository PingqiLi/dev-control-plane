"""Tests for minimal persistent CI test failure history store (CORE-321)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from dcp.core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from dcp.core.db import StateDB
from dcp.core.errors import NotFoundError, ValidationError
from dcp.core.projects import ProjectRegistry, ProjectSpec
from dcp.core.test_failures import (
    TestFailureStore,
    ingest_verification_result,
    load_step_event_payloads,
)
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.verify import VerificationService


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_update(repo_dir: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def _register_project(db: StateDB, repo: Path | None = None) -> ProjectSpec:
    cfg = (
        {
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "commands": [{"name": "unit", "cmd": [sys.executable, "-m", "pytest", "-q"]}],
            }
        }
        if repo is not None
        else {}
    )
    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo-repo",
        repository_slug="local/demo",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )
    ProjectRegistry(db).register(spec)
    return spec


def test_execute_spec_persists_correlated_failures_and_survives_restart_and_prune(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo, {"tests/test_sample.py": "def test_ok():\n    assert True\n"})
    fail_sha = _commit_update(
        repo,
        {
            "tests/test_sample.py": (
                "import time\n\n"
                "def test_ok():\n"
                "    assert True\n\n"
                "def test_broken():\n"
                "    assert 1 == 2, 'broken_math api_key=secret_token_xyz'\n\n"
                "def test_hang():\n"
                "    time.sleep(30)\n"
            )
        },
        "introduce failure and hang",
    )
    tree_sha = "b" * 40

    db_path = tmp_path / "state.db"
    db = StateDB(db_path)
    ws = WorkspaceManager(tmp_path / "ws")
    verifier = VerificationService(db, ws)
    spec = _register_project(db, repo)
    run_spec = RunSpec(
        project_id="demo",
        aggregate_key="task:CORE-10",
        commit_sha=fail_sha,
        executor="local_sandbox",
        commands=(
            CheckCommand(
                "unit",
                (sys.executable, "-m", "pytest", "-q", "tests/test_sample.py"),
                timeout_seconds=3.5,
            ),
        ),
        source_repo_path=str(repo),
    )

    t0 = time.time()
    res = verifier.execute_spec(
        spec,
        run_spec,
        allow_reuse=False,
        operation_id="op-fail-1",
        base_sha=base_sha,
        integration_tree_sha=tree_sha,
        now=t0,
    )
    assert res.status == "failed"

    # Reopen StateDB to simulate Core restart.
    db_reopened = StateDB(db_path)
    store = TestFailureStore(db_reopened)
    cases = store.list_cases("demo", task_id="CORE-10")
    assert len(cases) == 1
    case = cases[0]
    assert case["nodeid"] == "tests/test_sample.py::test_broken"
    assert case["status"] == "open"
    assert case["phase"] == "call"
    assert case["first_run_id"] == res.run_id
    assert case["first_commit_sha"] == fail_sha
    assert case["occurrence_count"] == 1
    assert case["recurrence_count"] == 0
    assert case["raw_evidence_available"] is True
    assert case["raw_evidence_status"] == "available"
    assert "secret_token_xyz" not in case["message"]
    assert "secret_token_xyz" not in case["traceback_excerpt"]

    # Interrupted hanging test must never be recorded as a failure case.
    assert all(c["nodeid"] != "tests/test_sample.py::test_hang" for c in store.list_cases("demo"))

    detail = store.get_case("demo", case["case_id"])
    assert len(detail["occurrences"]) == 1
    occ = detail["occurrences"][0]
    assert occ["task_id"] == "CORE-10"
    assert occ["operation_id"] == "op-fail-1"
    assert occ["lane"] == "unit"
    assert occ["commit_sha"] == fail_sha
    assert occ["base_sha"] == base_sha
    assert occ["integration_tree_sha"] == tree_sha
    assert occ["env_fingerprint"].startswith("env-")
    assert occ["outcome"] == "failed"

    # Idempotent re-ingestion (e.g., retry) must not duplicate occurrence or bump count.
    with db_reopened.write() as conn:
        ingest_verification_result(
            conn,
            res,
            step_payloads=load_step_event_payloads(db_reopened.cas, res),
            operation_id="op-fail-1",
            base_sha=base_sha,
            integration_tree_sha=tree_sha,
            now=t0 + 10.0,
        )
    detail_after_retry = store.get_case("demo", case["case_id"])
    assert detail_after_retry["occurrence_count"] == 1
    assert len(detail_after_retry["occurrences"]) == 1

    # Routine pruning removes verification_runs and sweeps unpinned CAS blobs,
    # while redacted failure summary stays queryable and reports raw_evidence_status='pruned'.
    prune_res = db_reopened.prune_terminal(
        older_than_seconds=1.0,
        failed_older_than_seconds=1.0,
        min_grace_seconds=0.0,
        now=t0 + 1000.0,
    )
    assert prune_res["pruned_verification_runs"] >= 1
    with db_reopened.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM verification_runs").fetchone()[0] == 0

    after_prune = store.get_case("demo", case["case_id"])
    assert after_prune["nodeid"] == "tests/test_sample.py::test_broken"
    assert after_prune["status"] == "open"
    assert after_prune["raw_evidence_available"] is False
    assert after_prune["raw_evidence_status"] == "pruned"
    assert after_prune["occurrences"][0]["raw_evidence_available"] is False
    assert after_prune["occurrences"][0]["raw_evidence_status"] == "pruned"


def test_non_overwriting_followup_runs_human_note_resolve_and_recurrence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha_fail = _init_git_repo(
        repo,
        {
            "tests/test_calc.py": (
                "def test_add():\n"
                "    assert 1 + 1 == 3, 'wrong_sum'\n"
            )
        },
    )
    sha_pass = _commit_update(
        repo,
        {"tests/test_calc.py": "def test_add():\n    assert 1 + 1 == 2\n"},
        "fix add",
    )
    sha_recur = _commit_update(
        repo,
        {"tests/test_calc.py": "def test_add():\n    assert 1 + 1 == 3, 'wrong_sum'\n"},
        "regress add",
    )

    db = StateDB(tmp_path / "state.db")
    verifier = VerificationService(db, WorkspaceManager(tmp_path / "ws"))
    store = TestFailureStore(db)
    spec = _register_project(db, repo)

    def _run(commit: str, agg: str, ts: float) -> VerificationResult:
        rs = RunSpec(
            project_id="demo",
            aggregate_key=agg,
            commit_sha=commit,
            executor="local_sandbox",
            commands=(CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/test_calc.py")),),
            source_repo_path=str(repo),
        )
        return verifier.execute_spec(spec, rs, allow_reuse=False, now=ts)

    r1 = _run(sha_fail, "task:CORE-11", 100.0)
    assert r1.status == "failed"
    cases = store.list_cases("demo")
    assert len(cases) == 1
    case_id = cases[0]["case_id"]

    # Subsequent passing control/rerun appends a 'passed' occurrence without overwriting r1 or auto-closing!
    r2 = _run(sha_pass, "baseline-control", 200.0)
    assert r2.status == "passed"
    d2 = store.get_case("demo", case_id)
    assert d2["status"] == "open"  # Never auto-waived/closed by a control run!
    assert d2["first_run_id"] == r1.run_id
    assert d2["first_commit_sha"] == sha_fail
    assert d2["last_run_id"] == r2.run_id
    assert d2["last_outcome"] == "passed"
    assert [o["outcome"] for o in d2["occurrences"]] == ["failed", "passed"]
    assert d2["occurrences"][0]["run_id"] == r1.run_id
    assert d2["occurrences"][1]["run_id"] == r2.run_id

    # Attach optional human note and explicitly mark resolved.
    updated = store.update_note(
        "demo",
        case_id,
        note="Verified fixed on main; ignore api_key=note_secret_123",
        status="resolved",
        resolved_run_id=r2.run_id,
        resolved_commit_sha=sha_pass,
        now=250.0,
    )
    assert updated["status"] == "resolved"
    assert updated["resolved_run_id"] == r2.run_id
    assert "note_secret_123" not in (updated["note"] or "")
    assert "[REDACTED]" in (updated["note"] or "")

    # Recurrence on a later commit automatically reopens to 'open' and increments recurrence_count.
    r3 = _run(sha_recur, "task:CORE-12", 300.0)
    assert r3.status == "failed"
    d3 = store.get_case("demo", case_id)
    assert d3["status"] == "open"
    assert d3["recurrence_count"] == 1
    assert d3["occurrence_count"] == 2  # 2 failed occurrences (r1, r3)
    assert [o["outcome"] for o in d3["occurrences"]] == ["failed", "passed", "failed"]
    assert d3["first_run_id"] == r1.run_id
    assert d3["last_run_id"] == r3.run_id

    # Validation checks on update_note and missing cases.
    with pytest.raises(ValidationError):
        store.update_note("demo", case_id, status="invalid_state")
    with pytest.raises(NotFoundError):
        store.get_case("demo", "fc-doesnotexist")


def test_unknown_missing_evidence_and_external_runner_ingestion(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    ws = WorkspaceManager(tmp_path / "ws")
    verifier = VerificationService(db, ws)
    store = TestFailureStore(db)
    spec = _register_project(db)
    run_spec = RunSpec(
        project_id="demo",
        aggregate_key="task:CORE-99",
        commit_sha="c" * 40,
        executor="docker_host",
        docker_image="python:3.12-slim",
        commands=(CheckCommand("unit", ("pytest", "-q", "tests/")),),
    )

    # Historical / crashed pytest run without test_summary records explicit 'unknown'.
    res_unknown = verifier.record_external_result(
        spec,
        run_spec,
        outcome="failed",
        reported_result={
            "commit_sha": run_spec.commit_sha,
            "plan_digest": run_spec.plan_digest,
            "status": "failed",
            "steps": [
                StepResult("unit", ("pytest", "-q", "tests/"), -9, 600.0, timed_out=True, stop_reason="timeout").to_dict()
            ],
        },
        runner_id="runner-1",
        operation_id="op-ext-1",
        now=500.0,
    )
    assert res_unknown.status == "failed"

    unknown_cases = store.list_cases("demo", run_id=res_unknown.run_id)
    assert len(unknown_cases) == 1
    assert unknown_cases[0]["status"] == "unknown"
    assert unknown_cases[0]["nodeid"] == "<unknown:unit>"
    assert unknown_cases[0]["raw_evidence_status"] == "unavailable"

    # resolve_targeted_nodeids must exclude synthetic unknown entries so rerun can fail closed.
    resolved = store.resolve_targeted_nodeids("demo", run_id=res_unknown.run_id)
    assert resolved["nodeids"] == []
    assert len(resolved["unknown_cases"]) == 1
    assert resolved["lanes"] == ["unit"]


@pytest.mark.parametrize("has_message", [True, False])
def test_complete_stream_without_any_executed_nodes_records_a_session_error(tmp_path, has_message):
    from dcp.cli.output_views import format_operation_receipt

    db = StateDB(tmp_path / "state.db")
    spec = _register_project(db)
    verifier = VerificationService(db, WorkspaceManager(tmp_path / "ws"))
    store = TestFailureStore(db)
    command = CheckCommand("unit", ("pytest", "-q", "tests/"))
    plan = RunSpec("demo", "task:C", "c" * 40, "docker_host", (command,), docker_image="python:3.12-slim")
    summary = {"capture_status": "complete", "collected": 33, "not_run": 33, "failed": 0, "failures": []}
    if has_message:
        summary["internal_error"] = {"worker": "gw0", "message": "Connection refused token=privateValue"}
    step = StepResult("unit", command.argv, 3, 1, test_summary=summary)
    result = verifier.record_external_result(
        spec, plan, outcome="failed", reported_result={
            "commit_sha": plan.commit_sha, "plan_digest": plan.plan_digest, "status": "failed",
            "steps": [step.to_dict()],
        },
    )
    case, = store.list_cases("demo", run_id=result.run_id)
    assert case["status"] == "unknown" and case["nodeid"] == "<unknown:unit>"
    assert "not_run=33" in case["message"] and "pytest internal error" in case["message"]
    if has_message:
        assert "Connection refused" in case["message"] and "privateValue" not in case["message"]
    assert not store.resolve_targeted_nodeids("demo", run_id=result.run_id)["nodeids"]
    assert verifier.find_passing("demo", commit_sha=plan.commit_sha) is None
    receipt = format_operation_receipt(None, "demo", {"operation": {"result": result.to_dict()}})
    assert receipt["operation"]["result"]["failure_scope"]["unit"] == {
        "kind": "pytest_internal_error", "failed": 0, "not_run": 33,
    }
