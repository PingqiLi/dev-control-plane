"""Tests for new v2 production muscles: TaskBoard DAG, PullRunner, Parallel Lanes, Tree-SHA Cache, GitHub & Acme."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dcp.core import Authenticator, ConflictError, ProjectSpec, StateDB, TaskBoard, TaskSpec
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.providers import MergeOutcomeUnknown
from dcp.server import ControlPlaneApp, CoreHttpClient, PullRunner, create_http_server


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_task_board_dag_path_leases_unattended_dispatch_and_escalation(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "tasks.sqlite3")
    app = ControlPlaneApp(db)
    app.projects.register(
        ProjectSpec(
            project_id="alpha",
            provider="local",
            host="localhost",
            repository_id="R_a",
            repository_slug="org/alpha",
            default_branch="main",
            adapter="generic.v1",
        )
    )
    board = app.tasks

    # T1 & T2 have overlapping path `src/store/`; T3 is disjoint (`apps/ui/`); T4 depends on T1
    board.add_task("alpha", TaskSpec("T1", "Refactor store", priority=10, owned_paths=("src/store",), acceptance=("unit pass",)))
    board.add_task("alpha", TaskSpec("T2", "Add store cache", priority=20, owned_paths=("src/store/cache.py",)))
    board.add_task("alpha", TaskSpec("T3", "Fix UI chart", priority=30, owned_paths=("apps/ui",)))
    board.add_task("alpha", TaskSpec("T4", "Store migration", priority=5, depends_on=("T1",), owned_paths=("alembic/versions",)))

    # T4 is pending (depends on T1); next_ready picks T1 & T3 (skipping T2 due to path overlap with T1!)
    nxt = board.next_ready_tasks("alpha", limit=5)
    assert [t.task_id for t in nxt] == ["T1", "T3"]

    # Unattended dispatcher launches T1 and T3 in parallel
    launched_packets: list[dict] = []

    from dataclasses import replace
    from dcp.harnesses import HarnessRegistry
    from dcp.cli.client import _LocalAppClient
    client = _LocalAppClient(app)
    author_packets = {}

    def request(method, path):
        assert "/context?view=author&paths=lean&read_intent=author&binding=v1." in path
        response = client.request(method, path)
        ctx = response["context"]
        assert response["author_read"]["matched"] and ctx["claim_token"] not in path
        assert ctx["task_id"] not in author_packets
        author_packets[ctx["task_id"]] = ctx
        return response

    registry = HarnessRegistry()
    class Worker:
        def run(self, *, mode, prompt, **kwargs):
            assert mode == "workspace_write"
            ctx = json.loads(prompt)
            assert ctx == author_packets[ctx["task_id"]]
            launched_packets.append(ctx)
            return {"ok": True}

    registry.register(replace(registry.resolve("codex"), headless_run=Worker()))
    dispatched = board.dispatch_ready("alpha", registry=registry, request=request, max_concurrent=4)
    assert [d["task_id"] for d in dispatched] == ["T1", "T3"]
    assert len(json.dumps(launched_packets[0])) < 2048  # Compact ~1-2 KiB worker context packet

    # Claiming T2 while T1 holds `src/store` fails closed with ConflictError
    with pytest.raises(ConflictError):
        board.claim_task("alpha", "T2", owner_thread="thread-T2", harness="codex")

    # Completing T1 releases `src/store` lease AND automatically unblocks T4!
    _, unblocked = board.complete_task("alpha", "T1", summary={"pr": 101})
    assert unblocked == ["T4"]
    nxt2 = board.next_ready_tasks("alpha", limit=5)
    assert [t.task_id for t in nxt2] == ["T4", "T2"]

    # T4's compact context carries T1's completion summary directly (zero PM hop!)
    ctx4 = board.build_task_context("alpha", "T4")
    assert ctx4["upstream_dependencies"]["T1"]["summary"] == {"pr": 101}

    # Recording failures past max_auto_retries escalates T3 and releases its lease
    board.record_failure("alpha", "T3", reason="flaky 1")
    board.record_failure("alpha", "T3", reason="flaky 2")
    esc = board.record_failure("alpha", "T3", reason="still failing")
    assert esc.state == "escalated"
    prog = board.progress_summary("alpha")
    assert prog["done"] == 1
    assert len(prog["escalations"]) == 1


def test_parallel_lanes_speedup_and_git_tree_sha_incremental_cache(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "A")
    (repo / "backend").mkdir()
    (repo / "frontend").mkdir()
    (repo / "backend" / "a.py").write_text("v = 1\n", encoding="utf-8")
    (repo / "frontend" / "b.txt").write_text("ui = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v1")
    c1 = _git(repo, "rev-parse", "HEAD")

    # Commit 2 modifies ONLY backend/, leaving frontend/ tree SHA identical!
    (repo / "backend" / "a.py").write_text("v = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v2 backend only")
    c2 = _git(repo, "rev-parse", "HEAD")

    db = StateDB(tmp_path / "par.sqlite3")
    app = ControlPlaneApp(db)
    spec = ProjectSpec(
        project_id="mono",
        provider="local",
        host="localhost",
        repository_id="R_mono",
        repository_slug="org/mono",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "shared_cache_key": "mono-v1",
                "commands": [
                    {
                        "name": "backend",
                        "stage": 0,
                        "input_paths": ["backend"],
                        "cmd": [sys.executable, "-c", "import time; time.sleep(0.35); print('be ok')"],
                    },
                    {
                        "name": "frontend",
                        "stage": 0,
                        "input_paths": ["frontend"],
                        "cmd": [sys.executable, "-c", "import time; time.sleep(0.35); print('fe ok')"],
                    },
                ],
            }
        },
    )
    app.projects.register(spec)
    plugin = app.plugins.get("generic.v1")

    # Run 1 on c1: both 0.35s lanes run IN PARALLEL (< 0.65s total instead of > 0.70s serial)
    r1 = app.verifier.run_for_project(spec, plugin, aggregate_key="pr:1", commit_sha=c1)
    assert r1.status == "passed"
    assert r1.duration_seconds < 0.65

    # Run 2 on c2 (backend changed only): frontend lane hits Git tree-SHA cache (`cached=True`)!
    r2 = app.verifier.run_for_project(spec, plugin, aggregate_key="pr:1", commit_sha=c2)
    assert r2.status == "passed"
    by_name = {s.name: s for s in r2.steps}
    assert by_name["frontend"].cached is True
    assert by_name["backend"].cached is False


def test_pull_runner_cross_host_end_to_end_over_http(tmp_path: Path) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "A")
    (repo / "check.py").write_text("print('runner ok')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    sha = _git(repo, "rev-parse", "HEAD")

    db = StateDB(tmp_path / "core.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "remote-runner",
                    "token_env": "RUNNER_TOK",
                    "projects": ["*"],
                    "scopes": ["runner:execute", "verify:run", "operations:read"],
                }
            ]
        },
        environ={"RUNNER_TOK": "runner-secret-token-12345"},
    )
    app = ControlPlaneApp(db, auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="svc",
            provider="local",
            host="localhost",
            repository_id="R_svc",
            repository_slug="org/svc",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [{"name": "smoke", "cmd": [sys.executable, "check.py"]}],
                }
            },
        )
    )
    app.ops.submit(
        project_id="svc",
        operation_id="verify-1",
        aggregate_key="pr:5",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["check.py"]},
        authority={"principal": "remote-runner"},
    )

    srv = create_http_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = CoreHttpClient(f"http://127.0.0.1:{port}", token="runner-secret-token-12345")
        runner = PullRunner(client, runner_id="remote-node-1", workspace_root=tmp_path / "runner-ws")
        assert runner.poll_once() is True
        assert runner.poll_once() is False
        op = app.ops.get("svc", "verify-1")
        assert op.state == "succeeded"
        assert op.result["status"] == "passed"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
