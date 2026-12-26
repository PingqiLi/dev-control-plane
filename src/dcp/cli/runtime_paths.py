"""Runtime storage path & warm-pool configuration helpers for local CLI/server commands.

Supports separating hot execution scratch (`workspaces/` and `host_capacity.sqlite3`) onto
fast storage while keeping SQLite state and CAS defaults 100% backward compatible.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.errors import ValidationError
from ..executors import HostBudget, HostCapacityGate, parse_cpus, parse_memory_mb

WORKSPACE_DIR_ENV = "DCP_WORKSPACE_DIR"
CAPACITY_DB_ENV = "DCP_CAPACITY_DB"
WARM_POOL_SIZE_ENV = "DCP_WARM_POOL_SIZE"

DEFAULT_WARM_POOL_SIZE = 2
MIN_AUTO_WARM_POOL_SIZE = 2
MAX_AUTO_WARM_POOL_SIZE = 8


@dataclass(frozen=True)
class RuntimeStorageConfig:
    workspace_dir: Path
    capacity_db_path: Path
    warm_pool_size: int


def parse_cli_path(raw: str) -> Path:
    text = str(raw)
    if not text.strip():
        raise argparse.ArgumentTypeError("path must be non-empty")
    return Path(text)


def parse_warm_pool_size(raw: str) -> int:
    text = str(raw).strip()
    try:
        val = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"warm pool size must be an integer >= 0, got {raw!r}") from exc
    if val < 0:
        raise argparse.ArgumentTypeError(f"warm pool size must be an integer >= 0, got {raw!r}")
    return val


def add_runtime_storage_args(
    parser: argparse.ArgumentParser,
    *,
    include_warm_pool: bool = False,
    include_workspace_dir: bool = True,
    suppress_defaults: bool = False,
) -> None:
    path_default: Any = argparse.SUPPRESS if suppress_defaults else None
    if include_workspace_dir:
        parser.add_argument(
            "--workspace-dir",
            type=parse_cli_path,
            default=path_default,
            help="hot execution workspace directory for mirrors, worktrees & caches (env DCP_WORKSPACE_DIR)",
        )
    parser.add_argument(
        "--capacity-db",
        type=parse_cli_path,
        default=path_default,
        help="host capacity admission SQLite database path (env DCP_CAPACITY_DB)",
    )
    if include_warm_pool:
        parser.add_argument(
            "--warm-pool-size",
            type=parse_warm_pool_size,
            default=None,
            help=(
                "warm worktree pool slots per project (>= 0; env DCP_WARM_POOL_SIZE; "
                "defaults to min(max(2, workers), 8) in serve)"
            ),
        )


def _validate_path_value(raw: Any, label: str) -> Path:
    text = os.fspath(raw) if isinstance(raw, (str, os.PathLike)) else str(raw)
    if not text.strip():
        raise ValidationError(f"{label} must be a non-empty path")
    return Path(text).expanduser()


def resolve_workspace_dir(
    args: argparse.Namespace | None,
    db_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    raw_cli = getattr(args, "workspace_dir", None) if args is not None else None
    if raw_cli is not None:
        return _validate_path_value(raw_cli, "--workspace-dir")
    env_map = os.environ if env is None else env
    raw_env = env_map.get(WORKSPACE_DIR_ENV)
    if raw_env is not None and raw_env.strip():
        return Path(raw_env.strip()).expanduser()
    return db_path.parent / "workspaces"


def resolve_capacity_db_path(
    args: argparse.Namespace | None,
    db_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    raw_cli = getattr(args, "capacity_db", None) if args is not None else None
    if raw_cli is not None:
        return _validate_path_value(raw_cli, "--capacity-db")
    env_map = os.environ if env is None else env
    raw_env = env_map.get(CAPACITY_DB_ENV)
    if raw_env is not None and raw_env.strip():
        return Path(raw_env.strip()).expanduser()
    return db_dir / "host_capacity.sqlite3"


def _coerce_non_negative_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValidationError(f"{label} must be an integer >= 0, got {raw!r}")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValidationError(f"{label} must be an integer >= 0, got {raw!r}") from exc
    else:
        raise ValidationError(f"{label} must be an integer >= 0, got {raw!r}")
    if val < 0:
        raise ValidationError(f"{label} must be an integer >= 0, got {raw!r}")
    return val


def resolve_warm_pool_size(
    args: argparse.Namespace | None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    raw_cli = getattr(args, "warm_pool_size", None) if args is not None else None
    if raw_cli is not None:
        return _coerce_non_negative_int(raw_cli, "--warm-pool-size")
    env_map = os.environ if env is None else env
    raw_env = env_map.get(WARM_POOL_SIZE_ENV)
    if raw_env is not None and raw_env.strip():
        return _coerce_non_negative_int(raw_env, WARM_POOL_SIZE_ENV)
    cmd = getattr(args, "command", None) if args is not None else None
    if cmd == "serve" or (cmd == "worker" and not bool(getattr(args, "once", False))):
        workers = int(getattr(args, "workers", DEFAULT_WARM_POOL_SIZE))
        return min(max(MIN_AUTO_WARM_POOL_SIZE, workers), MAX_AUTO_WARM_POOL_SIZE)
    return DEFAULT_WARM_POOL_SIZE


def resolve_runtime_storage(
    args: argparse.Namespace | None,
    db_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> RuntimeStorageConfig:
    return RuntimeStorageConfig(
        workspace_dir=resolve_workspace_dir(args, db_path, env=env),
        capacity_db_path=resolve_capacity_db_path(args, db_path.parent, env=env),
        warm_pool_size=resolve_warm_pool_size(args, env=env),
    )


def build_capacity_gate(
    args: argparse.Namespace | None,
    root: Path,
    scratch_dir: Path,
    *,
    capacity_db_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> HostCapacityGate:
    env_map = os.environ if env is None else env
    raw_mem = getattr(args, "max_verify_memory", None) or env_map.get("DCP_MAX_VERIFY_MEMORY") or "32g"
    raw_cpus = getattr(args, "max_verify_cpus", None) or env_map.get("DCP_MAX_VERIFY_CPUS")
    max_cpus = parse_cpus(str(raw_cpus)) if raw_cpus else float(max(2, os.cpu_count() or 4))
    cap_db = capacity_db_path if capacity_db_path is not None else resolve_capacity_db_path(args, root, env=env_map)
    return HostCapacityGate(
        cap_db,
        HostBudget(
            host_id=os.uname().nodename,
            max_cpu_cores=max_cpus,
            max_memory_mb=parse_memory_mb(str(raw_mem)),
            scratch_dir=scratch_dir,
        ),
    )
