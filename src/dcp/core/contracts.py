"""Unified delivery pipeline contracts supporting parallel stages & tree-SHA lane caching."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any

from .errors import ValidationError
from .schema import (
    canonical_bytes,
    check_docker_image,
    check_env_name,
    check_exact_keys,
    check_git_sha,
    check_safe_relpath,
    check_slug,
    check_text,
    sha256_json,
)

VALID_RUNTIME_PROFILES: tuple[str, ...] = ("auto", "python", "generic")
LEGACY_OOM_TARGETS: frozenset[str] = frozenset({"container", "postgres", "both"})
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]{0,63}\Z")
_MEM_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)([kmgKMG]?)[bB]?\Z")


def reject_removed_tmpfs(data, path):
    if isinstance(data, dict) and "pytest_tmpfs_size" in data:
        raise ValidationError(f"{path}.pytest_tmpfs_size has been removed; use {path}.tmpfs_size")


def check_size_spec(value: Any, label: str) -> str:
    text = check_text(value, label, min_len=1, max_len=32, allow_whitespace=False)
    m = _MEM_SIZE_RE.fullmatch(text)
    if not m:
        raise ValidationError(f"{label} must be a valid size specification (e.g. '512m', '4g')")
    num = float(m.group(1))
    if not math.isfinite(num) or num <= 0:
        raise ValidationError(f"{label} must be positive")
    return text


def _check_cpus_spec(value: Any, label: str) -> str:
    text = check_text(value, label, min_len=1, max_len=32, allow_whitespace=False)
    try:
        num = float(text)
    except ValueError as exc:
        raise ValidationError(f"{label} must be a positive number") from exc
    if not math.isfinite(num) or num <= 0:
        raise ValidationError(f"{label} must be finite and positive")
    return text


def _check_url_scheme(value: Any, label: str) -> str:
    text = check_text(value, label, min_len=1, max_len=64, allow_whitespace=False)
    if _URL_SCHEME_RE.fullmatch(text) is None:
        raise ValidationError(f"{label} must be a valid URL scheme")
    return text


def _check_oom_target(value: Any, label: str = "step.oom_target") -> str:
    text = check_text(value, label, min_len=1, max_len=128, allow_whitespace=False)
    if text in LEGACY_OOM_TARGETS:
        return text
    if text.startswith("service:"):
        kind = text[len("service:") :]
        check_slug(kind, f"{label} service kind")
        return text
    raise ValidationError(
        f"{label} must be 'container', 'postgres', 'both', or 'service:<kind>'"
    )


@dataclass(frozen=True)
class ServiceSpec:
    """Declarative sidecar service dependency attached to a verification command."""

    kind: str
    image: str | None = None
    url_env: str = "DATABASE_URL"
    url_scheme: str | None = None
    cpus: str | None = None
    memory: str | None = None
    tmpfs_size: str | None = None
    shm_size: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        check_slug(self.kind, "service.kind")
        if self.image is not None:
            check_docker_image(self.image, "service.image")
        check_env_name(self.url_env, "service.url_env")
        if self.url_scheme is not None:
            _check_url_scheme(self.url_scheme, "service.url_scheme")
        if self.cpus is not None:
            _check_cpus_spec(self.cpus, "service.cpus")
        if self.memory is not None:
            check_size_spec(self.memory, "service.memory")
        if self.tmpfs_size is not None:
            check_size_spec(self.tmpfs_size, "service.tmpfs_size")
        if self.shm_size is not None:
            check_size_spec(self.shm_size, "service.shm_size")
        if not isinstance(self.options, dict):
            raise ValidationError("service.options must be a mapping")
        for key in self.options:
            check_text(key, "service.options key", min_len=1, max_len=128, allow_whitespace=False)
        canonical_bytes(self.options)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "url_env": self.url_env,
        }
        for key in ("image", "url_scheme", "cpus", "memory", "tmpfs_size", "shm_size"):
            val = getattr(self, key)
            if val is not None:
                out[key] = val
        if self.options:
            out["options"] = copy.deepcopy(self.options)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServiceSpec:
        reject_removed_tmpfs(data, "service")
        check_exact_keys(
            data,
            required={"kind"},
            optional={
                "image",
                "url_env",
                "url_scheme",
                "cpus",
                "memory",
                "tmpfs_size",
                "shm_size",
                "options",
            },
            label="service",
        )
        raw_url_env = data.get("url_env")
        url_env = "DATABASE_URL" if raw_url_env is None else raw_url_env
        raw_options = data.get("options")
        if raw_options is None:
            options: dict[str, Any] = {}
        elif isinstance(raw_options, dict):
            options = copy.deepcopy(raw_options)
        else:
            raise ValidationError("service.options must be a mapping")
        return cls(
            kind=data["kind"],
            image=data.get("image"),
            url_env=url_env,
            url_scheme=data.get("url_scheme"),
            cpus=data.get("cpus"),
            memory=data.get("memory"),
            tmpfs_size=data.get("tmpfs_size"),
            shm_size=data.get("shm_size"),
            options=options,
        )


@dataclass(frozen=True)
class CheckCommand:
    """One bounded verification lane/step supporting parallel stage execution and tree-SHA caching."""

    name: str
    argv: tuple[str, ...]
    timeout_seconds: float = 300.0
    env: dict[str, str] = field(default_factory=dict)
    cwd_rel: str = "."
    stage: int = 0  # Commands with the same stage run in parallel!
    docker_image: str | None = None
    input_paths: tuple[str, ...] = ()  # Subtrees hashed for lane-level incremental reuse
    needs_postgres: bool = False  # Provision isolated PG inside container when True
    pg_url_env: str = "DATABASE_URL"  # Env var name exported with the isolated PG URL
    pg_url_scheme: str = "postgresql"  # URL scheme (e.g. 'postgresql' or 'postgresql+asyncpg')
    cpus: str | None = None  # Optional per-lane CPU quota override (clamped by host cap)
    memory: str | None = None  # Optional per-lane memory quota override (clamped by host cap)
    pids_limit: int | None = None
    pg_cpus: str | None = None
    pg_memory: str | None = None
    pg_tmpfs_size: str | None = None
    pg_shm_size: str | None = None
    pg_max_connections: int | None = None
    services: tuple[ServiceSpec, ...] = ()
    tmpfs_size: str = "4g"
    runtime_profile: str = "auto"  # "auto" | "python" | "generic"

    def __post_init__(self) -> None:
        check_text(self.name, "command.name", allow_whitespace=False)
        check_safe_relpath(self.cwd_rel, "command.cwd_rel")
        if self.docker_image is not None:
            check_docker_image(self.docker_image, "command.docker_image")
        if not isinstance(self.services, tuple) or not all(isinstance(s, ServiceSpec) for s in self.services):
            raise ValidationError("command.services must be a tuple of ServiceSpec")
        check_size_spec(self.tmpfs_size, "command.tmpfs_size")
        if type(self.runtime_profile) is not str or self.runtime_profile not in VALID_RUNTIME_PROFILES:
            raise ValidationError(
                f"command.runtime_profile must be one of {', '.join(VALID_RUNTIME_PROFILES)}"
            )

    def effective_services(self) -> tuple[ServiceSpec, ...]:
        """Return explicit `services`, or synthesize an equivalent postgres ServiceSpec for legacy configs."""
        if self.services:
            return self.services
        if not self.needs_postgres:
            return ()
        options: dict[str, Any] = {}
        if self.pg_max_connections is not None:
            options["max_connections"] = int(self.pg_max_connections)
        return (
            ServiceSpec(
                kind="postgres",
                url_env=self.pg_url_env or "DATABASE_URL",
                url_scheme=self.pg_url_scheme or None,
                cpus=self.pg_cpus,
                memory=self.pg_memory,
                tmpfs_size=self.pg_tmpfs_size,
                shm_size=self.pg_shm_size,
                options=options,
            ),
        )

    @property
    def cmd_digest(self) -> str:
        payload: dict[str, Any] = {
            "digest_version": 2,
            "name": self.name,
            "argv": list(self.argv),
            "timeout_seconds": float(self.timeout_seconds),
            "env": sorted(self.env.items()),
            "cwd_rel": self.cwd_rel,
            "stage": int(self.stage),
            "docker_image": self.docker_image,
            "input_paths": list(self.input_paths),
            "needs_postgres": self.needs_postgres,
            "pg_url_env": self.pg_url_env,
            "pg_url_scheme": self.pg_url_scheme,
            "tmpfs_size": self.tmpfs_size,
            "cpus": self.cpus,
            "memory": self.memory,
            "pids_limit": self.pids_limit,
            "pg_cpus": self.pg_cpus,
            "pg_memory": self.pg_memory,
            "pg_tmpfs_size": self.pg_tmpfs_size,
            "pg_shm_size": self.pg_shm_size,
            "pg_max_connections": self.pg_max_connections,
        }
        if self.services:
            payload["services"] = [s.to_dict() for s in self.services]
        if self.runtime_profile != "auto":
            payload["runtime_profile"] = self.runtime_profile
        return sha256_json(payload)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "argv": list(self.argv),
            "timeout_seconds": self.timeout_seconds,
            "env": dict(self.env),
            "cwd_rel": self.cwd_rel,
            "stage": self.stage,
            "docker_image": self.docker_image,
            "input_paths": list(self.input_paths),
            "needs_postgres": self.needs_postgres,
            "pg_url_env": self.pg_url_env,
            "pg_url_scheme": self.pg_url_scheme,
            "tmpfs_size": self.tmpfs_size,
        }
        for key in (
            "cpus",
            "memory",
            "pids_limit",
            "pg_cpus",
            "pg_memory",
            "pg_tmpfs_size",
            "pg_shm_size",
            "pg_max_connections",
        ):
            val = getattr(self, key)
            if val is not None:
                out[key] = val
        if self.services:
            out["services"] = [s.to_dict() for s in self.services]
        if self.runtime_profile != "auto":
            out["runtime_profile"] = self.runtime_profile
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckCommand:
        if not isinstance(data, dict):
            raise ValidationError("command must be a mapping")
        reject_removed_tmpfs(data, "command")
        raw_name = data.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValidationError("command.name must be a non-empty string")
        raw_argv = data.get("argv")
        if not isinstance(raw_argv, (list, tuple)) or not raw_argv:
            raise ValidationError("command.argv must be a non-empty list")
        raw_env = data.get("env")
        if raw_env is None:
            env: dict[str, str] = {}
        elif isinstance(raw_env, dict):
            env = {str(k): str(v) for k, v in raw_env.items()}
        else:
            raise ValidationError("command.env must be a mapping")
        raw_input_paths = data.get("input_paths")
        if raw_input_paths is None:
            input_paths: tuple[str, ...] = ()
        elif isinstance(raw_input_paths, (list, tuple)):
            input_paths = tuple(str(p) for p in raw_input_paths)
        else:
            raise ValidationError("command.input_paths must be a list")
        raw_services = data.get("services")
        if raw_services is None:
            services: tuple[ServiceSpec, ...] = ()
        elif isinstance(raw_services, (list, tuple)):
            services = tuple(ServiceSpec.from_dict(s) for s in raw_services)
        else:
            raise ValidationError("command.services must be a list")

        raw_profile = data.get("runtime_profile")
        if raw_profile is None:
            runtime_profile = "auto"
        elif type(raw_profile) is str:
            runtime_profile = raw_profile
        else:
            raise ValidationError("command.runtime_profile must be a string")

        def _opt_str(key: str) -> str | None:
            val = data.get(key)
            return None if val is None else str(val)

        def _opt_int(key: str) -> int | None:
            val = data.get(key)
            if val is None:
                return None
            if isinstance(val, bool):
                raise ValidationError(f"command.{key} must be an integer")
            return int(val)

        return cls(
            name=raw_name,
            argv=tuple(str(a) for a in raw_argv),
            timeout_seconds=float(data.get("timeout_seconds", 300.0)),
            env=env,
            cwd_rel=str(data.get("cwd_rel", ".")),
            stage=int(data.get("stage", 0)),
            docker_image=_opt_str("docker_image"),
            input_paths=input_paths,
            needs_postgres=bool(data.get("needs_postgres", False)),
            pg_url_env=str(data.get("pg_url_env", "DATABASE_URL")),
            pg_url_scheme=str(data.get("pg_url_scheme", "postgresql")),
            cpus=_opt_str("cpus"),
            memory=_opt_str("memory"),
            pids_limit=_opt_int("pids_limit"),
            pg_cpus=_opt_str("pg_cpus"),
            pg_memory=_opt_str("pg_memory"),
            pg_tmpfs_size=_opt_str("pg_tmpfs_size"),
            pg_shm_size=_opt_str("pg_shm_size"),
            pg_max_connections=_opt_int("pg_max_connections"),
            services=services,
            tmpfs_size=data.get("tmpfs_size", cls.tmpfs_size),
            runtime_profile=runtime_profile,
        )


@dataclass(frozen=True)
class RunSpec:
    """Canonical verification plan bound to an exact commit/tree."""

    project_id: str
    aggregate_key: str
    commit_sha: str
    executor: str  # "local_sandbox" | "docker_host" | "github_actions" | "remote_runner"
    commands: tuple[CheckCommand, ...]
    source_repo_path: str | None = None
    shared_cache_key: str | None = None
    docker_image: str | None = None
    fail_fast: bool = False
    reasons: tuple[str, ...] = ()
    repository_identity: str | None = None
    required_workflows: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        check_text(self.project_id, "run.project_id", allow_whitespace=False)
        check_text(self.aggregate_key, "run.aggregate_key", allow_whitespace=False)
        check_git_sha(self.commit_sha, "run.commit_sha")
        check_text(self.executor, "run.executor", allow_whitespace=False)
        if not self.commands and self.executor != "github_actions":
            raise ValidationError("run.commands: no_verify_commands_configured")
        seen = set()
        for index, command in enumerate(self.commands):
            if command.name in seen:
                raise ValidationError(f"run.commands[{index}].name: duplicate command {command.name!r}")
            seen.add(command.name)
        if self.docker_image is not None:
            check_docker_image(self.docker_image, "run.docker_image")
        if self.repository_identity is not None:
            check_text(self.repository_identity, "run.repository_identity", allow_whitespace=False)

    @property
    def plan_digest(self) -> str:
        # Exclude diagnostic `reasons` and host-local `source_repo_path` so cosmetic reason text
        # or cross-host runner checkout paths never invalidate cache reuse!
        return sha256_json(
            {
                "plan_digest_version": 2,
                "project_id": self.project_id,
                "repository_identity": self.repository_identity,
                "commit_sha": self.commit_sha,
                "executor": self.executor,
                "commands": [c.cmd_digest for c in self.commands],
                "shared_cache_key": self.shared_cache_key,
                "docker_image": self.docker_image,
                "fail_fast": self.fail_fast,
                "required_workflows": sorted(set(self.required_workflows)),
            }
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "project_id": self.project_id,
            "aggregate_key": self.aggregate_key,
            "commit_sha": self.commit_sha,
            "executor": self.executor,
            "commands": [c.to_dict() for c in self.commands],
            "shared_cache_key": self.shared_cache_key,
            "docker_image": self.docker_image,
            "fail_fast": self.fail_fast,
            "reasons": list(self.reasons),
            "repository_identity": self.repository_identity,
            "required_workflows": list(self.required_workflows),
        }
        if self.source_repo_path is not None:
            out["source_repo_path"] = self.source_repo_path
        return out

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        source_repo_path: str | None = None,
    ) -> RunSpec:
        if not isinstance(data, dict):
            raise ValidationError("run_spec must be a mapping")
        raw_cmds = data.get("commands")
        if not isinstance(raw_cmds, (list, tuple)):
            raise ValidationError("run_spec.commands must be a list")
        commands = tuple(CheckCommand.from_dict(c) for c in raw_cmds)
        raw_reasons = data.get("reasons")
        if raw_reasons is None:
            reasons: tuple[str, ...] = ()
        elif isinstance(raw_reasons, (list, tuple)):
            reasons = tuple(str(r) for r in raw_reasons)
        else:
            raise ValidationError("run_spec.reasons must be a list")
        raw_wfs = data.get("required_workflows")
        if raw_wfs is None:
            required_workflows: tuple[str, ...] = ()
        elif isinstance(raw_wfs, (list, tuple)):
            required_workflows = tuple(str(w) for w in raw_wfs if str(w).strip())
        else:
            raise ValidationError("run_spec.required_workflows must be a list")

        eff_repo_path = source_repo_path if source_repo_path is not None else data.get("source_repo_path")
        raw_cache_key = data.get("shared_cache_key")
        raw_image = data.get("docker_image")
        raw_repo_id = data.get("repository_identity")
        return cls(
            project_id=str(data.get("project_id", "")),
            aggregate_key=str(data.get("aggregate_key", "")),
            commit_sha=str(data.get("commit_sha", "")),
            executor=str(data.get("executor", "")),
            commands=commands,
            source_repo_path=str(eff_repo_path) if eff_repo_path is not None else None,
            shared_cache_key=str(raw_cache_key) if raw_cache_key is not None else None,
            docker_image=str(raw_image) if raw_image is not None else None,
            fail_fast=bool(data.get("fail_fast", False)),
            reasons=reasons,
            repository_identity=str(raw_repo_id).strip() if raw_repo_id is not None and str(raw_repo_id).strip() else None,
            required_workflows=required_workflows,
        )


@dataclass(frozen=True)
class StepResult:
    name: str
    argv: tuple[str, ...]
    exit_code: int
    duration_seconds: float
    timed_out: bool = False
    truncated: bool = False
    cached: bool = False
    tree_sha: str | None = None
    stdout_cas_sha256: str | None = None
    stderr_cas_sha256: str | None = None
    tail_excerpt: str = ""
    # Newly added diagnostics placed strictly after original fields to preserve positional compatibility.
    cancelled: bool = False
    stop_reason: str | None = None  # "timeout" | "cancelled" | "fail_fast" | None
    oom_killed: bool | None = None  # True / False / None (unknown)
    oom_target: str | None = None  # "container" | "postgres" | "service:<kind>" | "both" | None
    queue_wait_seconds: float = 0.0
    timeout_seconds: float | None = None
    test_events_cas_sha256: str | None = None
    test_summary: dict[str, Any] | None = None
    reused_from_run_id: str | None = None
    reuse_reason: str | None = None

    def __post_init__(self) -> None:
        if self.oom_target is not None:
            _check_oom_target(self.oom_target, "step.oom_target")

    @property
    def oom_service_kind(self) -> str | None:
        """Extract service kind for legacy 'postgres' or generic 'service:<kind>' OOM targets."""
        if self.oom_target == "postgres":
            return "postgres"
        if self.oom_target is not None and self.oom_target.startswith("service:"):
            return self.oom_target[len("service:") :]
        return None

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled and self.oom_killed is not True

    def failure_summary(self) -> str:
        """Compact, unambiguous diagnostic string for step failures."""
        budget = f"/{int(round(self.timeout_seconds))}s" if self.timeout_seconds else ""
        elapsed = f"{self.duration_seconds:.1f}s"
        if self.stop_reason == "fail_fast":
            return f"fail_fast:{self.name}({elapsed})"
        if self.stop_reason == "cancelled" or self.cancelled:
            return f"cancelled:{self.name}({elapsed})"
        if self.stop_reason == "timeout" or self.timed_out:
            return f"timeout:{self.name}({elapsed}{budget})"
        if self.oom_killed is True:
            tgt = f"/{self.oom_target}" if self.oom_target else ""
            return f"oom{tgt}:{self.name}(rc={self.exit_code},{elapsed})"
        return f"failed:{self.name}(rc={self.exit_code},{elapsed})"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 4),
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "stop_reason": self.stop_reason,
            "oom_killed": self.oom_killed,
            "oom_target": self.oom_target,
            "queue_wait_seconds": round(self.queue_wait_seconds, 4),
            "truncated": self.truncated,
            "cached": self.cached,
            "tree_sha": self.tree_sha,
            "passed": self.passed,
            "stdout_cas_sha256": self.stdout_cas_sha256,
            "stderr_cas_sha256": self.stderr_cas_sha256,
            "tail_excerpt": self.tail_excerpt,
        }
        if self.timeout_seconds is not None:
            out["timeout_seconds"] = round(self.timeout_seconds, 2)
        if self.test_events_cas_sha256 is not None:
            out["test_events_cas_sha256"] = self.test_events_cas_sha256
        if self.test_summary is not None:
            out["test_summary"] = self.test_summary
        if self.reused_from_run_id:
            out.update(reused_from_run_id=self.reused_from_run_id, reuse_reason=self.reuse_reason)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StepResult:
        if not isinstance(data, dict):
            raise ValidationError("step result must be a mapping")
        raw_argv = data.get("argv") or ()
        if not isinstance(raw_argv, (list, tuple)):
            raise ValidationError("step.argv must be a list")
        return cls(
            name=str(data["name"]),
            argv=tuple(str(a) for a in raw_argv),
            exit_code=int(data["exit_code"]),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            timed_out=bool(data.get("timed_out", False)),
            truncated=bool(data.get("truncated", False)),
            cached=bool(data.get("cached", False)),
            tree_sha=str(data["tree_sha"]) if data.get("tree_sha") is not None else None,
            stdout_cas_sha256=(
                str(data["stdout_cas_sha256"]) if data.get("stdout_cas_sha256") is not None else None
            ),
            stderr_cas_sha256=(
                str(data["stderr_cas_sha256"]) if data.get("stderr_cas_sha256") is not None else None
            ),
            tail_excerpt=str(data.get("tail_excerpt", "")),
            cancelled=bool(data.get("cancelled", False)),
            stop_reason=str(data["stop_reason"]) if data.get("stop_reason") is not None else None,
            oom_killed=bool(data["oom_killed"]) if data.get("oom_killed") is not None else None,
            oom_target=str(data["oom_target"]) if data.get("oom_target") is not None else None,
            queue_wait_seconds=float(data.get("queue_wait_seconds", 0.0)),
            timeout_seconds=float(data["timeout_seconds"]) if data.get("timeout_seconds") is not None else None,
            test_events_cas_sha256=(
                str(data["test_events_cas_sha256"]) if data.get("test_events_cas_sha256") is not None else None
            ),
            test_summary=dict(data["test_summary"]) if isinstance(data.get("test_summary"), dict) else None,
            reused_from_run_id=data.get("reused_from_run_id"),
            reuse_reason=data.get("reuse_reason"),
        )


@dataclass(frozen=True)
class VerificationResult:
    run_id: str
    project_id: str
    aggregate_key: str
    commit_sha: str
    executor: str
    status: str  # "passed" | "failed" | "uncertain"
    steps: tuple[StepResult, ...]
    duration_seconds: float
    workspace_prep_seconds: float = 0.0
    workspace_bytes_written: int = 0
    evidence_cas_sha256: str | None = None
    error: str | None = None
    reused_from_run_id: str | None = None
    reuse_reason: str | None = None

    def reused_for(self, aggregate_key: str, reason: str) -> VerificationResult:
        """Attach request-local provenance without rewriting the original execution."""
        return replace(self, aggregate_key=aggregate_key, reused_from_run_id=self.run_id, reuse_reason=reason)

    def all_cas_digests(self) -> list[str]:
        out: list[str] = []
        if self.evidence_cas_sha256:
            out.append(self.evidence_cas_sha256)
        for s in self.steps:
            if s.stdout_cas_sha256:
                out.append(s.stdout_cas_sha256)
            if s.stderr_cas_sha256:
                out.append(s.stderr_cas_sha256)
            if s.test_events_cas_sha256:
                out.append(s.test_events_cas_sha256)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            **({"reused_from_run_id": self.reused_from_run_id, "reuse_reason": self.reuse_reason}
               if self.reused_from_run_id else {}),
            "project_id": self.project_id,
            "aggregate_key": self.aggregate_key,
            "commit_sha": self.commit_sha,
            "executor": self.executor,
            "status": self.status,
            "steps": [s.to_dict() for s in self.steps],
            "duration_seconds": round(self.duration_seconds, 4),
            "workspace_prep_seconds": round(self.workspace_prep_seconds, 4),
            "workspace_bytes_written": self.workspace_bytes_written,
            "evidence_cas_sha256": self.evidence_cas_sha256,
            "error": self.error,
        }


@dataclass(frozen=True)
class ReviewFinding:
    finding_id: str
    severity: str
    resolved: bool
    summary: str = ""
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "severity": self.severity,
            "resolved": self.resolved,
            "summary": self.summary,
            "path": self.path,
        }


@dataclass(frozen=True)
class ReviewVerdict:
    status: str  # "approved" | "waiting" | "blocked" | "uncertain"
    reason: str
    generation_count: int = 0
    unresolved_counts: dict[str, int] = field(default_factory=dict)
    findings: tuple[ReviewFinding, ...] = ()
    next_check_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "generation_count": self.generation_count,
            "unresolved_counts": dict(self.unresolved_counts),
            "findings": [f.to_dict() for f in self.findings],
            "next_check_at": self.next_check_at,
        }


@dataclass(frozen=True)
class MergePlan:
    allowed: bool
    reason: str
    strategy: str = "squash"
    queue_lock_key: str | None = None
    requires_rechain: bool = False
    target_branch: str = "main"
    owner_action_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "strategy": self.strategy,
            "queue_lock_key": self.queue_lock_key,
            "requires_rechain": self.requires_rechain,
            "owner_action_required": self.owner_action_required,
            "target_branch": self.target_branch,
        }


@dataclass(frozen=True)
class GateDecision:
    project_id: str
    aggregate_key: str
    head_sha: str
    status: str  # "ready" | "waiting" | "owner_action" | "uncertain" | "merged"
    reason: str
    actionable: bool
    verification: dict[str, Any] | None
    review: dict[str, Any]
    merge: dict[str, Any]
    observed_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "aggregate_key": self.aggregate_key,
            "head_sha": self.head_sha,
            "status": self.status,
            "reason": self.reason,
            "actionable": self.actionable,
            "verification": self.verification,
            "review": self.review,
            "merge": self.merge,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class WakeSignal:
    project_id: str
    delivery_id: str
    aggregate_key: str
    target: str
    reason: str
    head_sha: str
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "delivery_id": self.delivery_id,
            "aggregate_key": self.aggregate_key,
            "target": self.target,
            "reason": self.reason,
            "head_sha": self.head_sha,
            "summary": self.summary,
        }
