"""Hardened Docker container executor: parallel lanes, RO cache + writable tmpfs, service sidecars, uid mapping.

Fixes all v2 adversarial review findings:
- Runs same-stage lanes in parallel via ThreadPoolExecutor (cuts CI latency in half).
- Passes `--user <uid>:<gid>`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, and
  `--label dcp.managed=true` so containers NEVER leave root-owned debris and orphan containers
  can be reaped cleanly after crashes.
- Mounts shared wheelhouse/dependency store `:ro` at `/ro-cache` while provisioning writable tmpfs
  scoped by runtime profile (`python` -> `/dcp-pytest-tmp` with Python/pytest/uv env vars;
  `generic` -> `/dcp-tmp` with clean POSIX env vars) — solving BOTH read-only lock errors AND
  btrfs/overlayfs SQLite D-state hangs without polluting non-Python runtimes!
- Supports per-lane `cmd.docker_image` and declarative sidecar services (`cmd.effective_services()`,
  with built-in hardened PostgreSQL provider and extensible custom service providers).
- Streams stdout/stderr with bounded memory (`cas.put_stream`) and supports live `cancel_event`.
"""

from __future__ import annotations

from .docker_env import python_profile_env_args
from .docker_names import run_name, sidecar_container_name

import inspect
import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Protocol

from ..core.cas import ContentStore
from ..core.contracts import (
    VALID_RUNTIME_PROFILES,
    CheckCommand,
    RunSpec,
    ServiceSpec,
    StepResult,
    VerificationResult,
)
from ..core.errors import ValidationError
from ..core.schema import check_docker_image, check_safe_relpath, check_slug
from .capacity import (
    CapacityRejected, CapacityUnavailable, HostCapacityGate, acquire_capacity, effective_lane_priority,
    parse_cpus, parse_memory_mb,
)
from ._output import ProcessOutput
from ._stage_runner import (
    abort_stage, cancel_stop_reason, cancelled_step, format_failure_summary, run_cancellable, run_stages, trigger_fail_fast,
)
from .pytest_events_runtime import PytestEventCapture
from .workspace import WorkspaceManager

_PYTHON_EXE_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|pypy\d*|pytest(?:\d+(?:\.\d+)*)?|py\.test|uv)$",
    re.IGNORECASE,
)
_SHELL_EXE_NAMES = frozenset({"sh", "bash", "dash", "zsh"})
_PYTHON_SHELL_TOKEN_RE = re.compile(
    r"(?:^|[\s;/&|()=])(?:[^\s'\";&|()]*/)?(?:python(?:\d+(?:\.\d+)*)?|pypy\d*|pytest(?:\d+(?:\.\d+)*)?|py\.test|uv)(?:$|[\s'\";&|()])",
    re.IGNORECASE,
)
_PYTHON_ENV_KEYS = frozenset({"PYTEST_BASETEMP", "PYTEST_ADDOPTS", "PYTHONPATH", "UV_CACHE_DIR", "VIRTUAL_ENV"})


def _resolve_runtime_profile(cmd: CheckCommand) -> str:
    """Resolve effective container runtime profile ('python' or 'generic') for a CheckCommand."""
    if cmd.runtime_profile == "python":
        return "python"
    if cmd.runtime_profile == "generic":
        return "generic"
    if cmd.runtime_profile != "auto":
        raise ValidationError(
            f"command.runtime_profile must be one of {', '.join(VALID_RUNTIME_PROFILES)}"
        )

    for key, val in cmd.env.items():
        if key in _PYTHON_ENV_KEYS or "/dcp-pytest-tmp" in val:
            return "python"

    for arg in cmd.argv:
        if "/dcp-pytest-tmp" in arg or arg == "--basetemp" or arg.startswith("--basetemp="):
            return "python"

    if not cmd.argv:
        return "generic"

    # Unwrap simple command wrappers like `env K=V ...` or `timeout 60 ...`
    idx = 0
    while idx < len(cmd.argv):
        head = os.path.basename(cmd.argv[idx]).lower()
        if head == "env":
            idx += 1
            while idx < len(cmd.argv) and (cmd.argv[idx].startswith("-") or "=" in cmd.argv[idx]):
                idx += 1
            continue
        if head == "timeout":
            idx += 1
            while idx < len(cmd.argv) and cmd.argv[idx].startswith("-"):
                idx += 1
            if idx < len(cmd.argv):
                idx += 1  # skip duration token
            continue
        break

    if idx >= len(cmd.argv):
        return "generic"

    raw_exe = cmd.argv[idx]
    exe = os.path.basename(raw_exe)
    if _PYTHON_EXE_RE.fullmatch(exe) or "/.venv/bin/" in raw_exe or raw_exe.startswith(".venv/bin/"):
        return "python"

    if exe.lower() in _SHELL_EXE_NAMES:
        for j in range(idx + 1, len(cmd.argv)):
            tok = cmd.argv[j]
            if tok.startswith("-") and "c" in tok[1:] and (j + 1) < len(cmd.argv):
                script = cmd.argv[j + 1]
                if _PYTHON_SHELL_TOKEN_RE.search(script):
                    return "python"
                break

    return "generic"


class _SidecarStartError(RuntimeError):
    """Raised when a service sidecar fails to become ready, preserving OOM diagnostics."""

    def __init__(
        self,
        message: str,
        *,
        oom_killed: bool | None = None,
        service_kind: str = "postgres",
        cancelled: bool = False,
    ) -> None:
        super().__init__(message)
        self.oom_killed = oom_killed
        self.service_kind = service_kind
        self.cancelled = cancelled


class ServiceSidecarProvider(Protocol):
    """Extensible provider protocol for starting isolated Docker service sidecars."""

    def start(
        self,
        executor: DockerHostExecutor,
        service: ServiceSpec,
        *,
        container_name: str,
        run_id: str,
        limits: DockerLimits,
        lane: str,
        network_mode: str = "none",
    ) -> dict[str, str]: ...


class PostgresSidecarProvider:
    """Built-in hardened PostgreSQL sidecar provider."""

    def uses_sidecar(self, executor: DockerHostExecutor, service: ServiceSpec) -> bool:
        return bool(service.image or executor.postgres_image)

    def resource_request(
        self,
        executor: DockerHostExecutor,
        service: ServiceSpec,
        limits: DockerLimits,
    ) -> tuple[float, int]:
        pg_cpus = _clamp_cpus(service.cpus, limits.max_pg_cpus) if service.cpus else limits.pg_cpus
        pg_memory = _clamp_memory(service.memory, limits.max_pg_memory) if service.memory else limits.pg_memory
        return parse_cpus(pg_cpus), parse_memory_mb(pg_memory)

    def start(
        self,
        executor: DockerHostExecutor,
        service: ServiceSpec,
        *,
        container_name: str,
        run_id: str,
        limits: DockerLimits,
        lane: str,
        network_mode: str = "none",
        cancel_event: Any = None,
    ) -> dict[str, str]:
        return executor._start_private_pg_sidecar(
            container_name,
            run_id,
            limits=limits,
            lane=lane,
            service=service,
            network_mode=network_mode,
            cancel_event=cancel_event,
        )


def _clamp_memory(requested: str, cap: str) -> str:
    req_mb = parse_memory_mb(requested)
    cap_mb = parse_memory_mb(cap)
    return cap if req_mb > cap_mb else requested


def _clamp_cpus(requested: str, cap: str) -> str:
    req_c = parse_cpus(requested)
    cap_c = parse_cpus(cap)
    return cap if req_c > cap_c else requested


def parse_container_user(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+:[0-9]+", value):
        raise ValueError("container user must be a numeric UID:GID")
    return value


@dataclass(frozen=True)
class DockerLimits:
    cpus: str = "2.0"
    memory: str = "12g"
    pids_limit: int = 1024
    network_mode: str = "none"
    secondary_tmpfs_size: str = "512m"
    pg_cpus: str = "2.0"
    pg_memory: str = "4g"
    pg_tmpfs_size: str = "2g"
    pg_shm_size: str = "512m"
    pg_max_connections: int = 200
    max_container_cpus: str = "6.0"
    max_container_memory: str = "16g"
    max_pg_cpus: str = "4.0"
    max_pg_memory: str = "6g"
    container_user: str | None = None

    def __post_init__(self) -> None:
        if self.container_user is not None:
            parse_container_user(self.container_user)


def _build_private_pg_wrapper(tmp_root: str) -> str:
    return (
        "set -e; "
        f"PGDATA={tmp_root}/pgdata; "
        f'mkdir -p "$PGDATA" {tmp_root}/pgrun; '
        'initdb -D "$PGDATA" --username=dcp_test --auth=trust --no-locale --encoding=UTF8 >/dev/null; '
        f'pg_ctl -D "$PGDATA" -o "-k {tmp_root}/pgrun -h 127.0.0.1 -p 54329 -F -c fsync=off" '
        f"-l {tmp_root}/pg.log start >/dev/null; "
        "trap 'pg_ctl -D \"$PGDATA\" -m immediate stop >/dev/null 2>&1 || true' EXIT; "
        "createdb -h 127.0.0.1 -p 54329 -U dcp_test test_db; "
        "export DCP_TEST_PG_URL='postgresql+psycopg://dcp_test@127.0.0.1:54329/test_db'; "
        "export DATABASE_URL='postgresql://dcp_test@127.0.0.1:54329/test_db'; "
    )


_PRIVATE_PG_WRAPPER = _build_private_pg_wrapper("/dcp-pytest-tmp")


def _worktree_ro_git_mounts(source_dir: Path) -> list[str]:
    """Resolve read-only bind mounts for Git worktree metadata so git reads work inside Docker."""
    dot_git = source_dir / ".git"
    if not dot_git.is_file():
        return []
    try:
        content = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    if not content.startswith("gitdir:"):
        return []
    raw_gitdir = content[len("gitdir:") :].strip()
    if not raw_gitdir or "\n" in raw_gitdir or "\x00" in raw_gitdir or ":" in raw_gitdir:
        return []
    gitdir_path = Path(raw_gitdir)
    if not gitdir_path.is_absolute():
        gitdir_path = (source_dir / gitdir_path).resolve()
    else:
        gitdir_path = Path(os.path.normpath(str(gitdir_path)))
    if not gitdir_path.is_dir():
        return []

    mounts: list[Path] = []
    common_path: Path | None = None
    commondir_file = gitdir_path / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            raw_common = ""
        if raw_common and "\n" not in raw_common and "\x00" not in raw_common and ":" not in raw_common:
            cand = Path(raw_common)
            cand = Path(os.path.normpath(str(cand if cand.is_absolute() else (gitdir_path / cand))))
            if cand.is_dir():
                common_path = cand
                mounts.append(common_path)

    if common_path is None:
        mounts.append(gitdir_path)
    else:
        try:
            gitdir_path.relative_to(common_path)
        except ValueError:
            mounts.append(gitdir_path)

    seen: set[str] = set()
    specs: list[str] = []
    for m in mounts:
        ms = str(m)
        if ms in ("", "/", "/workspace") or ms in seen or ":" in ms:
            continue
        seen.add(ms)
        specs.append(f"{ms}:{ms}:ro")
    return specs


class DockerHostExecutor:
    """Runs verification lanes in hardened, network-free containers with zero multi-GB copies."""

    name = "docker_host"
    _resolve_runtime_profile = staticmethod(_resolve_runtime_profile)

    def __init__(
        self,
        workspaces: WorkspaceManager,
        cas: ContentStore,
        *,
        default_image: str = "python:3.12-slim",
        postgres_image: str | None = "postgres:15-alpine",
        limits: DockerLimits | None = None,
        docker_bin: str = "docker",
        max_parallel_lanes: int = 4,
        capacity_gate: HostCapacityGate | None = None,
        boot_epoch: str | None = None,
        service_providers: dict[str, ServiceSidecarProvider] | None = None,
    ) -> None:
        self.workspaces = workspaces
        self.cas = cas
        self.default_image = check_docker_image(default_image, "default_image")
        self.postgres_image = (
            check_docker_image(postgres_image, "postgres_image") if postgres_image else None
        )
        self.limits = limits or DockerLimits()
        self.docker_bin = docker_bin
        self.max_parallel_lanes = max(1, max_parallel_lanes)
        self.capacity_gate = capacity_gate
        self.boot_epoch = boot_epoch or f"b-{uuid.uuid4().hex[:12]}"
        self._service_providers: dict[str, Any] = {
            "postgres": PostgresSidecarProvider(),
        }
        if service_providers:
            for kind, provider in service_providers.items():
                self.register_service_provider(kind, provider)

    def register_service_provider(self, kind: str, provider: ServiceSidecarProvider) -> None:
        """Register or override a sidecar service provider for a normalized service kind."""
        norm_kind = check_slug(kind, "service.kind")
        if not hasattr(provider, "start") and not callable(provider):
            raise ValidationError(f"service provider for {norm_kind!r} must implement start()")
        self._service_providers[norm_kind] = provider

    def supported_service_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._service_providers))

    @staticmethod
    def _service_oom_target(service_kind: str) -> str:
        return "postgres" if service_kind == "postgres" else f"service:{service_kind}"

    _sidecar_container_name = staticmethod(sidecar_container_name)

    def _service_resource_request(
        self,
        service: ServiceSpec,
        provider: Any,
        limits: DockerLimits,
    ) -> tuple[float, int]:
        if hasattr(provider, "resource_request"):
            return provider.resource_request(self, service, limits)
        sc_cpus = _clamp_cpus(service.cpus, limits.max_pg_cpus) if service.cpus else "1.0"
        sc_mem = _clamp_memory(service.memory, limits.max_pg_memory) if service.memory else "512m"
        return parse_cpus(sc_cpus), parse_memory_mb(sc_mem)

    def _start_service_sidecar(
        self,
        service: ServiceSpec,
        *,
        container_name: str,
        run_id: str,
        limits: DockerLimits | None = None,
        lane: str = "service",
        network_mode: str = "none",
        cancel_event: Any = None,
    ) -> dict[str, str]:
        """Dispatch sidecar startup to the registered provider for `service.kind`."""
        provider = self._service_providers.get(service.kind)
        if provider is None:
            supported = ", ".join(sorted(self._service_providers))
            raise ValidationError(
                f"unsupported service kind {service.kind!r} (supported: {supported or 'none'})"
            )
        eff = limits or self.limits
        start_fn = provider.start if hasattr(provider, "start") else provider
        kwargs: dict[str, Any] = {
            "container_name": container_name,
            "run_id": run_id,
            "limits": eff,
            "lane": lane,
        }
        sig = inspect.signature(start_fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "network_mode" in sig.parameters or has_varkw:
            kwargs["network_mode"] = network_mode
        elif network_mode != "none":
            raise ValidationError(
                f"service provider for {service.kind!r} does not support shared sidecar networking"
            )
        if "cancel_event" in sig.parameters or has_varkw:
            kwargs["cancel_event"] = cancel_event
        return start_fn(self, service, **kwargs)

    def _effective_limits(self, cmd: CheckCommand | None) -> DockerLimits:
        """Merge optional per-lane `CheckCommand` resource overrides clamped by host hard limits."""
        base = self.limits
        if cmd is None:
            return base
        return replace(
            base,
            cpus=_clamp_cpus(cmd.cpus, base.max_container_cpus) if cmd.cpus else base.cpus,
            memory=_clamp_memory(cmd.memory, base.max_container_memory) if cmd.memory else base.memory,
            pids_limit=min(max(64, int(cmd.pids_limit)), 4096) if cmd.pids_limit is not None else base.pids_limit,
            pg_cpus=_clamp_cpus(cmd.pg_cpus, base.max_pg_cpus) if cmd.pg_cpus else base.pg_cpus,
            pg_memory=_clamp_memory(cmd.pg_memory, base.max_pg_memory) if cmd.pg_memory else base.pg_memory,
            pg_tmpfs_size=_clamp_memory(cmd.pg_tmpfs_size, base.max_pg_memory) if cmd.pg_tmpfs_size else base.pg_tmpfs_size,
            pg_shm_size=_clamp_memory(cmd.pg_shm_size, base.max_pg_memory) if cmd.pg_shm_size else base.pg_shm_size,
            pg_max_connections=min(max(20, int(cmd.pg_max_connections)), 1000)
            if cmd.pg_max_connections is not None
            else base.pg_max_connections,
        )

    def _start_private_pg_sidecar(
        self,
        pg_name: str,
        run_id: str,
        *,
        limits: DockerLimits | None = None,
        lane: str = "integration",
        service: ServiceSpec | None = None,
        network_mode: str = "none",
        cancel_event: Any = None,
    ) -> dict[str, str]:
        """Start an isolated, network-free (`--network none`) private PostgreSQL sidecar."""
        pg_image = service.image if (service is not None and service.image) else self.postgres_image
        if not pg_image:
            raise ValidationError("postgres sidecar requires postgres_image or service.image")
        eff = limits or self.limits
        pg_cpus = _clamp_cpus(service.cpus, eff.max_pg_cpus) if (service and service.cpus) else eff.pg_cpus
        pg_memory = _clamp_memory(service.memory, eff.max_pg_memory) if (service and service.memory) else eff.pg_memory
        pg_tmpfs_size = (
            _clamp_memory(service.tmpfs_size, eff.max_pg_memory)
            if (service and service.tmpfs_size)
            else eff.pg_tmpfs_size
        )
        pg_shm_size = (
            _clamp_memory(service.shm_size, eff.max_pg_memory)
            if (service and service.shm_size)
            else eff.pg_shm_size
        )
        pg_max_connections = eff.pg_max_connections
        if service is not None and "max_connections" in service.options:
            raw_mc = service.options["max_connections"]
            if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or raw_mc <= 0:
                raise ValidationError("postgres service.options.max_connections must be a positive integer")
            pg_max_connections = min(max(20, raw_mc), 1000)

        cmd = [
            self.docker_bin,
            "run",
            "-d",
            "--name",
            pg_name,
            "--label",
            "dcp.managed=true",
            "--label",
            f"dcp.owner={self.workspaces.owner_id}",
            "--label",
            f"dcp.boot_epoch={self.boot_epoch}",
            "--label",
            "dcp.role=postgres",
            "--label",
            f"dcp.lane={lane}",
            "--label",
            f"dcp.run_id={run_id}",
            "--network",
            network_mode,
            "--memory",
            pg_memory,
            "--cpus",
            pg_cpus,
            "--pids-limit",
            "256",
            "--shm-size",
            pg_shm_size,
            "--tmpfs",
            f"/var/lib/postgresql/data:rw,nosuid,size={pg_tmpfs_size}",
            "-e",
            "POSTGRES_USER=dcp_test",
            "-e",
            "POSTGRES_PASSWORD=dcp_test",
            "-e",
            "POSTGRES_DB=test_db",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            pg_image,
            "-c",
            "fsync=off",
            "-c",
            "synchronous_commit=off",
            "-c",
            "full_page_writes=off",
            "-c",
            "shared_buffers=256MB",
            "-c",
            "max_wal_size=256MB",
            "-c",
            "min_wal_size=32MB",
            "-c",
            "checkpoint_completion_target=0.9",
            "-c",
            f"max_connections={pg_max_connections}",
        ]
        try:
            proc = run_cancellable(cmd, timeout=30.0, cancel_event=cancel_event)
            if proc is None:
                raise _SidecarStartError("cancelled", cancelled=True, service_kind="postgres")
            if proc.returncode != 0:
                raise RuntimeError(f"failed to start private PG sidecar: {proc.stderr.strip()[:300]}")
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                ready = run_cancellable(
                    [self.docker_bin, "exec", pg_name, "pg_isready", "-U", "dcp_test", "-d", "test_db"],
                    timeout=5.0, cancel_event=cancel_event,
                )
                if ready is None:
                    raise _SidecarStartError("cancelled", cancelled=True, service_kind="postgres")
                if ready.returncode == 0:
                    default_url = "postgresql://dcp_test:dcp_test@127.0.0.1:5432/test_db"
                    env = {"DATABASE_URL": default_url, "DCP_TEST_PG_URL": default_url}
                    if service is not None:
                        scheme = service.url_scheme or "postgresql"
                        env[service.url_env or "DATABASE_URL"] = f"{scheme}://dcp_test:dcp_test@127.0.0.1:5432/test_db"
                    return env
                # Fail fast if PG already exited/OOMKilled before becoming ready
                if self._inspect_oom_killed(pg_name, cancel_event=cancel_event) is True:
                    raise _SidecarStartError(
                        f"private PG sidecar '{pg_name}' was OOMKilled before ready",
                        oom_killed=True, service_kind="postgres",
                    )
                cancel_event.wait(0.25) if cancel_event is not None else time.sleep(0.25)
            oom = self._inspect_oom_killed(pg_name, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                raise _SidecarStartError("cancelled", cancelled=True, service_kind="postgres")
            raise _SidecarStartError(
                f"private PG sidecar '{pg_name}' failed to become ready within 25s"
                + (" (OOMKilled)" if oom is True else ""),
                oom_killed=oom, service_kind="postgres",
            )
        except BaseException as exc:
            if not (isinstance(exc, _SidecarStartError) and exc.cancelled):
                trigger_fail_fast(cancel_event)
            self._remove_container_verified(pg_name)
            raise

    def build_docker_argv(
        self,
        *,
        image: str,
        source_dir: Path,
        shared_cache_dir: Path | None,
        cmd: CheckCommand,
        container_name: str,
        run_id: str,
        pg_sidecar_name: str | None = None,
        pg_env: dict[str, str] | None = None,
        service_sidecar_name: str | None = None,
        service_env: dict[str, str] | None = None,
        limits: DockerLimits | None = None,
        event_capture: PytestEventCapture | None = None,
    ) -> list[str]:
        safe_image = check_docker_image(image, "docker_image")
        safe_cwd = check_safe_relpath(cmd.cwd_rel, "cwd_rel")
        workdir = "/workspace" if safe_cwd == "." else f"/workspace/{safe_cwd}"
        eff = limits or self._effective_limits(cmd)
        uid_gid = eff.container_user or f"{os.getuid()}:{os.getgid()}"
        home_tmpfs_options = ""
        tmpfs_mode = ""
        if eff.container_user is not None:
            uid, gid = eff.container_user.split(":")
            home_tmpfs_options = f",uid={uid},gid={gid},mode=0700"
            tmpfs_mode = ",mode=1777"
        sidecar_name = service_sidecar_name or pg_sidecar_name
        net_mode = f"container:{sidecar_name}" if sidecar_name else eff.network_mode
        profile = _resolve_runtime_profile(cmd)
        tmp_root = "/dcp-pytest-tmp" if profile == "python" else "/dcp-tmp"
        eff_tmpfs_size = cmd.tmpfs_size
        sec_tmpfs = _clamp_memory(eff_tmpfs_size, eff.secondary_tmpfs_size)

        argv = [
            self.docker_bin,
            "run",
            "--name",
            container_name,
            "--label",
            "dcp.managed=true",
            "--label",
            f"dcp.owner={self.workspaces.owner_id}",
            "--label",
            f"dcp.boot_epoch={self.boot_epoch}",
            "--label",
            "dcp.role=test",
            "--label",
            f"dcp.lane={cmd.name}",
            "--label",
            f"dcp.run_id={run_id}",
            "--user",
            uid_gid,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--network",
            net_mode,
            "--cpus",
            eff.cpus,
            "--memory",
            eff.memory,
            "--pids-limit",
            str(eff.pids_limit),
            "--tmpfs",
            f"{tmp_root}:rw,nosuid,nodev,exec,size={eff_tmpfs_size}{home_tmpfs_options}",
            "--tmpfs",
            f"/tmp:rw,nosuid,nodev,exec,size={sec_tmpfs}{tmpfs_mode}",
            "-v",
            f"{source_dir}:/workspace:rw",
            "-w",
            workdir,
            "-e",
            f"HOME={tmp_root}",
            "-e",
            f"TMPDIR={tmp_root}",
            "-e",
            f"XDG_CACHE_HOME={tmp_root}/xdg",
        ]
        if profile == "python":
            argv.extend(python_profile_env_args(tmp_root, cmd.env))
        argv.extend(
            [
                "-e",
                "GIT_CONFIG_GLOBAL=/dev/null",
                "-e",
                "GIT_CONFIG_COUNT=1",
                "-e",
                "GIT_CONFIG_KEY_0=safe.directory",
                "-e",
                "GIT_CONFIG_VALUE_0=*",
            ]
        )
        if eff.container_user is not None and (source_dir / ".git").is_file():
            argv.extend(["-v", f"{source_dir}/.git:/workspace/.git:ro"])
        for git_ro_mount in _worktree_ro_git_mounts(source_dir):
            argv.extend(["-v", git_ro_mount])
        if shared_cache_dir is not None:
            # Read-only cache/store mount; writable lock/scratch stays in tmpfs!
            argv.extend(["-v", f"{shared_cache_dir}:/ro-cache:ro", "-e", "DCP_RO_CACHE=/ro-cache"])

        eff_services = cmd.effective_services()
        pg_service = next((s for s in eff_services if s.kind == "postgres"), None)
        merged_svc_env: dict[str, str] = {}
        if pg_env:
            merged_svc_env.update(pg_env)
        if service_env:
            merged_svc_env.update(service_env)
        if merged_svc_env:
            for k, v in sorted(merged_svc_env.items()):
                argv.extend(["-e", f"{k}={v}"])
            if pg_service is not None and pg_service.url_env and pg_service.url_env not in merged_svc_env:
                scheme = pg_service.url_scheme or "postgresql"
                custom_url = f"{scheme}://dcp_test:dcp_test@127.0.0.1:5432/test_db"
                argv.extend(["-e", f"{pg_service.url_env}={custom_url}"])
        for k, v in sorted(cmd.env.items()):
            argv.extend(["-e", f"{k}={v}"])
        if event_capture is not None:
            event_capture.extend_docker_argv(argv, cmd=cmd, profile=profile)
        argv.append(safe_image)
        if pg_service is not None and not sidecar_name:
            inner = " ".join(shlex.quote(a) for a in cmd.argv)
            extra_export = ""
            if pg_service.url_env and pg_service.url_env not in ("DATABASE_URL", "DCP_TEST_PG_URL"):
                if cmd.services and pg_service.url_scheme:
                    custom_url = f"{pg_service.url_scheme}://dcp_test@127.0.0.1:54329/test_db"
                    extra_export = f"export {pg_service.url_env}={shlex.quote(custom_url)}; "
                else:
                    extra_export = f'export {pg_service.url_env}="$DCP_TEST_PG_URL"; '
            argv.extend(["sh", "-c", _build_private_pg_wrapper(tmp_root) + extra_export + "exec " + inner])
        else:
            argv.extend(cmd.argv)
        return argv

    def _remove_container_verified(self, container_ref: str) -> bool:
        """Remove one container by unique name/ID and return True only when confirmed absent."""
        try:
            proc = subprocess.run(
                [self.docker_bin, "rm", "-f", container_ref],
                capture_output=True,
                timeout=20,
                check=False,
            )
        except Exception:
            return False
        if proc.returncode == 0:
            return True
        err_txt = (
            proc.stderr.decode("utf-8", errors="replace")
            if isinstance(proc.stderr, (bytes, bytearray))
            else str(proc.stderr or "")
        ).lower()
        return "no such container" in err_txt

    def _inspect_oom_killed(self, container_name: str, *, cancel_event: Any = None) -> bool | None:
        """Return `State.OOMKilled` for a container before removal, or None if unavailable."""
        try:
            proc = run_cancellable(
                [self.docker_bin, "inspect", "--format", "{{.State.OOMKilled}}", container_name],
                timeout=10.0, cancel_event=cancel_event,
            )
        except Exception:
            return None
        if proc is None or proc.returncode != 0:
            return None
        raw = proc.stdout.strip().lower()
        if raw == "true":
            return True
        if raw == "false":
            return False
        return None

    def list_managed_containers(self) -> dict[str, Any]:
        """List all Docker containers labeled with `dcp.managed=true` and `dcp.owner=<self.workspaces.owner_id>`."""
        owner_id = self.workspaces.owner_id
        try:
            proc = subprocess.run(
                [
                    self.docker_bin,
                    "ps",
                    "-a",
                    "--filter",
                    "label=dcp.managed=true",
                    "--filter",
                    f"label=dcp.owner={owner_id}",
                    "--format",
                    '{{.ID}}\t{{.Label "dcp.run_id"}}\t{{.Label "dcp.role"}}\t{{.Label "dcp.boot_epoch"}}\t{{.Label "dcp.lane"}}\t{{.State}}',
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except Exception as exc:
            return {"owner_id": owner_id, "containers": [], "error": str(exc)}
        if proc.returncode != 0:
            return {
                "owner_id": owner_id,
                "containers": [],
                "error": proc.stderr.strip()[:200],
            }

        containers: list[dict[str, str]] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            cid = parts[0].strip()
            if not cid:
                continue
            rid = parts[1].strip() if len(parts) > 1 else ""
            role = parts[2].strip() if len(parts) > 2 else ""
            epoch = parts[3].strip() if len(parts) > 3 else ""
            lane = parts[4].strip() if len(parts) > 4 else ""
            state = parts[5].strip() if len(parts) > 5 else ""
            containers.append(
                {
                    "id": cid,
                    "run_id": rid,
                    "role": role,
                    "boot_epoch": epoch,
                    "lane": lane,
                    "state": state,
                }
            )
        return {"owner_id": owner_id, "containers": containers}

    def reconcile_orphan_containers(
        self,
        *,
        active_run_ids: set[str] | None = None,
        managed_containers: dict[str, Any] | list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Safely reconcile leftover containers owned strictly by this `state_dir`'s persistent owner ID.

        Never touches untagged legacy containers or containers belonging to other DCP instances.
        Only reaps containers whose `dcp.owner` matches `self.workspaces.owner_id`, from a prior
        `boot_epoch`, and whose `dcp.run_id` is not in `active_run_ids`.
        """
        owner_id = self.workspaces.owner_id
        if managed_containers is None:
            listed = self.list_managed_containers()
        elif isinstance(managed_containers, dict):
            listed = managed_containers
        else:
            listed = {"owner_id": owner_id, "containers": list(managed_containers)}

        if listed.get("error"):
            return {
                "owner_id": owner_id,
                "reaped": [],
                "failed": [],
                "failed_details": [],
                "preserved": [],
                "error": str(listed["error"]),
            }

        keep_runs = set(active_run_ids or ())
        reaped: list[str] = []
        failed: list[str] = []
        failed_details: list[dict[str, str]] = []
        preserved: list[dict[str, str]] = []
        for entry in listed.get("containers") or ():
            cid = str(entry.get("id") or "").strip()
            if not cid:
                continue
            rid = str(entry.get("run_id") or "").strip()
            role = str(entry.get("role") or "").strip()
            epoch = str(entry.get("boot_epoch") or "").strip()
            lane = str(entry.get("lane") or "").strip()
            if epoch == self.boot_epoch:
                preserved.append(
                    {
                        "id": cid,
                        "run_id": rid,
                        "role": role,
                        "boot_epoch": epoch,
                        "lane": lane,
                        "reason": "current_boot",
                    }
                )
                continue
            if rid and rid in keep_runs:
                preserved.append(
                    {
                        "id": cid,
                        "run_id": rid,
                        "role": role,
                        "boot_epoch": epoch,
                        "lane": lane,
                        "reason": "active_run",
                    }
                )
                continue
            if self._remove_container_verified(cid):
                reaped.append(cid)
            else:
                failed.append(cid)
                failed_details.append(
                    {
                        "id": cid,
                        "run_id": rid,
                        "role": role,
                        "boot_epoch": epoch,
                        "lane": lane,
                    }
                )

        return {
            "owner_id": owner_id,
            "reaped": reaped,
            "failed": failed,
            "failed_details": failed_details,
            "preserved": preserved,
        }

    def reap_orphan_containers(self, *, active_run_ids: set[str] | None = None) -> int:
        """Remove owner-scoped leftover `dcp.managed=true` containers after an unexpected host crash."""
        report = self.reconcile_orphan_containers(active_run_ids=active_run_ids)
        return len(report.get("reaped") or ())

    def _run_one(
        self,
        run_id: str,
        idx: int,
        cmd: CheckCommand,
        *,
        default_image: str,
        source_dir: Path,
        shared_cache_dir: Path | None,
        cancel_event: threading.Event | None,
        capacity_priority: int = 0,
    ) -> tuple[StepResult, int]:
        eff = self._effective_limits(cmd)
        eff_services = cmd.effective_services()
        sidecar_services: list[tuple[ServiceSpec, Any]] = []
        for svc in eff_services:
            provider = self._service_providers.get(svc.kind)
            if provider is None:
                supported = ", ".join(sorted(self._service_providers))
                raise ValidationError(
                    f"unsupported service kind {svc.kind!r} (supported: {supported or 'none'})"
                )
            uses_sc = provider.uses_sidecar(self, svc) if hasattr(provider, "uses_sidecar") else True
            if uses_sc:
                sidecar_services.append((svc, provider))

        req_cpus = parse_cpus(eff.cpus)
        req_mem_mb = parse_memory_mb(eff.memory)
        for svc, provider in sidecar_services:
            sc_cpus, sc_mem_mb = self._service_resource_request(svc, provider, eff)
            req_cpus += sc_cpus
            req_mem_mb += sc_mem_mb

        lease_id: str | None = None
        queue_wait_seconds = 0.0
        lease_ttl = 300.0
        if self.capacity_gate is not None:
            cand_lease = f"lane:{run_id}:{idx}:{uuid.uuid4().hex[:8]}"
            lease, queue_wait_seconds = acquire_capacity(
                self.capacity_gate, cand_lease,
                capacity_priority=effective_lane_priority(
                    capacity_priority, cmd, req_cpus=req_cpus, req_mem_mb=req_mem_mb,
                ),
                owner=f"{self.workspaces.owner_id}:{self.boot_epoch}:{run_id}:{cmd.name}",
                cpu_cores=req_cpus,
                memory_mb=req_mem_mb,
                lease_seconds=lease_ttl,
                cancel_event=cancel_event,
            )
            if lease is None:
                return cancelled_step(
                    cmd, cancel_event, queue_wait_seconds=queue_wait_seconds,
                    tail_excerpt="[cancelled while waiting for host capacity]",
                ), 0
            lease_id = lease.lease_id

        exec_tok = uuid.uuid4().hex[:8]
        cname = f"dcp-{run_name(run_id)}-{idx}-{exec_tok}"
        primary_sidecar_name: str | None = None
        merged_service_env: dict[str, str] = {}
        started_sidecars: list[tuple[str, str]] = []
        created_targets: list[str] = []
        with PytestEventCapture(cmd, event_root=self.workspaces.live_events_dir(run_id, cmd.name), preserve_on_cancel=self.workspaces.should_preserve_live_events) as ev_cap:
            try:
                for svc_idx, (svc, _provider) in enumerate(sidecar_services):
                    if cancel_event is not None and cancel_event.is_set():
                        return cancelled_step(cmd, cancel_event, queue_wait_seconds=queue_wait_seconds), 0
                    sname = self._sidecar_container_name(svc.kind, run_id, idx, exec_tok, svc_idx)
                    net_mode = "none" if primary_sidecar_name is None else f"container:{primary_sidecar_name}"
                    # Register before starting so timeouts/errors still verify container cleanup and capacity release.
                    created_targets.append(sname)
                    try:
                        s_env = self._start_service_sidecar(
                            svc,
                            container_name=sname,
                            run_id=run_id,
                            limits=eff,
                            lane=cmd.name,
                            network_mode=net_mode,
                            cancel_event=cancel_event,
                        )
                    except _SidecarStartError as exc:
                        if exc.cancelled:
                            return cancelled_step(cmd, cancel_event, queue_wait_seconds=queue_wait_seconds), 0
                        if exc.oom_killed is True:
                            trigger_fail_fast(cancel_event)
                            return (
                                StepResult(
                                    name=cmd.name,
                                    argv=cmd.argv,
                                    exit_code=137,
                                    duration_seconds=0.0,
                                    timed_out=False,
                                    cancelled=False,
                                    stop_reason=None,
                                    oom_killed=True,
                                    oom_target=self._service_oom_target(exc.service_kind or svc.kind),
                                    queue_wait_seconds=queue_wait_seconds,
                                    timeout_seconds=cmd.timeout_seconds,
                                    tail_excerpt=str(exc),
                                ),
                                0,
                            )
                        raise
                    if primary_sidecar_name is None:
                        primary_sidecar_name = sname
                    started_sidecars.append((svc.kind, sname))
                    merged_service_env.update(s_env)

                if cancel_event is not None and cancel_event.is_set():
                    return cancelled_step(cmd, cancel_event, queue_wait_seconds=queue_wait_seconds), 0

                docker_argv = self.build_docker_argv(
                    image=cmd.docker_image or default_image,
                    source_dir=source_dir,
                    shared_cache_dir=shared_cache_dir,
                    cmd=cmd,
                    container_name=cname,
                    run_id=run_id,
                    pg_sidecar_name=primary_sidecar_name,
                    pg_env=merged_service_env or None,
                    limits=eff,
                    event_capture=ev_cap,
                )
                # Start execution budget strictly AFTER host capacity admission and service readiness!
                t0 = time.monotonic()
                last_renew = t0
                timed_out = False
                cancelled = False
                stop_reason: str | None = None
                proc = subprocess.Popen(docker_argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                created_targets.append(cname)
                output = ProcessOutput(self.cas, proc)

                deadline = t0 + cmd.timeout_seconds
                while proc.poll() is None:
                    now_m = time.monotonic()
                    if lease_id is not None and self.capacity_gate is not None and (now_m - last_renew) >= 60.0:
                        try:
                            self.capacity_gate.renew(lease_id, lease_seconds=lease_ttl)
                        except Exception:
                            pass
                        last_renew = now_m
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        stop_reason = cancel_stop_reason(cancel_event)
                    elif now_m >= deadline:
                        timed_out = True
                        stop_reason = "timeout"
                        trigger_fail_fast(cancel_event)
                    if stop_reason:
                        subprocess.run([self.docker_bin, "kill", cname], capture_output=True, timeout=15, check=False)
                        proc.kill()
                        break
                    time.sleep(0.05)
                exit_code = proc.wait(timeout=10.0)
                if exit_code != 0 and not cancelled:
                    trigger_fail_fast(cancel_event)
                elapsed = time.monotonic() - t0
                test_oom = self._inspect_oom_killed(cname)
                sidecar_ooms = [
                    (skind, self._inspect_oom_killed(sname)) for skind, sname in started_sidecars
                ]
                oom_services = [skind for skind, soom in sidecar_ooms if soom is True]
                if test_oom is True and oom_services:
                    oom_killed: bool | None = True
                    oom_target: str | None = "both"
                elif test_oom is True:
                    oom_killed = True
                    oom_target = "container"
                elif oom_services:
                    oom_killed = True
                    oom_target = self._service_oom_target(oom_services[0])
                elif test_oom is False and all(soom is False for _, soom in sidecar_ooms):
                    oom_killed = False
                    oom_target = None
                else:
                    oom_killed = None
                    oom_target = None
                if oom_killed is True:
                    trigger_fail_fast(cancel_event)
            except BaseException:
                abort_stage(cancel_event)
                raise
            finally:
                all_removed = True
                for target in reversed(created_targets):
                    if not self._remove_container_verified(target):
                        all_removed = False
                if lease_id is not None and self.capacity_gate is not None:
                    if all_removed:
                        self.capacity_gate.release(lease_id, cleanup_verified=True)
                    # If container removal could not be verified, keep capacity leased until TTL/reaper settles it!

            out_ref, err_ref, truncated, tail = output.finish()
            stopped = timed_out or cancelled
            final_exit = -9 if stopped and exit_code == 0 else exit_code
            ev_sha, test_summary, ev_bw = ev_cap.finalize(
                self.cas, exit_code=final_exit, timed_out=timed_out, cancelled=cancelled, oom_killed=oom_killed
            )
        bw = (out_ref.stored_bytes if out_ref else 0) + (err_ref.stored_bytes if err_ref else 0) + ev_bw
        return (
            StepResult(
                name=cmd.name,
                argv=cmd.argv,
                exit_code=final_exit,
                duration_seconds=elapsed,
                timed_out=timed_out,
                cancelled=cancelled,
                stop_reason=stop_reason,
                oom_killed=oom_killed,
                oom_target=oom_target,
                queue_wait_seconds=queue_wait_seconds,
                timeout_seconds=cmd.timeout_seconds,
                truncated=truncated,
                stdout_cas_sha256=out_ref.sha256 if out_ref else None,
                stderr_cas_sha256=err_ref.sha256 if err_ref else None,
                tail_excerpt=tail,
                test_events_cas_sha256=ev_sha,
                test_summary=test_summary,
            ),
            bw,
        )

    def execute(
        self,
        run_id: str,
        spec: RunSpec,
        *,
        cancel_event: threading.Event | None = None,
        precomputed_steps: dict[str, StepResult] | None = None,
        on_step_complete: Callable[[StepResult], None] | None = None,
        capacity_priority: int = 0,
    ) -> VerificationResult:
        if not spec.source_repo_path:
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor=self.name,
                status="uncertain",
                steps=(),
                duration_seconds=0.0,
                error="source_repo_path_missing",
            )

        default_image = spec.docker_image or self.default_image
        started = time.monotonic()
        results_by_name: dict[str, StepResult] = dict(precomputed_steps or {})
        prep_seconds = 0.0
        bytes_written = 0
        to_run = [c for c in spec.commands if c.name not in results_by_name]

        if to_run:
            try:
                with self.workspaces.ephemeral_checkout(
                    project_id=spec.project_id,
                    source_repo=Path(spec.source_repo_path),
                    commit_sha=spec.commit_sha,
                    shared_cache_key=spec.shared_cache_key,
                    container_user=self.limits.container_user,
                ) as ws:
                    prep_seconds = ws.prep_seconds
                    bytes_written = run_stages(
                        to_run,
                        results_by_name,
                        max_parallel_lanes=self.max_parallel_lanes,
                        fail_fast=spec.fail_fast,
                        cancel_event=cancel_event,
                        on_step_complete=on_step_complete,
                        capacity_gate=self.capacity_gate,
                        run_lane=lambda idx, cmd, lane_cancel: self._run_one(
                            run_id,
                            idx,
                            cmd,
                            default_image=default_image,
                            source_dir=ws.source_dir,
                            shared_cache_dir=ws.shared_cache_dir,
                            cancel_event=lane_cancel,
                            capacity_priority=capacity_priority,
                        ),
                    )
            except (CapacityRejected, CapacityUnavailable):
                raise
            except Exception as exc:
                ordered = tuple(results_by_name[c.name] for c in spec.commands if c.name in results_by_name)
                return VerificationResult(
                    run_id=run_id,
                    project_id=spec.project_id,
                    aggregate_key=spec.aggregate_key,
                    commit_sha=spec.commit_sha,
                    executor=self.name,
                    status="uncertain",
                    steps=ordered,
                    duration_seconds=time.monotonic() - started,
                    workspace_prep_seconds=prep_seconds,
                    workspace_bytes_written=bytes_written,
                    error=f"{type(exc).__name__}: {exc}",
                )

        ordered_steps = tuple(
            results_by_name[c.name] for c in spec.commands if c.name in results_by_name
        )
        status = (
            "passed"
            if (ordered_steps and len(ordered_steps) == len(spec.commands) and all(s.passed for s in ordered_steps))
            else "failed"
        )
        err_summary = format_failure_summary(ordered_steps) if status == "failed" else None
        evidence_ref = self.cas.put_json(
            {
                "run_id": run_id,
                "plan": spec.to_dict(),
                "status": status,
                "error": err_summary,
                "steps": [s.to_dict() for s in ordered_steps],
            }
        )
        bytes_written += evidence_ref.stored_bytes
        return VerificationResult(
            run_id=run_id,
            project_id=spec.project_id,
            aggregate_key=spec.aggregate_key,
            commit_sha=spec.commit_sha,
            executor=self.name,
            status=status,
            steps=ordered_steps,
            duration_seconds=time.monotonic() - started,
            workspace_prep_seconds=prep_seconds,
            workspace_bytes_written=bytes_written,
            evidence_cas_sha256=evidence_ref.sha256,
            error=err_summary,
        )
