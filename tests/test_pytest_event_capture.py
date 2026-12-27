"""Tests for live incremental pytest/xdist failure event capture (CORE-320)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from dcp.core.test_events import (
    MAX_TRACEBACK_CHARS,
    compute_error_fingerprint,
    parse_pytest_events_dir,
    redact_sensitive_text,
)
from dcp.executors.docker_host import DockerHostExecutor
from dcp.executors.local_sandbox import LocalSandboxExecutor
from dcp.executors.pytest_events_runtime import (
    DOCKER_EVENTS_MOUNT,
    DOCKER_PLUGIN_MOUNT,
    PytestEventCapture,
    is_pytest_command,
)
from dcp.executors.workspace import WorkspaceManager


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
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    return sha


def _make_local_executor(tmp_path: Path) -> tuple[LocalSandboxExecutor, ContentStore]:
    cas = ContentStore(tmp_path / "cas")
    ws = WorkspaceManager(tmp_path / "ws")
    return LocalSandboxExecutor(ws, cas), cas


def test_is_pytest_command_detection() -> None:
    assert is_pytest_command(CheckCommand("t1", ("pytest", "-q")))
    assert is_pytest_command(CheckCommand("t2", (sys.executable, "-m", "pytest", "-q")))
    assert is_pytest_command(CheckCommand("t3", ("uv", "run", "pytest", "-n", "2")))
    assert is_pytest_command(CheckCommand("t4", ("sh", "-ec", "pytest -q tests/")))
    assert not is_pytest_command(CheckCommand("t5", ("ruff", "check", ".")))
    assert not is_pytest_command(CheckCommand("t6", (sys.executable, "-m", "unittest", "discover")))
    assert not is_pytest_command(
        CheckCommand("t7", ("pytest", "-q"), env={"DCP_TEST_EVENTS_DISABLE": "1"})
    )


def test_secret_redaction_and_fingerprint_stability() -> None:
    raw = (
        "Authorization: Bearer super_secret_token_999\n"
        "dsn=postgresql://admin:my_db_pass@db.internal:5432/app\n"
        "openai=sk-proj-1234567890abcdef1234\n"
        "claim=ct-0123456789abcdef\n"
        "api_key='live_secret_value_abc'\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvAIBADANBgkqhkiG\n-----END PRIVATE KEY-----\n"
        "safe_flag=None ok=True"
    )
    redacted = redact_sensitive_text(raw)
    for secret in (
        "super_secret_token_999",
        "my_db_pass",
        "sk-proj-1234567890abcdef1234",
        "ct-0123456789abcdef",
        "live_secret_value_abc",
        "MIIEvAIBADANBgkqhkiG",
    ):
        assert secret not in redacted
    assert "[REDACTED]" in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "safe_flag=None" in redacted

    fp1 = compute_error_fingerprint(
        "call",
        "AssertionError",
        "object at 0x7f12ab34 in /tmp/pytest-1/run at 2026-12-16T01:02:03Z pid=1234 foo.py:42",
    )
    fp2 = compute_error_fingerprint(
        "call",
        "AssertionError",
        "object at 0x9988ccdd in /tmp/pytest-9/run at 2026-12-16T09:08:07Z pid=9999 foo.py:88",
    )
    assert fp1 == fp2
    assert fp1.startswith("ef-")


def test_local_sandbox_timeout_kill_recovers_failures_and_separates_interrupted_not_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_git_repo(
        repo,
        {
            "tests/test_suite.py": (
                "import time\n"
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def broken_fixture():\n"
                "    raise RuntimeError('fixture_boom api_key=fixture_secret_999')\n\n"
                "def test_01_pass():\n"
                "    assert 1 + 1 == 2\n\n"
                "@pytest.mark.parametrize('case', ['alpha', 'beta'])\n"
                "def test_02_param_fail(case):\n"
                "    if case == 'beta':\n"
                "        assert False, 'bad_value Authorization: Bearer leak_token_12345 ' + ('X' * 10000)\n\n"
                "def test_03_setup_error(broken_fixture):\n"
                "    assert True\n\n"
                "def test_04_hang_until_kill():\n"
                "    time.sleep(30)\n\n"
                "def test_05_never_started():\n"
                "    assert True\n"
            )
        },
    )
    executor, cas = _make_local_executor(tmp_path)
    cmd = CheckCommand(
        name="unit",
        argv=(sys.executable, "-m", "pytest", "-q", "tests/test_suite.py"),
        timeout_seconds=3.5,
    )
    spec = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(cmd,),
        source_repo_path=str(repo),
    )

    res = executor.execute("vr-timeout-1", spec)
    assert res.status == "failed"
    step = res.steps[0]
    assert step.timed_out is True
    assert step.stop_reason == "timeout"
    assert step.test_events_cas_sha256 is not None
    assert step.test_events_cas_sha256 in res.all_cas_digests()

    summary = step.test_summary
    assert summary is not None
    assert summary["capture_status"] == "partial"
    assert summary["collected"] == 6
    assert summary["passed"] == 2  # test_01_pass + test_02_param_fail[alpha]
    assert summary["failed"] == 2
    assert summary["interrupted"] == 1
    assert summary["not_run"] == 1

    by_node = {f["nodeid"]: f for f in summary["failures"]}
    assert set(by_node.keys()) == {
        "tests/test_suite.py::test_02_param_fail[beta]",
        "tests/test_suite.py::test_03_setup_error",
    }
    assert by_node["tests/test_suite.py::test_02_param_fail[beta]"]["phase"] == "call"
    assert by_node["tests/test_suite.py::test_02_param_fail[beta]"]["traceback_truncated"] is True
    assert len(by_node["tests/test_suite.py::test_02_param_fail[beta]"]["traceback_excerpt"]) <= MAX_TRACEBACK_CHARS + 64
    assert by_node["tests/test_suite.py::test_03_setup_error"]["phase"] == "setup"

    # Secrets must never leak into summary or CAS payload.
    cas_payload = cas.get_json(step.test_events_cas_sha256)
    serialized = json.dumps({"summary": summary, "cas": cas_payload})
    assert "leak_token_12345" not in serialized
    assert "fixture_secret_999" not in serialized
    assert "[REDACTED]" in serialized

    # Hanging test is interrupted (never misclassified as failed); trailing test is not_run.
    assert [it["nodeid"] for it in summary["interrupted_tests"]] == [
        "tests/test_suite.py::test_04_hang_until_kill"
    ]
    assert cas_payload["not_run_nodeids"] == ["tests/test_suite.py::test_05_never_started"]

    # Round-trip StepResult serialization preserves test_summary and test_events_cas_sha256.
    roundtrip = StepResult.from_dict(step.to_dict())
    assert roundtrip.test_events_cas_sha256 == step.test_events_cas_sha256
    assert roundtrip.test_summary == step.test_summary
    assert StepResult.from_dict(roundtrip.to_dict()) == roundtrip


def test_collection_error_captured_with_exact_nodeid(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_git_repo(
        repo,
        {
            "tests/test_broken_import.py": "import nonexistent_module_xyz_999\n\ndef test_never(): pass\n",
        },
    )
    executor, _ = _make_local_executor(tmp_path)
    spec = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/test_broken_import.py")),),
        source_repo_path=str(repo),
    )
    res = executor.execute("vr-collect-1", spec)
    assert res.status == "failed"
    summary = res.steps[0].test_summary
    assert summary is not None
    assert summary["collect_errors"] == 1
    assert summary["failed"] == 1
    failure = summary["failures"][0]
    assert failure["phase"] == "collect"
    assert failure["failure_kind"] == "collect_error"
    assert "test_broken_import.py" in failure["nodeid"]


def test_xdist_parallel_timeout_and_worker_crash_recovery(tmp_path: Path) -> None:
    pytest.importorskip("xdist")
    repo = tmp_path / "repo"
    sha = _init_git_repo(
        repo,
        {
            "tests/test_xdist_timeout.py": (
                "import time\n\n"
                "def test_fast_pass():\n"
                "    assert True\n\n"
                "def test_fast_fail():\n"
                "    assert 1 == 2, 'xdist_boom'\n\n"
                "def test_slow_hang():\n"
                "    time.sleep(30)\n"
            ),
            "tests/test_xdist_crash.py": (
                "import os\n\n"
                "def test_ok():\n"
                "    assert True\n\n"
                "def test_crash_worker():\n"
                "    os._exit(1)\n"
            ),
        },
    )
    executor, _ = _make_local_executor(tmp_path)

    # 1) Parallel xdist timeout kill recovers exact failure without duplicate entries.
    spec_to = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(
            CheckCommand(
                "unit",
                (sys.executable, "-m", "pytest", "-q", "-n", "2", "tests/test_xdist_timeout.py"),
                timeout_seconds=6.0,
            ),
        ),
        source_repo_path=str(repo),
    )
    res_to = executor.execute("vr-xdist-to", spec_to)
    assert res_to.status == "failed"
    st_to = res_to.steps[0]
    assert st_to.timed_out is True
    assert st_to.test_summary is not None
    assert st_to.test_summary["capture_status"] == "partial"
    failed_nodes = [f["nodeid"] for f in st_to.test_summary["failures"]]
    assert failed_nodes == ["tests/test_xdist_timeout.py::test_fast_fail"]
    assert any(it["nodeid"] == "tests/test_xdist_timeout.py::test_slow_hang" for it in st_to.test_summary["interrupted_tests"])

    # 2) Worker crash (os._exit) captured via pytest_handlecrashitem.
    spec_cr = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(
            CheckCommand(
                "unit",
                (sys.executable, "-m", "pytest", "-q", "-n", "2", "tests/test_xdist_crash.py"),
                timeout_seconds=15.0,
            ),
        ),
        source_repo_path=str(repo),
    )
    res_cr = executor.execute("vr-xdist-cr", spec_cr)
    assert res_cr.status == "failed"
    st_cr = res_cr.steps[0]
    assert st_cr.test_summary is not None
    assert st_cr.test_summary["worker_crashes"] >= 1
    crash_failures = [f for f in st_cr.test_summary["failures"] if f["failure_kind"] == "worker_crash"]
    assert [f["nodeid"] for f in crash_failures] == ["tests/test_xdist_crash.py::test_crash_worker"]
    assert not any(
        it["nodeid"] == "tests/test_xdist_crash.py::test_crash_worker"
        for it in st_cr.test_summary["interrupted_tests"]
    )


def test_unknown_missing_events_and_torn_ndjson_line_tolerance(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    summary_unknown, payload_unknown = parse_pytest_events_dir(
        empty_dir, step_name="unit", exit_code=137, oom_killed=True
    )
    assert summary_unknown is not None and payload_unknown is not None
    assert summary_unknown["capture_status"] == "unknown"
    assert summary_unknown["unknown_reason"] == "no_events_captured"

    # Passing non-emitting step returns (None, None).
    summary_ok, payload_ok = parse_pytest_events_dir(empty_dir, step_name="noop", exit_code=0)
    assert summary_ok is None and payload_ok is None

    # Torn trailing line does not lose prior valid failure events.
    torn_dir = tmp_path / "torn"
    torn_dir.mkdir()
    (torn_dir / "events-main-1.ndjson").write_text(
        json.dumps({"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0}) + "\n"
        + json.dumps({
            "schema": 1,
            "event": "test_report",
            "nodeid": "tests/a.py::test_one",
            "phase": "call",
            "outcome": "failed",
            "worker": "main",
            "attempt": 1,
            "ts": 2.0,
            "exc_type": "AssertionError",
            "message": "boom",
            "traceback": "assert False",
        }) + "\n"
        + '{"schema":1,"event":"test_start","nodeid":"tests/a.py::test_trun',
        encoding="utf-8",
    )
    summary_torn, _ = parse_pytest_events_dir(torn_dir, step_name="unit", exit_code=-9, timed_out=True)
    assert summary_torn is not None
    assert summary_torn["capture_status"] == "partial"
    assert summary_torn["malformed_lines"] == 1
    assert summary_torn["failed_nodeids"] == ["tests/a.py::test_one"]


def test_non_pytest_step_and_nested_pytest_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_git_repo(
        repo,
        {
            "tests/test_outer.py": (
                "import os, subprocess, sys\n\n"
                "def test_spawns_inner_failing_pytest(tmp_path):\n"
                "    inner = tmp_path / 'test_inner.py'\n"
                "    inner.write_text('def test_inner_fail():\\n    assert False\\n', encoding='utf-8')\n"
                "    proc = subprocess.run([sys.executable, '-m', 'pytest', '-q', str(inner)], capture_output=True)\n"
                "    assert proc.returncode == 1\n"
            )
        },
    )
    executor, _ = _make_local_executor(tmp_path)
    spec = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="local_sandbox",
        commands=(
            CheckCommand("lint", (sys.executable, "-c", "print('clean')")),
            CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/test_outer.py")),
        ),
        source_repo_path=str(repo),
    )
    res = executor.execute("vr-nested-1", spec)
    assert res.status == "passed"
    lint_step, unit_step = res.steps
    assert lint_step.test_summary is None
    assert lint_step.test_events_cas_sha256 is None
    assert unit_step.test_summary is not None
    assert unit_step.test_summary["capture_status"] == "complete"
    assert unit_step.test_summary["passed"] == 1
    assert unit_step.test_summary["failed"] == 0


def test_docker_host_event_mounts_and_post_container_removal_survival(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    ws = WorkspaceManager(tmp_path / "ws")
    cmd = CheckCommand(
        "unit",
        ("pytest", "-q", "tests/"),
        env={"PYTEST_ADDOPTS": "-x", "PYTHONPATH": "/custom/lib"},
        timeout_seconds=5.0,
    )
    docker_exec = DockerHostExecutor(ws, cas, docker_bin="docker")

    # Without event_capture, build_docker_argv stays completely unchanged.
    argv_plain = docker_exec.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=cmd,
        container_name="dcp-plain",
        run_id="vr-1",
    )
    assert DOCKER_PLUGIN_MOUNT not in " ".join(argv_plain)
    assert DOCKER_EVENTS_MOUNT not in " ".join(argv_plain)

    # With PytestEventCapture, mounts read-only plugin + writable host events outside tmpfs.
    with PytestEventCapture(cmd) as cap:
        argv_ev = docker_exec.build_docker_argv(
            image="python:3.12-slim",
            source_dir=tmp_path,
            shared_cache_dir=None,
            cmd=cmd,
            container_name="dcp-ev",
            run_id="vr-2",
            event_capture=cap,
        )
        assert f"{cap.plugin_dir}:{DOCKER_PLUGIN_MOUNT}:ro" in argv_ev
        assert f"{cap.events_dir}:{DOCKER_EVENTS_MOUNT}:rw" in argv_ev
        assert f"PYTHONPATH=/custom/lib:{DOCKER_PLUGIN_MOUNT}" in argv_ev
        assert "PYTEST_ADDOPTS=-x -p _dcp_pytest_events" in argv_ev
        assert f"DCP_TEST_EVENTS_DIR={DOCKER_EVENTS_MOUNT}" in argv_ev

    # Simulate container kill + docker rm -f: host-mounted NDJSON survives and populates StepResult!
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'run':\n"
        "    for i, a in enumerate(args):\n"
        "        if a == '-v' and i + 1 < len(args) and ':/dcp-pytest-events:rw' in args[i + 1]:\n"
        "            host_dir = args[i + 1].split(':', 1)[0]\n"
        "            with open(os.path.join(host_dir, 'events-gw0-99.ndjson'), 'w', encoding='utf-8') as f:\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'session_start', 'worker': 'gw0', 'ts': 1.0}) + '\\n')\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'test_report', 'nodeid': 'tests/t.py::test_oom', "
        "'phase': 'call', 'outcome': 'failed', 'worker': 'gw0', 'attempt': 1, 'ts': 2.0, "
        "'exc_type': 'AssertionError', 'message': 'docker_fail', 'traceback': 'E assert 0'}) + '\\n')\n"
        "    sys.exit(137)\n"
        "elif args and args[0] == 'inspect':\n"
        "    print('true')\n"
        "    sys.exit(0)\n"
        "elif args and args[0] == 'rm':\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    os.chmod(fake_docker, 0o755)

    repo = tmp_path / "repo"
    sha = _init_git_repo(repo, {"README.md": "ok\n"})
    docker_sim = DockerHostExecutor(ws, cas, docker_bin=str(fake_docker))
    spec = RunSpec(
        project_id="proj",
        aggregate_key="agg",
        commit_sha=sha,
        executor="docker_host",
        docker_image="python:3.12-slim",
        commands=(cmd,),
        source_repo_path=str(repo),
    )
    res = docker_sim.execute("vr-docker-oom", spec)
    assert res.status == "failed"
    step = res.steps[0]
    assert step.oom_killed is True
    assert step.test_events_cas_sha256 is not None
    assert step.test_summary is not None
    assert step.test_summary["capture_status"] == "partial"
    assert step.test_summary["failed_nodeids"] == ["tests/t.py::test_oom"]


@pytest.mark.parametrize("xdist", [False, True])
def test_collection_hook_internal_error_captures_redacted_cause_without_failing_a_node(tmp_path, xdist):
    if xdist:
        pytest.importorskip("xdist")
    repo = tmp_path / "repo"
    sha = _init_git_repo(repo, {
        "conftest.py": (
            "def pytest_collection_finish(session):\n"
            "    raise ConnectionRefusedError('service unavailable password=secret_value')\n"
        ),
        "test_sample.py": "def test_not_started(): assert False\n",
    })
    executor, cas = _make_local_executor(tmp_path)
    options = ("-n", "2") if xdist else ()
    cmd = CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", *options), timeout_seconds=20)
    plan = RunSpec("proj", "agg", sha, "local_sandbox", (cmd,), source_repo_path=str(repo))
    result = executor.execute("vr-internal", plan)
    step, = result.steps
    assert result.status == "failed" and step.exit_code == 3
    summary = step.test_summary
    assert summary["failed"] == 0 and not summary["failed_nodeids"]
    assert summary["internal_error"]["message"].startswith("ConnectionRefusedError: service unavailable")
    payload = cas.get_json(step.test_events_cas_sha256)
    assert "secret_value" not in str(payload) and "[REDACTED]" in str(payload)


def test_internal_error_preserves_worker_root_cause_and_forbids_checkpoint(tmp_path):
    from dcp.pipeline.checkpoint_resume import compute_file_level_checkpoint, resumed_step_events_ok

    records = [
        {"event": "session_start", "worker": "controller", "xdist_mode": "controller"},
        {"event": "collection_batch", "nodeids": ["a.py::test_a", "b.py::test_b"]},
        {"event": "test_report", "phase": "call", "outcome": "passed", "nodeid": "a.py::test_a"},
        {"event": "internal_error", "worker": "controller", "message": "KeyError: worker"},
        {"event": "internal_error", "worker": "gw0", "message": "OSError: broken token=privateValue"},
        {"event": "session_finish", "worker": "controller", "exitstatus": 3},
    ]
    (tmp_path / "events-test.ndjson").write_text("".join(json.dumps(r) + "\n" for r in records))
    summary, payload = parse_pytest_events_dir(tmp_path, step_name="unit", exit_code=3)
    assert summary["internal_error"] == {"worker": "gw0", "message": "OSError: broken token=[REDACTED]"}
    assert summary["capture_status"] == "complete" and summary["not_run"] == 1 and not summary["failed"]
    assert compute_file_level_checkpoint(summary, payload) is None
    assert not resumed_step_events_ok(StepResult("unit", ("pytest",), 0, 1, test_summary=summary))
