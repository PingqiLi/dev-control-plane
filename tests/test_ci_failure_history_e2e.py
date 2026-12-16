"""End-to-end key-scenario verification and basic overhead checks for CI failure history (PIPE-323)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dcp.cli.main import main as cli_main
from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.test_failures import ingest_verification_result, load_step_event_payloads
from dcp.server import ControlPlaneApp
from dcp.server.worker import WorkerPool


def _init_repo(repo_dir: Path, files: dict[str, str]) -> str:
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


def _commit(repo_dir: Path, files: dict[str, str], msg: str, *, remove: tuple[str, ...] = ()) -> str:
    for rel in remove:
        target = repo_dir / rel
        if target.exists():
            target.unlink()
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_app(tmp_path: Path, repo: Path, cmd: list[str], *, timeout_seconds: float = 6.0) -> tuple[ControlPlaneApp, Path]:
    db_path = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo-repo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [
                        {"name": "unit", "cmd": cmd, "timeout_seconds": timeout_seconds},
                    ],
                }
            },
        )
    )
    return app, db_path


def test_e2e_xdist_timeout_kill_recovery_targeted_rerun_resolve_recurrence_and_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("xdist")
    repo = tmp_path / "repo"
    base_sha = _init_repo(
        repo,
        {
            "tests/test_core.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def good_fixture():\n"
                "    return 42\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "@pytest.mark.parametrize('variant', ['ok', 'bad'])\n"
                "def test_param(variant):\n"
                "    assert True\n\n"
                "def test_setup_err(good_fixture):\n"
                "    assert good_fixture == 42\n"
            )
        },
    )
    fail_sha = _commit(
        repo,
        {
            "tests/test_core.py": (
                "import time\n"
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def good_fixture():\n"
                "    raise RuntimeError('setup_failed dsn=postgresql://u:top_secret_pw@db/app')\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "@pytest.mark.parametrize('variant', ['ok', 'bad'])\n"
                "def test_param(variant):\n"
                "    if variant == 'bad':\n"
                "        assert False, 'assertion_failed Bearer secret_tok_999 ' + ('Z' * 9000)\n\n"
                "def test_setup_err(good_fixture):\n"
                "    assert good_fixture == 42\n\n"
                "def test_hang_timeout():\n"
                "    time.sleep(30)\n"
            ),
            "tests/test_collect_err.py": "import missing_dep_e2e_xyz\n\ndef test_never(): pass\n",
        },
        "introduce assertion, setup, collection failures and hang",
    )

    app, db_path = _make_app(
        tmp_path,
        repo,
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "tests/"],
        timeout_seconds=6.5,
    )
    proj = app.projects.get("demo")
    t0 = time.time()

    # 1) Single xdist (-n 2) run captures collection error + assertion failure + fixture setup error
    #    before hanging test triggers timeout kill!
    res_to = app.verifier.run_for_project(
        proj.spec,
        app.plugins.get(proj.spec.adapter),
        aggregate_key="task:E2E-1",
        commit_sha=fail_sha,
        mode="full",
        allow_reuse=False,
        base_sha=base_sha,
        now=t0,
    )
    assert res_to.status == "failed"
    assert res_to.steps[0].timed_out is True

    # 2) Simulate Core restart (fresh StateDB + ControlPlaneApp) and idempotent re-ingestion.
    app2 = ControlPlaneApp(StateDB(db_path))
    with app2.db.write() as conn:
        ingest_verification_result(
            conn,
            res_to,
            step_payloads=load_step_event_payloads(app2.db.cas, res_to),
            base_sha=base_sha,
            now=t0,
        )

    cases_to = app2.test_failures.list_cases("demo", run_id=res_to.run_id)
    by_node = {c["nodeid"]: c for c in cases_to}
    assert any(c["phase"] == "collect" and "test_collect_err.py" in c["nodeid"] for c in cases_to)
    assert "tests/test_core.py::test_param[bad]" in by_node
    assert "tests/test_core.py::test_setup_err" in by_node
    assert by_node["tests/test_core.py::test_param[bad]"]["phase"] == "call"
    assert by_node["tests/test_core.py::test_param[bad]"]["traceback_truncated"] is True
    assert by_node["tests/test_core.py::test_param[bad]"]["occurrence_count"] == 1
    assert by_node["tests/test_core.py::test_setup_err"]["phase"] == "setup"

    # Secrets must be redacted everywhere; hanging test must NOT become a failure case.
    all_json = json.dumps(cases_to)
    assert "top_secret_pw" not in all_json
    assert "secret_tok_999" not in all_json
    assert "[REDACTED]" in all_json
    assert "test_hang_timeout" not in all_json

    # 4) Baseline control run on clean base_sha appends 'passed' without overwriting earlier failure or auto-closing.
    res_ctrl = app2.verifier.run_for_project(
        proj.spec,
        app2.plugins.get(proj.spec.adapter),
        aggregate_key="baseline-control",
        commit_sha=base_sha,
        mode="full",
        allow_reuse=False,
        now=t0 + 20.0,
    )
    assert res_ctrl.status == "passed"
    param_case_id = by_node["tests/test_core.py::test_param[bad]"]["case_id"]
    setup_case_id = by_node["tests/test_core.py::test_setup_err"]["case_id"]
    ctrl_detail = app2.test_failures.get_case("demo", param_case_id)
    assert ctrl_detail["status"] == "open"
    assert ctrl_detail["first_run_id"] == res_to.run_id
    assert [o["outcome"] for o in ctrl_detail["occurrences"]] == ["failed", "passed"]

    # 5) Fix assertion + fixture while KEEPING test_hang_timeout (30s); run managed targeted rerun via CLI!
    fix_sha = _commit(
        repo,
        {
            "tests/test_core.py": (
                "import time\n"
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def good_fixture():\n"
                "    return 42\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "@pytest.mark.parametrize('variant', ['ok', 'bad'])\n"
                "def test_param(variant):\n"
                "    assert True\n\n"
                "def test_setup_err(good_fixture):\n"
                "    assert good_fixture == 42\n\n"
                "def test_hang_timeout():\n"
                "    time.sleep(30)\n"
            )
        },
        "fix assertion and setup while leaving hang test in suite",
    )
    rc_rerun = cli_main(
        [
            "--db",
            str(db_path),
            "failures",
            "rerun",
            "--project",
            "demo",
            "--case-id",
            param_case_id,
            "--case-id",
            setup_case_id,
            "--commit",
            fix_sha,
        ]
    )
    assert rc_rerun == 0
    rerun_receipt = json.loads(capsys.readouterr().out)
    assert set(rerun_receipt["targeted_nodeids"]) == {
        "tests/test_core.py::test_param[bad]",
        "tests/test_core.py::test_setup_err",
    }
    op_id = rerun_receipt["operation"]["operation_id"]

    # Worker executes ONLY the 2 targeted tests (never runs the 30s hang test!).
    WorkerPool(app2, concurrency=1).run_once()
    assert app2.ops.get("demo", op_id).state == "succeeded"
    # Targeted rerun must NEVER satisfy authoritative full-CI lookup.
    assert app2.verifier.find_passing("demo", commit_sha=fix_sha) is None

    # 6) Resolve via CLI note command, then verify recurrence reopens case automatically.
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "failures",
                "note",
                param_case_id,
                "--project",
                "demo",
                "--note",
                "Fixed and verified via targeted rerun",
                "--resolve",
                "--commit",
                fix_sha,
            ]
        )
        == 0
    )
    resolved_out = json.loads(capsys.readouterr().out)
    assert resolved_out["case"]["status"] == "resolved"

    regress_sha = _commit(
        repo,
        {
            "tests/test_core.py": (
                "import pytest\n\n"
                "@pytest.mark.parametrize('variant', ['ok', 'bad'])\n"
                "def test_param(variant):\n"
                "    if variant == 'bad':\n"
                "        assert False, 'assertion_failed Bearer secret_tok_999 ' + ('Z' * 9000)\n"
            )
        },
        "reintroduce regression",
    )
    res_rec = app2.verifier.run_for_project(
        proj.spec,
        app2.plugins.get(proj.spec.adapter),
        aggregate_key="task:E2E-2",
        commit_sha=regress_sha,
        mode="full",
        allow_reuse=False,
        now=t0 + 60.0,
    )
    assert res_rec.status == "failed"
    recurred = app2.test_failures.get_case("demo", param_case_id)
    assert recurred["status"] == "open"
    assert recurred["recurrence_count"] == 1
    assert recurred["occurrence_count"] == 2

    # 7) Routine prune_terminal reclaims verification_runs and CAS while summaries remain readable.
    prune_stats = app2.db.prune_terminal(
        older_than_seconds=1.0,
        failed_older_than_seconds=1.0,
        min_grace_seconds=0.0,
        now=t0 + 2000.0,
    )
    assert prune_stats["pruned_verification_runs"] >= 1
    assert cli_main(["--db", str(db_path), "failures", "show", param_case_id, "--project", "demo"]) == 0
    after_prune = json.loads(capsys.readouterr().out)["case"]
    assert after_prune["nodeid"] == "tests/test_core.py::test_param[bad]"
    assert after_prune["raw_evidence_available"] is False
    assert after_prune["raw_evidence_status"] == "pruned"


def test_e2e_xdist_worker_crash_and_unknown_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("xdist")
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_crash.py": (
                "import os\n\n"
                "def test_healthy():\n"
                "    assert True\n\n"
                "def test_oom_or_segfault_sim():\n"
                "    os._exit(1)\n"
            )
        },
    )
    app, db_path = _make_app(
        tmp_path,
        repo,
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "tests/"],
        timeout_seconds=15.0,
    )
    proj = app.projects.get("demo")
    res = app.verifier.run_for_project(
        proj.spec,
        app.plugins.get(proj.spec.adapter),
        aggregate_key="task:CRASH-1",
        commit_sha=sha,
        mode="full",
        allow_reuse=False,
    )
    assert res.status == "failed"
    cases = app.test_failures.list_cases("demo", task_id="CRASH-1")
    assert [c["nodeid"] for c in cases] == ["tests/test_crash.py::test_oom_or_segfault_sim"]
    assert cases[0]["phase"] == "crash"

    # Historical/unobservable failure recorded as unknown fails closed on CLI rerun.
    rs = RunSpec(
        project_id="demo",
        aggregate_key="task:UNK-1",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/")),),
    )
    res_unk = app.verifier.record_external_result(
        proj.spec,
        rs,
        outcome="failed",
        reported_result={
            "commit_sha": sha,
            "plan_digest": rs.plan_digest,
            "status": "failed",
            "steps": [StepResult("unit", rs.commands[0].argv, -9, 600.0, timed_out=True).to_dict()],
        },
    )
    rc = cli_main(["--db", str(db_path), "failures", "rerun", "--project", "demo", "--run-id", res_unk.run_id])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert "refusing to fall back to full suite" in err["message"]
    assert app.dispatch("GET", "/v1/projects/demo/operations").body["operations"] == []


def test_e2e_capture_and_store_overhead_is_bounded(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    lines = ["import pytest\n"]
    for i in range(195):
        lines.append(f"def test_ok_{i:03d}():\n    assert {i} == {i}\n")
    for i in range(5):
        lines.append(f"def test_fail_{i:02d}():\n    assert {i} == -1, 'fail_{i}'\n")
    sha = _init_repo(repo, {"tests/test_perf.py": "\n".join(lines)})

    app, db_path = _make_app(
        tmp_path,
        repo,
        [sys.executable, "-m", "pytest", "-q", "tests/test_perf.py"],
        timeout_seconds=30.0,
    )
    proj = app.projects.get("demo")
    db_before = db_path.stat().st_size

    spec_off = RunSpec(
        project_id="demo",
        aggregate_key="perf-off",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(
            CheckCommand(
                "unit",
                (sys.executable, "-m", "pytest", "-q", "tests/test_perf.py"),
                env={"DCP_TEST_EVENTS_DISABLE": "1"},
            ),
        ),
        source_repo_path=str(repo),
    )
    t_off0 = time.monotonic()
    res_off = app.verifier.local_executor.execute("vr-perf-off", spec_off)
    dur_off = time.monotonic() - t_off0
    assert res_off.status == "failed"
    assert res_off.steps[0].test_summary is None

    spec_on = RunSpec(
        project_id="demo",
        aggregate_key="perf-on",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/test_perf.py")),),
        source_repo_path=str(repo),
    )
    t_on0 = time.monotonic()
    res_on = app.verifier.execute_spec(proj.spec, spec_on, allow_reuse=False)
    dur_on = time.monotonic() - t_on0
    assert res_on.status == "failed"
    st = res_on.steps[0]
    assert st.test_summary is not None
    assert st.test_summary["passed"] == 195
    assert st.test_summary["failed"] == 5
    assert st.test_events_cas_sha256 is not None

    cas_bytes = len(app.db.cas.get_bytes(st.test_events_cas_sha256))
    db_delta = db_path.stat().st_size - db_before
    overhead_sec = max(0.0, dur_on - dur_off)

    assert cas_bytes < 64 * 1024, f"unexpectedly large CAS payload: {cas_bytes} bytes"
    assert db_delta < 512 * 1024, f"unexpectedly large SQLite delta: {db_delta} bytes"
    assert overhead_sec < 3.0, f"unexpected capture runtime overhead: {overhead_sec:.3f}s"
