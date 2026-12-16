"""Tests for minimal CI failure HTTP API, CLI, and fail-closed targeted rerun (CLI-322)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dcp.cli.main import main as cli_main
from dcp.core.auth import Authenticator, Principal
from dcp.core.contracts import CheckCommand, RunSpec, StepResult
from dcp.core.db import StateDB
from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectSpec
from dcp.pipeline.targeted_rerun import (
    apply_targeted_nodeids_to_run_spec,
    rewrite_command_for_targeted_nodeids,
    validate_targeted_nodeids,
)
from dcp.server import ControlPlaneApp
from dcp.server.services.runner_claims import build_runner_run_spec
from dcp.server.worker import WorkerPool


def _init_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_files(repo_dir: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def _setup_app(tmp_path: Path, repo: Path, *, auth: Authenticator | None = None) -> tuple[ControlPlaneApp, Path]:
    db_path = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db_path), auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo-repo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(repo),
                    "commands": [
                        {"name": "lint", "cmd": [sys.executable, "-c", "print('lint ok')"]},
                        {
                            "name": "unit",
                            "cmd": [sys.executable, "-m", "pytest", "-q", "tests/"],
                            "timeout_seconds": 4.0,
                        },
                    ],
                }
            },
        )
    )
    return app, db_path


def test_targeted_pytest_argv_rewriting_and_fail_closed_validation() -> None:
    cmd_direct = CheckCommand(
        "unit",
        (sys.executable, "-m", "pytest", "-q", "-n", "2", "-k", "not slow", "tests/unit", "--maxfail=3"),
    )
    rw = rewrite_command_for_targeted_nodeids(cmd_direct, ("tests/a.py::test_x[1]",))
    assert rw is not None
    assert rw.argv == (
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-n",
        "2",
        "--maxfail=3",
        "--",
        "tests/a.py::test_x[1]",
    )
    assert "tests/unit" not in rw.argv
    assert "-k" not in rw.argv

    cmd_shell = CheckCommand(
        "unit",
        ("sh", "-ec", 'd="$(mktemp -d)"; /opt/bin/pytest -q tests/ --basetemp="$d/pt"'),
    )
    rw_sh = rewrite_command_for_targeted_nodeids(cmd_shell, ("tests/a.py::test_y",))
    assert rw_sh is not None
    assert "tests/a.py::test_y" in rw_sh.argv[2]
    assert " tests/ " not in rw_sh.argv[2]
    assert '--basetemp="$d/pt"' in rw_sh.argv[2]

    # Ambiguous multi-pytest shell script fails closed (returns None).
    cmd_multi = CheckCommand("unit", ("sh", "-ec", "pytest tests/a.py && pytest tests/b.py"))
    assert rewrite_command_for_targeted_nodeids(cmd_multi, ("tests/a.py::test_1",)) is None

    # Non-pytest lane fails closed.
    spec = RunSpec(
        project_id="demo",
        aggregate_key="agg",
        commit_sha="a" * 40,
        executor="local_sandbox",
        commands=(CheckCommand("lint", ("ruff", "check", ".")),),
    )
    with pytest.raises(ValidationError, match="refusing to fall back"):
        apply_targeted_nodeids_to_run_spec(spec, ("tests/a.py::test_1",))

    # Unsafe/unknown nodeids rejected.
    for bad in ([], ["<unknown:unit>"], ["-k"], ["../escape.py::test_1"], ["tests/"]):
        with pytest.raises(ValidationError):
            validate_targeted_nodeids(bad)


def test_http_api_list_show_note_and_fail_closed_managed_targeted_rerun(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha_fail = _init_repo(
        repo,
        {
            "tests/test_app.py": (
                "import time\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "def test_target_fail():\n"
                "    assert 2 + 2 == 5, 'target_boom'\n\n"
                "def test_would_hang_if_full_suite():\n"
                "    time.sleep(30)\n"
            )
        },
    )
    app, _ = _setup_app(tmp_path, repo)
    proj = app.projects.get("demo")

    # 1) Full run times out on test_would_hang_if_full_suite after capturing test_target_fail.
    res_fail = app.verifier.run_for_project(
        proj.spec,
        app.plugins.get(proj.spec.adapter),
        aggregate_key="task:T-42",
        commit_sha=sha_fail,
        mode="full",
        allow_reuse=False,
    )
    assert res_fail.status == "failed"

    # 2) Query via HTTP API.
    r_list = app.dispatch("GET", "/v1/projects/demo/test-failures", query={"task_id": "T-42"})
    assert r_list.status == 200
    assert r_list.body["count"] == 1
    case = r_list.body["cases"][0]
    case_id = case["case_id"]
    assert case["nodeid"] == "tests/test_app.py::test_target_fail"
    assert case["status"] == "open"
    assert case["raw_evidence_available"] is True

    r_show = app.dispatch("GET", f"/v1/projects/demo/test-failures/{case_id}")
    assert r_show.status == 200
    assert len(r_show.body["case"]["occurrences"]) == 1

    # 3) Attach human note via HTTP API.
    r_note = app.dispatch(
        "POST",
        f"/v1/projects/demo/test-failures/{case_id}/note",
        raw_body=json.dumps({"note": "Investigating target_boom"}).encode("utf-8"),
    )
    assert r_note.status == 200
    assert r_note.body["case"]["note"] == "Investigating target_boom"
    assert r_note.body["case"]["status"] == "open"

    # 4) Fix ONLY test_target_fail (test_would_hang_if_full_suite STILL sleeps 30s!),
    #    then dispatch managed targeted rerun via HTTP API. If rerun fell back to full suite, it would time out!
    sha_fix = _commit_files(
        repo,
        {
            "tests/test_app.py": (
                "import time\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "def test_target_fail():\n"
                "    assert 2 + 2 == 4\n\n"
                "def test_would_hang_if_full_suite():\n"
                "    time.sleep(30)\n"
            )
        },
        "fix target test only",
    )
    r_rerun = app.dispatch(
        "POST",
        "/v1/projects/demo/test-failures/rerun",
        raw_body=json.dumps({"case_ids": [case_id], "commit_sha": sha_fix}).encode("utf-8"),
    )
    assert r_rerun.status == 202
    assert r_rerun.body["targeted_nodeids"] == ["tests/test_app.py::test_target_fail"]
    assert r_rerun.body["selected_lanes"] == ["unit"]
    op_id = r_rerun.body["operation"]["operation_id"]

    # Also verify Pull Runner claim builder builds the exact same restricted RunSpec.
    queued_op = app.ops.get("demo", op_id)
    runner_spec = build_runner_run_spec(app, proj.spec, queued_op)
    assert runner_spec is not None
    assert [c.name for c in runner_spec.commands] == ["unit"]
    assert runner_spec.commands[0].argv[-1] == "tests/test_app.py::test_target_fail"

    # Execute queued targeted rerun through WorkerPool!
    WorkerPool(app, concurrency=1).run_once()
    finished_op = app.ops.get("demo", op_id)
    assert finished_op.state == "succeeded"

    # Verify targeted rerun ran ONLY 1 test (never hit the 30s hanging test), appended 'passed' occurrence,
    # and did NOT satisfy authoritative CI `find_passing`!
    detail = app.test_failures.get_case("demo", case_id)
    assert [o["outcome"] for o in detail["occurrences"]] == ["failed", "passed"]
    assert detail["occurrences"][1]["commit_sha"] == sha_fix
    assert app.verifier.find_passing("demo", commit_sha=sha_fix) is None

    # 5) Unknown historical run fails closed on rerun (400, 0 ops queued).
    raw_spec = RunSpec(
        project_id="demo",
        aggregate_key="task:T-UNK",
        commit_sha=sha_fail,
        executor="local_sandbox",
        commands=(CheckCommand("unit", (sys.executable, "-m", "pytest", "-q", "tests/")),),
    )
    res_unk = app.verifier.record_external_result(
        proj.spec,
        raw_spec,
        outcome="failed",
        reported_result={
            "commit_sha": sha_fail,
            "plan_digest": raw_spec.plan_digest,
            "status": "failed",
            "steps": [StepResult("unit", raw_spec.commands[0].argv, -9, 600.0, timed_out=True).to_dict()],
        },
    )
    r_unk_rerun = app.dispatch(
        "POST",
        "/v1/projects/demo/test-failures/rerun",
        raw_body=json.dumps({"run_id": res_unk.run_id}).encode("utf-8"),
    )
    assert r_unk_rerun.status == 400
    assert "refusing to fall back to full suite" in r_unk_rerun.body["message"]

    # 6) Direct POST /v1/projects/demo/verify with empty targeted_nodeids also fails closed.
    r_bad_verify = app.dispatch(
        "POST",
        "/v1/projects/demo/verify",
        raw_body=json.dumps(
            {"aggregate_key": "agg", "commit_sha": sha_fix, "targeted_nodeids": []}
        ).encode("utf-8"),
    )
    assert r_bad_verify.status == 400


def test_http_api_auth_scopes_enforced(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"tests/test_a.py": "def test_ok(): assert True\n"})
    auth = Authenticator.from_dict(
        {
            "principals": [
                {"name": "reader", "token_env": "READ_TOK", "scopes": ["operations:read"], "projects": ["demo"]},
                {"name": "writer", "token_env": "WRITE_TOK", "scopes": ["tasks:write"], "projects": ["demo"]},
            ]
        },
        environ={"READ_TOK": "tok-read-1234567890123456", "WRITE_TOK": "tok-write-1234567890123456"},
    )
    app, _ = _setup_app(tmp_path, repo, auth=auth)

    # Reader can list, cannot note or rerun.
    assert app.dispatch("GET", "/v1/projects/demo/test-failures", headers={"authorization": "Bearer tok-read-1234567890123456"}).status == 200
    assert (
        app.dispatch(
            "POST",
            "/v1/projects/demo/test-failures/fc-000/note",
            raw_body=b'{"note":"x"}',
            headers={"authorization": "Bearer tok-read-1234567890123456"},
        ).status
        == 403
    )
    assert (
        app.dispatch(
            "POST",
            "/v1/projects/demo/test-failures/rerun",
            raw_body=b'{"nodeids":["tests/test_a.py::test_ok"]}',
            headers={"authorization": "Bearer tok-write-1234567890123456"},
        ).status
        == 403
    )


def test_cli_failures_list_show_note_and_rerun(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    sha_fail = _init_repo(
        repo,
        {
            "tests/test_cli.py": (
                "def test_ok():\n"
                "    assert True\n\n"
                "def test_fail_cli():\n"
                "    assert False, 'cli_boom'\n"
            )
        },
    )
    app, db_path = _setup_app(tmp_path, repo)
    proj = app.projects.get("demo")
    res = app.verifier.run_for_project(
        proj.spec,
        app.plugins.get(proj.spec.adapter),
        aggregate_key="task:CLI-1",
        commit_sha=sha_fail,
        mode="full",
        allow_reuse=False,
    )
    assert res.status == "failed"

    # 1) dcp failures list (JSON)
    assert cli_main(["--db", str(db_path), "failures", "list", "--project", "demo", "--task-id", "CLI-1"]) == 0
    out_list = json.loads(capsys.readouterr().out)
    assert out_list["count"] == 1
    case_id = out_list["cases"][0]["case_id"]

    # 2) dcp failures list --format markdown
    assert cli_main(["--db", str(db_path), "failures", "list", "--project", "demo", "--format", "markdown"]) == 0
    md = capsys.readouterr().out
    assert "# CI Test Failures (`demo`)" in md
    assert "tests/test_cli.py::test_fail_cli" in md

    # 3) dcp failures show
    assert cli_main(["--db", str(db_path), "failures", "show", case_id, "--project", "demo"]) == 0
    out_show = json.loads(capsys.readouterr().out)
    assert out_show["case"]["case_id"] == case_id

    # 4) dcp failures note --resolve
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "failures",
                "note",
                case_id,
                "--project",
                "demo",
                "--note",
                "Checked locally",
                "--resolve",
            ]
        )
        == 0
    )
    out_note = json.loads(capsys.readouterr().out)
    assert out_note["case"]["status"] == "resolved"
    assert out_note["case"]["note"] == "Checked locally"

    # 5) dcp failures rerun (queues targeted op)
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "failures",
                "rerun",
                "--project",
                "demo",
                "--case-id",
                case_id,
                "--commit",
                sha_fail,
            ]
        )
        == 0
    )
    out_rerun = json.loads(capsys.readouterr().out)
    assert out_rerun["targeted_nodeids"] == ["tests/test_cli.py::test_fail_cli"]

    # 6) dcp failures rerun with no selector fails closed (exit non-zero).
    rc_bad = cli_main(["--db", str(db_path), "failures", "rerun", "--project", "demo"])
    assert rc_bad != 0
    err_json = json.loads(capsys.readouterr().err)
    assert "refusing to fall back" in err_json["message"]
