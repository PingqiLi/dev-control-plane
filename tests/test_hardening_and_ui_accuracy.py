"""Regression tests for P0/P1/P2 DCP hardening and TaskBoard Web UI accuracy."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core import (
    Authenticator,
    ProjectSpec,
    StateDB,
    TaskSpec,
    ValidationError,
)
from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.executors import (
    DockerHostExecutor,
    DockerLimits,
    HostBudget,
    HostCapacityGate,
    WorkspaceManager,
)
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.ui import render_board_page


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_selector_repo(root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")
    files = {
        "pyproject.toml": "[project]\nname='acme'\n",
        "src/acme/research/dedup.py": "def guard(): return True\n",
        "src/acme/research/conductor.py": "from acme.research.dedup import guard\n",
        # Direct importer with alphabetically LATE filename (must beat 1-hop & stem mirror!)
        "tests/integration/research/test_zzz_direct_pg.py": "from acme.research.dedup import guard\n",
        "tests/integration/research/test_zzy_direct_pg.py": "import acme.research.dedup\n",
        # 1-hop importer with alphabetically EARLY filename
        "tests/integration/research/test_aaa_hop_pg.py": "from acme.research.conductor import guard\n",
        # Stem mirror with alphabetically EARLY filename
        "tests/integration/research/test_aab_dedup_mirror_pg.py": "def test_stem(): assert True\n",
        "tests/governance_ci/test_policy.py": "def test_g(): assert True\n",
    }
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return root, _git(root, "rev-parse", "HEAD")


def test_p0_selector_tunes_integration_xdist_and_preserves_tiered_priority_and_lane_overrides(tmp_path: Path) -> None:
    repo, sha = _init_selector_repo(tmp_path / "repo")
    spec = ProjectSpec(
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
                "docker_image": "acme-verify:py312",
                "pytest_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q"],
                "pytest_integration_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q"],
                "full_pytest_integration_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q", "--maxfail=50"],
                "max_targeted_integration_tests": 2,
                "lane_timeouts": {"integration": 900.0, "governance": 180.0},
                "full_lane_timeouts": {"integration": 7200.0},
                "lane_resources": {
                    "integration": {"cpus": "4.0", "memory": "10g", "pg_cpus": "2.0", "pg_memory": "4g"},
                    "governance": {"cpus": "2.0", "memory": "4g"},
                },
                "full_lane_resources": {
                    "integration": {"cpus": "4.0", "memory": "12g", "pg_tmpfs_size": "3g"},
                },
            }
        },
    )
    prov = PythonMonorepoVerifyProvider()
    rs = prov.build_run_spec(
        spec,
        aggregate_key="pr:tier",
        commit_sha=sha,
        changed_files=("src/acme/research/dedup.py",),
        mode="targeted",
    )
    cmds = {c.name: c for c in rs.commands}
    integ = cmds["integration"]
    # 1. Strict tiered priority: BOTH direct reverse-importers beat alphabetically-earlier 1-hop & stem!
    assert "tests/integration/research/test_zzz_direct_pg.py" in integ.argv
    assert "tests/integration/research/test_zzy_direct_pg.py" in integ.argv
    assert "tests/integration/research/test_aaa_hop_pg.py" not in integ.argv
    assert "tests/integration/research/test_aab_dedup_mirror_pg.py" not in integ.argv
    assert any(r.startswith("targeted_integration_tiers:") for r in rs.reasons)
    # 2. Both targeted integration files fit the serial execution budget.
    assert "-n" not in integ.argv
    # 3. Per-lane timeout & resource overrides applied cleanly
    assert integ.timeout_seconds == 900.0
    assert integ.cpus == "4.0"
    assert integ.memory == "10g"
    assert cmds["governance"].timeout_seconds == 180.0
    assert cmds["governance"].memory == "4g"

    # 4. When direct hits exceed cap, explicit `direct_truncated` reason is emitted
    spec_cap1 = ProjectSpec(
        **{
            **spec.__dict__,
            "config": {"verify": {**spec.config["verify"], "max_targeted_integration_tests": 1}},
        }
    )
    rs_cap1 = prov.build_run_spec(
        spec_cap1,
        aggregate_key="pr:cap1",
        commit_sha=sha,
        changed_files=("src/acme/research/dedup.py",),
        mode="targeted",
    )
    assert "targeted_integration_direct_truncated:1" in rs_cap1.reasons

    # 5. Full mode resolves `full_pytest_integration_argv`, `full_lane_timeouts`, and `full_lane_resources`
    rs_full = prov.build_run_spec(spec, aggregate_key="sched:full", commit_sha=sha, changed_files=(), mode="full")
    full_integ = next(c for c in rs_full.commands if c.name == "integration")
    assert "--maxfail=50" in full_integ.argv
    assert full_integ.timeout_seconds == 7200.0
    assert full_integ.memory == "12g"
    assert full_integ.pg_tmpfs_size == "3g"


def test_full_governance_trigger_promotes_governance_lane_budgets_only(tmp_path: Path) -> None:
    repo, sha = _init_selector_repo(tmp_path / "repo")
    base_verify = {
        "repo_path": str(repo),
        "strategy": "python_monorepo",
        "governance_dir": "tests/governance_ci",
        "core_governance_tests": ["tests/governance_ci/test_policy.py"],
        "full_governance_prefixes": ["scripts/governance_ratchet.json", "tests/governance_ci/_"],
        "executor": "docker_host",
        "docker_image": "acme-verify:py312",
        "pytest_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q"],
        "pytest_governance_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q"],
        "full_pytest_governance_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q", "--tb=short"],
        "lane_timeouts": {"fast": 600.0, "integration": 900.0, "governance": 300.0},
        "full_lane_timeouts": {"fast": 3600.0, "integration": 5400.0, "governance": 900.0},
        "lane_resources": {
            "fast": {"cpus": "2.0", "memory": "5g"},
            "integration": {"cpus": "2.0", "memory": "6g"},
            "governance": {"cpus": "1.0", "memory": "1g"},
        },
        "full_lane_resources": {
            "fast": {"cpus": "4.0", "memory": "12g"},
            "integration": {"cpus": "4.0", "memory": "12g"},
            "governance": {"cpus": "2.0", "memory": "4g"},
        },
    }
    spec = ProjectSpec(
        project_id="acme",
        provider="github",
        host="github.com",
        repository_id="1",
        repository_slug="org/acme",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": base_verify},
    )
    prov = PythonMonorepoVerifyProvider()

    # 1. Ordinary targeted change runs only core governance tests in the compact governance container.
    rs_normal = prov.build_run_spec(
        spec,
        aggregate_key="task:ordinary",
        commit_sha=sha,
        changed_files=("src/acme/research/dedup.py",),
        mode="targeted",
    )
    normal_cmds = {c.name: c for c in rs_normal.commands}
    assert normal_cmds["governance"].argv[-1] == "tests/governance_ci/test_policy.py"
    assert "--tb=short" not in normal_cmds["governance"].argv
    assert normal_cmds["governance"].cpus == "1.0"
    assert normal_cmds["governance"].memory == "1g"
    assert normal_cmds["governance"].timeout_seconds == 300.0

    # 2. Targeted change hitting full_governance_trigger runs the full governance_dir with full governance
    # resources/timeout/argv while keeping other targeted lanes on targeted budgets.
    rs_full_gov = prov.build_run_spec(
        spec,
        aggregate_key="task:full-gov",
        commit_sha=sha,
        changed_files=("src/acme/research/dedup.py", "scripts/governance_ratchet.json"),
        mode="targeted",
    )
    fg_cmds = {c.name: c for c in rs_full_gov.commands}
    assert "full_governance_trigger:scripts/governance_ratchet.json" in rs_full_gov.reasons
    assert fg_cmds["governance"].argv[-1] == "tests/governance_ci"
    assert "--tb=short" in fg_cmds["governance"].argv
    assert fg_cmds["governance"].cpus == "2.0"
    assert fg_cmds["governance"].memory == "4g"
    assert fg_cmds["governance"].timeout_seconds == 900.0
    assert fg_cmds["integration"].cpus == "2.0"
    assert fg_cmds["integration"].memory == "6g"
    assert fg_cmds["integration"].timeout_seconds == 900.0

    # 3. Missing full governance overrides cleanly fall back to ordinary governance budgets.
    fallback_spec = ProjectSpec(
        **{
            **spec.__dict__,
            "config": {
                "verify": {
                    **base_verify,
                    "full_pytest_governance_argv": None,
                    "full_lane_timeouts": {"integration": 5400.0},
                    "full_lane_resources": {"integration": {"cpus": "4.0", "memory": "12g"}},
                }
            },
        }
    )
    rs_fallback = prov.build_run_spec(
        fallback_spec,
        aggregate_key="task:fallback-gov",
        commit_sha=sha,
        changed_files=("scripts/governance_ratchet.json",),
        mode="targeted",
    )
    fb_gov = next(c for c in rs_fallback.commands if c.name == "governance")
    assert fb_gov.argv[-1] == "tests/governance_ci"
    assert "--tb=short" not in fb_gov.argv
    assert fb_gov.cpus == "1.0"
    assert fb_gov.memory == "1g"
    assert fb_gov.timeout_seconds == 300.0


def test_p1_cas_head_tail_preserves_small_exact_and_keeps_both_ends_on_overflow(tmp_path: Path) -> None:
    cas = ContentStore(tmp_path / "cas", max_object_bytes=4096)

    # 1. Under cap: byte-for-byte identical, truncated=False
    small = b"START\n" + b"x" * 1000 + b"\nFINAL_SUMMARY_OK"
    ref_small, trunc_small, tail_small = cas.put_stream(io.BytesIO(small), strategy="head_tail")
    assert trunc_small is False
    assert ref_small is not None
    assert cas.get_bytes(ref_small.sha256) == small
    assert "FINAL_SUMMARY_OK" in tail_small

    # 2. Over cap: keeps BOTH head and trailing failure summary, strictly <= cap!
    big = b"HEADER_SESSION_INFO\n" + (b"." * 12000) + b"\nFAILED tests/test_x.py::test_boom - AssertionError\n"
    ref_big, trunc_big, tail_big = cas.put_stream(io.BytesIO(big), strategy="head_tail", head_bytes=512)
    assert trunc_big is True
    assert ref_big is not None
    stored = cas.get_bytes(ref_big.sha256)
    assert len(stored) <= 4096
    assert stored.startswith(b"HEADER_SESSION_INFO\n")
    assert b"DCP log truncated: raw=" in stored
    assert b"FAILED tests/test_x.py::test_boom - AssertionError" in stored
    assert "test_boom" in tail_big

    # 3. Tiny cap under default head strategy NEVER exceeds cap
    ref_tiny, trunc_tiny, _ = cas.put_stream(io.BytesIO(b"abcdef"), max_bytes=2, strategy="head")
    assert trunc_tiny is True and ref_tiny is not None
    assert len(cas.get_bytes(ref_tiny.sha256)) <= 2
    with pytest.raises(ValidationError):
        cas.put_stream(io.BytesIO(b"abc"), max_bytes=0)


def test_p1_capacity_gate_fifo_blocking_and_cancel(tmp_path: Path) -> None:
    gate = HostCapacityGate(
        tmp_path / "cap.sqlite3",
        HostBudget(host_id="test-host", max_cpu_cores=4.0, max_memory_mb=16384),
    )
    l1 = gate.acquire("l1", owner="w1", cpu_cores=2.0, memory_mb=12288)

    # Second lane needs 12 GiB -> blocks until l1 releases!
    acquired_t: list[tuple[object, float]] = []

    def _waiter() -> None:
        acquired_t.append(
            gate.acquire_blocking("l2", owner="w2", cpu_cores=2.0, memory_mb=12288, poll_interval=0.05)
        )

    th = threading.Thread(target=_waiter, daemon=True)
    th.start()
    time.sleep(0.15)
    assert acquired_t == []
    gate.release(l1.lease_id, cleanup_verified=True)
    th.join(timeout=3.0)
    assert len(acquired_t) == 1
    l2, wait_s = acquired_t[0]
    assert l2 is not None
    assert wait_s >= 0.1

    # Third lane cancelled while waiting returns None cleanly without acquiring
    cancel_evt = threading.Event()
    cancel_res: list[tuple[object, float]] = []

    def _cancelled_waiter() -> None:
        cancel_res.append(
            gate.acquire_blocking(
                "l3",
                owner="w3",
                cpu_cores=2.0,
                memory_mb=12288,
                cancel_event=cancel_evt,
                poll_interval=0.05,
            )
        )

    th2 = threading.Thread(target=_cancelled_waiter, daemon=True)
    th2.start()
    time.sleep(0.1)
    cancel_evt.set()
    th2.join(timeout=3.0)
    assert cancel_res[0][0] is None
    gate.release("l2", cleanup_verified=True)

    # Fourth: single-lane request exceeding total host budget is explicitly rejected (never under-booked!)
    with pytest.raises(ValidationError):
        gate.acquire_blocking("l-huge", owner="w4", cpu_cores=2.0, memory_mb=32768)
    with pytest.raises(ValidationError):
        gate.acquire_blocking("l-nan", owner="w5", cpu_cores=float("nan"), memory_mb=1024)


def test_p1_docker_executor_oom_pg_detection_timeout_vs_cancel_and_owner_reaper(
    tmp_path: Path, monkeypatch
) -> None:
    ws = WorkspaceManager(tmp_path / "ws")
    cas = ContentStore(tmp_path / "cas")
    ex = DockerHostExecutor(ws, cas, limits=DockerLimits(max_container_cpus="4.0", max_container_memory="12g"))

    # 1. Verify clamping + secondary /tmp cap + owner/role/boot_epoch labels + no `--rm`
    cmd = CheckCommand(
        name="integration",
        argv=("pytest", "-q"),
        needs_postgres=True,
        cpus="99.0",
        memory="64g",
        tmpfs_size="4g",
    )
    argv = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=cmd,
        container_name="dcp-c1",
        run_id="vr-1",
        pg_sidecar_name="dcp-pg-1",
    )
    assert "--rm" not in argv
    assert argv[argv.index("--cpus") + 1] == "4.0"
    assert argv[argv.index("--memory") + 1] == "12g"
    assert "/dcp-pytest-tmp:rw,nosuid,nodev,exec,size=4g" in argv
    assert "/tmp:rw,nosuid,nodev,exec,size=512m" in argv
    assert f"dcp.owner={ws.owner_id}" in argv
    assert "dcp.role=test" in argv
    assert f"dcp.boot_epoch={ex.boot_epoch}" in argv

    # 2. PG sidecar OOM detected even when test container itself was NOT OOMKilled!
    rm_calls: list[list[str]] = []
    docker_runs = []
    operation_id = "verify:ci:abcdef123456"

    def fake_run(args, **_kwargs):
        if args[1] == "run":
            docker_runs.append(args)
        if args[1] == "inspect":
            target = args[-1]
            return SimpleNamespace(returncode=0, stdout="true\n" if "dcp-pg-" in target else "false\n", stderr="")
        if args[1] == "rm":
            rm_calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class FakePopen:
        def __init__(self, *_a, **_kw):
            docker_runs.append(_a[0])
            self.stdout = io.BytesIO(b"psycopg OperationalError: server closed the connection\n")
            self.stderr = io.BytesIO(b"")
            self._rc = 1

        def poll(self):
            return self._rc

        def wait(self, timeout=None):
            return self._rc

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    step, _ = ex._run_one(
        operation_id,
        0,
        cmd,
        default_image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cancel_event=None,
    )
    assert step.passed is False
    assert step.oom_killed is True
    assert step.oom_target == "postgres"
    assert step.stop_reason is None
    assert "oom/postgres:integration" in step.failure_summary()
    import re
    assert len(docker_runs) == 2
    for run in docker_runs:
        name = run[run.index("--name") + 1]
        assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
        assert f"dcp.run_id={operation_id}" in run
        assert any(name in call for call in rm_calls)
    assert ex._sidecar_container_name("postgres", operation_id, 0, "tok", 0) != ex._sidecar_container_name(
        "postgres", operation_id + "-another", 0, "tok", 0)

    # 2b. Verify parse_cpus rejects nan/inf and StepResult preserves old positional arg semantics!
    from dcp.core.contracts import StepResult
    from dcp.executors.docker_host import parse_cpus

    for bad_cpu in ("nan", "inf", "-inf", "0", "-1"):
        with pytest.raises(ValidationError):
            parse_cpus(bad_cpu)
    pos_step = StepResult("unit", ("pytest",), 0, 1.0, False, True)
    assert pos_step.timed_out is False
    assert pos_step.truncated is True
    assert pos_step.cancelled is False
    assert pos_step.passed is True

    # 3. Owner-scoped orphan container reconciliation preserves active runs & current boot, reaps stale dead ones
    reaped_calls: list[list[str]] = []

    def fake_ps_run(args, **_kwargs):
        if args[1] == "ps":
            assert f"label=dcp.owner={ws.owner_id}" in args
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    f"cid-dead-1\tvr-old\ttest\tb-old-epoch\n"
                    f"cid-active-2\tvr-running\ttest\tb-old-epoch\n"
                    f"cid-curr-3\tvr-now\ttest\t{ex.boot_epoch}\n"
                ),
                stderr="",
            )
        if args[1] == "rm":
            reaped_calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_ps_run)
    rep = ex.reconcile_orphan_containers(active_run_ids={"vr-running"})
    assert rep["reaped"] == ["cid-dead-1"]
    assert {p["id"] for p in rep["preserved"]} == {"cid-active-2", "cid-curr-3"}
    assert reaped_calls == [["docker", "rm", "-f", "cid-dead-1"]]


def test_p1_workspace_warm_pool_lives_in_warm_dir_and_service_lock_is_exclusive(tmp_path: Path) -> None:
    repo = tmp_path / "src-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    sha = _git(repo, "rev-parse", "HEAD")

    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=1)
    assert ws.owner_id.startswith("dcp-")
    # Restarting WorkspaceManager on same root loads the exact same owner_id!
    ws2 = WorkspaceManager(tmp_path / "ws", warm_pool_size=1)
    assert ws2.owner_id == ws.owner_id

    with ws.ephemeral_checkout(project_id="demo", source_repo=repo, commit_sha=sha) as prep:
        assert prep.work_dir.parent == ws.warm_dir
        assert prep.used_warm_pool is False
    usage = ws.disk_usage_bytes()
    assert usage["ephemeral_runs"] == 0
    assert usage["warm_pool"] > 0
    assert usage["total"] >= usage["warm_pool"]

    # Second checkout reuses warm slot in warm-worktrees/
    with ws.ephemeral_checkout(project_id="demo", source_repo=repo, commit_sha=sha) as prep2:
        assert prep2.used_warm_pool is True
        assert prep2.work_dir.parent == ws.warm_dir

    # Service lock is strictly exclusive
    with ws.service_lock():
        with pytest.raises(ValidationError):
            with ws2.service_lock():
                pass

    assert ws.drain_warm_pool() == 1
    assert ws.disk_usage_bytes()["warm_pool"] == 0


def test_p2_skip_ci_requires_dedicated_scope_and_records_prior_verify_status(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "T")
    (work / "README.md").write_text("v1\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "main")
    base_sha = _git(work, "rev-parse", "HEAD")

    (work / "README.md").write_text("v2\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "update")
    _git(work, "push", "origin", "HEAD:refs/staging/test-skip")
    head_sha = _git(work, "rev-parse", "HEAD")

    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "worker-no-skip",
                    "token_env": "TOK_NOSKIP",
                    "projects": ["demo"],
                    "scopes": ["deliver:submit", "verify:run", "operations:read"],
                },
                {
                    "name": "operator-with-skip",
                    "token_env": "TOK_SKIP",
                    "projects": ["demo"],
                    "scopes": ["deliver:submit", "deliver:skip_ci", "verify:run", "operations:read"],
                },
            ]
        },
        environ={"TOK_NOSKIP": "worker-token-no-skip-12345", "TOK_SKIP": "operator-token-skip-67890"},
    )
    app = ControlPlaneApp(StateDB(tmp_path / "skip.sqlite3"), auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="1",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {"repo_path": str(bare), "executor": "local_sandbox", "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                "merge": {"local_only": True, "allow_authorized_skip_ci": True, "target_branch": "main"},
            },
        )
    )

    payload = json.dumps(
        {"commit_sha": head_sha, "expected_base_sha": base_sha, "skip_ci_reason": "emergency doc fix"}
    ).encode()

    # 1. Normal `deliver:submit` token WITHOUT `deliver:skip_ci` is rejected with 403!
    r_denied = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=payload,
        headers={"authorization": "Bearer worker-token-no-skip-12345"},
    )
    assert r_denied.status == 403
    assert "deliver:skip_ci" in r_denied.body["message"]

    # 2. Principal WITH `deliver:skip_ci` succeeds and auto-links `prior_verify: not_run`
    r_ok = app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=payload,
        headers={"authorization": "Bearer operator-token-skip-67890"},
    )
    assert r_ok.status == 202
    assert r_ok.body["skip_ci_attestation"]["prior_verify"]["status"] == "not_run"

    # 3. Execute deliver and verify `skip_ci_attestation` survives on op result
    pool = WorkerPool(app)
    pool.run_once("w1")
    op = app.ops.get("demo", r_ok.body["operation"]["operation_id"])
    assert op.state == "succeeded"
    assert op.result["ci_mode"] == "skip_ci_authorized"
    assert op.result["skip_ci_attestation"]["prior_verify"]["status"] == "not_run"


def test_taskboard_dag_integrity_and_web_ui_status_accuracy(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "ui-acc.sqlite3")
    app = ControlPlaneApp(db)
    cat_inline = {
        "version": "test-v1",
        "groups": [
            {
                "id": "G",
                "code": "GOAL",
                "name": "Core Goal",
                "nodes": [
                    {"id": "N-DONE", "code": "G-01", "weight": 6, "earned": 6, "issues": [10]},
                    # Bound to BOTH gh-20 (awaiting) and gh-21 (ready) -> PARTIAL, MUST NOT inflate awaiting_weight!
                    {"id": "N-PART", "code": "G-02", "weight": 4, "earned": 0, "issues": [20, 21]},
                    # Bound ONLY to gh-22 (awaiting) -> FULLY LANDED awaiting!
                    {"id": "N-FULL", "code": "G-03", "weight": 2, "earned": 0, "issues": [22]},
                    # Bound ONLY to gh-23 (escalated signoff pending) -> ALSO landed awaiting signoff!
                    {"id": "N-SIGN", "code": "G-04", "weight": 3, "earned": 0, "issues": [23]},
                ],
            }
        ],
    }
    spec = ProjectSpec(
        project_id="demo",
        provider="github",
        host="github.com",
        repository_id="1",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "goal_catalog": {"inline": cat_inline},
            "review": {"post_land": {
                "batch_size": 2,
                "manual_acceptance_tasks": ["gh-20"],
                "human_signoff_items": ["N-SIGN"],
            }},
        },
    )
    app.projects.register(spec)
    app.tasks.add_task("demo", TaskSpec(task_id="gh-20", title="Upstream awaiting", priority=20, context={"issue_number": 20}))
    app.tasks.claim_task("demo", "gh-20", owner_thread="old-worker-1", harness="codex")
    app.tasks.complete_task("demo", "gh-20")
    # Downstream gh-21 depends on gh-20 (initially ready because gh-20 was done)
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="gh-21", title="Downstream task", priority=20, depends_on=("gh-20",), context={"issue_number": 21}),
    )
    assert app.tasks.get("demo", "gh-21").state == "ready"
    # Now gh-20 reverts to awaiting_acceptance -> gh-21 MUST be demoted to pending & excluded from next_ready_tasks!
    app.tasks.mark_awaiting_acceptance("demo", "gh-20")
    assert app.tasks.get("demo", "gh-21").state == "pending"
    assert [t.task_id for t in app.tasks.next_ready_tasks("demo")] == []

    # Add gh-22 (fully landed awaiting), gh-23 (escalated signoff pending), gh-24 (blocked with stale rework_priority)
    app.tasks.add_task("demo", TaskSpec(task_id="gh-22", title="Landed awaiting", priority=20, context={"issue_number": 22}))
    app.tasks.mark_awaiting_acceptance("demo", "gh-22")
    app.tasks.add_task("demo", TaskSpec(task_id="gh-23", title="Signoff pending", priority=20, context={"issue_number": 23}))
    app.tasks.escalate_task(
        "demo",
        "gh-23",
        reason="AI passed",
        signoff_pending={"node_ids": ["N-SIGN"], "summaries": ["looks good"]},
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="gh-24", title="Blocked rework", priority=20, context={"rework_priority": True}),
    )
    app.tasks.block_task("demo", "gh-24", reason="waiting external env")

    # Simulate legacy DB anomaly right before render: gh-21 stuck in 'ready' despite unmet dep gh-20,
    # and gh-20 carrying stale owner_thread in awaiting_acceptance
    with db.write() as conn:
        conn.execute("UPDATE tasks SET owner_thread = 'stale-owner' WHERE task_id = 'gh-20'")
        conn.execute("UPDATE tasks SET state = 'ready' WHERE task_id = 'gh-21'")
    assert "gh-21" not in [t.task_id for t in app.tasks.next_ready_tasks("demo")]

    # Seed degraded AI acceptance report (one reviewer failed) + 12 finished ops + 1 older uncertain op
    app.db.kv_cas_put(
        "demo",
        "acceptance_review",
        "latest",
        {
            "applied_at": 1_700_000_000.0,
            "reviewers": [
                {"id": "claude_opus_high", "model": "claude-opus", "effort": "high", "ok": False, "error": "429"},
                {"id": "gemini_neon_high", "model": "gemini-neon", "effort": "high", "ok": True, "error": None},
            ],
            "settlements": {"gh-10": {"action": "accepted"}},
            "out_of_scope_proposals": [{"severity": "P0", "source": "gemini", "title": "Fix bug", "detail": "now"}],
            "auto_enqueued_proposals": ["review-abc"],
        },
    )
    # Create an old uncertain op PLUS 42 newer succeeded ops so uncertain falls past limit=40!
    app.ops.submit(
        project_id="demo",
        operation_id="op-old-unc",
        aggregate_key="pr:old",
        kind="deliver",
        payload={},
        authority={"principal": "test"},
    )
    c_old = app.ops.claim_next(worker_id="w1")
    app.ops.finish("demo", "op-old-unc", c_old.claim_token or "", outcome="uncertain", error="timeout_unknown")
    for i in range(42):
        oid = f"op-hist-{i:02d}"
        app.ops.submit(
            project_id="demo",
            operation_id=oid,
            aggregate_key=f"pr:{i}",
            kind="deliver",
            payload={},
            authority={"principal": "test"},
        )
        c_i = app.ops.claim_next(worker_id="w1")
        app.ops.finish(
            "demo",
            oid,
            c_i.claim_token or "",
            outcome="succeeded",
            result={
                "ci_mode": "skip_ci_authorized",
                "skip_ci_attestation": {"prior_verify": {"status": "not_run"}},
                "merge": {"commit_subject": f"feat: item {i}"},
            },
        )

    # Render live board via _handle_ui_board
    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    html_doc = resp.raw_bytes.decode("utf-8")

    # 1. Honest awaiting_weight: N-FULL (2) + N-SIGN (3) = 5pt; N-PART (4pt) stays partial, NOT inflated!
    assert "已合入，待验收 5 分，尚未计入 40.0%" in html_doc
    assert "另有 4 分部分已合入" in html_doc
    # 2. Failed reviewer honestly shown as degraded single-path, NOT silently hidden behind '+'!
    assert "降级单路；失败：claude-opus:high" in html_doc
    # 3. OOS block heading reflects real P0/P1 auto-enqueue behavior (never says "不自动建任务")
    assert "不自动建任务" not in html_doc
    assert "P0/P1 自动入队，P2 仅作参考" in html_doc
    assert "已自动入队 1 条" in html_doc
    # 4. Blocked gh-24 does NOT show `返工高优` chip!
    assert 'data-task-id="gh-24"' in html_doc
    gh24_chunk = html_doc.split('data-task-id="gh-24"')[1].split("</article>")[0]
    assert "返工高优" not in gh24_chunk
    # 5. gh-21 (ready with unmet dep gh-20) does NOT get `可立即开工` chip and warns upstream unmet!
    gh21_chunk = html_doc.split('data-task-id="gh-21"')[1].split("</article>")[0]
    assert "可立即开工" not in gh21_chunk
    assert "等待上游验收完成" in gh21_chunk
    # 6. Older uncertain op (past limit=40) STILL appears in Attention banner & infra badge shows >=1!
    assert "op-old-unc" in html_doc
    assert 'data-nav-view="infra"' in html_doc
    infra_btn = html_doc.split('data-nav-view="infra"')[1].split("</button>")[0]
    assert ">1</span>" in infra_btn
    # 7. Recent history ops says 12 and renders ALL 12 rows + shows `skip-CI（verify:not_run）`!
    assert "最近结果（12）" in html_doc
    hist_block = html_doc.split("最近结果（12）")[1].split("</section>")[0]
    assert hist_block.count('class="delivery-row"') == 12
    assert "skip-CI（verify:not_run）" in hist_block

    # 8. Lazy task detail for gh-20 returns exact sub-bucket label (`待实跑或人工验收`) & `上次执行者`!
    det_resp = app.dispatch("GET", "/ui/api/projects/demo/tasks/gh-20/detail")
    assert det_resp.status == 200
    det_html = det_resp.body["html"]
    assert "状态：待实跑或人工验收" in det_html
    assert "上次执行者" in det_html
    assert "当前执行者" not in det_html


def test_verify_container_user_cli_and_argv(tmp_path: Path, monkeypatch) -> None:
    from dcp.cli import build_parser, main

    parser = build_parser()
    assert parser.parse_args(["serve"]).verify_container_user is None
    for invalid in ("root", "-1:2", "1:-2", "1:", " 1:2", "1:2:3"):
        with pytest.raises(SystemExit):
            parser.parse_args(["serve", "--verify-container-user", invalid])
        with pytest.raises(ValueError):
            DockerLimits(container_user=invalid)

    class ServerReady(SystemExit):
        pass

    def check_executor(app):
        executor = app.verifier.docker_executor
        argv = executor.build_docker_argv(
            image="python:3.12", source_dir=tmp_path, shared_cache_dir=None,
            cmd=CheckCommand(name="unit", argv=("pytest",)), container_name="test", run_id="run",
        )
        assert argv[argv.index("--user") + 1] == "1000:1001"
        mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"]
        options = dict(m.split(":", 1) for m in mounts)
        assert options.keys() == {"/tmp", "/dcp-pytest-tmp"}
        assert options["/dcp-pytest-tmp"].endswith(",uid=1000,gid=1001,mode=0700")
        assert options["/tmp"].endswith(",mode=1777")
        raise ServerReady

    monkeypatch.setattr(ControlPlaneApp, "reconcile_on_startup", check_executor)
    with pytest.raises(ServerReady):
        main(["--db", str(tmp_path / "state.sqlite3"), "serve", "--verify-container-user", "1000:1001"])


def test_container_user_permissions_cold_and_reused(tmp_path: Path) -> None:
    repo, sha = _init_selector_repo(tmp_path / "repo")
    target = tmp_path / "private"
    target.write_text("private")
    target.chmod(0o600)
    (repo / "link").symlink_to(target)
    (repo / "payload").write_text("one")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add payload")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "payload").write_text("two")
    _git(repo, "commit", "-am", "change payload")
    second = _git(repo, "rev-parse", "HEAD")
    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=1)
    old_mask = os.umask(0o077)
    try:
        for commit, reused in ((first, False), (second, True)):
            with ws.ephemeral_checkout(
                project_id="demo", source_repo=repo, commit_sha=commit, shared_cache_key="deps",
                container_user=f"{os.getuid() + 1}:{os.getgid()}",
            ) as prep:
                assert prep.used_warm_pool == reused
                assert prep.work_dir.stat().st_mode & 0o010
                assert prep.source_dir.stat().st_mode & 0o070 == 0o070
                assert (prep.source_dir / "payload").stat().st_mode & 0o060 == 0o060
                assert (prep.source_dir / ".git").stat().st_mode & 0o040
                mirror = ws.bare_mirror_path("demo")
                for path in (mirror, *mirror.rglob("*"), prep.shared_cache_dir):
                    assert path.stat().st_mode & 0o040
                    assert not path.stat().st_mode & 0o022
                    if path.is_dir():
                        assert path.stat().st_mode & 0o010
                assert target.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old_mask)


def test_delivery_board_tracks_migration_holder_and_preserves_session_identity(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "delivery.sqlite3"))
    app.projects.register(ProjectSpec(project_id="demo", provider="github", host="github.com",
                                     repository_id="1", repository_slug="org/demo", default_branch="main",
                                     adapter="generic", config={}))
    thread = "agent-01a210c1-a28a-78c0-898f-9ddf3fe803c4"
    app.tasks.add_task("demo", TaskSpec(task_id="schema", title="为运行单元添加迁移字段",
                                       context={"last_owner_harness": "custom-harness", "last_owner_thread": thread}))

    def submit(oid, lock=None):
        app.ops.submit(project_id="demo", operation_id=oid, aggregate_key=oid, kind="deliver",
                       lock_key=lock, authority={}, payload={"task_id": "schema", "changed_files": ["alembic/versions/a.py"]})

    def resource():
        html = app.dispatch("GET", "/ui/projects/demo", query={"view": "infra"}).raw_bytes.decode()
        return html.split('<section class="delivery-resource">', 1)[1].split("</section>", 1)[0]

    submit("migration", "migration-chain:main")
    assert "已排队 · 尚未占用" in resource()
    claim = app.ops.claim_next(worker_id="worker-test")
    assert claim and claim.claim_token
    block = resource()
    assert all(text in block for text in ("占用中", "worker-test", "custom-harness", thread, "为运行单元添加迁移字段", "alembic/versions/a.py"))
    # Later claims must not change the identity displayed for this operation.
    with app.db.write() as conn:
        conn.execute("UPDATE tasks SET owner_thread='different-session' WHERE project_id='demo' AND task_id='schema'")
    assert "different-session" not in resource()
    assert "入队时最近认领会话" in resource()
    app.ops.request_cancel("demo", "migration")
    assert "正在取消 · 继续持锁" in resource()
    app.ops.finish("demo", "migration", claim.claim_token, outcome="uncertain", error="timeout")
    assert "结果待核实 · 继续持锁" in resource()
    op = app.ops.get("demo", "migration")
    app.ops.resolve_uncertain("demo", "migration", expected_version=op.version, outcome="succeeded", evidence={"verified": True})
    for i in range(13):
        submit(f"other-{i}")
        other = app.ops.claim_next(worker_id="someone-else")
        app.ops.finish("demo", other.operation_id, other.claim_token, outcome="succeeded")
    block = resource()
    assert all(text in block for text in ("空闲", "查看上次占用", "worker-test", thread))
    assert "someone-else" not in block


def test_t8_ui_polish_gate_links_breadcrumb_delivery_readability_and_clean_hints(tmp_path: Path) -> None:
    from dcp.pipeline.goal_catalog import parse_goal_catalog
    from dcp.server.ui import (
        UI_CSS,
        UI_JS,
        _humanize_op_error,
        _humanize_task_hint,
        render_task_details_html,
    )

    # 1. Pure function unit checks for _humanize_task_hint & _humanize_op_error
    quota_log = (
        "[DCP 合并器] 全部裁判执行失败（0/2 路有效）：claude_opus_high: failed to start conversation "
        "(empty conversation id); gemini_neon_high: Individual quota reached. Please upgrade your subscription. "
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED","code":429,"detail":"quota"}'
    )
    h_quota = _humanize_task_hint(quota_log)
    assert h_quota == "AI 裁判额度已用尽，建议切换备用裁判重试复审"
    for leak in ("RESOURCE_EXHAUSTED", "AGY_ERROR", "Individual quota reached", "empty conversation id", "{"):
        assert leak not in h_quota

    assert _humanize_task_hint("claude_opus_high: failed to start conversation (empty conversation id)") == (
        "AI 裁判会话启动失败，建议重试复审"
    )
    assert _humanize_task_hint("正常返工重点：补齐实盘风控调用路径") == "正常返工重点：补齐实盘风控调用路径"

    assert _humanize_op_error("ConflictError: base branch moved: expected aaa111, actual bbb222") == (
        "主干已有新提交，基线过期需重新合入"
    )
    assert _humanize_op_error("timeout:integration(900s)") == "集成测试超时"
    assert _humanize_op_error("verification_failed:unit,governance") == "自动验证未通过（失败步骤：unit,governance）"
    assert _humanize_op_error("verification_failed:step(multiline\nerror detail)") == "自动验证未通过（详见失败步骤）"

    # 2. Render full board with hard gates (node + group), noisy rework/escalated tasks, and diverse delivery ops
    cat = parse_goal_catalog(
        {
            "version": "v-t8",
            "gate_label": "生产准入进度（Go-Live Line）",
            "hard_gate_targets": ["D-06", "R-02", "T", "F"],
            "groups": [
                {
                    "id": "D",
                    "code": "DATA",
                    "name": "数据基线",
                    "nodes": [{"id": "D-06", "code": "DATA-06", "weight": 3, "earned": 3, "issues": [101], "outcome": "数据完成"}],
                },
                {
                    "id": "R",
                    "code": "RESEARCH",
                    "name": "研究闭环",
                    "nodes": [{"id": "R-02", "code": "RESEARCH-02", "weight": 4, "earned": 0, "issues": [102], "outcome": "研究待验"}],
                },
                {
                    "id": "T",
                    "code": "TRADE",
                    "name": "交易执行",
                    "nodes": [{"id": "T-01", "code": "TRADE-01", "weight": 22, "earned": 18, "issues": [103], "outcome": "交易待验"}],
                },
                {
                    "id": "F",
                    "code": "LIVE",
                    "name": "上线终验",
                    "nodes": [{"id": "F-01", "code": "LIVE-01", "weight": 7, "earned": 2, "issues": [104], "outcome": "终验待验"}],
                },
            ],
        }
    ).to_summary_dict()

    session_err = "claude_opus_high: failed to start conversation (empty conversation id)"
    tasks = [
        {
            "task_id": "research02-capital-total-cost-confirmation",
            "title": "资金与总成本口径确认",
            "state": "ready",
            "priority": 20,
            "depends_on": [],
            "owned_paths": ["src/cost/"],
            "acceptance": [],
            "context": {
                "rework_priority": True,
                "review_feedback": {"summaries": [quota_log]},
            },
            "updated_at": 2000.0,
        },
        {
            "task_id": "esc-session-fail",
            "title": "复审会话异常升级任务",
            "state": "escalated",
            "priority": 10,
            "depends_on": [],
            "owned_paths": [],
            "acceptance": [],
            "escalation_reason": session_err,
            "failure_count": 2,
            "max_auto_retries": 3,
            "context": {},
            "updated_at": 2000.0,
        },
        {
            "task_id": "t-op",
            "title": "订单状态机收敛",
            "state": "claimed",
            "priority": 20,
            "depends_on": [],
            "owned_paths": [],
            "acceptance": [],
            "context": {},
            "updated_at": 2000.0,
        },
    ]

    operations = [
        {
            "operation_id": "op-q-1",
            "aggregate_key": "task:t-op",
            "kind": "deliver",
            "state": "queued",
            "payload": {"task_id": "t-op", "commit_sha": "111122223333"},
            "authority": {},
            "created_at": 1950.0,
            "updated_at": 1950.0,
        },
        {
            "operation_id": "op-run-v",
            "aggregate_key": "task:t-op",
            "kind": "verify",
            "state": "running",
            "worker_id": "remote-worker-1",
            "payload": {"task_id": "t-op", "commit_sha": "222233334444"},
            "authority": {},
            "attempt_started": 1970.0,
            "updated_at": 1970.0,
        },
        {
            "operation_id": "op-ok-v",
            "result": {"status": "passed"},
            "aggregate_key": "task:t-op",
            "kind": "verify",
            "state": "succeeded",
            "worker_id": "remote-worker-1",
            "payload": {"task_id": "t-op", "commit_sha": "333344445555"},
            "authority": {},
            "attempt_started": 1900.0,
            "updated_at": 1945.0,
        },
        {
            "operation_id": "op-fail-conflict",
            "aggregate_key": "task:t-op",
            "kind": "deliver",
            "state": "failed",
            "worker_id": "remote-worker-1",
            "payload": {"task_id": "t-op", "commit_sha": "444455556666"},
            "authority": {},
            "attempt_started": 1800.0,
            "updated_at": 1825.0,
            "error": "ConflictError: base branch moved: expected aaaa1111, actual bbbb2222",
        },
        {
            "operation_id": "op-fail-timeout",
            "aggregate_key": "task:t-op",
            "kind": "deliver",
            "state": "failed",
            "worker_id": "remote-worker-1",
            "payload": {"task_id": "t-op", "commit_sha": "555566667777"},
            "authority": {},
            "attempt_started": 1000.0,
            "updated_at": 1900.0,
            "error": "timeout:integration(900s)",
        },
    ]

    html_doc = render_board_page(
        projects=[{"project_id": "demo", "state": "active", "spec": {"repository_slug": "org/demo", "adapter": "generic", "config": {}}}],
        active_project={"project_id": "demo", "state": "active", "spec": {"repository_slug": "org/demo", "adapter": "generic", "config": {}}},
        tasks=tasks,
        progress={
            "total": len(tasks),
            "done": 0,
            "completion_pct": 0.0,
            "counts": {"ready": 1, "escalated": 1, "claimed": 1},
            "active_leases": [],
            "escalations": [],
            "goal_catalog": cat,
            "alignment_drifts": [],
        },
        ready_next_ids=set(),
        operations=operations,
        health={"writer_epoch": 1, "storage": {}},
        now=2000.0,
    )

    # Strict CSP: zero inline style attributes
    assert 'style="' not in html_doc

    # Fix 1: Clickable gate chips linking to each group's scorecard detail page + 明细 › target
    assert '<a class="gate-chip gate-pass" href="/ui/projects/demo?view=scorecard&amp;group=D#goal-scorecard"' in html_doc
    assert "DATA-06 (3/3)</a>" in html_doc
    assert '<a class="gate-chip gate-block" href="/ui/projects/demo?view=scorecard&amp;group=R#goal-scorecard"' in html_doc
    assert "RESEARCH-02 (0/4)</a>" in html_doc
    assert '<a class="gate-chip gate-block" href="/ui/projects/demo?view=scorecard&amp;group=T#goal-scorecard"' in html_doc
    assert "TRADE (18/22)</a>" in html_doc
    assert '<a class="gate-chip gate-block" href="/ui/projects/demo?view=scorecard&amp;group=F#goal-scorecard"' in html_doc
    assert "LIVE (2/7)</a>" in html_doc
    assert 'class="link-btn js-open-scorecard" data-target-group="R">明细 ›</button>' in html_doc
    assert 'data-group-id="R" data-has-pending="1"' in html_doc
    assert "is-flash-focus" in UI_CSS and "dcpFlashFocus" in UI_CSS
    assert "flashFocusElement" in UI_JS and "is-flash-focus" in UI_JS

    # Fix 2: Clickable breadcrumb project button returning to tasks view
    assert (
        '<button type="button" class="crumb-project crumb-project-btn js-nav-view" '
        'data-nav-view="tasks" title="返回任务看板首页">demo</button>'
    ) in html_doc
    assert '<span class="crumb-project">' not in html_doc
    assert ".crumb-project-btn" in UI_CSS

    # Fix 3: Delivery board human readability, error translation, duration, and zero missing-session noise in main view
    delivery_block = html_doc.split('class="collapsible-body delivery-board"', 1)[1].split("</details>\n          </div>", 1)[0]
    assert "等待合并排队" in delivery_block
    assert "正在沙箱验证" in delivery_block
    assert "验证通过" in delivery_block
    assert "合入失败" in delivery_block
    assert "耗时 45 秒" in delivery_block
    assert "主干已有新提交，基线过期需重新合入" in delivery_block
    assert "集成测试超时" in delivery_block
    # Raw error preserved inside collapsible <details class="delivery-evidence">
    assert "ConflictError: base branch moved: expected aaaa1111, actual bbbb2222" in delivery_block
    assert "原始错误信息" in delivery_block
    # Main delivery card surface MUST NOT spam empty session placeholders
    assert "入队时会话未记录" not in delivery_block
    assert "harness 未记录 · thread ID 未记录" not in delivery_block

    # Fix 4: Task card subtitles (.task-hint) never leak raw quota/CLI JSON logs; raw details stay folded in drawer
    rework_card = html_doc.split('data-task-id="research02-capital-total-cost-confirmation"', 1)[1].split("</article>", 1)[0]
    rework_hint = rework_card.split('<p class="task-hint"', 1)[1].split("</p>", 1)[0]
    assert "返工重点：AI 裁判额度已用尽，建议切换备用裁判重试复审" in rework_hint
    for leak in ("RESOURCE_EXHAUSTED", "AGY_ERROR", "Individual quota reached", "empty conversation id"):
        assert leak not in rework_hint

    esc_card = html_doc.split('data-task-id="esc-session-fail"', 1)[1].split("</article>", 1)[0]
    esc_hint = esc_card.split('<p class="task-hint"', 1)[1].split("</p>", 1)[0]
    assert "AI 裁判会话启动失败，建议重试复审" in esc_hint
    assert "empty conversation id" not in esc_hint

    # Raw technical details remain inspectable inside collapsed drawer in task detail view
    det_rework = render_task_details_html(tasks[0], active_pid="demo", task_state_map={"research02-capital-total-cost-confirmation": "ready"})
    assert "查看原始技术详情" in det_rework
    assert "RESOURCE_EXHAUSTED" in det_rework
    det_esc = render_task_details_html(tasks[1], active_pid="demo", task_state_map={"esc-session-fail": "escalated"})
    assert "查看原始技术详情" in det_esc
    assert "empty conversation id" in det_esc
