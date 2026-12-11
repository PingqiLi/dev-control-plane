#!/usr/bin/env python3
"""Verify Docker execution, PostgreSQL connectivity and sidecar cleanup."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from dcp.core.contracts import CheckCommand, RunSpec
from dcp.core.db import StateDB
from dcp.executors import DockerHostExecutor, DockerLimits, HostBudget, HostCapacityGate, WorkspaceManager


def _create_smoke_repo(root: Path) -> tuple[Path, str]:
    repo = root / "smoke.git"
    work = root / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(repo), str(work)], check=True, capture_output=True)
    for k, v in [("user.name", "DCP Smoke"), ("user.email", "smoke@dcp.local")]:
        subprocess.run(["git", "-C", str(work), "config", k, v], check=True)
    (work / "check_pg.sh").write_text(
        'set -eu\nvalue=$(psql -XAt --set=ON_ERROR_STOP=1 "$DATABASE_URL" -c "SELECT 40 + 2")\n'
        'test "$value" = 42\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "smoke"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return repo, sha


def main() -> int:
    parser = argparse.ArgumentParser(description="Docker and PostgreSQL smoke check")
    parser.add_argument("--docker-image", required=True, help="Verification image containing sh and psql")
    parser.add_argument("--postgres-image", default="postgres:15-alpine")
    parser.add_argument("--scratch-dir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--archive-dir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--min-free-scratch-mb", type=int, default=4096)
    parser.add_argument("--max-cpu", type=float, default=16.0)
    parser.add_argument("--max-mem-mb", type=int, default=48000)
    args = parser.parse_args()

    if args.max_cpu <= 0 or args.max_mem_mb <= 0:
        parser.error("--max-cpu and --max-mem-mb must be positive")
    cpus = min(2.0, args.max_cpu)
    memory_mb = min(2048, args.max_mem_mb)
    args.scratch_dir.mkdir(parents=True, exist_ok=True)
    args.archive_dir.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="dcp-pg-state-", dir=args.archive_dir) as td,
        tempfile.TemporaryDirectory(prefix="dcp-pg-work-", dir=args.scratch_dir) as work_dir,
    ):
        tmp = Path(td)
        gate = HostCapacityGate(
            tmp / "host-capacity.sqlite3",
            HostBudget(
                host_id="docker-pg-smoke",
                max_cpu_cores=args.max_cpu,
                max_memory_mb=args.max_mem_mb,
                min_free_scratch_mb=args.min_free_scratch_mb,
                scratch_dir=args.scratch_dir,
                archive_dir=args.archive_dir,
            ),
        )
        lease = gate.acquire("smoke-1", owner="docker-pg-smoke-cli", cpu_cores=cpus, memory_mb=memory_mb)
        cleanup_ok = False
        try:
            repo, sha = _create_smoke_repo(tmp)
            db = StateDB(tmp / "state.sqlite3")
            ws = WorkspaceManager(Path(work_dir))
            exe = DockerHostExecutor(
                ws,
                db.cas,
                postgres_image=args.postgres_image,
                limits=DockerLimits(memory=f"{memory_mb}m", cpus=str(cpus), pids_limit=256),
            )
            spec = RunSpec(
                project_id="docker-pg-smoke",
                aggregate_key="smoke:1",
                commit_sha=sha,
                executor="docker_host",
                commands=(
                    CheckCommand(
                        name="postgres-check",
                        argv=("sh", "check_pg.sh"),
                        timeout_seconds=120.0,
                        needs_postgres=True,
                        runtime_profile="generic",
                    ),
                ),
                source_repo_path=str(repo),
                docker_image=args.docker_image,
            )
            res = exe.execute("smoke-run-001", spec)
            ps = subprocess.check_output(
                ["docker", "ps", "-aq", "--filter", "label=dcp.managed=true",
                 "--filter", f"label=dcp.owner={ws.owner_id}"],
                text=True,
            ).strip()
            cleanup_ok = ps == ""
            print(
                json.dumps(
                    {
                        "status": res.status,
                        "duration_seconds": round(res.duration_seconds, 3),
                        "cleanup_verified": cleanup_ok,
                        "steps": [s.to_dict() for s in res.steps],
                        "host_summary": gate.summary(),
                    },
                    indent=2,
                )
            )
            return 0 if (res.status == "passed" and cleanup_ok) else 1
        finally:
            gate.release(lease.lease_id, cleanup_verified=cleanup_ok)


if __name__ == "__main__":
    raise SystemExit(main())
