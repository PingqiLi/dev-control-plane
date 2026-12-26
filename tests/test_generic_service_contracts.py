"""Tests for generic ServiceSpec, CheckCommand runtime profiles, and DockerHostExecutor sidecar dispatch."""

from __future__ import annotations

import io
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand, RunSpec, ServiceSpec, StepResult
from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectSpec
from dcp.core.schema import sha256_json
from dcp.executors.capacity import HostBudget, HostCapacityGate
from dcp.executors.docker_host import (
    DockerHostExecutor,
    DockerLimits,
    _SidecarStartError,
    _resolve_runtime_profile,
)
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider


def _extract_env_map(argv: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for i in range(len(argv) - 1):
        if argv[i] == "-e" and "=" in argv[i + 1]:
            k, v = argv[i + 1].split("=", 1)
            env[k] = v
    return env


def _extract_tmpfs_map(argv: list[str]) -> dict[str, str]:
    mounts: dict[str, str] = {}
    for i in range(len(argv) - 1):
        if argv[i] == "--tmpfs":
            target, opts = argv[i + 1].split(":", 1)
            mounts[target] = opts
    return mounts


def test_service_spec_roundtrip_and_strict_validation() -> None:
    spec = ServiceSpec(
        kind="postgres",
        image="postgres:16-alpine",
        url_env="APP_DB_URL",
        url_scheme="postgresql+asyncpg",
        cpus="1.5",
        memory="2g",
        tmpfs_size="1g",
        shm_size="256m",
        options={"max_connections": 150, "extensions": ["pg_trgm"]},
    )
    payload = spec.to_dict()
    assert payload["kind"] == "postgres"
    assert payload["image"] == "postgres:16-alpine"
    assert payload["url_env"] == "APP_DB_URL"
    assert payload["options"] == {"max_connections": 150, "extensions": ["pg_trgm"]}

    # Mutating serialized dict does not mutate frozen ServiceSpec options
    payload["options"]["max_connections"] = 999
    assert spec.options["max_connections"] == 150

    rt = ServiceSpec.from_dict(spec.to_dict())
    assert rt == spec

    minimal = ServiceSpec.from_dict({"kind": "redis"})
    assert minimal == ServiceSpec(kind="redis", url_env="DATABASE_URL")
    assert "image" not in minimal.to_dict()
    assert "options" not in minimal.to_dict()

    # Strict validation cases
    with pytest.raises(ValidationError):
        ServiceSpec(kind="Postgres")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="bad kind")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", image="-bad:tag")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", url_env="BAD;ENV")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", url_scheme="123bad")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", cpus="0")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", cpus="nan")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", memory="0g")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", tmpfs_size="bogus")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", shm_size="-512m")
    with pytest.raises(ValidationError):
        ServiceSpec(kind="postgres", options={"bad": float("nan")})
    with pytest.raises(ValidationError):
        ServiceSpec.from_dict({"kind": "redis", "unknown_field": 1})
    with pytest.raises(ValidationError):
        ServiceSpec.from_dict({"url_env": "REDIS_URL"})


def test_check_command_legacy_and_generic_compatibility_and_digest() -> None:
    legacy = CheckCommand(
        name="integration",
        argv=("pytest", "-q", "tests/integration"),
        timeout_seconds=600.0,
        env={"APP_ENV": "test"},
        cwd_rel="backend",
        stage=1,
        docker_image="ci:py312",
        input_paths=("backend",),
        needs_postgres=True,
        pg_url_env="CUSTOM_PG_URL",
        pg_url_scheme="postgresql+asyncpg",
        tmpfs_size="2g",
        cpus="2.0",
        memory="4g",
        pids_limit=512,
        pg_cpus="1.0",
        pg_memory="1g",
        pg_tmpfs_size="512m",
        pg_shm_size="256m",
        pg_max_connections=120,
    )

    # The digest includes the canonical scratch size.
    expected_legacy_digest = sha256_json(
        {
            "digest_version": 2,
            "name": "integration",
            "argv": ["pytest", "-q", "tests/integration"],
            "timeout_seconds": 600.0,
            "env": [["APP_ENV", "test"]],
            "cwd_rel": "backend",
            "stage": 1,
            "docker_image": "ci:py312",
            "input_paths": ["backend"],
            "needs_postgres": True,
            "pg_url_env": "CUSTOM_PG_URL",
            "pg_url_scheme": "postgresql+asyncpg",
            "tmpfs_size": "2g",
            "cpus": "2.0",
            "memory": "4g",
            "pids_limit": 512,
            "pg_cpus": "1.0",
            "pg_memory": "1g",
            "pg_tmpfs_size": "512m",
            "pg_shm_size": "256m",
            "pg_max_connections": 120,
        }
    )
    assert legacy.cmd_digest == expected_legacy_digest
    legacy_dict = legacy.to_dict()
    assert "services" not in legacy_dict
    assert legacy_dict["tmpfs_size"] == "2g"
    assert "runtime_profile" not in legacy_dict
    assert CheckCommand.from_dict(legacy_dict) == legacy

    # Legacy postgres settings synthesize an equivalent service.
    assert legacy.tmpfs_size == "2g"
    assert legacy.effective_services() == (
        ServiceSpec(
            kind="postgres",
            url_env="CUSTOM_PG_URL",
            url_scheme="postgresql+asyncpg",
            cpus="1.0",
            memory="1g",
            tmpfs_size="512m",
            shm_size="256m",
            options={"max_connections": 120},
        ),
    )

    # 3. Explicit generic fields take precedence and affect digest + round-trip cleanly
    redis_svc = ServiceSpec(kind="redis", image="redis:7-alpine", url_env="REDIS_URL", url_scheme="redis")
    generic_cmd = replace(
        legacy,
        services=(redis_svc,),
        tmpfs_size="1g",
        runtime_profile="generic",
    )
    assert generic_cmd.tmpfs_size == "1g"
    assert generic_cmd.effective_services() == (redis_svc,)
    assert generic_cmd.cmd_digest != legacy.cmd_digest
    assert replace(legacy, tmpfs_size="1g").cmd_digest != legacy.cmd_digest
    assert replace(legacy, runtime_profile="python").cmd_digest != legacy.cmd_digest
    assert replace(legacy, runtime_profile="generic").cmd_digest != legacy.cmd_digest
    assert CheckCommand.from_dict(generic_cmd.to_dict()) == generic_cmd

    # Plan digest propagates generic CheckCommand fields
    spec_a = RunSpec(
        project_id="demo",
        aggregate_key="pr:1",
        commit_sha="a" * 40,
        executor="docker_host",
        commands=(legacy,),
    )
    spec_b = replace(spec_a, commands=(generic_cmd,))
    assert spec_a.plan_digest != spec_b.plan_digest
    assert RunSpec.from_dict(spec_b.to_dict()) == spec_b

    # Validation errors on invalid generic fields
    with pytest.raises(ValidationError):
        CheckCommand(name="bad-prof", argv=("go", "test"), runtime_profile="node")
    with pytest.raises(ValidationError):
        CheckCommand(name="bad-tmpfs", argv=("go", "test"), tmpfs_size="0g")
    with pytest.raises(ValidationError):
        CheckCommand(name="bad-svc", argv=("go", "test"), services=["not-a-spec"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        CheckCommand.from_dict({"name": "bad", "argv": ["go", "test"], "services": "postgres"})


def test_step_result_generic_oom_target_semantics() -> None:
    s_pg = StepResult("it", ("pytest",), 137, 1.5, oom_killed=True, oom_target="postgres")
    assert s_pg.oom_service_kind == "postgres"
    assert "oom/postgres:it" in s_pg.failure_summary()

    s_redis = StepResult("cache", ("go", "test"), 137, 2.0, oom_killed=True, oom_target="service:redis")
    assert s_redis.oom_service_kind == "redis"
    assert "oom/service:redis:cache" in s_redis.failure_summary()
    assert StepResult.from_dict(s_redis.to_dict()) == s_redis

    s_svc_pg = StepResult("it2", ("pytest",), 137, 0.5, oom_killed=True, oom_target="service:postgres")
    assert s_svc_pg.oom_service_kind == "postgres"

    for legacy_target in ("container", "both", None):
        st = StepResult("u", ("go", "test"), 137, 0.2, oom_killed=True, oom_target=legacy_target)
        assert st.oom_service_kind is None

    for bad_target in ("", "service:", "service:Redis", "unknown", "service:bad kind"):
        with pytest.raises(ValidationError):
            StepResult("bad", ("true",), 137, 0.1, oom_killed=True, oom_target=bad_target)


def test_runtime_profile_resolution_and_clean_generic_container_env(tmp_path: Path) -> None:
    ws = WorkspaceManager(tmp_path / "ws")
    cas = ContentStore(tmp_path / "cas")
    ex = DockerHostExecutor(ws, cas)

    # Auto-detection: pure non-Python commands resolve to generic
    for name, argv in (
        ("go-unit", ("go", "test", "./...")),
        ("go-py-pkg", ("go", "test", "./pkg/python/client")),
        ("rust-unit", ("cargo", "test", "--package", "uv-core")),
        ("node-unit", ("npm", "run", "test")),
        ("node-script", ("node", "scripts/check.js")),
        ("shell-cmd", ("sh", "-c", "echo ok && ls -la")),
        ("noop", ("true",)),
    ):
        cmd = CheckCommand(name=name, argv=argv, tmpfs_size="1g")
        assert _resolve_runtime_profile(cmd) == "generic", f"expected generic for {name}: {argv}"
        docker_argv = ex.build_docker_argv(
            image="golang:1.23-alpine",
            source_dir=tmp_path,
            shared_cache_dir=None,
            cmd=cmd,
            container_name=f"dcp-{name}",
            run_id="vr-generic",
        )
        mounts = _extract_tmpfs_map(docker_argv)
        env = _extract_env_map(docker_argv)
        assert "/dcp-tmp" in mounts
        assert "/dcp-pytest-tmp" not in mounts
        assert "size=1g" in mounts["/dcp-tmp"]
        assert mounts["/tmp"].startswith("rw,nosuid,nodev,exec,size=512m")
        assert env["HOME"] == "/dcp-tmp"
        assert env["TMPDIR"] == "/dcp-tmp"
        assert env["XDG_CACHE_HOME"] == "/dcp-tmp/xdg"
        for py_key in (
            "PYTEST_BASETEMP",
            "UV_CACHE_DIR",
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONPYCACHEPREFIX",
            "PYTHONPATH",
            "OPENBLAS_NUM_THREADS",
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
        ):
            assert py_key not in env, f"unexpected Python env {py_key} for generic cmd {name}"

    # Auto-detection: Python/pytest/uv commands & explicit basetemp retain /dcp-pytest-tmp
    for name, cmd in (
        ("pytest-plain", CheckCommand(name="py1", argv=("pytest", "-q"))),
        (
            "venv-pytest",
            CheckCommand(
                name="py2",
                argv=("/app/.venv/bin/pytest", "--basetemp=/dcp-pytest-tmp/basetemp", "-q"),
            ),
        ),
        ("python3-mod", CheckCommand(name="py3", argv=("python3", "-m", "unittest"))),
        ("uv-run", CheckCommand(name="py4", argv=("uv", "run", "pytest"))),
        ("shell-pytest", CheckCommand(name="py5", argv=("sh", "-c", "cd app && pytest -q"))),
        ("env-wrapper", CheckCommand(name="py6", argv=("env", "FOO=1", "pytest", "-q"))),
        (
            "basetemp-env",
            CheckCommand(name="py7", argv=("sh", "-c", "run-suite"), env={"PYTEST_BASETEMP": "/dcp-pytest-tmp/x"}),
        ),
    ):
        assert _resolve_runtime_profile(cmd) == "python", f"expected python for {name}"
        docker_argv = ex.build_docker_argv(
            image="python:3.12-slim",
            source_dir=tmp_path,
            shared_cache_dir=None,
            cmd=cmd,
            container_name=f"dcp-{name}",
            run_id="vr-python",
        )
        mounts = _extract_tmpfs_map(docker_argv)
        env = _extract_env_map(docker_argv)
        assert "/dcp-pytest-tmp" in mounts
        assert "/dcp-tmp" not in mounts
        assert env["HOME"] == "/dcp-pytest-tmp"
        assert env["TMPDIR"] == "/dcp-pytest-tmp"
        expected_basetemp = cmd.env.get("PYTEST_BASETEMP", "/dcp-pytest-tmp/pytest")
        assert env["PYTEST_BASETEMP"] == expected_basetemp
        assert env["UV_CACHE_DIR"] == "/dcp-pytest-tmp/uv-cache"
        assert env["XDG_CACHE_HOME"] == "/dcp-pytest-tmp/xdg"
        assert env["PYTHONPYCACHEPREFIX"] == "/dcp-pytest-tmp/pycache"
        assert "PYTHONDONTWRITEBYTECODE" not in env
        assert env["PYTHONPATH"] == "/workspace/src:/workspace"
        for blas_key in (
            "OPENBLAS_NUM_THREADS",
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
        ):
            assert env[blas_key] == "1"

    # Explicit overrides take priority over auto-detection
    forced_generic = CheckCommand(name="forced-g", argv=("pytest", "-q"), runtime_profile="generic")
    assert _resolve_runtime_profile(forced_generic) == "generic"
    fg_argv = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=forced_generic,
        container_name="dcp-fg",
        run_id="vr-fg",
    )
    assert "/dcp-tmp" in _extract_tmpfs_map(fg_argv)
    assert "PYTEST_BASETEMP" not in _extract_env_map(fg_argv)

    forced_python = CheckCommand(name="forced-p", argv=("sh", "-c", "echo ok"), runtime_profile="python", tmpfs_size="2g")
    assert _resolve_runtime_profile(forced_python) == "python"
    fp_argv = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=forced_python,
        container_name="dcp-fp",
        run_id="vr-fp",
    )
    fp_mounts = _extract_tmpfs_map(fp_argv)
    assert "/dcp-pytest-tmp" in fp_mounts and "size=2g" in fp_mounts["/dcp-pytest-tmp"]
    assert _extract_env_map(fp_argv)["PYTEST_BASETEMP"] == "/dcp-pytest-tmp/pytest"

    # The configured monorepo lanes select the expected container runtime profiles.
    spec = ProjectSpec(
        project_id="acme",
        provider="github",
        host="github.com",
        repository_id="123456",
        repository_slug="org/acme",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"strategy": "python_monorepo", "executor": "docker_host",
                            "governance_dir": "tests/governance_ci", "frontend_prefixes": ["apps/ui_frontend/"]}},
    )
    rspec = PythonMonorepoVerifyProvider().build_run_spec(
        spec,
        aggregate_key="pr:2026",
        commit_sha="b" * 40,
        changed_files=("src/acme/core.py", "apps/ui_frontend/src/App.tsx"),
        mode="full",
    )
    cmds = {c.name: c for c in rspec.commands}
    for py_lane in ("governance", "integration"):
        assert _resolve_runtime_profile(cmds[py_lane]) == "python"
        assert any("--basetemp=/dcp-pytest-tmp/basetemp" in a for a in cmds[py_lane].argv)
        d_argv = ex.build_docker_argv(
            image="acme-ci:latest",
            source_dir=tmp_path,
            shared_cache_dir=None,
            cmd=cmds[py_lane],
            container_name=f"dcp-{py_lane}",
            run_id="vr-acme",
        )
        assert "/dcp-pytest-tmp" in _extract_tmpfs_map(d_argv)
    assert _resolve_runtime_profile(cmds["frontend"]) == "generic"


def test_sidecar_dispatch_postgres_options_unknown_kind_and_custom_provider(
    tmp_path: Path, monkeypatch
) -> None:
    ws = WorkspaceManager(tmp_path / "ws")
    cas = ContentStore(tmp_path / "cas")
    gate = HostCapacityGate(
        tmp_path / "cap.sqlite3",
        HostBudget(host_id="test-host", max_cpu_cores=8.0, max_memory_mb=16384),
    )
    ex = DockerHostExecutor(
        ws,
        cas,
        limits=DockerLimits(max_pg_cpus="4.0", max_pg_memory="6g"),
        capacity_gate=gate,
    )

    # 1. Built-in postgres ServiceSpec dispatch uses custom image/resources/options/url_scheme
    run_calls: list[list[str]] = []

    def fake_pg_run(args, **_kwargs):
        run_calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_pg_run)
    pg_svc = ServiceSpec(
        kind="postgres",
        image="postgres:16-alpine",
        url_env="APP_PG_URL",
        url_scheme="postgresql+asyncpg",
        cpus="1.5",
        memory="2g",
        tmpfs_size="1g",
        shm_size="256m",
        options={"max_connections": 150},
    )
    pg_env = ex._start_service_sidecar(
        pg_svc,
        container_name="dcp-pg-custom",
        run_id="vr-pg",
        lane="integration",
    )
    assert pg_env["APP_PG_URL"] == "postgresql+asyncpg://dcp_test:dcp_test@127.0.0.1:5432/test_db"
    assert pg_env["DATABASE_URL"] == "postgresql://dcp_test:dcp_test@127.0.0.1:5432/test_db"
    docker_run = run_calls[0]
    assert "postgres:16-alpine" in docker_run
    assert docker_run[docker_run.index("--cpus") + 1] == "1.5"
    assert docker_run[docker_run.index("--memory") + 1] == "2g"
    assert docker_run[docker_run.index("--shm-size") + 1] == "256m"
    assert "/var/lib/postgresql/data:rw,nosuid,size=1g" in docker_run
    assert "max_connections=150" in docker_run

    # 2. Unsupported service kind fails fast with ValidationError
    bad_svc = ServiceSpec(kind="mongodb", image="mongo:7")
    with pytest.raises(ValidationError, match="unsupported service kind 'mongodb'"):
        ex._start_service_sidecar(bad_svc, container_name="dcp-mongo", run_id="vr-bad")
    with pytest.raises(ValidationError, match="unsupported service kind 'mongodb'"):
        ex._run_one(
            "vr-bad",
            0,
            CheckCommand(name="mongo-it", argv=("go", "test"), services=(bad_svc,)),
            default_image="golang:1.23-alpine",
            source_dir=tmp_path,
            shared_cache_dir=None,
            cancel_event=None,
        )

    # 3. Extensible custom sidecar provider ('redis'): dispatch, env injection, OOM='service:redis', cleanup
    started_records: list[dict[str, object]] = []

    class FakeRedisProvider:
        def resource_request(self, _executor, service: ServiceSpec, _limits: DockerLimits) -> tuple[float, int]:
            return (0.5, 256)

        def start(
            self,
            _executor,
            service: ServiceSpec,
            *,
            container_name: str,
            run_id: str,
            limits: DockerLimits,
            lane: str,
            network_mode: str = "none",
        ) -> dict[str, str]:
            started_records.append(
                {
                    "container_name": container_name,
                    "run_id": run_id,
                    "lane": lane,
                    "network_mode": network_mode,
                    "image": service.image,
                }
            )
            scheme = service.url_scheme or "redis"
            return {service.url_env: f"{scheme}://127.0.0.1:6379/0"}

    ex.register_service_provider("redis", FakeRedisProvider())
    assert "redis" in ex.supported_service_kinds()

    captured_popen_argv: list[list[str]] = []
    rm_targets: list[str] = []

    def fake_redis_oom_run(args, **_kwargs):
        if args[1] == "inspect":
            target = args[-1]
            return SimpleNamespace(returncode=0, stdout="true\n" if "dcp-svc-redis-" in target else "false\n", stderr="")
        if args[1] == "rm":
            rm_targets.append(args[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class FakePopen:
        def __init__(self, argv, **_kw):
            captured_popen_argv.append(list(argv))
            self.stdout = io.BytesIO(b"redis connection reset\n")
            self.stderr = io.BytesIO(b"")
            self._rc = 1

        def poll(self):
            return self._rc

        def wait(self, timeout=None):
            return self._rc

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(subprocess, "run", fake_redis_oom_run)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    redis_cmd = CheckCommand(
        name="go-cache",
        argv=("go", "test", "./cache/..."),
        services=(ServiceSpec(kind="redis", image="redis:7-alpine", url_env="CACHE_REDIS_URL", url_scheme="redis"),),
        tmpfs_size="1g",
    )
    step, _ = ex._run_one(
        "vr-redis-oom",
        0,
        redis_cmd,
        default_image="golang:1.23-alpine",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cancel_event=None,
    )
    assert step.passed is False
    assert step.oom_killed is True
    assert step.oom_target == "service:redis"
    assert step.oom_service_kind == "redis"
    assert "oom/service:redis:go-cache" in step.failure_summary()
    assert len(started_records) == 1
    assert started_records[0]["network_mode"] == "none"
    env_passed = _extract_env_map(captured_popen_argv[0])
    assert env_passed["CACHE_REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert "DATABASE_URL" not in env_passed
    assert "DCP_TEST_PG_URL" not in env_passed
    assert "PYTEST_BASETEMP" not in env_passed
    assert any(t.startswith("dcp-svc-redis-") for t in rm_targets)
    # Capacity lease released cleanly after verified removal
    assert gate.summary()["active_leases"] == 0

    # 3b. Both container and custom sidecar OOM reports 'both'
    def fake_both_oom_run(args, **_kwargs):
        if args[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_both_oom_run)
    step_both_oom, _ = ex._run_one(
        "vr-both-oom",
        0,
        redis_cmd,
        default_image="golang:1.23-alpine",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cancel_event=None,
    )
    assert step_both_oom.oom_killed is True
    assert step_both_oom.oom_target == "both"
    assert "oom/both:go-cache" in step_both_oom.failure_summary()

    # 4. Sidecar OOM during startup also reports generic 'service:<kind>'
    class OomOnStartRedisProvider:
        def start(self, _executor, service: ServiceSpec, *, container_name: str, **_kw) -> dict[str, str]:
            raise _SidecarStartError(
                f"redis sidecar '{container_name}' OOMKilled before ready",
                oom_killed=True,
                service_kind=service.kind,
            )

    ex.register_service_provider("redis", OomOnStartRedisProvider())
    step_boot_oom, _ = ex._run_one(
        "vr-redis-boot",
        0,
        redis_cmd,
        default_image="golang:1.23-alpine",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cancel_event=None,
    )
    assert step_boot_oom.exit_code == 137
    assert step_boot_oom.oom_killed is True
    assert step_boot_oom.oom_target == "service:redis"
    assert "oom/service:redis:go-cache" in step_boot_oom.failure_summary()


def test_multi_sidecar_shared_network_and_generic_wrapper_tmp_root(tmp_path: Path, monkeypatch) -> None:
    ws = WorkspaceManager(tmp_path / "ws")
    cas = ContentStore(tmp_path / "cas")

    # 1. Multi-sidecar (postgres + redis) shares first sidecar's isolated network namespace
    seen_networks: list[tuple[str, str]] = []

    class RecordingRedisProvider:
        def start(
            self,
            _executor,
            service: ServiceSpec,
            *,
            container_name: str,
            run_id: str,
            limits: DockerLimits,
            lane: str,
            network_mode: str = "none",
        ) -> dict[str, str]:
            seen_networks.append((service.kind, network_mode))
            return {service.url_env: "redis://127.0.0.1:6379/0"}

    ex = DockerHostExecutor(ws, cas, service_providers={"redis": RecordingRedisProvider()})
    rm_targets: list[str] = []
    captured_popen_argv: list[list[str]] = []

    def fake_run(args, **_kwargs):
        if args[1] == "run" and "--network" in args:
            seen_networks.append(("postgres", args[args.index("--network") + 1]))
        if args[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
        if args[1] == "rm":
            rm_targets.append(args[-1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class OkPopen:
        def __init__(self, argv, **_kw):
            captured_popen_argv.append(list(argv))
            self.stdout = io.BytesIO(b"ok\n")
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", OkPopen)

    cmd = CheckCommand(
        name="fullstack",
        argv=("go", "test", "./..."),
        services=(
            ServiceSpec(kind="postgres", url_env="PG_URL", url_scheme="postgresql"),
            ServiceSpec(kind="redis", url_env="REDIS_URL"),
        ),
    )
    step, _ = ex._run_one(
        "vr-multi",
        0,
        cmd,
        default_image="golang:1.23-alpine",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cancel_event=None,
    )
    assert step.passed is True
    assert seen_networks[0] == ("postgres", "none")
    assert seen_networks[1][0] == "redis"
    assert seen_networks[1][1].startswith("container:dcp-pg-vr-multi-0-")
    env_map = _extract_env_map(captured_popen_argv[0])
    assert env_map["PG_URL"].startswith("postgresql://")
    assert env_map["REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert len(rm_targets) == 3  # test container + redis sidecar + postgres sidecar

    # 2. When postgres_image is disabled and generic profile is active, wrapper uses /dcp-tmp
    ex_no_pg_img = DockerHostExecutor(ws, cas, postgres_image=None)
    generic_pg = CheckCommand(
        name="go-pg-inline",
        argv=("go", "test", "./db/..."),
        services=(ServiceSpec(kind="postgres", url_env="APP_DB_URL", url_scheme="postgresql"),),
    )
    argv = ex_no_pg_img.build_docker_argv(
        image="golang:1.23-alpine",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=generic_pg,
        container_name="dcp-inline",
        run_id="vr-inline",
    )
    assert "/dcp-tmp" in _extract_tmpfs_map(argv)
    assert "PGDATA=/dcp-tmp/pgdata;" in argv[-1]
    assert "export APP_DB_URL=postgresql://dcp_test@127.0.0.1:54329/test_db;" in argv[-1]
