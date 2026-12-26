"""End-to-end and fail-closed tests for integration_tree pytest checkpoint resume (PIPE-346)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.schema import DEFAULT_JSON_MAX_BYTES, canonical_text
from dcp.pipeline.checkpoint_resume import _validate_lane_checkpoint, plan_checkpoint_resume
from dcp.pipeline.verification_summary import pack_summary, unpack_summary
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


def _synthetic_commit(repo: Path, tree_sha: str, base_sha: str) -> str:
    """Create a fresh synthetic integration commit with a unique SHA, like merge_preview."""
    return _git(
        repo,
        "-c",
        "user.name=DCP",
        "-c",
        "user.email=dcp@localhost",
        "commit-tree",
        tree_sha,
        "-p",
        base_sha,
        "-m",
        f"Verify integration on {base_sha}",
        "-m",
        f"Attempt {uuid.uuid4().hex}",
    )


def _make_app(
    tmp_path: Path,
    repo: Path,
    commands: list[dict[str, Any]],
    *,
    db_path: Path | None = None,
    extra_verify_cfg: dict[str, Any] | None = None,
) -> tuple[ControlPlaneApp, Path]:
    eff_db = db_path or (tmp_path / "state.sqlite3")
    app = ControlPlaneApp(StateDB(eff_db))
    verify_cfg: dict[str, Any] = {
        "executor": "local_sandbox",
        "repo_path": str(repo),
        "commands": commands,
    }
    if extra_verify_cfg:
        verify_cfg.update(extra_verify_cfg)
    spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo-repo",
        repository_slug="local/demo",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": verify_cfg},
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


def _write_two_file_partial_events(ev_dir: Path) -> None:
    _write_ndjson(
        ev_dir / "events-main-1.ndjson",
        [
            {"schema": 1, "event": "session_start", "worker": "main", "ts": 1.0},
            {
                "schema": 1,
                "event": "collection_batch",
                "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
                "ts": 1.1,
            },
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.2},
            {
                "schema": 1,
                "event": "test_report",
                "nodeid": "tests/test_a.py::test_a",
                "phase": "call",
                "outcome": "passed",
                "attempt": 1,
                "ts": 1.3,
            },
            {"schema": 1, "event": "test_finish", "nodeid": "tests/test_a.py::test_a", "attempt": 1, "ts": 1.4},
            {"schema": 1, "event": "test_start", "nodeid": "tests/test_b.py::test_b", "attempt": 1, "ts": 1.5},
        ],
    )


def _read_run_summary(app: ControlPlaneApp, run_id: str) -> dict[str, Any]:
    with app.db.read() as conn:
        row = conn.execute(
            "SELECT summary_json FROM verification_runs WHERE project_id = 'demo' AND run_id = ?",
            (run_id,),
        ).fetchone()
    assert row is not None
    return unpack_summary(row["summary_json"], app.db.cas)


def _insert_running_integration_run(
    app: ControlPlaneApp,
    spec: ProjectSpec,
    plan: RunSpec,
    *,
    run_id: str,
    base_sha: str,
    integration_tree_sha: str,
    tree_shas: dict[str, str] | None = None,
    lane_env_keys: dict[str, str] | None = None,
    boot_epoch: str = "b-old-boot",
    created_at: float = 100.0,
    extra_summary: dict[str, Any] | None = None,
    pack_with_cas: bool = False,
) -> None:
    resolved = app.verifier.resolve_run_spec(spec, plan)
    env_keys = (
        lane_env_keys
        if lane_env_keys is not None
        else {c.name: app.verifier._lane_env_key(spec, resolved, c) for c in resolved.commands}
    )
    summary: dict[str, Any] = {
        "run_id": run_id,
        "project_id": resolved.project_id,
        "aggregate_key": resolved.aggregate_key,
        "commit_sha": resolved.commit_sha,
        "executor": resolved.executor,
        "status": "running",
        "steps": [],
        "plan_digest": resolved.plan_digest,
        "fail_fast": resolved.fail_fast,
        "docker_image": resolved.docker_image,
        "shared_cache_key": resolved.shared_cache_key,
        "mode": "targeted",
        "reasons": list(resolved.reasons),
        "owner_id": app.workspaces.owner_id,
        "boot_epoch": boot_epoch,
        "lane_cmd_digests": {c.name: c.cmd_digest for c in resolved.commands},
        "lane_env_keys": env_keys,
        "base_sha": base_sha,
        "integration_tree_sha": integration_tree_sha,
    }
    if tree_shas:
        summary["lane_tree_shas"] = dict(tree_shas)
    if extra_summary:
        summary.update(extra_summary)
    if pack_with_cas:
        raw_json, parts = pack_summary(summary, app.db.cas)
        assert parts, "expected summary to spill into summary_parts"
    else:
        raw_json = canonical_text(summary)
    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
            "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'running', ?, NULL, ?, ?, ?, ?)",
            (
                resolved.project_id,
                run_id,
                resolved.aggregate_key,
                resolved.commit_sha,
                resolved.executor,
                raw_json,
                app.workspaces.owner_id,
                boot_epoch,
                created_at,
                created_at,
            ),
        )


def _setup_two_file_repo(tmp_path: Path, *, input_paths: list[str] | None = None) -> dict[str, Any]:
    log_file = tmp_path / "invocations.log"
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo, {"README.md": "base\n", "src/mod.py": "VAL = 1\n"})
    head_sha = _commit(
        repo,
        {
            "src/mod.py": "VAL = 2\n",
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8').write('a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8').write('b\\n')\n"
                "    assert True\n"
            ),
        },
        "candidate changes",
    )
    tree_sha = _git(repo, "rev-parse", f"{head_sha}^{{tree}}")
    synth_a = _synthetic_commit(repo, tree_sha, base_sha)
    synth_b = _synthetic_commit(repo, tree_sha, base_sha)
    assert synth_a != synth_b
    cmd: dict[str, Any] = {
        "name": "unit",
        "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
        "env": {"DCP_TEST_LOG": str(log_file)},
    }
    if input_paths is not None:
        cmd["input_paths"] = input_paths
    return {
        "log_file": log_file,
        "repo": repo,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "tree_sha": tree_sha,
        "synth_a": synth_a,
        "synth_b": synth_b,
        "cmd": cmd,
    }


def test_e2e_integration_tree_sigkill_resume_across_synthetic_commits_and_lane_cache(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.log"
    in_b_marker = tmp_path / "in_b.marker"
    kill_flag = tmp_path / "kill_in_b.flag"
    kill_flag.write_text("1", encoding="utf-8")

    repo = tmp_path / "repo"
    base_sha = _init_repo(repo, {"README.md": "base\n", "src/app.py": "X = 1\n"})
    head_sha = _commit(
        repo,
        {
            "src/app.py": "X = 2\n",
            "tests/test_a.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_a():\n"
                "    with Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8') as f:\n"
                "        f.write('test_a\\n')\n"
                "    assert True\n"
            ),
            "tests/test_b.py": (
                "import os, time\nfrom pathlib import Path\n"
                "def test_b():\n"
                "    with Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8') as f:\n"
                "        f.write('test_b\\n')\n"
                "    Path(os.environ['DCP_IN_B_MARKER']).write_text('started', encoding='utf-8')\n"
                "    if Path(os.environ['DCP_KILL_FLAG']).exists():\n"
                "        time.sleep(60)\n"
                "    assert True\n"
            ),
        },
        "candidate",
    )
    tree_sha = _git(repo, "rev-parse", f"{head_sha}^{{tree}}")
    synth_a = _synthetic_commit(repo, tree_sha, base_sha)
    synth_b = _synthetic_commit(repo, tree_sha, base_sha)
    assert synth_a != synth_b

    commands = [
        {
            "name": "lint",
            "stage": 0,
            "cmd": [
                sys.executable,
                "-c",
                "import os; from pathlib import Path; "
                "Path(os.environ['DCP_TEST_LOG']).open('a', encoding='utf-8').write('lint\\n')",
            ],
            "input_paths": ["src"],
            "env": {"DCP_TEST_LOG": str(log_file)},
            "timeout_seconds": 30.0,
        },
        {
            "name": "unit",
            "stage": 1,
            "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
            "input_paths": ["src", "tests"],
            "env": {
                "DCP_TEST_LOG": str(log_file),
                "DCP_IN_B_MARKER": str(in_b_marker),
                "DCP_KILL_FLAG": str(kill_flag),
            },
            "timeout_seconds": 30.0,
        },
    ]
    app1, db_path = _make_app(tmp_path, repo, commands)
    spec = app1.projects.get("demo").spec
    plugin = app1.plugins.get(spec.adapter)
    plan_a = app1.verifier.build_run_spec(spec, plugin, aggregate_key="task:INT-1", commit_sha=synth_a, mode="targeted")
    app1.db.close()

    # Run #1 on synthetic commit A; SIGKILL mid-flight while test_b runs (after lint & test_a passed).
    runner_script = (
        "from pathlib import Path\n"
        "from dcp.core.db import StateDB\n"
        "from dcp.server import ControlPlaneApp\n"
        "import sys\n"
        "app = ControlPlaneApp(StateDB(Path(sys.argv[1])))\n"
        "spec = app.projects.get('demo').spec\n"
        "plugin = app.plugins.get(spec.adapter)\n"
        "app.verifier.run_for_project(\n"
        "    spec, plugin, aggregate_key='task:INT-1', commit_sha=sys.argv[2],\n"
        "    mode='targeted', allow_reuse=True, base_sha=sys.argv[3], integration_tree_sha=sys.argv[4],\n"
        ")\n"
    )
    child_env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-c", runner_script, str(db_path), synth_a, base_sha, tree_sha],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not in_b_marker.exists():
            assert proc.poll() is None, f"child exited early: {proc.stderr.read().decode()}"
            assert time.monotonic() < deadline, "timed out waiting for test_b to start"
            time.sleep(0.05)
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

    # Restart: fresh ControlPlaneApp reconciles crashed run #1 and harvests live events.
    app2 = ControlPlaneApp(StateDB(db_path))
    try:
        with app2.db.read() as conn:
            rows = conn.execute("SELECT run_id, status FROM verification_runs WHERE project_id = 'demo'").fetchall()
        assert len(rows) == 1
        rid1 = str(rows[0]["run_id"])
        assert rows[0]["status"] == "running"

        reconcile = app2.verifier.reconcile_running_runs()
        assert reconcile == {"active_run_ids": [], "interrupted_run_ids": [rid1]}

        sum1 = _read_run_summary(app2, rid1)
        assert sum1["status"] == "failed"
        assert sum1["error"] == "interrupted_by_restart"
        assert sum1["integration_tree_sha"] == tree_sha
        assert sum1["base_sha"] == base_sha
        cp = sum1["resume_checkpoints"]["unit"]
        assert cp["completed_test_files"] == ["tests/test_a.py"]
        assert cp["remaining_test_files"] == ["tests/test_b.py"]
        assert cp["tree_sha"]
        assert cp["env_key"] == app2.verifier._lane_env_key(spec, plan_a, plan_a.commands[1])
        prior_ev_sha = cp["events_cas_sha256"]

        # Aggressive CAS GC preserves harvested checkpoint AND completed lint lane logs.
        app2.db.cas.sweep(pinned_provider=app2.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
        assert app2.db.cas.exists(prior_ev_sha)

        # Retry on a NEW synthetic commit B (different commit_sha, SAME integration_tree_sha & base_sha).
        kill_flag.unlink()
        log_file.write_text("", encoding="utf-8")
        plan_b = app2.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:INT-1", commit_sha=synth_b, mode="targeted"
        )
        assert plan_b.commit_sha != plan_a.commit_sha
        assert plan_b.plan_digest != plan_a.plan_digest

        res2 = app2.verifier.execute_spec(
            spec,
            plan_b,
            allow_reuse=True,
            mode="targeted",
            base_sha=base_sha,
            integration_tree_sha=tree_sha,
        )
        assert res2.status == "passed"
        assert res2.run_id != rid1
        steps_by_name = {s.name: s for s in res2.steps}

        # Already-passed `lint` lane stayed cached via lane_cache!
        assert steps_by_name["lint"].cached is True
        assert steps_by_name["lint"].reused_from_run_id == rid1
        assert steps_by_name["lint"].reuse_reason == "lane_cache"

        # Resumed `unit` lane skipped test_a.py, ran ONLY test_b.py, and restored canonical argv!
        assert steps_by_name["unit"].cached is False
        assert steps_by_name["unit"].argv == plan_b.commands[1].argv
        executed = [ln.strip() for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert executed == ["test_b"]

        sum2 = _read_run_summary(app2, res2.run_id)
        assert sum2["integration_tree_sha"] == tree_sha
        assert sum2["base_sha"] == base_sha
        rcp = sum2["resumed_checkpoints"]["unit"]
        assert rcp["from_run_id"] == rid1
        assert rcp["prior_events_cas_sha256"] == prior_ev_sha
        assert rcp["resumed_events_cas_sha256"] == steps_by_name["unit"].test_events_cas_sha256
        assert rcp["completed_test_files"] == ["tests/test_a.py"]
        assert rcp["resumed_test_files"] == ["tests/test_b.py"]
        assert res2.evidence_cas_sha256 is not None
        assert app2.db.cas.get_json(res2.evidence_cas_sha256)["resumed_checkpoints"]["unit"] == rcp

        # Both event segments survive CAS GC and `unit` is now in lane_cache under canonical argv.
        app2.db.cas.sweep(pinned_provider=app2.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)
        assert app2.db.cas.exists(prior_ev_sha)
        assert app2.db.cas.exists(steps_by_name["unit"].test_events_cas_sha256)
        with app2.db.read() as conn:
            lane_row = conn.execute(
                "SELECT run_id, result_json FROM lane_cache WHERE project_id = 'demo' AND lane_name = 'unit'"
            ).fetchone()
        assert lane_row is not None and lane_row["run_id"] == res2.run_id
        assert json.loads(lane_row["result_json"])["argv"] == list(plan_b.commands[1].argv)
    finally:
        app2.db.close()


def test_fail_closed_base_sha_or_integration_tree_sha_changed_never_resumes(tmp_path: Path) -> None:
    fx = _setup_two_file_repo(tmp_path, input_paths=["src", "tests"])
    app, _ = _make_app(tmp_path, fx["repo"], [fx["cmd"]])
    try:
        spec = app.projects.get("demo").spec
        plugin = app.plugins.get(spec.adapter)
        plan_a = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:NEG-1", commit_sha=fx["synth_a"], mode="targeted"
        )
        tree_shas_a = app.verifier._lane_tree_shas(spec, plan_a)
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-int-1", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas_a, created_at=100.0,
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-int-1", "unit") / "events")
        app.verifier.reconcile_running_runs(now=110.0)

        # 1. base_sha changed (even with same integration_tree_sha) -> NO resume
        other_base = _commit(fx["repo"], {"OTHER.md": "moved base\n"}, "move base")
        plan_b = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:NEG-1", commit_sha=fx["synth_b"], mode="targeted"
        )
        res_other_base = app.verifier.execute_spec(
            spec, plan_b, allow_reuse=True, mode="targeted",
            base_sha=other_base, integration_tree_sha=fx["tree_sha"], now=120.0,
        )
        assert res_other_base.status == "passed"
        assert fx["log_file"].read_text(encoding="utf-8").splitlines() == ["a", "b"]
        assert "resumed_checkpoints" not in _read_run_summary(app, res_other_base.run_id)

        # 2. integration_tree_sha changed -> NO resume (clear lane_cache so unit actually executes)
        with app.db.write() as conn:
            conn.execute("DELETE FROM lane_cache")
        fx["log_file"].write_text("", encoding="utf-8")
        other_tree = _git(fx["repo"], "rev-parse", f"{other_base}^{{tree}}")
        synth_c = _synthetic_commit(fx["repo"], other_tree, fx["base_sha"])
        plan_c = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:NEG-1", commit_sha=synth_c, mode="targeted"
        )
        res_other_tree = app.verifier.execute_spec(
            spec, plan_c, allow_reuse=True, mode="targeted",
            base_sha=fx["base_sha"], integration_tree_sha=other_tree, now=130.0,
        )
        assert res_other_tree.status == "passed"
        assert fx["log_file"].read_text(encoding="utf-8").splitlines() == ["a", "b"]
        assert "resumed_checkpoints" not in _read_run_summary(app, res_other_tree.run_id)
        assert plan_checkpoint_resume(
            app.db,
            spec.project_id,
            plan_c,
            exclude_run_id="vr-probe",
            tree_shas=app.verifier._lane_tree_shas(spec, plan_c),
            cached_steps={},
            allow_reuse=True,
            mode="targeted",
            integration_tree_sha=other_tree,
            base_sha=fx["base_sha"],
            lane_env_keys={c.name: app.verifier._lane_env_key(spec, plan_c, c) for c in plan_c.commands},
        ) is None
    finally:
        app.db.close()


def test_fail_closed_missing_tree_sha_never_resumes_integration_tree(tmp_path: Path) -> None:
    fx = _setup_two_file_repo(tmp_path, input_paths=None)  # NO input_paths -> tree_sha is missing!
    app, _ = _make_app(tmp_path, fx["repo"], [fx["cmd"]])
    try:
        spec = app.projects.get("demo").spec
        plugin = app.plugins.get(spec.adapter)
        plan_a = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:NOTREE", commit_sha=fx["synth_a"], mode="targeted"
        )
        assert app.verifier._lane_tree_shas(spec, plan_a) == {}
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-notree", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas={}, created_at=100.0,
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-notree", "unit") / "events")
        app.verifier.reconcile_running_runs(now=110.0)
        assert _read_run_summary(app, "vr-notree")["resume_checkpoints"]["unit"]["tree_sha"] is None

        plan_b = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:NOTREE", commit_sha=fx["synth_b"], mode="targeted"
        )
        res = app.verifier.execute_spec(
            spec, plan_b, allow_reuse=True, mode="targeted",
            base_sha=fx["base_sha"], integration_tree_sha=fx["tree_sha"], now=120.0,
        )
        assert res.status == "passed"
        assert fx["log_file"].read_text(encoding="utf-8").splitlines() == ["a", "b"]
        assert "resumed_checkpoints" not in _read_run_summary(app, res.run_id)
    finally:
        app.db.close()


@pytest.mark.parametrize("mutation", ["shared_cache_key", "docker_image", "cmd_digest", "fail_fast"])
def test_fail_closed_env_key_cmd_digest_and_plan_shape_mutations(tmp_path: Path, mutation: str) -> None:
    fx = _setup_two_file_repo(tmp_path, input_paths=["src", "tests"])
    app, _ = _make_app(
        tmp_path,
        fx["repo"],
        [fx["cmd"]],
        extra_verify_cfg={"shared_cache_key": "cache-v1"},
    )
    try:
        spec = app.projects.get("demo").spec
        plugin = app.plugins.get(spec.adapter)
        plan_a = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:MUT", commit_sha=fx["synth_a"], mode="targeted"
        )
        if mutation == "docker_image":
            plan_a = replace(plan_a, docker_image="python:3.11-slim")
        tree_shas = app.verifier._lane_tree_shas(spec, plan_a)
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-mut-1", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas, created_at=100.0,
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-mut-1", "unit") / "events")
        app.verifier.reconcile_running_runs(now=110.0)

        plan_b = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:MUT", commit_sha=fx["synth_b"], mode="targeted"
        )
        if mutation == "shared_cache_key":
            plan_b = replace(plan_b, shared_cache_key="cache-v2")
        elif mutation == "docker_image":
            plan_b = replace(plan_b, docker_image="python:3.12-slim")
        elif mutation == "cmd_digest":
            plan_b = replace(plan_b, commands=(replace(plan_b.commands[0], timeout_seconds=999.0),))
        elif mutation == "fail_fast":
            plan_b = replace(plan_b, fail_fast=not plan_a.fail_fast)

        res = app.verifier.execute_spec(
            spec, plan_b, allow_reuse=True, mode="targeted",
            base_sha=fx["base_sha"], integration_tree_sha=fx["tree_sha"], now=120.0,
        )
        assert res.status == "passed"
        assert fx["log_file"].read_text(encoding="utf-8").splitlines() == ["a", "b"]
        assert "resumed_checkpoints" not in _read_run_summary(app, res.run_id)
    finally:
        app.db.close()


def test_fail_closed_lane_reuse_blocked_and_prior_real_failure_and_recovery(tmp_path: Path) -> None:
    fx = _setup_two_file_repo(tmp_path, input_paths=["src", "tests"])
    app, _ = _make_app(tmp_path, fx["repo"], [fx["cmd"]])
    try:
        spec = app.projects.get("demo").spec
        plugin = app.plugins.get(spec.adapter)
        plan_a = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:HIST", commit_sha=fx["synth_a"], mode="targeted"
        )
        plan_b = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:HIST", commit_sha=fx["synth_b"], mode="targeted"
        )
        tree_shas = app.verifier._lane_tree_shas(spec, plan_a)
        env_keys = {c.name: app.verifier._lane_env_key(spec, plan_b, c) for c in plan_b.commands}

        # 1. lane_reuse_blocked=1 on prior interrupted run -> NO resume
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-blocked", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas, created_at=100.0,
            extra_summary={"lane_reuse_blocked": 1},
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-blocked", "unit") / "events")
        app.verifier.reconcile_running_runs(now=105.0)
        assert plan_checkpoint_resume(
            app.db, spec.project_id, plan_b, exclude_run_id="vr-next",
            tree_shas=tree_shas, cached_steps={}, allow_reuse=True, mode="targeted",
            integration_tree_sha=fx["tree_sha"], base_sha=fx["base_sha"], lane_env_keys=env_keys,
        ) is None

        # 2. Prior unrecovered real failure on same integration_tree_sha -> NO resume
        with app.db.write() as conn:
            conn.execute("DELETE FROM verification_runs")
            conn.execute(
                "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
                "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
                "VALUES ('demo', 'vr-real-fail', 'task:HIST', ?, 'local_sandbox', 'failed', ?, NULL, ?, 'b-old', 200.0, 200.0)",
                (
                    fx["synth_a"],
                    canonical_text(
                        {
                            "run_id": "vr-real-fail",
                            "project_id": "demo",
                            "aggregate_key": "task:HIST",
                            "commit_sha": fx["synth_a"],
                            "executor": "local_sandbox",
                            "status": "failed",
                            "error": "failed:unit(rc=1,1.0s)",
                            "plan_digest": plan_a.plan_digest,
                            "fail_fast": plan_a.fail_fast,
                            "mode": "targeted",
                            "base_sha": fx["base_sha"],
                            "integration_tree_sha": fx["tree_sha"],
                            "steps": [StepResult("unit", plan_a.commands[0].argv, 1, 1.0).to_dict()],
                        }
                    ),
                    app.workspaces.owner_id,
                ),
            )
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-restart-after-fail", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas, created_at=210.0,
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-restart-after-fail", "unit") / "events")
        app.verifier.reconcile_running_runs(now=215.0)
        assert plan_checkpoint_resume(
            app.db, spec.project_id, plan_b, exclude_run_id="vr-next",
            tree_shas=tree_shas, cached_steps={}, allow_reuse=True, mode="targeted",
            integration_tree_sha=fx["tree_sha"], base_sha=fx["base_sha"], lane_env_keys=env_keys,
        ) is None

        # 3. Passed run on a DIFFERENT base_sha does NOT recover the prior failure -> STILL NO resume
        other_base = _commit(fx["repo"], {"OTHER.md": "other\n"}, "other base")
        with app.db.write() as conn:
            conn.execute(
                "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
                "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
                "VALUES ('demo', 'vr-pass-wrong-base', 'task:HIST', ?, 'local_sandbox', 'passed', ?, NULL, ?, 'b-old', 220.0, 220.0)",
                (
                    fx["synth_a"],
                    canonical_text(
                        {
                            "run_id": "vr-pass-wrong-base",
                            "project_id": "demo",
                            "aggregate_key": "task:HIST",
                            "commit_sha": fx["synth_a"],
                            "executor": "local_sandbox",
                            "status": "passed",
                            "plan_digest": plan_a.plan_digest,
                            "fail_fast": plan_a.fail_fast,
                            "mode": "targeted",
                            "base_sha": other_base,
                            "integration_tree_sha": fx["tree_sha"],
                            "steps": [StepResult("unit", plan_a.commands[0].argv, 0, 1.0).to_dict()],
                        }
                    ),
                    app.workspaces.owner_id,
                ),
            )
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-restart-after-wrong-pass", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas, created_at=230.0,
        )
        _write_two_file_partial_events(
            app.workspaces.live_events_dir("vr-restart-after-wrong-pass", "unit") / "events"
        )
        app.verifier.reconcile_running_runs(now=235.0)
        assert plan_checkpoint_resume(
            app.db, spec.project_id, plan_b, exclude_run_id="vr-next",
            tree_shas=tree_shas, cached_steps={}, allow_reuse=True, mode="targeted",
            integration_tree_sha=fx["tree_sha"], base_sha=fx["base_sha"], lane_env_keys=env_keys,
        ) is None

        # 4. Passed run on MATCHING (integration_tree_sha, base_sha) recovers the prior failure -> RESUMES!
        with app.db.write() as conn:
            conn.execute(
                "INSERT INTO verification_runs(project_id, run_id, aggregate_key, commit_sha, executor, "
                "status, summary_json, evidence_cas_sha256, owner_id, boot_epoch, created_at, updated_at) "
                "VALUES ('demo', 'vr-pass-same-base', 'task:HIST', ?, 'local_sandbox', 'passed', ?, NULL, ?, 'b-old', 240.0, 240.0)",
                (
                    fx["synth_a"],
                    canonical_text(
                        {
                            "run_id": "vr-pass-same-base",
                            "project_id": "demo",
                            "aggregate_key": "task:HIST",
                            "commit_sha": fx["synth_a"],
                            "executor": "local_sandbox",
                            "status": "passed",
                            "plan_digest": plan_a.plan_digest,
                            "fail_fast": plan_a.fail_fast,
                            "mode": "targeted",
                            "base_sha": fx["base_sha"],
                            "integration_tree_sha": fx["tree_sha"],
                            "steps": [StepResult("unit", plan_a.commands[0].argv, 0, 1.0).to_dict()],
                        }
                    ),
                    app.workspaces.owner_id,
                ),
            )
        _insert_running_integration_run(
            app, spec, plan_a, run_id="vr-restart-after-recovery", base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"], tree_shas=tree_shas, created_at=250.0,
        )
        _write_two_file_partial_events(
            app.workspaces.live_events_dir("vr-restart-after-recovery", "unit") / "events"
        )
        app.verifier.reconcile_running_runs(now=255.0)
        resume_plan = plan_checkpoint_resume(
            app.db, spec.project_id, plan_b, exclude_run_id="vr-next",
            tree_shas=tree_shas, cached_steps={}, allow_reuse=True, mode="targeted",
            integration_tree_sha=fx["tree_sha"], base_sha=fx["base_sha"], lane_env_keys=env_keys,
        )
        assert resume_plan is not None
        assert resume_plan.from_run_id == "vr-restart-after-recovery"
        assert resume_plan.resumed_lanes["unit"].remaining_test_files == ("tests/test_b.py",)
    finally:
        app.db.close()


def test_packed_summary_parts_hot_index_preserves_integration_tree_sha_lookup(tmp_path: Path) -> None:
    fx = _setup_two_file_repo(tmp_path, input_paths=["src", "tests"])
    app, _ = _make_app(tmp_path, fx["repo"], [fx["cmd"]])
    try:
        spec = app.projects.get("demo").spec
        plugin = app.plugins.get(spec.adapter)
        plan_a = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:PACK-1", commit_sha=fx["synth_a"], mode="targeted"
        )
        tree_shas = app.verifier._lane_tree_shas(spec, plan_a)

        # Force the initial/reconciled summary past DEFAULT_JSON_MAX_BYTES so pack_summary spills into CAS.
        _insert_running_integration_run(
            app,
            spec,
            plan_a,
            run_id="vr-packed-int",
            base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"],
            tree_shas=tree_shas,
            created_at=100.0,
            extra_summary={"padding": "x" * (DEFAULT_JSON_MAX_BYTES + 2048)},
            pack_with_cas=True,
        )
        _write_two_file_partial_events(app.workspaces.live_events_dir("vr-packed-int", "unit") / "events")
        app.verifier.reconcile_running_runs(now=110.0)

        # Verify SQLite hot row is genuinely packed AND keeps integration_tree_sha / base_sha queryable.
        with app.db.read() as conn:
            row = conn.execute(
                "SELECT summary_json, json_extract(summary_json, '$.integration_tree_sha') AS it_sha "
                "FROM verification_runs WHERE run_id = 'vr-packed-int'"
            ).fetchone()
        assert row is not None
        hot = json.loads(row["summary_json"])
        assert "summary_parts" in hot
        assert hot["integration_tree_sha"] == fx["tree_sha"]
        assert hot["base_sha"] == fx["base_sha"]
        assert row["it_sha"] == fx["tree_sha"]

        # Packed summary parts and harvested checkpoint survive aggressive CAS GC!
        app.db.cas.sweep(pinned_provider=app.db.active_cas_digests, min_grace_seconds=0, max_total_bytes=0)

        # Retry on synthetic commit B finds the packed row via SQL json_extract, unpacks, and resumes!
        plan_b = app.verifier.build_run_spec(
            spec, plugin, aggregate_key="task:PACK-1", commit_sha=fx["synth_b"], mode="targeted"
        )
        res = app.verifier.execute_spec(
            spec,
            plan_b,
            allow_reuse=True,
            mode="targeted",
            base_sha=fx["base_sha"],
            integration_tree_sha=fx["tree_sha"],
            now=120.0,
        )
        assert res.status == "passed"
        assert fx["log_file"].read_text(encoding="utf-8").splitlines() == ["b"]
        sum2 = _read_run_summary(app, res.run_id)
        assert sum2["resumed_checkpoints"]["unit"]["from_run_id"] == "vr-packed-int"
        assert sum2["resumed_checkpoints"]["unit"]["completed_test_files"] == ["tests/test_a.py"]
        assert sum2["resumed_checkpoints"]["unit"]["resumed_test_files"] == ["tests/test_b.py"]
    finally:
        app.db.close()


def test_validate_lane_checkpoint_env_key_and_require_tree_sha_unit(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    try:
        ev_sha = db.cas.put_json({"collected_nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]}).sha256
        cmd = CheckCommand("unit", ("pytest", "-q", "tests/"), input_paths=("tests",))
        base_cp: dict[str, Any] = {
            "lane": "unit",
            "cmd_digest": cmd.cmd_digest,
            "tree_sha": "a" * 40,
            "env_key": "v2:" + "1" * 64,
            "events_cas_sha256": ev_sha,
            "completed_test_files": ["tests/test_a.py"],
            "remaining_test_files": ["tests/test_b.py"],
            "collected_count": 2,
            "completed_nodeids_count": 1,
        }
        trees = {"unit": "a" * 40}
        envs = {"unit": "v2:" + "1" * 64}

        # Happy path (both candidate_tree and integration_tree modes)
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas=trees, cas=db.cas, lane_env_keys=envs, require_tree_sha=False) is not None
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas=trees, cas=db.cas, lane_env_keys=envs, require_tree_sha=True) is not None

        # Present env_key must match even when require_tree_sha=False
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas=trees, cas=db.cas, lane_env_keys={"unit": "v2:" + "2" * 64}, require_tree_sha=False) is None
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas=trees, cas=db.cas, lane_env_keys=None, require_tree_sha=False) is None

        # Missing env_key allowed for legacy candidate_tree (require_tree_sha=False), rejected for integration_tree (require_tree_sha=True)
        no_env_cp = {k: v for k, v in base_cp.items() if k != "env_key"}
        assert _validate_lane_checkpoint(cmd, no_env_cp, tree_shas=trees, cas=db.cas, lane_env_keys=envs, require_tree_sha=False) is not None
        assert _validate_lane_checkpoint(cmd, no_env_cp, tree_shas=trees, cas=db.cas, lane_env_keys=envs, require_tree_sha=True) is None

        # Missing or mismatched tree_sha rejected when require_tree_sha=True
        no_tree_cp = {**base_cp, "tree_sha": None}
        assert _validate_lane_checkpoint(cmd, no_tree_cp, tree_shas={}, cas=db.cas, lane_env_keys=envs, require_tree_sha=True) is None
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas={}, cas=db.cas, lane_env_keys=envs, require_tree_sha=True) is None
        assert _validate_lane_checkpoint(cmd, base_cp, tree_shas={"unit": "b" * 40}, cas=db.cas, lane_env_keys=envs, require_tree_sha=True) is None
    finally:
        db.close()
