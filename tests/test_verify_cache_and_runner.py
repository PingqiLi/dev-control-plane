"""Tests for PIPE-16: complete verification cache keys & single-track Pull Runner RunSpec settlement."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dcp.core import Authenticator, ProjectSpec, StateDB
from dcp.core.contracts import CheckCommand, RunSpec, StepResult, VerificationResult
from dcp.core.schema import loads_strict_json
from dcp.executors import GitHubActionsExecutor, WorkspaceManager
from dcp.pipeline import VerificationService
from dcp.plugins import default_registry
from dcp.plugins.generic import (
    DeclarativeMergePolicy,
    DeclarativeReviewGate,
    FileInboxWakeNotifier,
)
from dcp.plugins.protocol import ProjectPlugin
from dcp.server import ControlPlaneApp, CoreHttpClient, PullRunner, create_http_server


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo(repo: Path) -> tuple[Path, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "backend").mkdir()
    (repo / "frontend").mkdir()
    (repo / "backend" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "frontend" / "index.txt").write_text("UI = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_cmd_digest_and_plan_digest_sensitivity_and_lossless_roundtrip() -> None:
    base_cmd = CheckCommand(
        name="integration",
        argv=("pytest", "-q", "tests/integration"),
        timeout_seconds=600.0,
        env={"APP_ENV": "test", "PYTHONHASHSEED": "0"},
        cwd_rel="services/api",
        stage=1,
        docker_image="custom-ci:v1",
        input_paths=("services/api", "shared"),
        needs_postgres=True,
        pg_url_env="CUSTOM_PG_URL",
        pg_url_scheme="postgresql+asyncpg",
        tmpfs_size="2g",
        cpus="2.5",
        memory="3g",
        pids_limit=512,
        pg_cpus="1.0",
        pg_memory="1g",
        pg_tmpfs_size="512m",
        pg_shm_size="256m",
        pg_max_connections=120,
    )

    # 1. Exact CheckCommand round-trip
    rt_cmd = CheckCommand.from_dict(base_cmd.to_dict())
    assert rt_cmd == base_cmd
    assert rt_cmd.cmd_digest == base_cmd.cmd_digest

    # 2. Exact RunSpec round-trip
    base_spec = RunSpec(
        project_id="svc",
        aggregate_key="pr:42",
        commit_sha="a" * 40,
        executor="docker_host",
        commands=(base_cmd,),
        source_repo_path="/tmp/fake-repo",
        shared_cache_key="py312-v1",
        docker_image="base-ci:v1",
        fail_fast=True,
        reasons=("mode:targeted", "selected:integration"),
        repository_identity="github:github.com:999:org/svc",
        required_workflows=("ci", "lint"),
    )
    rt_spec = RunSpec.from_dict(base_spec.to_dict())
    assert rt_spec == base_spec
    assert rt_spec.plan_digest == base_spec.plan_digest

    # Override source_repo_path via from_dict without affecting plan_digest
    rt_override = RunSpec.from_dict(base_spec.to_dict(), source_repo_path="/other/host/repo")
    assert rt_override.source_repo_path == "/other/host/repo"
    assert rt_override.plan_digest == base_spec.plan_digest

    # Cosmetic reasons & aggregate_key do not bust plan_digest
    assert replace(base_spec, reasons=("different:reason",)).plan_digest == base_spec.plan_digest
    assert replace(base_spec, aggregate_key="task:T-9").plan_digest == base_spec.plan_digest

    # 3. Every result/isolation-affecting CheckCommand field changes both cmd_digest and plan_digest
    cmd_mutations: list[tuple[str, CheckCommand]] = [
        ("argv", replace(base_cmd, argv=("pytest", "-k", "fast"))),
        ("timeout_seconds", replace(base_cmd, timeout_seconds=900.0)),
        ("env_value", replace(base_cmd, env={"APP_ENV": "prod", "PYTHONHASHSEED": "0"})),
        ("env_key", replace(base_cmd, env={"APP_ENV": "test", "OTHER": "1"})),
        ("cwd_rel", replace(base_cmd, cwd_rel="services/worker")),
        ("stage", replace(base_cmd, stage=0)),
        ("docker_image", replace(base_cmd, docker_image="custom-ci:v2")),
        ("input_paths", replace(base_cmd, input_paths=("services/api",))),
        ("needs_postgres", replace(base_cmd, needs_postgres=False)),
        ("pg_url_env", replace(base_cmd, pg_url_env="DATABASE_URL")),
        ("pg_url_scheme", replace(base_cmd, pg_url_scheme="postgresql")),
        ("tmpfs_size", replace(base_cmd, tmpfs_size="4g")),
        ("cpus", replace(base_cmd, cpus="4.0")),
        ("memory", replace(base_cmd, memory="6g")),
        ("pids_limit", replace(base_cmd, pids_limit=1024)),
        ("pg_cpus", replace(base_cmd, pg_cpus="2.0")),
        ("pg_memory", replace(base_cmd, pg_memory="2g")),
        ("pg_tmpfs_size", replace(base_cmd, pg_tmpfs_size="1g")),
        ("pg_shm_size", replace(base_cmd, pg_shm_size="512m")),
        ("pg_max_connections", replace(base_cmd, pg_max_connections=200)),
    ]
    for label, mutated in cmd_mutations:
        assert mutated.cmd_digest != base_cmd.cmd_digest, f"cmd_digest did not change for {label}"
        mutated_spec = replace(base_spec, commands=(mutated,))
        assert mutated_spec.plan_digest != base_spec.plan_digest, f"plan_digest did not change for {label}"

    # 4. RunSpec-level execution fields all affect plan_digest
    spec_mutations: list[tuple[str, RunSpec]] = [
        ("executor", replace(base_spec, executor="local_sandbox")),
        ("docker_image", replace(base_spec, docker_image="base-ci:v2")),
        ("shared_cache_key", replace(base_spec, shared_cache_key="py312-v2")),
        ("fail_fast", replace(base_spec, fail_fast=False)),
        ("repository_identity", replace(base_spec, repository_identity="github:github.com:999:org/renamed")),
        ("required_workflows_add", replace(base_spec, required_workflows=("ci", "lint", "security"))),
        ("required_workflows_remove", replace(base_spec, required_workflows=("ci",))),
    ]
    for label, mutated_spec in spec_mutations:
        assert mutated_spec.plan_digest != base_spec.plan_digest, f"plan_digest did not change for {label}"


def test_same_commit_adding_required_workflow_must_reverify(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "gha.sqlite3")
    ws = WorkspaceManager(tmp_path / "ws")
    commit_sha = "c" * 40
    fetch_calls: list[tuple[str, str]] = []
    available_runs: list[dict[str, Any]] = [
        {"id": 101, "name": "ci", "head_sha": commit_sha, "status": "completed", "conclusion": "success"},
    ]

    def fake_fetcher(repo_slug: str, sha: str) -> list[dict[str, Any]]:
        fetch_calls.append((repo_slug, sha))
        return list(available_runs)

    gh_exec = GitHubActionsExecutor(db.cas, svc_cache := None or VerificationService(db, ws).cache, fetcher=fake_fetcher)
    svc = VerificationService(db, ws, cache=svc_cache, github_executor=gh_exec)
    plugin = default_registry().get("generic.v1")

    spec_v1 = ProjectSpec(
        project_id="ghproj",
        provider="github",
        host="github.com",
        repository_id="1001",
        repository_slug="org/ghproj",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"executor": "github_actions", "required_workflows": ["ci"]}},
    )
    app = ControlPlaneApp(db)
    app.projects.register(spec_v1)

    # Run 1: passes on required_workflows=["ci"]
    r1 = svc.run_for_project(spec_v1, plugin, aggregate_key="pr:1", commit_sha=commit_sha)
    assert r1.status == "passed"
    assert len(fetch_calls) == 1

    # Run 2: identical plan -> reuses green result without calling GitHub API again
    r2 = svc.run_for_project(spec_v1, plugin, aggregate_key="pr:1", commit_sha=commit_sha)
    assert r2.run_id == r1.run_id
    assert len(fetch_calls) == 1

    # Run 3: add required workflow "security" for the SAME commit_sha -> MUST NOT reuse old green result!
    spec_v2 = replace(
        spec_v1,
        config={"verify": {"executor": "github_actions", "required_workflows": ["ci", "security"]}},
    )
    app.projects.update_config(spec_v2)
    r3 = svc.run_for_project(spec_v2, plugin, aggregate_key="pr:1", commit_sha=commit_sha)
    assert r3.run_id != r1.run_id
    assert r3.status == "uncertain"  # "security" workflow has not completed yet
    assert len(fetch_calls) == 2

    # Run 4: once "security" finishes green, re-verification runs and passes with both workflows
    available_runs.append(
        {"id": 102, "name": "security", "head_sha": commit_sha, "status": "completed", "conclusion": "success"}
    )
    r4 = svc.run_for_project(spec_v2, plugin, aggregate_key="pr:1", commit_sha=commit_sha)
    assert r4.status == "passed"
    assert [s.name for s in r4.steps] == ["ci", "security"]
    assert len(fetch_calls) == 3

    # Run 5: renaming repository_slug changes repository_identity -> MUST re-verify even on same commit_sha
    spec_v3 = replace(spec_v2, repository_slug="org/ghproj-renamed")
    app.projects.update_config(spec_v3)
    r5 = svc.run_for_project(spec_v3, plugin, aggregate_key="pr:1", commit_sha=commit_sha)
    assert r5.status == "passed"
    assert r5.run_id != r4.run_id
    assert len(fetch_calls) == 4
    assert fetch_calls[-1] == ("org/ghproj-renamed", commit_sha)


def test_same_shared_cache_key_changing_docker_image_misses_lane_cache(tmp_path: Path) -> None:
    repo, c1 = _init_repo(tmp_path / "mono")
    # Commit 2 modifies ONLY backend/, keeping frontend/ Git tree SHA unchanged
    (repo / "backend" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "backend change")
    c2 = _git(repo, "rev-parse", "HEAD")

    db = StateDB(tmp_path / "lane.sqlite3")
    ws = WorkspaceManager(tmp_path / "ws")
    executed: list[tuple[str, str | None]] = []

    class RecordingDockerExecutor:
        name = "docker_host"
        default_image = "python:3.12-slim"
        boot_epoch = "b-test"

        def execute(
            self,
            run_id: str,
            spec: RunSpec,
            *,
            cancel_event: threading.Event | None = None,
            precomputed_steps: dict[str, StepResult] | None = None,
        ) -> VerificationResult:
            pre = dict(precomputed_steps or {})
            steps: list[StepResult] = []
            for cmd in spec.commands:
                if cmd.name in pre:
                    steps.append(pre[cmd.name])
                    continue
                eff_image = cmd.docker_image or spec.docker_image
                executed.append((cmd.name, eff_image))
                steps.append(StepResult(name=cmd.name, argv=cmd.argv, exit_code=0, duration_seconds=0.01))
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor=self.name,
                status="passed",
                steps=tuple(steps),
                duration_seconds=0.02,
            )

    svc = VerificationService(db, ws, docker_executor=RecordingDockerExecutor())  # type: ignore[arg-type]
    plugin = default_registry().get("generic.v1")
    app = ControlPlaneApp(db)

    def _make_spec(run_image: str, *, frontend_image: str | None = None) -> ProjectSpec:
        fe_cmd: dict[str, Any] = {"name": "frontend", "input_paths": ["frontend"], "cmd": ["echo", "fe"]}
        if frontend_image is not None:
            fe_cmd["docker_image"] = frontend_image
        return ProjectSpec(
            project_id="mono",
            provider="local",
            host="localhost",
            repository_id="R_mono",
            repository_slug="local/mono",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "docker_host",
                    "repo_path": str(repo),
                    "shared_cache_key": "shared-deps-v1",  # Stays identical across image changes!
                    "docker_image": run_image,
                    "commands": [
                        {"name": "backend", "input_paths": ["backend"], "cmd": ["echo", "be"]},
                        fe_cmd,
                    ],
                }
            },
        )

    spec_img1 = _make_spec("ci-image:v1")
    app.projects.register(spec_img1)

    # Run 1 on c1 with ci-image:v1 -> both lanes execute
    r1 = svc.run_for_project(spec_img1, plugin, aggregate_key="pr:1", commit_sha=c1)
    assert r1.status == "passed"
    assert executed == [("backend", "ci-image:v1"), ("frontend", "ci-image:v1")]

    # Run 2 on c2 with SAME shared_cache_key & SAME ci-image:v1 -> frontend hits lane cache
    executed.clear()
    r2 = svc.run_for_project(spec_img1, plugin, aggregate_key="pr:1", commit_sha=c2)
    assert r2.status == "passed"
    by_name2 = {s.name: s for s in r2.steps}
    assert by_name2["frontend"].cached is True
    assert by_name2["backend"].cached is False
    assert executed == [("backend", "ci-image:v1")]

    # Run 3 on SAME c2 & SAME shared_cache_key, but CHANGED docker_image="ci-image:v2"
    # MUST miss BOTH plan_digest reuse AND lane_cache -> both backend and frontend re-run!
    executed.clear()
    spec_img2 = _make_spec("ci-image:v2")
    app.projects.update_config(spec_img2)
    r3 = svc.run_for_project(spec_img2, plugin, aggregate_key="pr:1", commit_sha=c2)
    assert r3.status == "passed"
    assert r3.run_id != r2.run_id
    by_name3 = {s.name: s for s in r3.steps}
    assert by_name3["backend"].cached is False
    assert by_name3["frontend"].cached is False
    assert executed == [("backend", "ci-image:v2"), ("frontend", "ci-image:v2")]

    # Run 4: changing ONLY command-level docker_image on frontend misses frontend lane cache (backend stays cached!)
    executed.clear()
    spec_fe_override = _make_spec("ci-image:v2", frontend_image="node-ci:22")
    app.projects.update_config(spec_fe_override)
    r4 = svc.run_for_project(spec_fe_override, plugin, aggregate_key="pr:1", commit_sha=c2)
    assert r4.status == "passed"
    by_name4 = {s.name: s for s in r4.steps}
    assert by_name4["backend"].cached is True
    assert by_name4["frontend"].cached is False
    assert executed == [("frontend", "node-ci:22")]


def test_pull_runner_preserves_pg_and_resource_limits_matching_builtin_worker(tmp_path: Path) -> None:
    repo, sha = _init_repo(tmp_path / "pgsvc")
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
        environ={"RUNNER_TOK": "runner-secret-pg-12345"},
    )
    app = ControlPlaneApp(db, auth=auth)

    class RichDockerVerifyProvider:
        def build_run_spec(
            self,
            spec: ProjectSpec,
            *,
            aggregate_key: str,
            commit_sha: str,
            changed_files: tuple[str, ...],
            source_repo_path: str | None = None,
            mode: str = "targeted",
        ) -> RunSpec:
            return RunSpec(
                project_id=spec.project_id,
                aggregate_key=aggregate_key,
                commit_sha=commit_sha,
                executor="docker_host",
                source_repo_path=source_repo_path or spec.config.get("verify", {}).get("repo_path"),
                shared_cache_key="pg-cache-v1",
                docker_image="svc-ci:py312",
                fail_fast=True,
                commands=(
                    CheckCommand(
                        name="integration",
                        argv=("pytest", "-q", "tests/integration"),
                        timeout_seconds=450.0,
                        env={"PYTHONPATH": "/workspace/src"},
                        cwd_rel="backend",
                        stage=1,
                        docker_image="svc-ci:pg15",
                        input_paths=("backend",),
                        needs_postgres=True,
                        pg_url_env="SVC_TEST_PG_URL",
                        pg_url_scheme="postgresql+asyncpg",
                        tmpfs_size="2g",
                        cpus="2.5",
                        memory="3g",
                        pids_limit=384,
                        pg_cpus="1.0",
                        pg_memory="1g",
                        pg_tmpfs_size="512m",
                        pg_shm_size="256m",
                        pg_max_connections=120,
                    ),
                ),
            )

    rich_plugin = ProjectPlugin(
        name="rich.v1",
        verify=RichDockerVerifyProvider(),
        review=DeclarativeReviewGate(),
        merge=DeclarativeMergePolicy(),
        wake=FileInboxWakeNotifier(),
    )
    app.plugins.register(rich_plugin)

    proj_spec = ProjectSpec(
        project_id="pgsvc",
        provider="local",
        host="localhost",
        repository_id="R_pgsvc",
        repository_slug="local/pgsvc",
        default_branch="main",
        adapter="rich.v1",
        config={"verify": {"executor": "docker_host", "repo_path": str(repo)}},
    )
    app.projects.register(proj_spec)
    app.ops.submit(
        project_id="pgsvc",
        operation_id="verify-pg-1",
        aggregate_key="pr:7",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["backend/app.py"], "mode": "targeted"},
        authority={"principal": "remote-runner"},
    )

    builtin_spec = app.verifier.build_run_spec(
        proj_spec,
        rich_plugin,
        aggregate_key="pr:7",
        commit_sha=sha,
        changed_files=("backend/app.py",),
        mode="targeted",
    )

    captured_specs: list[RunSpec] = []
    local_called = False

    class CapturingDockerExec:
        def execute(self, run_id: str, spec: RunSpec, *, cancel_event=None) -> VerificationResult:
            captured_specs.append(spec)
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor="docker_host",
                status="passed",
                steps=(StepResult(name="integration", argv=spec.commands[0].argv, exit_code=0, duration_seconds=0.1),),
                duration_seconds=0.1,
            )

    class FailIfCalledLocalExec:
        def execute(self, *args, **kwargs):
            nonlocal local_called
            local_called = True
            raise AssertionError("local_sandbox should not be called for docker_host RunSpec")

    srv = create_http_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = CoreHttpClient(f"http://127.0.0.1:{port}", token="runner-secret-pg-12345")
        runner = PullRunner(client, runner_id="remote-pg-1", workspace_root=tmp_path / "runner-ws")
        runner.docker_exec = CapturingDockerExec()  # type: ignore[assignment]
        runner.local_exec = FailIfCalledLocalExec()  # type: ignore[assignment]

        assert runner.poll_once() is True
        assert local_called is False
        assert len(captured_specs) == 1

        runner_spec = captured_specs[0]
        assert runner_spec == builtin_spec
        assert runner_spec.plan_digest == builtin_spec.plan_digest
        rcmd = runner_spec.commands[0]
        assert rcmd.needs_postgres is True
        assert rcmd.pg_url_env == "SVC_TEST_PG_URL"
        assert rcmd.pg_url_scheme == "postgresql+asyncpg"
        assert rcmd.cpus == "2.5"
        assert rcmd.memory == "3g"
        assert rcmd.pids_limit == 384
        assert rcmd.pg_cpus == "1.0"
        assert rcmd.pg_memory == "1g"
        assert rcmd.pg_tmpfs_size == "512m"
        assert rcmd.pg_shm_size == "256m"
        assert rcmd.pg_max_connections == 120
        assert rcmd.tmpfs_size == "2g"

        # Central VerificationService immediately reuses the runner's settled passing run!
        found = app.verifier.find_passing("pgsvc", commit_sha=sha, plan_digest=builtin_spec.plan_digest)
        assert found is not None
        assert found.status == "passed"
        assert found.executor == "docker_host"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_pull_runner_excludes_and_rejects_unsupported_executors(tmp_path: Path) -> None:
    repo, sha = _init_repo(tmp_path / "exec-filter")
    db = StateDB(tmp_path / "filter.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "runner",
                    "token_env": "RUNNER_TOK",
                    "projects": ["*"],
                    "scopes": ["runner:execute"],
                }
            ]
        },
        environ={"RUNNER_TOK": "runner-secret-filter-123"},
    )
    app = ControlPlaneApp(db, auth=auth)
    headers = {"authorization": "Bearer runner-secret-filter-123"}

    app.projects.register(
        ProjectSpec(
            project_id="proj-gh",
            provider="github",
            host="github.com",
            repository_id="R_gh",
            repository_slug="org/proj-gh",
            default_branch="main",
            adapter="generic.v1",
            config={"verify": {"executor": "github_actions", "required_workflows": ["ci"]}},
        )
    )
    app.projects.register(
        ProjectSpec(
            project_id="proj-local",
            provider="local",
            host="localhost",
            repository_id="R_local",
            repository_slug="local/proj-local",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [{"name": "smoke", "cmd": [sys.executable, "-c", "print('ok')"]}],
                }
            },
        )
    )

    app.ops.submit(
        project_id="proj-gh",
        operation_id="ver-gh-1",
        aggregate_key="pr:10",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["backend/app.py"]},
        authority={"principal": "admin"},
    )

    # 1. Server pre-filters github_actions work: claim returns work=None and leaves op untouched in queued!
    for req_body in (
        {"runner_id": "node-1", "kinds": ["verify"]},
        {"runner_id": "node-1", "kinds": ["verify"], "supported_executors": ["local_sandbox", "docker_host"]},
    ):
        resp = app.dispatch("POST", "/v1/runners/claim", headers=headers, raw_body=json.dumps(req_body).encode())
        assert resp.status == 200
        assert resp.body["work"] is None
    gh_op = app.ops.get("proj-gh", "ver-gh-1")
    assert gh_op.state == "queued"
    assert gh_op.attempts == 0

    # 2. When a supported project has queued work, runner claims ONLY the supported project's op!
    app.ops.submit(
        project_id="proj-local",
        operation_id="ver-local-1",
        aggregate_key="pr:11",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["backend/app.py"]},
        authority={"principal": "admin"},
    )
    claim_resp = app.dispatch(
        "POST",
        "/v1/runners/claim",
        headers=headers,
        raw_body=json.dumps({"runner_id": "node-1", "kinds": ["verify"], "supported_executors": ["local_sandbox"]}).encode(),
    )
    assert claim_resp.status == 200
    assert claim_resp.body["work"] is not None
    assert claim_resp.body["work"]["operation"]["project_id"] == "proj-local"
    assert app.ops.get("proj-gh", "ver-gh-1").state == "queued"

    # 3. Client-side defense: PullRunner NEVER silently falls back to local_sandbox if an unsupported executor arrives
    reports: list[dict[str, Any]] = []

    class FakeClient:
        def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
            if path == "/v1/runners/claim":
                return {
                    "work": {
                        "operation": {
                            "project_id": "proj-gh",
                            "operation_id": "ver-gh-1",
                            "aggregate_key": "pr:10",
                        },
                        "claim_token": "tok-1",
                        "project": {"config": {"verify": {"repo_path": str(repo)}}},
                        "run_spec": RunSpec(
                            project_id="proj-gh",
                            aggregate_key="pr:10",
                            commit_sha=sha,
                            executor="github_actions",
                            commands=(),
                            required_workflows=("ci",),
                        ).to_dict(),
                    }
                }
            if path == "/v1/runners/report":
                assert payload is not None
                reports.append(payload)
                return {"operation": {"state": "failed"}}
            return {}

    local_invoked = False

    class SpyLocal:
        def execute(self, *args, **kwargs):
            nonlocal local_invoked
            local_invoked = True
            raise AssertionError("local_sandbox must never be invoked as fallback")

    runner = PullRunner(
        FakeClient(),  # type: ignore[arg-type]
        runner_id="node-strict",
        workspace_root=tmp_path / "strict-ws",
        supported_executors=("local_sandbox",),
    )
    runner.local_exec = SpyLocal()  # type: ignore[assignment]
    assert runner.poll_once() is True
    assert local_invoked is False
    assert len(reports) == 1
    assert reports[0]["outcome"] == "failed"
    assert reports[0]["error"] == "unsupported_executor:github_actions"
    assert reports[0]["result"]["status"] == "failed"


def test_pull_runner_report_settles_central_verification_runs_and_enables_reuse(tmp_path: Path) -> None:
    repo, sha = _init_repo(tmp_path / "svc")
    db = StateDB(tmp_path / "central.sqlite3")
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
        environ={"RUNNER_TOK": "runner-secret-settle-123"},
    )
    app = ControlPlaneApp(db, auth=auth)
    spec = ProjectSpec(
        project_id="svc",
        provider="local",
        host="localhost",
        repository_id="R_svc",
        repository_slug="local/svc",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "commands": [
                    {
                        "name": "smoke",
                        "cmd": [sys.executable, "-c", "print('runner stdout ok')"],
                    }
                ],
            }
        },
    )
    app.projects.register(spec)
    app.ops.submit(
        project_id="svc",
        operation_id="verify-settle-1",
        aggregate_key="task:T-1",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["backend/app.py"]},
        authority={"principal": "remote-runner"},
    )

    srv = create_http_server(app, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = CoreHttpClient(f"http://127.0.0.1:{port}", token="runner-secret-settle-123")
        # Separate workspace_root => runner CAS is completely separate from central app.db.cas!
        runner = PullRunner(client, runner_id="remote-host-b", workspace_root=tmp_path / "remote-runner-ws")
        assert runner.poll_once() is True

        op = app.ops.get("svc", "verify-settle-1")
        assert op.state == "succeeded"
        assert op.result["status"] == "passed"

        # 1. Central `verification_runs` row settled with matching plan_digest and readable central CAS evidence!
        plugin = app.plugins.get("generic.v1")
        expected_spec = app.verifier.build_run_spec(
            spec,
            plugin,
            aggregate_key="task:T-1",
            commit_sha=sha,
            changed_files=("backend/app.py",),
        )
        settled = app.verifier.find_passing("svc", commit_sha=sha, plan_digest=expected_spec.plan_digest)
        assert settled is not None
        assert settled.status == "passed"
        assert settled.evidence_cas_sha256 is not None
        ev_doc = app.db.cas.get_json(settled.evidence_cas_sha256)
        assert ev_doc["source"] == "pull_runner"
        assert ev_doc["plan_digest"] == expected_spec.plan_digest
        assert ev_doc["commit_sha"] == sha

        # 2. Every pinned CAS digest for this verification_run MUST genuinely exist in central CAS (no dangling runner CAS!)
        with app.db.read() as conn:
            pin_rows = conn.execute(
                "SELECT sha256 FROM cas_pins WHERE owner_type = 'verification_run' AND owner_id = ?",
                (f"svc:{settled.run_id}",),
            ).fetchall()
            vr_row = conn.execute(
                "SELECT summary_json FROM verification_runs WHERE project_id = 'svc' AND run_id = ?",
                (settled.run_id,),
            ).fetchone()
        assert pin_rows, "central evidence digest should be pinned in cas_pins"
        for pr in pin_rows:
            assert app.db.cas.exists(pr["sha256"]), f"dangling CAS pin {pr['sha256']}"
        summary = loads_strict_json(vr_row["summary_json"])
        assert summary["plan_digest"] == expected_spec.plan_digest
        # Remote-only step stdout CAS digest must be cleared on central Core rather than left dangling
        assert settled.steps[0].stdout_cas_sha256 is None

        # 3. Subsequent central VerificationService.run_for_project (as used by `dcp land`) REUSES runner's result!
        exec_called = False

        class ShouldNotRunLocal:
            def execute(self, *args, **kwargs):
                nonlocal exec_called
                exec_called = True
                raise AssertionError("central VerificationService should have reused PullRunner verification run")

        app.verifier.local_executor = ShouldNotRunLocal()  # type: ignore[assignment]
        reused = app.verifier.run_for_project(
            spec,
            plugin,
            aggregate_key="land:main",
            commit_sha=sha,
            changed_files=("backend/app.py",),
        )
        assert reused.run_id == settled.run_id
        assert reused.status == "passed"
        assert exec_called is False
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_runner_report_fencing_and_fail_closed_inconsistent_payload(tmp_path: Path) -> None:
    repo, sha = _init_repo(tmp_path / "fence")
    db = StateDB(tmp_path / "fence.sqlite3")
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "runner",
                    "token_env": "RUNNER_TOK",
                    "projects": ["*"],
                    "scopes": ["runner:execute"],
                }
            ]
        },
        environ={"RUNNER_TOK": "runner-secret-fence-123"},
    )
    app = ControlPlaneApp(db, auth=auth)
    headers = {"authorization": "Bearer runner-secret-fence-123"}
    spec = ProjectSpec(
        project_id="fence",
        provider="local",
        host="localhost",
        repository_id="R_fence",
        repository_slug="local/fence",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "local_sandbox",
                "repo_path": str(repo),
                "commands": [{"name": "unit", "cmd": ["true"]}],
            }
        },
    )
    app.projects.register(spec)
    app.ops.submit(
        project_id="fence",
        operation_id="ver-fence-1",
        aggregate_key="pr:1",
        kind="verify",
        payload={"commit_sha": sha, "changed_files": ["backend/app.py"]},
        authority={"principal": "admin"},
    )

    claim = app.dispatch(
        "POST",
        "/v1/runners/claim",
        headers=headers,
        raw_body=json.dumps({"runner_id": "r1", "kinds": ["verify"]}).encode(),
    )
    assert claim.status == 200
    token = claim.body["work"]["claim_token"]

    # 1. Stale/wrong claim_token MUST fail with 409 and write ZERO rows to verification_runs
    bad_report = app.dispatch(
        "POST",
        "/v1/runners/report",
        headers=headers,
        raw_body=json.dumps(
            {
                "project_id": "fence",
                "operation_id": "ver-fence-1",
                "claim_token": "wrong-token",
                "outcome": "succeeded",
                "result": {"status": "passed", "steps": [{"name": "unit", "argv": ["true"], "exit_code": 0}]},
            }
        ).encode(),
    )
    assert bad_report.status == 409
    assert app.verifier.latest_for_commit("fence", sha) is None

    # 2. Inconsistent report claiming outcome="succeeded" while missing expected step "unit" MUST fail closed
    inconsistent = app.dispatch(
        "POST",
        "/v1/runners/report",
        headers=headers,
        raw_body=json.dumps(
            {
                "project_id": "fence",
                "operation_id": "ver-fence-1",
                "claim_token": token,
                "commit_sha": sha,
                "plan_digest": claim.body["work"]["plan_digest"],
                "outcome": "succeeded",
                "result": {"status": "passed", "steps": []},
            }
        ).encode(),
    )
    assert inconsistent.status == 200
    assert inconsistent.body["operation"]["state"] == "failed"
    assert inconsistent.body["verification"]["status"] == "failed"
    assert app.verifier.find_passing("fence", commit_sha=sha) is None


def _runner_request(app, route, **fields):
    return app.dispatch("POST", f"/v1/runners/{route}", raw_body=json.dumps(fields).encode())


@pytest.fixture
def scheduled(tmp_path):
    repo, sha = _init_repo(tmp_path / "repo")
    app = ControlPlaneApp(StateDB(tmp_path / "scheduled.sqlite"))
    spec = ProjectSpec(
        project_id="svc", provider="local", host="localhost", repository_id="svc",
        repository_slug="local/svc", default_branch="main", adapter="generic.v1",
        config={"verify": {"repo_path": str(repo), "executor": "local_sandbox",
                           "commands": [{"name": "unit", "cmd": ["true"], "env": {"COLOR": "blue"}}]}},
    )
    app.projects.register(spec)
    app.ops.submit(project_id="svc", operation_id="daily", aggregate_key="schedule:daily",
                   kind="verify", payload={"commit_sha": "HEAD", "branch": "main", "mode": "full"},
                   authority={"source": "schedule"})
    return app, repo, sha


def _claim_daily(app):
    work = _runner_request(app, "claim", runner_id="host").body["work"]
    report = {
        "project_id": "svc", "operation_id": "daily", "claim_token": work["claim_token"],
        "outcome": "succeeded", "commit_sha": work["commit_sha"], "plan_digest": work["plan_digest"],
        "result": {"status": "passed", "steps": [{"name": "unit", "argv": ["true"], "exit_code": 0}]},
    }
    return work, report


@pytest.mark.parametrize("change", ["branch", "lane"])
def test_scheduled_report_uses_persisted_claim_after_restart(scheduled, change, monkeypatch):
    app, repo, sha = scheduled
    work, report = _claim_daily(app)
    assert work["run_spec"]["commit_sha"] == sha == work["commit_sha"]
    app = ControlPlaneApp(StateDB(app.db.path))
    spec = app.projects.get("svc").spec
    if change == "branch":
        _git(repo, "commit", "--allow-empty", "-m", "advance main")
    else:
        spec.config["verify"]["commands"][0]["cmd"] = ["false"]
        spec.config["verify"]["shared_cache_key"] = "new-environment"
        app.projects.update_config(spec)
    new_sha = _git(repo, "rev-parse", "HEAD")
    current_plan = app.verifier.build_run_spec(spec, app.plugins.get(spec.adapter), aggregate_key="land:main",
                                               mode="full", commit_sha=new_sha)
    assert current_plan.plan_digest != work["plan_digest"]
    monkeypatch.setattr(app, "_build_runner_run_spec", lambda *a: pytest.fail("rebuilt plan at report"))
    monkeypatch.setattr(app.verifier, "resolve_run_spec", lambda *a: pytest.fail("resolved plan at report"))
    # A runner that echoes identity in the result is also supported.
    for key in ("commit_sha", "plan_digest"):
        report["result"][key] = report.pop(key)
    response = _runner_request(app, "report", **report)
    assert response.status == 200, response.body
    with app.db.read() as conn:
        row, = conn.execute("SELECT commit_sha, summary_json, evidence_cas_sha256 FROM verification_runs").fetchall()
    summary = json.loads(row["summary_json"])
    assert (row["commit_sha"], summary["mode"], summary["plan_digest"]) == (sha, "full", work["plan_digest"])
    assert app.db.cas.get_json(row["evidence_cas_sha256"])["plan"] == work["run_spec"]
    assert app.verifier.find_passing("svc", commit_sha=sha, plan_digest=work["plan_digest"])
    assert app.verifier.find_passing("svc", commit_sha=new_sha, plan_digest=current_plan.plan_digest) is None
    if change == "branch":
        assert app.verifier.latest_for_head("svc", "schedule:daily", new_sha) is None
        assert app.verifier.find_passing("svc", commit_sha=new_sha) is None


@pytest.mark.parametrize("field", ["commit_sha", "plan_digest"])
@pytest.mark.parametrize("problem", ["missing", "wrong", "conflicting"])
def test_runner_rejects_unconfirmed_identity(scheduled, field, problem):
    app, _, sha = scheduled
    _, report = _claim_daily(app)
    if problem == "missing":
        del report[field]
    elif problem == "conflicting":
        report["result"][field] = "0" * len(report[field])
    else:
        report[field] = "0" * len(report[field])
    rejected = _runner_request(app, "report", **report)
    assert rejected.status == 409 and field in rejected.body["message"]
    assert app.verifier.latest_for_commit("svc", sha) is None
    assert app.ops.get("svc", "daily").claim_token == report["claim_token"]


def test_missing_snapshot_and_previous_attempt_cannot_authorize_success(scheduled):
    app, repo, sha = scheduled
    legacy = app.ops.claim_next(worker_id="old")
    report = dict(project_id="svc", operation_id="daily", claim_token=legacy.claim_token,
                  outcome="succeeded", commit_sha=sha, plan_digest="0" * 64, result={"status": "passed"})
    assert _runner_request(app, "report", **report).status == 409
    expired, = app.ops.expire_leases(now=legacy.lease_until + 1)
    app.ops.resolve_uncertain("svc", "daily", expected_version=expired.version, outcome="queued", evidence={})
    first, old_report = _claim_daily(app)
    active = app.ops.get("svc", "daily")
    expired, = app.ops.expire_leases(now=active.lease_until + 1)
    app.ops.resolve_uncertain("svc", "daily", expected_version=expired.version, outcome="queued", evidence={})
    _git(repo, "commit", "--allow-empty", "-m", "next attempt")
    work, report = _claim_daily(app)
    assert work["commit_sha"] != first["commit_sha"]
    assert _runner_request(app, "report", **old_report).status == 409
    old_report["claim_token"] = work["claim_token"]
    assert _runner_request(app, "report", **old_report).status == 409
    assert app.verifier.latest_for_commit("svc", sha) is None
    assert _runner_request(app, "report", **report).body["operation"]["state"] == "succeeded"


@pytest.mark.parametrize("failure", ["verification_runs", "cas_pins"])
def test_runner_report_rolls_back_and_retries_same_claim(scheduled, failure):
    app, _, sha = scheduled
    work, report = _claim_daily(app)
    report["result"]["log"] = "runner log" * 1000
    with app.db.write() as conn:
        conn.execute(f"CREATE TRIGGER injected AFTER INSERT ON {failure} "
                     "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END")
    assert _runner_request(app, "report", **report).status == 500
    op = app.ops.get("svc", "daily")
    assert (op.state, op.claim_token, op.result) == ("running", work["claim_token"], None)
    with app.db.write() as conn:
        row = conn.execute("SELECT state, ended_at, result_cas_sha256 FROM execution_attempts").fetchone()
        assert tuple(row) == ("running", None, None)
        assert not conn.execute("SELECT 1 FROM verification_runs").fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_run'").fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
        conn.execute("DROP TRIGGER injected")
    accepted = _runner_request(app, "report", **report)
    assert accepted.status == 200, accepted.body
    op = app.ops.get("svc", "daily")
    assert (op.state, op.claim_token) == ("succeeded", None)
    assert _runner_request(app, "report", **report).status == 409
    with app.db.read() as conn:
        assert conn.execute("SELECT state FROM execution_attempts").fetchone()[0] == "succeeded"
        row, = conn.execute("SELECT commit_sha, status, evidence_cas_sha256 FROM verification_runs").fetchall()
        assert tuple(row)[:2] == (sha, "passed")
        assert conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_run' AND sha256=?", (row[2],)).fetchone()


def test_concurrent_reports_publish_once_and_prune_attempt_snapshot(scheduled, monkeypatch):
    app, _, _ = scheduled
    work, report = _claim_daily(app)
    both_prepared = threading.Barrier(2)
    prepare = app.verifier.prepare_external_result

    def prepare_together(*args, **kwargs):
        result = prepare(*args, **kwargs)
        both_prepared.wait(timeout=10)
        return result

    monkeypatch.setattr(app.verifier, "prepare_external_result", prepare_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [pool.submit(_runner_request, app, "report", **report) for _ in range(2)]
        assert sorted(f.result(timeout=15).status for f in responses) == [200, 409]
    with app.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM verification_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cas_pins WHERE owner_type='verification_run'").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='publication'").fetchone()
    op = app.ops.get("svc", "daily")
    assert app.ops.attempt_snapshot(work["claim_token"])["plan_digest"] == work["plan_digest"]
    app.db.prune_terminal(older_than_seconds=3600, now=op.updated_at + 7200)
    assert app.ops.attempt_snapshot(work["claim_token"]) is None


def test_runner_claim_discards_preview_if_project_changes(scheduled, monkeypatch):
    app, _, _ = scheduled
    claim = app.ops.claim_next

    def change_executor(**kwargs):
        spec = app.projects.get("svc").spec
        spec.config["verify"]["executor"] = "docker_host"
        app.projects.update_config(spec)
        return claim(**kwargs)

    monkeypatch.setattr(app.ops, "claim_next", change_executor)
    assert _runner_request(app, "claim", supported_executors=["local_sandbox"]).body["work"] is None
    op = app.ops.get("svc", "daily")
    assert (op.state, op.attempts) == ("queued", 0)
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM execution_attempts").fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins").fetchone()


def test_pull_runner_echoes_executed_plan_and_writes_central_evidence(scheduled, tmp_path):
    app, repo, sha = scheduled
    plan = {}

    class Client:
        def request(self, method, path, payload):
            if path.endswith("/report"):
                assert payload["commit_sha"] == payload["result"]["commit_sha"] == sha
                assert payload["plan_digest"] == RunSpec.from_dict(plan).plan_digest
            response = app.dispatch(method, path, raw_body=json.dumps(payload).encode())
            assert response.status == 200, response.body
            if path.endswith("/claim"):
                plan.update(response.body["work"]["run_spec"])
                _git(repo, "commit", "--allow-empty", "-m", "advance before runner checkout")
            return response.body

    runner = PullRunner(Client(), runner_id="remote", workspace_root=tmp_path / "remote")
    assert runner.poll_once(project_id="svc")
    assert app.ops.get("svc", "daily").state == "succeeded"
    passed = app.verifier.find_passing("svc", commit_sha=sha, plan_digest=RunSpec.from_dict(plan).plan_digest)
    assert app.db.cas.get_json(passed.evidence_cas_sha256)["plan"] == plan
    assert app.verifier.find_passing("svc", commit_sha=_git(repo, "rev-parse", "HEAD")) is None


@pytest.mark.parametrize("problem", ["unresolved_branch", "snapshot_write_failure"])
def test_claim_failure_leaves_no_attempt(scheduled, problem):
    app, repo, _ = scheduled
    if problem == "unresolved_branch":
        _git(repo, "branch", "-m", "renamed")
    else:
        with app.db.write() as conn:
            conn.execute("CREATE TRIGGER injected BEFORE INSERT ON cas_pins "
                         "BEGIN SELECT RAISE(ABORT, 'cannot pin snapshot'); END")
    response = _runner_request(app, "claim")
    if problem == "unresolved_branch":
        assert response.status == 200 and response.body["work"] is None
    else:
        assert response.status == 500
    op = app.ops.get("svc", "daily")
    assert (op.state, op.claim_token, op.attempts) == ("queued", None, 0)
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM execution_attempts").fetchone()
        assert not conn.execute("SELECT 1 FROM cas_pins").fetchone()


def test_lane_logs_survive_run_prune_and_expire_after_last_cache_hit(tmp_path, monkeypatch):
    import time

    repo, head = _init_repo(tmp_path / "repo")
    db = StateDB(tmp_path / "core.db")
    app = ControlPlaneApp(db)
    spec = ProjectSpec.from_dict({"id": "lanes", "config": {"verify": {
        "repo_path": str(repo), "executor": "local_sandbox", "commands": [{
            "name": "backend", "input_paths": ["backend"],
            "cmd": [sys.executable, "-c", "import sys; print('output'); print('diagnostic', file=sys.stderr)"],
        }],
    }}})
    app.projects.register(spec)
    plugin = app.plugins.get(spec.adapter)
    start = time.time()
    day = 86400
    first = app.verifier.run_for_project(spec, plugin, aggregate_key="task:T", commit_sha=head, now=start)
    assert first.status == "passed", first.error
    step, = first.steps
    logs = {step.stdout_cas_sha256: "output", step.stderr_cas_sha256: "diagnostic"}

    stats = db.prune_terminal(now=start + 15 * day, cas_max_bytes=0)
    assert stats["pruned_verification_runs"] == 1 and stats["pruned_lane_cache"] == 0
    with db.read() as conn:
        assert not conn.execute("SELECT 1 FROM cas_pins WHERE owner_type='verification_run'").fetchone()
    # Age out the cache while its consumer is running. Its new pins must
    # already be visible to the independent maintenance transaction.
    execute = app.verifier.local_executor.execute

    def prune_while_running(*args, **kwargs):
        assert db.prune_terminal(now=start + 31 * day, cas_max_bytes=0)["pruned_lane_cache"] == 1
        return execute(*args, **kwargs)

    monkeypatch.setattr(app.verifier.local_executor, "execute", prune_while_running)
    hit = app.verifier.run_for_project(spec, plugin, aggregate_key="task:T", commit_sha=head, now=start + 15 * day)
    reused, = hit.steps
    assert hit.run_id != first.run_id and reused.cached
    assert {reused.stdout_cas_sha256, reused.stderr_cas_sha256} == set(logs)
    for sha, expected in logs.items():
        assert db.cas.get_text(sha).strip() == expected

    stats = db.prune_terminal(now=start + 31 * day, cas_max_bytes=0)
    assert stats["pruned_lane_cache"] == 0 and stats["pruned_verification_runs"] == 1
    assert not any(db.cas.exists(sha) for sha in logs)


def test_runner_sweeps_bounded_batches_only_between_jobs(tmp_path, monkeypatch):
    import os
    import time
    from dcp.server import runner as runner_module

    class IdleClient:
        def request(self, *args):
            return {"work": None}

    root = tmp_path / "runner"
    runner = PullRunner(IdleClient(), runner_id="one", workspace_root=root)
    peer = PullRunner(IdleClient(), runner_id="two", workspace_root=root)
    old = [runner.cas.put_text(str(i)).sha256 for i in range(12)]
    recent = runner.cas.put_text("fresh").sha256
    then = time.time() - 8 * 86400
    for sha in old:
        os.utime(runner.cas._path_for(sha), (then, then))

    monkeypatch.setattr(runner_module, "_RUNNER_SWEEP_ENTRIES", 3)
    # A peer polling the same workspace must skip GC while this job holds its lease.
    def busy(project_id, cancel_event):
        assert not peer.poll_once()
        assert all(peer.cas.exists(sha) for sha in old)
        return True

    runner._next_sweep = float("inf")
    monkeypatch.setattr(runner, "_claim_and_execute", busy)
    assert runner.poll_once()
    for _ in range(100):
        before = sum(peer.cas.exists(sha) for sha in old)
        peer._next_sweep = 0
        assert not peer.poll_once()
        after = sum(peer.cas.exists(sha) for sha in old)
        assert before - after <= 3
        assert not peer.poll_once()
        assert sum(peer.cas.exists(sha) for sha in old) == after
        if not after:
            break
    assert not after and peer.cas.get_text(recent) == "fresh"

    def failed(**kwargs):
        raise OSError("temporary cleanup failure")

    peer._next_sweep = 0
    monkeypatch.setattr(peer.cas, "sweep_expired_batch", failed)
    assert not peer.poll_once()


def test_no_reuse_creates_fresh_operations_and_explicit_id_replays(scheduled, capsys):
    from dcp.cli import main

    app, _, sha = scheduled
    fields = {"aggregate_key": "ci", "commit_sha": sha}
    def post(**extra):
        response = app.dispatch("POST", "/v1/projects/svc/verify", raw_body=json.dumps(fields | extra).encode())
        assert response.status == 202, response.body
        return response.body

    from dcp.cli.client import _LocalAppClient
    runner = PullRunner(_LocalAppClient(app), runner_id="host", workspace_root=app.db.path.parent / "runner")
    assert runner.poll_once()  # Settle the fixture's initial scheduled tick.
    first = post()
    original_id = first["operation"]["operation_id"]
    assert runner.poll_once()
    completed = app.ops.get("svc", original_id)
    assert completed.state == "succeeded" and completed.result["run_id"] == original_id
    assert not post()["created"]
    ids = {post(allow_reuse=False)["operation"]["operation_id"] for _ in range(2)}
    assert len(ids) == 2 and first["operation"]["operation_id"] not in ids
    assert post(allow_reuse=False, operation_id="api-retry")["created"]
    assert not post(allow_reuse=False, operation_id="api-retry")["created"]

    command = ["--db", str(app.db.path), "verify", "--project", "svc", "--commit", sha,
               "--aggregate", "ci", "--no-reuse"]
    for extra, created in (([], True), (["--operation-id", "cli-retry"], True),
                           (["--operation-id", "cli-retry"], False)):
        assert main(command + extra) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["created"] is created
        assert not receipt["operation"]["payload"]["allow_reuse"]
        if extra:
            assert receipt["operation"]["operation_id"] == "cli-retry"


@pytest.mark.parametrize("simultaneous", [False, True])
def test_cross_worker_reuses_running_plan_under_distinct_aggregate(scheduled, monkeypatch, simultaneous):
    from dcp.server import WorkerPool

    first, _, sha = scheduled
    second = ControlPlaneApp(StateDB(first.db.path))
    second.ops.submit(project_id="svc", operation_id="other", aggregate_key="other", kind="verify",
                      payload={"commit_sha": sha, "mode": "full"}, authority={})
    started, waiting, release = (threading.Event() for _ in range(3))
    execute, find_running = first.verifier._dispatch_executor, second.verifier.find_running
    def block_executor(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return execute(*args, **kwargs)
    def observe_running(*args, **kwargs):
        result = find_running(*args, **kwargs)
        if result:
            waiting.set()
        return result
    monkeypatch.setattr(first.verifier, "_dispatch_executor", block_executor)
    monkeypatch.setattr(second.verifier, "find_running", observe_running)
    monkeypatch.setattr(second.verifier, "_dispatch_executor", lambda *a, **kw: pytest.fail("duplicate run"))
    def run(app, oid):
        return WorkerPool(app).run_once(oid, run_maintenance=False, project_id="svc", operation_id=oid)
    with ThreadPoolExecutor(2) as pool:
        if simultaneous:
            # Both workers see a cache miss. Let the first reserve the plan while the
            # second computes its lane hashes, before the latter's INSERT transaction.
            planning = threading.Event()
            lane_trees = second.verifier._lane_tree_shas
            def plan(*args):
                planning.set()
                assert started.wait(5)
                return lane_trees(*args)
            monkeypatch.setattr(second.verifier, "_lane_tree_shas", plan)
            other = pool.submit(run, second, "other")
            assert planning.wait(5)
        owner = pool.submit(run, first, "daily")
        try:
            assert started.wait(5)
            if not simultaneous:
                other = pool.submit(run, second, "other")
            assert waiting.wait(5)
            assert second.ops.get("svc", "other").state == "running"
        finally:
            release.set()
        assert owner.result(10) and other.result(10)
    a, b = (first.ops.get("svc", oid) for oid in ("daily", "other"))
    assert a.state == b.state == "succeeded"
    assert a.result["run_id"] == b.result["run_id"]
    assert a.attempts == b.attempts == 1


def test_pull_runner_scheduled_cursor_skips_only_successful_unchanged_head(scheduled):
    app, repo, sha = scheduled
    # Drain the fixture's initial, unrelated operation.
    _, first = _claim_daily(app)
    assert _runner_request(app, "report", **first).status == 200
    sched = app.schedules.upsert(project_id="svc", schedule_id="hourly", kind="verify", interval_seconds=60,
                                 payload={"commit_sha": "HEAD", "mode": "full", "skip_if_head_unchanged": True})
    def tick(oid):
        app.ops.submit(project_id="svc", aggregate_key="schedule:hourly", operation_id=oid, kind=sched.kind,
                       payload=sched.payload, authority={"source": "schedule", "schedule_id": "hourly"})
        return _runner_request(app, "claim", runner_id="host").body

    def settle(work, outcome):
        return _runner_request(app, "report", project_id="svc", operation_id=work["operation"]["operation_id"],
                               claim_token=work["claim_token"], outcome=outcome, commit_sha=work["commit_sha"],
                               plan_digest=work["plan_digest"], result={"status": "passed" if outcome == "succeeded" else "failed",
                               "steps": [{"name": "unit", "argv": ["true"], "exit_code": int(outcome == "failed")}]})
    # Older workers also stored failed attempts in the cursor.
    app.schedules.update_cursor("svc", "hourly", {"last_commit_sha": sha, "last_status": "failed"})
    assert settle(tick("fail")["work"], "failed").body["operation"]["state"] == "failed"
    work = tick("pass")["work"]
    assert work["commit_sha"] == sha
    assert settle(work, "succeeded").body["operation"]["state"] == "succeeded"
    assert tick("skip") == {"work": None, "settled": "skip"}
    assert app.ops.get("svc", "skip").result["reason"] == "head_unchanged"
    _git(repo, "commit", "--allow-empty", "-m", "advance")
    work = tick("advanced")["work"]
    new_sha = _git(repo, "rev-parse", "HEAD")
    assert work["commit_sha"] == new_sha != sha
    assert settle(work, "succeeded").status == 200
    assert app.schedules.get("svc", "hourly").cursor["last_commit_sha"] == new_sha


def test_lane_inputs_track_file_mode_and_only_selected_paths(tmp_path: Path) -> None:
    repo, first = _init_repo(tmp_path / "repo")
    manager = WorkspaceManager(tmp_path / "ws")
    path = "backend/app.py"
    inputs = (path, "frontend", "frontend/index.txt", "optional file")

    def digest(commit):
        return manager.subtree_hash("mono", repo, commit, inputs)

    (repo / "backend" / "other.py").touch()
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "unrelated sibling")
    sibling = _git(repo, "rev-parse", "HEAD")
    assert digest(first) == digest(sibling)
    _git(repo, "update-index", "--chmod=+x", path)
    _git(repo, "commit", "-m", "same blob, executable")
    executable = _git(repo, "rev-parse", "HEAD")
    assert digest(sibling) != digest(executable)
