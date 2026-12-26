"""End-to-end and fail-closed tests for host-side live-events & pytest checkpoint resume (PIPE-343)."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.schema import canonical_text
from dcp.executors.docker_host import DockerHostExecutor
from dcp.executors.pytest_events_runtime import DOCKER_EVENTS_MOUNT, DOCKER_PLUGIN_MOUNT, PytestEventCapture
from dcp.executors.workspace import WorkspaceManager
from dcp.pipeline.targeted_rerun import rewrite_command_for_targeted_nodeids
from dcp.pipeline.verification_summary import unpack_summary
from dcp.server import ControlPlaneApp


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "DCP Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_app(
    tmp_path: Path,
    repo: Path,
    commands: list[dict[str, Any]],
    *,
    db_path: Path | None = None,
) -> tuple[ControlPlaneApp, Path]:
    eff_db = db_path or (tmp_path / "state.sqlite3")
    app = ControlPlaneApp(StateDB(eff_db))
    spec = ProjectSpec(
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
                "commands": commands,
            }
        },
    )
    try:
        app.projects.register(spec)
    except Exception:
        app.projects.update_config(spec)
    return app, eff_db


def _write_ndjson(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, separators=(",", ":")) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _insert_running_prior_run(
    app: ControlPlaneApp,
    plan: RunSpec,
    *,
    run_id: str,
    owner_id: str | None = None,
    boot_epoch: str = "b-old-boot",
    tree_shas: dict[str, str] | None = None,
    created_at: float = 100.0,
) -> None:
    eff_owner = owner_id if owner_id is not None else app.workspaces.owner_id
    summary: dict[str, Any] = {
        "run_id": run_id,
        "project_id": plan.project_id,
        "aggregate_key": plan.aggregate_key,
        "commit_sha": plan.commit_sha,
        "executor": plan.executor,
        "status": "running",
        "steps": [],
        "plan_digest": plan.plan_digest,
        "fail_fast": plan.fail_fast,
        "mode": "full",
        "reasons": list(plan.reasons),
        "owner_id": eff_owner,
        "boot_epoch": boot_epoch,
        "lane_cmd_digests": {c.name: c.cmd_digest for c in plan.commands},
    }
    if tree_shas:
        summary["lane_tree_shas"] = dict(tree_shas)
    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
            "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'running', ?, NULL, ?, ?, ?, ?)",
            (
                plan.project_id,
                run_id,
                plan.aggregate_key,
                plan.commit_sha,
                plan.executor,
                canonical_text(summary),
                eff_owner,
                boot_epoch,
                created_at,
                created_at,
            ),
        )


def _read_run_summary(app: ControlPlaneApp, run_id: str) -> dict[str, Any]:
    with app.db.read() as conn:
        row = conn.execute(
            "SELECT summary_json FROM verification_runs WHERE project_id = 'demo' AND run_id = ?",
            (run_id,),
        ).fetchone()
    assert row is not None
    return unpack_summary(row["summary_json"], app.db.cas)


def test_e2e_sigkill_harvest_and_file_level_checkpoint_resume(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    in_b_marker = tmp_path / "in_b.marker"
    kill_flag = tmp_path / "kill_in_b.flag"
    kill_flag.write_text("1", encoding="utf-8")

    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\n"
                "from pathlib import Path\n"
                "import pytest\n\n"
                "def _log(tag):\n"
                "    with Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8') as f:\n"
                "        f.write(tag + '\\n')\n\n"
                "def test_a_pass():\n"
                "    _log('test_a_pass')\n"
                "    assert 1 + 1 == 2\n\n"
                "@pytest.mark.skip(reason='intentional skip')\n"
                "def test_a_skip():\n"
                "    assert False\n\n"
                "@pytest.mark.xfail(reason='expected xfail')\n"
                "def test_a_xfail():\n"
                "    assert False\n"
            ),
            "tests/test_b.py": (
                "import os, time\n"
                "from pathlib import Path\n\n"
                "def _log(tag):\n"
                "    with Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8') as f:\n"
                "        f.write(tag + '\\n')\n\n"
                "def test_b_first():\n"
                "    _log('test_b_first')\n"
                "    Path(os.environ['DCP_IN_B_MARKER']).write_text('started', encoding='utf-8')\n"
                "    if Path(os.environ['DCP_KILL_FLAG']).exists():\n"
                "        time.sleep(60)\n"
                "    assert True\n\n"
                "def test_b_second():\n"
                "    _log('test_b_second')\n"
                "    assert True\n"
            ),
            "tests/test_c.py": (
                "import os\n"
                "from pathlib import Path\n\n"
                "def test_c_pass():\n"
                "    with Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8') as f:\n"
                "        f.write('test_c_pass\\n')\n"
                "    assert True\n"
            ),
        },
    )

    cmd_cfg = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "input_paths": ["tests"],
        "env": {
            "DCP_TEST_LOG": str(log_file),
            "DCP_IN_B_MARKER": str(in_b_marker),
            "DCP_KILL_FLAG": str(kill_flag),
        },
        "timeout_seconds": 30.0,
    }
    app1, db_path = _make_app(tmp_path, repo, [cmd_cfg])
    spec = app1.projects.get("demo").spec
    plugin = app1.plugins.get(spec.adapter)
    plan = app1.verifier.build_run_spec(spec, plugin, aggregate_key="task:T-1", commit_sha=sha, mode="full")
    app1.db.close()

    # Run #1 in a separate process group and SIGKILL it mid-run while test_b_first is in-flight!
    runner_script = (
        "from pathlib import Path\n"
        "from dcp.core.db import StateDB\n"
        "from dcp.server import ControlPlaneApp\n"
        "import sys\n"
        "app = ControlPlaneApp(StateDB(Path(sys.argv[1])))\n"
        "spec = app.projects.get('demo').spec\n"
        "plugin = app.plugins.get(spec.adapter)\n"
        "app.verifier.run_for_project(spec, plugin, aggregate_key='task:T-1', commit_sha=sys.argv[2], mode='full')\n"
    )
    child_env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-c", runner_script, str(db_path), sha],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not in_b_marker.exists():
            assert proc.poll() is None, f"child exited early: {proc.stderr.read().decode()}"
            assert time.monotonic() < deadline, "timed out waiting for test_b_first to start"
            time.sleep(0.05)
        # Wait briefly so test_b_first's test_start NDJSON line is flushed, then hard SIGKILL the process group!
        time.sleep(0.15)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5.0)

    # Restart: fresh ControlPlaneApp on the same SQLite DB & workspace directory.
    app2 = ControlPlaneApp(StateDB(db_path))
    try:
        with app2.db.read() as conn:
            running_rows = conn.execute(
                "SELECT run_id, status FROM verification_runs WHERE project_id = 'demo'"
            ).fetchall()
        assert len(running_rows) == 1
        rid1 = str(running_rows[0]["run_id"])
        assert running_rows[0]["status"] == "running"

        # Verify NDJSON files live under <workspace_dir>/live-events/<run_id>/<lane>/events (NOT /tmp).
        lane_dir = app2.workspaces.live_events_dir(rid1, "unit")
        events_dir = lane_dir / "events"
        plugin_dir = lane_dir / "plugin"
        assert events_dir.is_dir()
        assert app2.workspaces.root in events_dir.parents
        ndjson_files = list(events_dir.glob("events-*.ndjson"))
        assert len(ndjson_files) >= 1
        assert stat.S_IMODE(app2.workspaces.live_events_root.stat().st_mode) == 0o755
        assert stat.S_IMODE(lane_dir.parent.stat().st_mode) == 0o755
        assert stat.S_IMODE(lane_dir.stat().st_mode) == 0o755
        assert stat.S_IMODE(plugin_dir.stat().st_mode) == 0o755
        assert stat.S_IMODE(events_dir.stat().st_mode) == 0o777
        assert stat.S_IMODE((plugin_dir / "_dcp_pytest_events.py").stat().st_mode) == 0o644

        # Startup reconciliation harvests live events into CAS, records resume_checkpoints, and cleans disk!
        reconcile = app2.verifier.reconcile_running_runs()
        assert reconcile == {"active_run_ids": [], "interrupted_run_ids": [rid1]}
        assert not app2.workspaces.live_events_run_dir(rid1).exists()
        assert app2.workspaces.disk_usage_bytes()["live_events"] == 0

        sum1 = _read_run_summary(app2, rid1)
        assert sum1["status"] == "failed"
        assert sum1["error"] == "interrupted_by_restart"
        assert "resume_checkpoints" in sum1
        cp = sum1["resume_checkpoints"]["unit"]
        assert cp["lane"] == "unit"
        assert cp["completed_test_files"] == ["tests/test_a.py"]
        assert cp["remaining_test_files"] == ["tests/test_b.py", "tests/test_c.py"]
        assert cp["collected_count"] == 6
        assert cp["completed_nodeids_count"] == 3
        assert cp["cmd_digest"] == plan.commands[0].cmd_digest
        assert cp["tree_sha"] is not None
        prior_ev_sha = cp["events_cas_sha256"]
        assert prior_ev_sha in app2.db.active_cas_digests()

        # Aggressive CAS GC must preserve the harvested checkpoint payload!
        app2.db.cas.sweep(pinned_provider=app2.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
        assert app2.db.cas.exists(prior_ev_sha)
        harvested_doc = app2.db.cas.get_json(prior_ev_sha)
        assert "tests/test_a.py::test_a_pass" in harvested_doc["passed_nodeids"]
        assert "tests/test_a.py::test_a_skip" in harvested_doc["skipped_nodeids"]
        assert "tests/test_a.py::test_a_xfail" in harvested_doc["xfail_nodeids"]

        # Re-run execute_spec for the EXACT same commit & plan: MUST ONLY run test_b + test_c (NOT test_a!).
        kill_flag.unlink()
        log_file.write_text("", encoding="utf-8")
        res2 = app2.verifier.execute_spec(spec, plan)
        assert res2.status == "passed"
        assert res2.run_id != rid1
        assert len(res2.steps) == 1
        assert res2.steps[0].argv == plan.commands[0].argv

        executed_tags = [ln.strip() for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert "test_a_pass" not in executed_tags
        assert executed_tags == ["test_b_first", "test_b_second", "test_c_pass"]

        # Verify full dual-segment provenance in summary & evidence CAS, and zero leftover live-events dirs.
        sum2 = _read_run_summary(app2, res2.run_id)
        rcp = sum2["resumed_checkpoints"]["unit"]
        assert rcp["from_run_id"] == rid1
        assert rcp["prior_events_cas_sha256"] == prior_ev_sha
        assert rcp["resumed_events_cas_sha256"] == res2.steps[0].test_events_cas_sha256
        assert rcp["completed_test_files_count"] == 1
        assert rcp["resumed_test_files_count"] == 2
        assert rcp["completed_test_files"] == ["tests/test_a.py"]
        assert rcp["resumed_test_files"] == ["tests/test_b.py", "tests/test_c.py"]
        assert res2.evidence_cas_sha256 is not None
        ev_doc = app2.db.cas.get_json(res2.evidence_cas_sha256)
        assert ev_doc["resumed_checkpoints"]["unit"] == rcp
        assert list(app2.workspaces.live_events_root.iterdir()) == []
        assert app2.workspaces.disk_usage_bytes()["live_events"] == 0

        # Both segment event payloads survive CAS GC.
        app2.db.cas.sweep(pinned_provider=app2.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
        assert app2.db.cas.exists(prior_ev_sha)
        assert app2.db.cas.exists(res2.steps[0].test_events_cas_sha256)

        # Canonical lane_cache entry was recorded with original cmd_digest & argv, so sibling commit reuses it!
        sha2 = _commit(repo, {"README.md": "docs only\n"}, "unrelated docs change")
        plan2 = app2.verifier.build_run_spec(spec, plugin, aggregate_key="task:T-2", commit_sha=sha2, mode="full")
        log_file.write_text("", encoding="utf-8")
        res3 = app2.verifier.execute_spec(spec, plan2)
        assert res3.status == "passed"
        assert res3.steps[0].cached is True
        assert res3.steps[0].reused_from_run_id == res2.run_id
        assert res3.steps[0].argv == plan.commands[0].argv
        assert log_file.read_text(encoding="utf-8") == ""
    finally:
        app2.db.close()


def test_docker_host_uses_workspace_live_events_and_cleans_up(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas")
    ws = WorkspaceManager(tmp_path / "ws")
    seen_mounts_file = tmp_path / "docker_mounts.json"

    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'run':\n"
        "    mounts = [args[i + 1] for i, a in enumerate(args) if a == '-v' and i + 1 < len(args)]\n"
        f"    open({str(seen_mounts_file)!r}, 'w').write(json.dumps(mounts))\n"
        "    for m in mounts:\n"
        f"        if m.endswith(':{DOCKER_EVENTS_MOUNT}:rw'):\n"
        "            host_ev = m.split(':', 1)[0]\n"
        "            with open(os.path.join(host_ev, 'events-main-1.ndjson'), 'w') as f:\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'session_start', 'worker': 'main', 'ts': 1.0}) + '\\n')\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'collection_batch', 'nodeids': ['tests/t.py::test_ok'], 'ts': 1.1}) + '\\n')\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'test_report', 'nodeid': 'tests/t.py::test_ok', 'phase': 'call', 'outcome': 'passed', 'ts': 1.2}) + '\\n')\n"
        "                f.write(json.dumps({'schema': 1, 'event': 'session_finish', 'exitstatus': 0, 'ts': 1.3}) + '\\n')\n"
        "    sys.exit(0)\n"
        "elif args and args[0] == 'inspect':\n"
        "    print('false')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    os.chmod(fake_docker, 0o755)

    repo = tmp_path / "repo"
    sha = _init_repo(repo, {"tests/t.py": "def test_ok(): assert True\n"})
    docker_exec = DockerHostExecutor(ws, cas, docker_bin=str(fake_docker))
    spec = RunSpec(
        project_id="proj",
        aggregate_key="task:D-1",
        commit_sha=sha,
        executor="docker_host",
        docker_image="python:3.12-slim",
        commands=(CheckCommand("unit", ("pytest", "-q", "tests/")),),
        source_repo_path=str(repo),
    )

    res = docker_exec.execute("vr-docker-1", spec)
    assert res.status == "passed"
    mounts = json.loads(seen_mounts_file.read_text(encoding="utf-8"))
    expected_lane = ws.live_events_dir("vr-docker-1", "unit")
    assert f"{expected_lane / 'plugin'}:{DOCKER_PLUGIN_MOUNT}:ro" in mounts
    assert f"{expected_lane / 'events'}:{DOCKER_EVENTS_MOUNT}:rw" in mounts
    # Cleaned up immediately after finalize()
    assert not ws.live_events_run_dir("vr-docker-1").exists()
    assert list(ws.live_events_root.iterdir()) == []


def test_fail_closed_prior_test_failure_and_unrecovered_failure_never_resume(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b\\n')\n"
                "    assert True\n"
            ),
        },
    )
    cmd_cfg = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "env": {"DCP_TEST_LOG": str(log_file)},
    }
    app, _ = _make_app(tmp_path, repo, [cmd_cfg])
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:F-1", commit_sha=sha, mode="full")

    # Case A: Run interrupted after a test failure occurred in file A -> NO checkpoint created!
    rid_fail = "vr-interrupted-with-failure"
    _insert_running_prior_run(app, plan, run_id=rid_fail, created_at=100.0)
    ev_dir = app.workspaces.live_events_dir(rid_fail, "unit") / "events"
    _write_ndjson(
        ev_dir / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"], "ts": 1.1},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {
                "schema": 1,
                "event": "test_report",
                "nodeid": "tests/test_a.py::test_a",
                "phase": "call",
                "outcome": "failed",
                "attempt": 1,
                "exc_type": "AssertionError",
                "message": "boom",
                "traceback": "assert False",
                "ts": 1.3,
            },
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )
    app.verifier.reconcile_running_runs(now=110.0)
    assert not app.workspaces.live_events_run_dir(rid_fail).exists()
    sum_fail = _read_run_summary(app, rid_fail)
    assert "resume_checkpoints" not in sum_fail

    res_full = app.verifier.execute_spec(spec, plan, now=120.0)
    assert res_full.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res_full.run_id)

    # Case B: Real unrecovered test failure precedes a clean restart interruption -> MUST NOT resume!
    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
            "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
            "VALUES ('demo', 'vr-real-fail', 'task:F-1', ?, 'local_sandbox', 'failed', ?, NULL, ?, 'b-old', 200.0, 200.0)",
            (
                sha,
                canonical_text(
                    {
                        "run_id": "vr-real-fail",
                        "project_id": "demo",
                        "commit_sha": sha,
                        "status": "failed",
                        "error": "failed:unit(rc=1,1.0s)",
                        "plan_digest": plan.plan_digest,
                        "steps": [StepResult("unit", plan.commands[0].argv, 1, 1.0).to_dict()],
                    }
                ),
                app.workspaces.owner_id,
            ),
        )
    rid_restart = "vr-restart-after-real-fail"
    _insert_running_prior_run(app, plan, run_id=rid_restart, created_at=210.0)
    ev_dir2 = app.workspaces.live_events_dir(rid_restart, "unit") / "events"
    _write_ndjson(
        ev_dir2 / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"], "ts": 1.1},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )
    app.verifier.reconcile_running_runs(now=220.0)
    assert "resume_checkpoints" in _read_run_summary(app, rid_restart)

    log_file.write_text("", encoding="utf-8")
    res_after = app.verifier.execute_spec(spec, plan, now=230.0)
    assert res_after.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res_after.run_id)
    app.db.close()


@pytest.mark.parametrize("failure_mode", ["timeout", "oom", "cancelled"])
def test_fail_closed_timeout_oom_and_cancel_never_resume(tmp_path: Path, failure_mode: str) -> None:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b\\n')\n"
                "    assert True\n"
            ),
        },
    )
    cmd_cfg = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "env": {"DCP_TEST_LOG": str(log_file)},
    }
    app, _ = _make_app(tmp_path, repo, [cmd_cfg])
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:N-1", commit_sha=sha, mode="full")

    ev_sha = app.db.cas.put_json({"collected_nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]}).sha256
    if failure_mode == "timeout":
        step = StepResult("unit", plan.commands[0].argv, -9, 5.0, timed_out=True, stop_reason="timeout")
        err = "timeout:unit(5.0s/5s)"
    elif failure_mode == "oom":
        step = StepResult("unit", plan.commands[0].argv, 137, 2.0, oom_killed=True, oom_target="container")
        err = "oom/container:unit(rc=137,2.0s)"
    else:
        step = StepResult("unit", plan.commands[0].argv, -9, 1.0, cancelled=True, stop_reason="cancelled")
        err = "cancelled_by_request"

    # Even if a bogus resume_checkpoints dict were somehow present, non-restart error must never resume!
    summary = {
        "run_id": f"vr-{failure_mode}",
        "project_id": "demo",
        "commit_sha": sha,
        "status": "failed",
        "error": err,
        "plan_digest": plan.plan_digest,
        "steps": [step.to_dict()],
        "resume_checkpoints": {
            "unit": {
                "lane": "unit",
                "events_cas_sha256": ev_sha,
                "completed_test_files": ["tests/test_a.py"],
                "remaining_test_files": ["tests/test_b.py"],
                "collected_count": 2,
                "completed_nodeids_count": 1,
                "tree_sha": None,
                "cmd_digest": plan.commands[0].cmd_digest,
            }
        },
    }
    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
            "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
            "VALUES ('demo', ?, 'task:N-1', ?, 'local_sandbox', 'failed', ?, NULL, ?, 'b-old', 100.0, 100.0)",
            (f"vr-{failure_mode}", sha, canonical_text(summary), app.workspaces.owner_id),
        )

    res = app.verifier.execute_spec(spec, plan, now=110.0)
    assert res.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res.run_id)
    app.db.close()


def test_fail_closed_different_commit_or_plan_digest_never_resumes(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    sha1 = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b\\n')\n"
                "    assert True\n"
            ),
        },
    )
    sha2 = _commit(repo, {"README.md": "new commit\n"}, "second commit")
    cmd_cfg = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "env": {"DCP_TEST_LOG": str(log_file)},
    }
    app, _ = _make_app(tmp_path, repo, [cmd_cfg])
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan1 = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:C-1", commit_sha=sha1, mode="full")

    rid = "vr-clean-restart"
    _insert_running_prior_run(app, plan1, run_id=rid, created_at=100.0)
    ev_dir = app.workspaces.live_events_dir(rid, "unit") / "events"
    _write_ndjson(
        ev_dir / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"], "ts": 1.1},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )
    app.verifier.reconcile_running_runs(now=110.0)

    # 1. Different commit_sha -> runs full lane
    plan_other_commit = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:C-2", commit_sha=sha2, mode="full")
    res_other_commit = app.verifier.execute_spec(spec, plan_other_commit, now=120.0)
    assert res_other_commit.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res_other_commit.run_id)

    # 2. Same commit_sha, different plan_digest (different timeout/env) -> runs full lane
    log_file.write_text("", encoding="utf-8")
    modified_cmd = replace(plan1.commands[0], timeout_seconds=123.0)
    plan_other_digest = replace(plan1, commands=(modified_cmd,))
    assert plan_other_digest.plan_digest != plan1.plan_digest
    res_other_plan = app.verifier.execute_spec(spec, plan_other_digest, now=130.0)
    assert res_other_plan.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res_other_plan.run_id)
    app.db.close()


def test_fail_closed_partial_file_and_teardown_interrupt_stay_remaining(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a1():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a1\\n')\n"
                "    assert True\n"
                "def test_a2():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a2\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b\\n')\n"
                "    assert True\n"
            ),
        },
    )
    cmd_cfg = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "env": {"DCP_TEST_LOG": str(log_file)},
    }
    app, _ = _make_app(tmp_path, repo, [cmd_cfg])
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:P-1", commit_sha=sha, mode="full")

    # Scenario 1: Only 1 of 2 tests in test_a.py finished before crash.
    rid1 = "vr-partial-file"
    _insert_running_prior_run(app, plan, run_id=rid1, created_at=100.0)
    ev_dir1 = app.workspaces.live_events_dir(rid1, "unit") / "events"
    _write_ndjson(
        ev_dir1 / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {
                "schema": 1,
                "event": "collection_batch",
                "nodeids": ["tests/test_a.py::test_a1", "tests/test_a.py::test_a2", "tests/test_b.py::test_b"],
                "ts": 1.1,
            },
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a1", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a1", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a1", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a2", "attempt": 1, "ts": 1.5},
        ],
    )
    app.verifier.reconcile_running_runs(now=110.0)
    cp1 = _read_run_summary(app, rid1)["resume_checkpoints"]["unit"]
    assert cp1["completed_test_files"] == []
    assert cp1["remaining_test_files"] == ["tests/test_a.py", "tests/test_b.py"]
    assert cp1["completed_nodeids_count"] == 0

    # Scenario 2: test_a2 emitted passed(call) but was killed during teardown (no test_finish) -> still interrupted!
    rid2 = "vr-teardown-interrupt"
    _insert_running_prior_run(app, plan, run_id=rid2, created_at=120.0)
    ev_dir2 = app.workspaces.live_events_dir(rid2, "unit") / "events"
    _write_ndjson(
        ev_dir2 / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {
                "schema": 1,
                "event": "collection_batch",
                "nodeids": ["tests/test_a.py::test_a1", "tests/test_a.py::test_a2", "tests/test_b.py::test_b"],
                "ts": 1.1,
            },
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a1", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a1", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a1", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a2", "attempt": 1, "ts": 1.5},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a2", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.6},
            # Missing test_finish for test_a2 -> killed during teardown!
        ],
    )
    app.verifier.reconcile_running_runs(now=130.0)
    cp2 = _read_run_summary(app, rid2)["resume_checkpoints"]["unit"]
    assert cp2["completed_test_files"] == []
    assert cp2["remaining_test_files"] == ["tests/test_a.py", "tests/test_b.py"]

    # Retry MUST run all 3 tests because completed_test_files is empty!
    res = app.verifier.execute_spec(spec, plan, now=140.0)
    assert res.status == "passed"
    assert log_file.read_text(encoding="utf-8").splitlines() == ["a1", "a2", "b"]
    assert "resumed_checkpoints" not in _read_run_summary(app, res.run_id)
    app.db.close()


def test_fail_closed_non_pytest_ambiguous_shell_and_selector_preservation(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\nimport pytest\n"
                "def test_b_fast():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b_fast\\n')\n"
                "    assert True\n"
                "@pytest.mark.slow\n"
                "def test_b_slow():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a').write('b_slow\\n')\n"
                "    assert False, 'slow test must stay filtered out'\n"
            ),
        },
    )

    # 1. Selector preservation keeps -m/-k on resume, rejects ambiguous pipes & --lf.
    cmd_sel = CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "-m", "not slow", "tests/"))
    rw_sel = rewrite_command_for_targeted_nodeids(cmd_sel, ("tests/test_b.py",), preserve_selectors=True)
    assert rw_sel is not None
    assert "-m" in rw_sel.argv and "not slow" in rw_sel.argv
    assert rw_sel.argv[-2:] == ("--", "tests/test_b.py")

    assert rewrite_command_for_targeted_nodeids(
        CheckCommand("u", ("sh", "-ec", "pytest tests/ | cat")),
        ("tests/test_b.py",),
        preserve_selectors=True,
    ) is None
    assert rewrite_command_for_targeted_nodeids(
        CheckCommand("u", ("pytest", "--lf", "tests/")),
        ("tests/test_b.py",),
        preserve_selectors=True,
    ) is None

    # 2. Ambiguous shell + non-pytest lanes fall back cleanly to full execution!
    commands = [
        {"name": "lint", "cmd": [sys.executable, "-c", "print('lint ok')"]},
        {
            "name": "ambiguous",
            "cmd": ["sh", "-ec", f"{sys.executable} -m pytest -q tests/test_a.py && {sys.executable} -m pytest -q tests/test_b.py -k fast"],
            "env": {"DCP_TEST_LOG": str(log_file)},
        },
        {
            "name": "unit",
            "cmd": [sys.executable, "-m", "pytest", "-q", "-m", "not slow", "tests/"],
            "env": {"DCP_TEST_LOG": str(log_file)},
        },
    ]
    app, _ = _make_app(tmp_path, repo, commands)
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:S-1", commit_sha=sha, mode="full")

    rid = "vr-mixed-lanes"
    _insert_running_prior_run(app, plan, run_id=rid, created_at=100.0)
    for lane in ("ambiguous", "unit"):
        ev_dir = app.workspaces.live_events_dir(rid, lane) / "events"
        _write_ndjson(
            ev_dir / "events-main-1.ndjson",
            [
                {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
                {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b_fast"], "ts": 1.1},
                {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
                {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
                {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
                {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b_fast", "attempt": 1, "ts": 1.5},
            ],
        )
    app.verifier.reconcile_running_runs(now=110.0)

    res = app.verifier.execute_spec(spec, plan, now=120.0)
    assert res.status == "passed"
    sum2 = _read_run_summary(app, res.run_id)
    # Only `unit` resumed (preserving `-m "not slow"`, so `test_b_slow` never ran!);
    # `ambiguous` fell back cleanly to full execution; `lint` ran normally without live-events.
    assert set(sum2["resumed_checkpoints"].keys()) == {"unit"}
    tags = log_file.read_text(encoding="utf-8").splitlines()
    assert "b_slow" not in tags
    # `ambiguous` ran both a & b_fast (1x 'a', 1x 'b_fast'); `unit` ran only b_fast (0x 'a', 1x 'b_fast').
    assert tags.count("a") == 1
    assert tags.count("b_fast") == 2
    app.db.close()


def test_fail_closed_resumed_lane_failure_marks_run_failed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": "def test_a(): assert True\n",
            "tests/test_b.py": "def test_b(): assert 1 == 2, 'real_failure_in_b'\n",
        },
    )
    app, _ = _make_app(
        tmp_path,
        repo,
        [{"name": "unit", "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"], "input_paths": ["tests"]}],
    )
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:RF-1", commit_sha=sha, mode="full")
    tree_shas = app.verifier._lane_tree_shas(spec, plan)

    rid = "vr-resume-will-fail"
    _insert_running_prior_run(app, plan, run_id=rid, tree_shas=tree_shas, created_at=100.0)
    ev_dir = app.workspaces.live_events_dir(rid, "unit") / "events"
    _write_ndjson(
        ev_dir / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"], "ts": 1.1},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )
    app.verifier.reconcile_running_runs(now=110.0)

    res = app.verifier.execute_spec(spec, plan, now=120.0)
    assert res.status == "failed"
    assert res.steps[0].passed is False
    assert "resumed_checkpoints" not in _read_run_summary(app, res.run_id)
    with app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM lane_cache").fetchone()[0] == 0
    cases = app.test_failures.list_cases("demo", run_id=res.run_id)
    assert [c["nodeid"] for c in cases] == ["tests/test_b.py::test_b"]
    app.db.close()


def test_cleanup_stale_runs_and_startup_reconcile_order_and_db_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(
        repo,
        {
            "tests/test_a.py": "def test_a(): assert True\n",
            "tests/test_b.py": "def test_b(): assert True\n",
        },
    )
    app, _ = _make_app(
        tmp_path,
        repo,
        [{"name": "unit", "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"]}],
    )
    spec = app.projects.get("demo").spec
    plugin = app.plugins.get(spec.adapter)
    plan = app.verifier.build_run_spec(spec, plugin, aggregate_key="task:O-1", commit_sha=sha, mode="full")

    # 1. Active locked PytestEventCapture dir and active_run_ids dir are protected; orphan dir is swept!
    orphan_dir = app.workspaces.live_events_dir("vr-orphan-untracked", "unit") / "events"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    (orphan_dir / "events-main-1.ndjson").write_text("{}\n", encoding="utf-8")

    protected_dir = app.workspaces.live_events_dir("vr-active-remote", "unit") / "events"
    protected_dir.mkdir(parents=True, exist_ok=True)

    cmd = CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/"))
    with PytestEventCapture(cmd, event_root=app.workspaces.live_events_dir("vr-locked-local", "unit")) as cap:
        assert cap.events_dir is not None and cap.events_dir.is_dir()
        removed = app.workspaces.cleanup_stale_runs(max_age_seconds=0.0, active_run_ids={"vr-active-remote"})
        assert removed == 1
        assert not app.workspaces.live_events_run_dir("vr-orphan-untracked").exists()
        assert app.workspaces.live_events_run_dir("vr-active-remote").is_dir()
        assert app.workspaces.live_events_run_dir("vr-locked-local").is_dir()
    assert not app.workspaces.live_events_run_dir("vr-locked-local").exists()

    # 2. DB failure during reconcile_running_runs rolls back publication pins AND preserves live-events on disk!
    rid_rb = "vr-rollback-case"
    _insert_running_prior_run(app, plan, run_id=rid_rb, created_at=100.0)
    ev_rb = app.workspaces.live_events_dir(rid_rb, "unit") / "events"
    _write_ndjson(
        ev_rb / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {"schema": 1, "event": "collection_batch", "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"], "ts": 1.1},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {"schema": 1, "event": "test_report", "nodeid": "tests/test_a.py::test_a", "phase": "call", "outcome": "passed", "attempt": 1, "ts": 1.3},
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )
    with app.db.write() as conn:
        conn.execute(
            "CREATE TRIGGER abort_reconcile BEFORE UPDATE ON verification_runs "
            "WHEN new.run_id = 'vr-rollback-case' BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        app.verifier.reconcile_running_runs(now=110.0)
    assert app.workspaces.live_events_run_dir(rid_rb).is_dir()
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
    with app.db.write() as conn:
        conn.execute("DROP TRIGGER abort_reconcile")

    # 3. reconcile_on_startup harvests dead run FIRST, then sweeps remaining orphan dirs cleanly!
    monkeypatch.setattr(app.verifier.docker_executor, "list_managed_containers", lambda: {"containers": []})
    report = app.reconcile_on_startup()
    assert report["interrupted_running_runs"] == [rid_rb]
    assert report["stale_workspaces_removed"] >= 1  # swept vr-active-remote (not active in DB!)
    assert not app.workspaces.live_events_run_dir(rid_rb).exists()
    assert not app.workspaces.live_events_run_dir("vr-active-remote").exists()
    assert app.workspaces.disk_usage_bytes()["live_events"] == 0
    assert _read_run_summary(app, rid_rb)["resume_checkpoints"]["unit"]["completed_test_files"] == ["tests/test_a.py"]
    app.db.close()
