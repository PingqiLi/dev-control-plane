"""Regression tests for targeted Git reverse-import selection, lane_commands guard & daily/idle schedules."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, StateDB
from dcp.core.schedules import is_in_window, next_window_start
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.server import ControlPlaneApp, WorkerPool


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_sample_acme_repo(root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")

    files = {
        "pyproject.toml": "[project]\nname='acme'\n",
        "src/acme/runtime/live/runner.py": "from acme.runtime.live._helper import calc\n",
        "src/acme/runtime/live/_helper.py": "def calc(x): return x + 1\n",
        "src/acme/unrelated/other.py": "VALUE = 1\n",
        "apps/ui_backend/src/acme_ui_backend/routers/candidates.py": "def route(): return 1\n",
        "apps/ui_backend/tests/test_candidates_router.py": "import acme_ui_backend.routers.candidates\n",
        "tests/unit/live/test_runner_core.py": "from acme.runtime.live.runner import calc\n",
        "tests/unit/live/test_unrelated.py": "def test_ok(): assert True\n",
        "tests/unit/other/test_other.py": "from acme.unrelated.other import VALUE\n",
        "tests/integration/live/test_runner_pg.py": "import acme.runtime.live.runner\n",
        "tests/integration/other/test_other_pg.py": "import acme.unrelated.other\n",
        "tests/governance_ci/test_policy.py": "def test_g(): assert True\n",
        "tests/governance_ci/automation/test_workflow_authority.py": "def test_g(): assert True\n",
        "tests/governance_ci/automation/test_slow_automation.py": "def test_slow(): assert True\n",
        "apps/ui_frontend/src/components/Foo.tsx": "export const Foo = () => null;\n",
        "apps/ui_frontend/src/components/Foo.test.tsx": "test('foo', () => {});\n",
        "apps/ui_frontend/src/App.tsx": "export const App = () => null;\n",
    }
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    sha = _git(root, "rev-parse", "HEAD")
    return root, sha


def _make_spec(repo: Path, extra_verify: dict | None = None) -> ProjectSpec:
    vcfg = {
        "repo_path": str(repo),
        "strategy": "python_monorepo",
        "governance_dir": "tests/governance_ci",
        "core_governance_tests": ["tests/governance_ci/test_policy.py"],
        "legacy_fast_roots": ["tests/unit", "tests/property", "apps/ui_backend/tests"],
        "legacy_src_roots": ["src", "apps/ui_backend/src"],
        "frontend_prefixes": ["apps/ui_frontend/"],
        "frontend_shared_prefixes": ["apps/ui_frontend/src/App.tsx"],
        "full_governance_prefixes": ["tests/governance_ci/", ".agents/"],
        "governance_input_paths": [".agents", "tests/governance_ci"],
        "executor": "docker_host",
        "docker_image": "acme-verify:py312",
        "pytest_argv": ["/app/.venv/bin/pytest", "-n", "2", "-q"],
        "pytest_integration_argv": ["/app/.venv/bin/pytest", "-q"],
        # Deliberately include legacy broad lane_commands to prove they CANNOT clobber targeted mode!
        "lane_commands": {
            "fast": ["/app/.venv/bin/pytest", "tests/unit", "-n", "2", "-q"],
            "integration": ["/app/.venv/bin/pytest", "tests/integration", "-q"],
            "governance": ["/app/.venv/bin/pytest", "tests/governance_ci", "-n", "2", "-q"],
        },
        **(extra_verify or {}),
    }
    return ProjectSpec(
        project_id="acme",
        provider="github",
        host="github.com",
        repository_id="1",
        repository_slug="org/acme",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": vcfg},
    )


@pytest.mark.parametrize(("executor", "prefix", "inject"), [
    ("docker_host", ["uv", "run", "--no-sync", "pytest"], True),
    ("local_sandbox", ["pytest"], False),
    ("docker_host", ["pytest", "--basetemp", "/custom"], False),
    ("docker_host", ["python", "-m", "pytest", "--basetemp=/custom"], False),
    ("docker_host", ["echo", "pytest"], False),
])
def test_selector_pytest_basetemp(tmp_path, executor, prefix, inject):
    spec = _make_spec(tmp_path, {"executor": executor, "pytest_argv": prefix})
    run = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="full", commit_sha="a" * 40, changed_files=(), mode="full",
    )
    fast = next(cmd for cmd in run.commands if cmd.name == "fast")
    expected = [*prefix, "--basetemp=/dcp-pytest-tmp/basetemp"] if inject else prefix
    assert fast.argv == (*expected, "tests/unit", "tests/property", "apps/ui_backend/tests")


def test_targeted_git_selector_never_clobbered_by_lane_commands_and_handles_1hop(tmp_path: Path) -> None:
    repo, sha = _init_sample_acme_repo(tmp_path / "repo")
    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()

    # 1. Changing private helper `_helper.py` expands 1 hop -> `runner.py` -> selects exact unit & integration tests
    rs = prov.build_run_spec(
        spec,
        aggregate_key="pr:1",
        commit_sha=sha,
        changed_files=("src/acme/runtime/live/_helper.py",),
        mode="targeted",
    )
    cmds = {c.name: c for c in rs.commands}
    assert set(cmds) == {"fast", "integration", "governance"}
    assert "tests/unit" not in cmds["fast"].argv
    assert "tests/unit/live/test_runner_core.py" in cmds["fast"].argv
    assert "tests/unit/other/test_other.py" not in cmds["fast"].argv
    # 1-file fast run strips `-n 2` to avoid xdist startup overhead
    assert "-n" not in cmds["fast"].argv
    assert "tests/integration" not in cmds["integration"].argv
    assert "tests/integration/live/test_runner_pg.py" in cmds["integration"].argv
    assert "tests/integration/other/test_other_pg.py" not in cmds["integration"].argv
    # Product code edit runs ONLY the fast core governance guards (not all 77 files / test_slow_automation.py)
    assert "tests/governance_ci" not in cmds["governance"].argv
    assert "tests/governance_ci/test_policy.py" in cmds["governance"].argv

    # 2. Pure unit test edit runs ONLY that file (skips governance & integration!)
    rs_test = prov.build_run_spec(
        spec,
        aggregate_key="pr:2",
        commit_sha=sha,
        changed_files=("tests/unit/live/test_unrelated.py",),
        mode="targeted",
    )
    assert [c.name for c in rs_test.commands] == ["fast"]
    assert rs_test.commands[0].argv == (
        "/app/.venv/bin/pytest", "--basetemp=/dcp-pytest-tmp/basetemp", "-q", "tests/unit/live/test_unrelated.py",
    )

    # 3. Deleted test file in changed_files is NOT passed to pytest
    rs_del = prov.build_run_spec(
        spec,
        aggregate_key="pr:3",
        commit_sha=sha,
        changed_files=("tests/unit/live/test_deleted_gone.py",),
        mode="targeted",
    )
    for c in rs_del.commands:
        assert "tests/unit/live/test_deleted_gone.py" not in c.argv

    # 4. Isolated frontend component edit runs targeted vitest, while shared App.tsx runs full npm test
    rs_fe_iso = prov.build_run_spec(
        spec,
        aggregate_key="pr:4",
        commit_sha=sha,
        changed_files=("apps/ui_frontend/src/components/Foo.tsx",),
        mode="targeted",
    )
    fe_iso_cmds = {c.name: c for c in rs_fe_iso.commands}
    assert fe_iso_cmds["frontend"].argv == ("npx", "vitest", "run", "src/components/Foo.test.tsx")

    rs_fe_shared = prov.build_run_spec(
        spec,
        aggregate_key="pr:5",
        commit_sha=sha,
        changed_files=("apps/ui_frontend/src/App.tsx",),
        mode="targeted",
    )
    fe_shared_cmds = {c.name: c for c in rs_fe_shared.commands}
    assert fe_shared_cmds["frontend"].argv == ("npm", "test", "--", "--run")

    # 5. Editing tests/governance_ci/ triggers FULL tests/governance_ci lane
    rs_gov = prov.build_run_spec(
        spec,
        aggregate_key="pr:6",
        commit_sha=sha,
        changed_files=("tests/governance_ci/automation/test_workflow_authority.py",),
        mode="targeted",
    )
    assert [c.name for c in rs_gov.commands] == ["governance"]
    assert rs_gov.commands[0].argv == (
        "/app/.venv/bin/pytest", "--basetemp=/dcp-pytest-tmp/basetemp", "-n", "2", "-q", "tests/governance_ci",
    )

    # 6. Explicit mode="full" runs complete suites with full_timeout_seconds
    rs_full = prov.build_run_spec(
        spec,
        aggregate_key="schedule:daily-full",
        commit_sha=sha,
        changed_files=(),
        mode="full",
    )
    full_cmds = {c.name: c for c in rs_full.commands}
    assert set(full_cmds) == {"fast", "integration", "governance", "frontend"}
    assert "tests/unit" in full_cmds["fast"].argv
    assert "tests/integration" in full_cmds["integration"].argv
    assert "tests/governance_ci" in full_cmds["governance"].argv
    assert full_cmds["fast"].timeout_seconds == 5400.0


def test_targeted_cap_preserves_tier0_and_never_explodes(tmp_path: Path) -> None:
    repo, sha = _init_sample_acme_repo(tmp_path / "repo-cap")
    spec = _make_spec(repo, extra_verify={"max_targeted_unit_tests": 1})
    rs = PythonMonorepoVerifyProvider().build_run_spec(
        spec,
        aggregate_key="pr:cap",
        commit_sha=sha,
        changed_files=(
            "tests/unit/live/test_unrelated.py",
            "tests/unit/other/test_other.py",
            "src/acme/runtime/live/runner.py",
        ),
        mode="targeted",
    )
    fast = next(c for c in rs.commands if c.name == "fast")
    # Both directly edited Tier 0 test files MUST stay even when cap=1!
    assert "tests/unit/live/test_unrelated.py" in fast.argv
    assert "tests/unit/other/test_other.py" in fast.argv
    assert any(r.startswith("targeted_unit_capped:") for r in rs.reasons)


def test_offpeak_window_and_idle_daily_full_schedule_end_to_end(tmp_path: Path) -> None:
    # 1. Pure window math in UTC+8 (BJT)
    ts_14_bjt = datetime(2026, 11, 24, 6, 0, 0, tzinfo=timezone.utc).timestamp()  # 14:00 BJT
    ts_03_bjt = datetime(2026, 11, 24, 19, 0, 0, tzinfo=timezone.utc).timestamp()  # 03:00 BJT (+1 day)
    assert is_in_window(ts_14_bjt, [2, 6], 8.0) is False
    assert is_in_window(ts_03_bjt, [2, 6], 8.0) is True
    nxt = next_window_start(ts_14_bjt, [2, 6], 8.0)
    assert datetime.fromtimestamp(nxt, tz=timezone.utc).hour == 18  # 18:00 UTC = 02:00 BJT!

    # 2. ScheduleStore + API + WorkerPool end-to-end
    repo = tmp_path / "local-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    head_sha = _git(repo, "rev-parse", "HEAD")

    db = StateDB(tmp_path / "sched.sqlite3")
    app = ControlPlaneApp(db)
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
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [
                        {"name": "unit", "cmd": ["python3", "-c", "print('ok')"], "paths": ["src/"]},
                    ],
                }
            },
        )
    )

    # Create daily full schedule via HTTP API
    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/schedules",
        raw_body=json.dumps(
            {
                "schedule_id": "daily-full",
                "kind": "verify",
                "interval_seconds": 86400.0,
                "payload": {
                    "mode": "full",
                    "branch": "main",
                    "commit_sha": "HEAD",
                    "window_hours": [2, 6],
                    "timezone_offset_hours": 8.0,
                    "idle_only": True,
                    "defer_seconds": 300.0,
                    "skip_if_head_unchanged": True,
                },
                "next_run_at": ts_14_bjt - 10.0,
            }
        ).encode(),
    )
    assert resp.status == 200
    assert app.dispatch("GET", "/v1/projects/demo/schedules").body["schedules"][0]["schedule_id"] == "daily-full"

    # Outside window (14:00 BJT): MUST NOT fire; snaps next_run_at to 02:00 BJT
    assert app.schedules.claim_due(now=ts_14_bjt, is_idle=lambda _p, _pl: True) == []
    srec = app.schedules.get("demo", "daily-full")
    assert srec.next_run_at == nxt

    # Inside window (03:00 BJT) but BUSY: defers cleanly by 300s
    assert app.schedules.claim_due(now=ts_03_bjt, is_idle=lambda _p, _pl: False) == []
    srec2 = app.schedules.get("demo", "daily-full")
    assert srec2.next_run_at == ts_03_bjt + 300.0

    # Inside window + IDLE: fires and runs full verification on branch HEAD!
    claimed = app.schedules.claim_due(now=ts_03_bjt + 301.0, is_idle=lambda _p, _pl: True)
    assert len(claimed) == 1
    sched = claimed[0]
    app.ops.submit(
        project_id=sched.project_id,
        operation_id="sched:daily-full:run1",
        aggregate_key=f"schedule:{sched.schedule_id}",
        kind=sched.kind,
        payload=sched.payload,
        authority={"source": "schedule", "schedule_id": sched.schedule_id},
    )
    pool = WorkerPool(app)
    assert pool.run_once("w1") is True
    op1 = app.ops.get("demo", "sched:daily-full:run1")
    assert op1.state == "succeeded"
    assert op1.result["commit_sha"] == head_sha
    assert op1.result["steps"][0]["name"] == "unit"  # full mode ran even though changed_files=()!
    assert app.schedules.get("demo", "daily-full").cursor["last_commit_sha"] == head_sha

    # Second scheduled run on unchanged HEAD skips cleanly without launching a sandbox!
    app.ops.submit(
        project_id=sched.project_id,
        operation_id="sched:daily-full:run2",
        aggregate_key=f"schedule:{sched.schedule_id}",
        kind=sched.kind,
        payload=sched.payload,
        authority={"source": "schedule", "schedule_id": sched.schedule_id},
    )
    assert pool.run_once("w1") is True
    op2 = app.ops.get("demo", "sched:daily-full:run2")
    assert op2.state == "succeeded"
    assert op2.result["skipped"] is True
    assert op2.result["reason"] == "head_unchanged"

    # Delete schedule via API
    assert app.dispatch("GET", "/v1/projects/demo/schedules").status == 200
    del_resp = app.dispatch("DELETE", "/v1/projects/demo/schedules/daily-full")
    assert del_resp.status == 200
    assert app.schedules.list_schedules("demo") == []


def test_cli_auto_loads_default_config_and_respects_explicit_db(tmp_path: Path, monkeypatch) -> None:
    from dcp.cli.main import _resolve_remote_client, build_parser

    fake_home = tmp_path / "home"
    cfg_dir = fake_home / ".config" / "dcp"
    cfg_dir.mkdir(parents=True)
    tok = cfg_dir / "operator.token"
    tok.write_text("secret-token-xyz\n", encoding="utf-8")
    (cfg_dir / "client.toml").write_text(
        f'core_url = "http://127.0.0.1:8780"\ntoken_file = "{tok}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("DCP_CONFIG", raising=False)

    parser = build_parser()
    # 1. Everyday command with no --config auto-loads ~/.config/dcp/client.toml
    args_auto = parser.parse_args(["status", "--project", "demo"])
    client = _resolve_remote_client(args_auto)
    assert client is not None
    assert client.base_url == "http://127.0.0.1:8780"
    assert client.token == "secret-token-xyz"

    # 2. Explicit --db forces local direct mode even when ~/.config/dcp/client.toml exists
    args_local = parser.parse_args(["--db", str(tmp_path / "local.sqlite3"), "status"])
    assert _resolve_remote_client(args_local) is None




def test_worker_task_lease_expiry_increments_stats_without_crashing_coordinator_tick(tmp_path: Path) -> None:
    from dcp.core.tasks import TaskSpec

    app = ControlPlaneApp(StateDB(tmp_path / "worker-lease.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="1",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    app.tasks.add_task("demo", TaskSpec(task_id="t-expire", title="Expiring task", priority=20, owned_paths=("src/a.py",)))
    claimed = app.tasks.claim_task("demo", "t-expire", owner_thread="agent-1", harness="codex", lease_seconds=1, now=1.0)
    assert claimed.state == "claimed"

    pool = WorkerPool(app, maintenance_tick_seconds=0.0)
    # Must NOT raise AttributeError on task_leases_expired
    pool.run_once("w1", run_maintenance=True)
    snap = pool.stats.snapshot()
    assert snap["task_leases_expired"] == 1
    assert app.tasks.get("demo", "t-expire").state == "ready"

    # Re-expire and verify _coordinator_tick also succeeds cleanly without breaking maintenance/schedules
    app.tasks.claim_task("demo", "t-expire", owner_thread="agent-2", harness="antigravity", lease_seconds=1, now=1.0)
    pool._last_maint = 0.0
    pool._coordinator_tick()
    assert pool.stats.snapshot()["task_leases_expired"] == 2


def test_docker_host_pg_sidecar_uses_sized_tmpfs_shm_and_wal_limits(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from dcp.core.cas import ContentStore
    from dcp.executors.docker_host import DockerHostExecutor, DockerLimits
    from dcp.executors.workspace import WorkspaceManager

    captured: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        captured.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ex = DockerHostExecutor(
        WorkspaceManager(tmp_path / "ws"),
        ContentStore(tmp_path / "cas"),
        limits=DockerLimits(),
    )
    env = ex._start_private_pg_sidecar("dcp-pg-test", "vr-test")
    assert env["DATABASE_URL"] == "postgresql://dcp_test:dcp_test@127.0.0.1:5432/test_db"
    run_cmd = captured[0]
    assert "--memory" in run_cmd and run_cmd[run_cmd.index("--memory") + 1] == "4g"
    assert "--cpus" in run_cmd and run_cmd[run_cmd.index("--cpus") + 1] == "2.0"
    assert "--shm-size" in run_cmd and run_cmd[run_cmd.index("--shm-size") + 1] == "512m"
    assert "/var/lib/postgresql/data:rw,nosuid,size=2g" in run_cmd
    assert "max_wal_size=256MB" in run_cmd
    assert "shared_buffers=256MB" in run_cmd
    assert "max_connections=200" in run_cmd


def test_acme_selector_recognizes_agents_dir_for_governance(tmp_path: Path) -> None:
    repo, sha = _init_sample_acme_repo(tmp_path / "repo")
    spec = _make_spec(repo)
    prov = PythonMonorepoVerifyProvider()

    rs = prov.build_run_spec(
        spec,
        aggregate_key="pr:agents",
        commit_sha=sha,
        changed_files=(".agents/skills/roadmap-governance/SKILL.md",),
        mode="targeted",
    )
    assert [c.name for c in rs.commands] == ["governance"]
    assert "tests/governance_ci" in rs.commands[0].argv
    assert ".agents" in rs.commands[0].input_paths
    assert ".claude" not in rs.commands[0].input_paths




def test_cli_schedule_inherits_trunk_and_rejects_incomplete_windows(tmp_path, capsys):
    from dcp.cli import main

    repo, sha = _init_sample_acme_repo(tmp_path / "repo")
    _git(repo, "branch", "-m", "trunk")
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(ProjectSpec.from_dict({"id": "svc", "default_branch": "trunk", "config": {
        "verify": {"repo_path": str(repo), "commands": [{"name": "unit", "cmd": ["true"]}]}}}))
    argv = ["--db", str(app.db.path), "schedule", "upsert", "--project", "svc", "--id", "nightly"]
    for given, missing in (("--window-start", "--window-end"), ("--window-end", "--window-start")):
        assert main(argv + [given, "3"]) == 1
        assert missing in json.loads(capsys.readouterr().err)["message"]
    assert app.schedules.list_schedules("svc") == []
    assert main(argv + ["--window-start", "2", "--window-end", "5"]) == 0
    payload = json.loads(capsys.readouterr().out)["schedule"]["payload"]
    assert "branch" not in payload and payload["window_hours"] == [2, 5]
    app.ops.submit(project_id="svc", operation_id="run", aggregate_key="nightly", kind="verify",
                   payload=payload, authority={"source": "schedule", "schedule_id": "nightly"})
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("svc", "run")
    assert op.state == "succeeded" and op.result["commit_sha"] == sha
    assert main(argv + ["--branch", "explicit"]) == 0
    assert json.loads(capsys.readouterr().out)["schedule"]["payload"]["branch"] == "explicit"


def test_unknown_schedule_kind_rejected_before_persist_and_legacy_operation_fails(tmp_path, capsys):
    from dcp.cli import main
    from dcp.core.errors import ValidationError

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(ProjectSpec.from_dict({"id": "svc"}))
    fields = dict(kind="verfiy", schedule_id="typo", interval_seconds=60)
    with pytest.raises(ValidationError, match="unsupported schedule kind"):
        app.schedules.upsert(project_id="svc", **fields)
    response = app.dispatch("POST", "/v1/projects/svc/schedules", raw_body=json.dumps(fields).encode())
    assert response.status == 400 and "verfiy" in response.body["message"]
    assert main(["--db", str(app.db.path), "schedule", "upsert", "--project", "svc",
                 "--id", "typo", "--kind", "verfiy"]) == 1
    assert "unsupported schedule kind" in json.loads(capsys.readouterr().err)["message"]
    assert not app.schedules.list_schedules("svc")
    app.ops.submit(project_id="svc", operation_id="legacy", aggregate_key="legacy",
                   kind="verfiy", payload={}, authority={"source": "schedule"})
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("svc", "legacy")
    assert (op.state, op.error) == ("failed", "unsupported_operation_kind:verfiy")
