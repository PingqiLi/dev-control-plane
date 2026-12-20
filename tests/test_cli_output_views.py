"""Contract tests for compact default CLI JSON views, `--raw`, and filtering options."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.cli.main import main
from dcp.cli.output_views import (
    emit_json,
    format_operation_receipt,
    format_operations_list,
    format_project_status,
    format_task_list,
    format_task_show,
)
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp


def _make_app(tmp_path: Path) -> tuple[ControlPlaneApp, Path]:
    db_path = tmp_path / "state.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            "demo",
            "local",
            "localhost",
            "demo",
            "org/demo",
            "main",
            "generic.v1",
            {
                "delivery_mode": "local_main",
                "task_authority": "dcp",
                "tasks": {"path_mode": "adaptive", "parallel_paths": True},
                "review": {
                    "pre_land": {"mode": "off", "high_impact_path_prefixes": ["src/critical/"]},
                    "post_land": {"enabled": False},
                },
                "verify": {"commands": [{"name": "unit", "cmd": ["pytest", "-q"]}]},
            },
        )
    )
    return app, db_path


def test_emit_json_compact_when_non_tty_and_pretty_when_tty(monkeypatch, capsys) -> None:
    payload = {"b": [1, 2], "a": {"k": "中文"}}
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    assert emit_json(payload) == 0
    non_tty = capsys.readouterr().out
    assert non_tty == '{"a":{"k":"中文"},"b":[1,2]}\n'

    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert emit_json(payload) == 0
    tty = capsys.readouterr().out
    assert "\n  " in tty and json.loads(tty) == payload


def test_task_list_compact_query_limit_and_raw(tmp_path: Path, capsys) -> None:
    app, db_path = _make_app(tmp_path)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-1",
            title="Stabilize queue retry",
            priority=10,
            owned_paths=("src/queue.py",),
            acceptance=("Retry stays idempotent", "Metrics increment"),
            context={
                "labels": ["domain:core"],
                "edit_history": [{"at": 1, "reason": "r", "diff": "x" * 2000}],
                "worklog": [{"at": 1, "text": "y" * 1000}],
                "completion_summary": {"summary": "z" * 1000},
                "spec_rev": 3,
            },
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="T-2",
            title="Polish CLI table",
            priority=20,
            context={"labels": ["domain:cli"], "blocked_reason": "waiting fixture"},
        ),
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-3", title="Queue metrics dashboard", priority=30))

    # Default compact list drops heavy context blobs while preserving semantic summary fields.
    assert main(["--db", str(db_path), "task", "list", "--project", "demo"]) == 0
    raw_text = capsys.readouterr().out
    assert "\n  " not in raw_text
    compact = json.loads(raw_text)
    assert [t["task_id"] for t in compact["tasks"]] == ["T-1", "T-2", "T-3"]
    t1 = compact["tasks"][0]
    assert t1["title"] == "Stabilize queue retry"
    assert t1["labels"] == ["domain:core"]
    assert t1["acceptance_count"] == 2
    assert t1["spec_rev"] == 3
    assert "context" not in t1 and "acceptance" not in t1 and "owned_paths" not in t1

    # Query + limit filtering works client-side and reports truncation metadata.
    assert main(["--db", str(db_path), "task", "list", "--project", "demo", "--query", "queue", "--limit", "1"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert [t["task_id"] for t in filtered["tasks"]] == ["T-1"]
    assert filtered["total"] == 2 and filtered["truncated"] is True

    # Query matches labels as well.
    assert main(["--db", str(db_path), "task", "list", "--project", "demo", "-q", "domain:cli"]) == 0
    by_label = json.loads(capsys.readouterr().out)
    assert [t["task_id"] for t in by_label["tasks"]] == ["T-2"]
    assert "truncated" not in by_label

    # Invalid --limit fails with usage error exit code 2.
    assert main(["--db", str(db_path), "task", "list", "--project", "demo", "--limit", "0"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"

    # --raw returns unmodified server task records including context.edit_history.
    assert main(["--db", str(db_path), "task", "list", "--project", "demo", "--query", "T-1", "--raw"]) == 0
    raw_list = json.loads(capsys.readouterr().out)
    assert len(raw_list["tasks"][0]["context"]["edit_history"]) == 1
    assert raw_list["tasks"][0]["acceptance"] == ["Retry stays idempotent", "Metrics increment"]


def test_task_show_and_mutations_compact_vs_raw(tmp_path: Path, capsys) -> None:
    app, db_path = _make_app(tmp_path)
    desc = "Full task specification body with concrete acceptance contract."
    assert main([
        "--db", str(db_path), "task", "add", "--project", "demo", "--id", "T-10",
        "--title", "Refactor CLI receipts", "--description", desc,
        "--ac", "Compact output keeps semantics", "--label", "domain:cli",
    ]) == 0
    added = json.loads(capsys.readouterr().out)
    assert added["task"]["task_id"] == "T-10"

    # Trigger two updates so edit_history accumulates, plus >10 notes so worklog truncates.
    for i in range(2):
        assert main([
            "--db", str(db_path), "task", "update", "--project", "demo", "--id", "T-10",
            "--title", f"Refactor CLI receipts v{i + 1}", "--reason", f"rev {i + 1}",
        ]) == 0
        upd = json.loads(capsys.readouterr().out)
        assert upd["changed"] is True
        assert "edit_history" not in upd["task"]["context"]
        assert upd["task"]["context"]["edit_history_count"] >= 1

    for i in range(12):
        assert main([
            "--db", str(db_path), "task", "note", "--project", "demo", "--id", "T-10",
            "--text", f"step {i}",
        ]) == 0
        capsys.readouterr()

    # Active task show keeps description, description_cas_sha256, land_checklist, and latest 10 worklogs;
    # drops edit_history, duplicate description_excerpt, and empty issue_body boilerplate.
    assert main(["--db", str(db_path), "task", "show", "--project", "demo", "--id", "T-10"]) == 0
    active = json.loads(capsys.readouterr().out)
    assert active["description"] == desc and active["description_status"] == "complete"
    assert active["description_cas_sha256"]
    assert "issue_body" not in active and "issue_body_status" not in active and "description_bytes" not in active
    assert "land_checklist" in active["task"]
    ctx = active["task"]["context"]
    assert "edit_history" not in ctx and ctx["edit_history_count"] == 2
    assert "description_excerpt" not in ctx
    assert len(ctx["worklog"]) == 10 and ctx["worklog_total"] == 12 and ctx["worklog_truncated"] is True

    # --raw restores edit_history, full worklog, description_excerpt, and empty issue_body fields.
    assert main(["--db", str(db_path), "task", "show", "--project", "demo", "--id", "T-10", "--raw"]) == 0
    raw_show = json.loads(capsys.readouterr().out)
    assert len(raw_show["task"]["context"]["edit_history"]) == 2
    assert len(raw_show["task"]["context"]["worklog"]) == 12
    assert "issue_body_status" in raw_show

    # Terminal tasks omit land_checklist by default, while --raw retains it.
    app.tasks.complete_task("demo", "T-10")
    assert main(["--db", str(db_path), "task", "show", "--project", "demo", "--id", "T-10"]) == 0
    done_show = json.loads(capsys.readouterr().out)
    assert done_show["task"]["state"] == "done" and "land_checklist" not in done_show["task"]
    assert main(["--db", str(db_path), "task", "show", "--project", "demo", "--id", "T-10", "--raw"]) == 0
    assert "land_checklist" in json.loads(capsys.readouterr().out)["task"]


def test_project_status_omits_static_config_and_raw_restores(tmp_path: Path, capsys) -> None:
    _, db_path = _make_app(tmp_path)
    assert main(["--db", str(db_path), "status", "--project", "demo"]) == 0
    compact = json.loads(capsys.readouterr().out)
    assert compact["status"] == "ok"
    assert compact["project"]["project_id"] == "demo"
    assert "config" not in compact["project"] and compact["project"]["config_omitted"] is True
    assert compact["project"]["policy_summary"]["parallel_paths"] is True
    assert compact["project"]["policy_summary"]["delivery_mode"] == "local_main"
    assert "project_overview" in compact and "operations" in compact and "tasks" in compact

    assert main(["--db", str(db_path), "status", "--project", "demo", "--raw"]) == 0
    raw = json.loads(capsys.readouterr().out)
    assert "config" in raw["project"] and raw["project"]["config"]["verify"]["commands"][0]["name"] == "unit"


def test_operations_list_compact_text_and_raw(tmp_path: Path, capsys) -> None:
    app, db_path = _make_app(tmp_path)
    app.ops.submit(
        project_id="demo",
        operation_id="land:task:T-1:aaaa",
        aggregate_key="task:T-1",
        kind="deliver",
        payload={
            "task_id": "T-1",
            "commit_sha": "a" * 40,
            "changed_files": [f"src/f{i}.py" for i in range(40)],
            "skip_ci_attestation": {"reason": "x" * 2000},
        },
        authority={"submitted_by": "tester"},
    )
    claimed = app.ops.claim_next(worker_id="w-1", project_id="demo")
    assert claimed is not None and claimed.claim_token
    app.ops.finish(
        "demo",
        "land:task:T-1:aaaa",
        claimed.claim_token,
        outcome="succeeded",
        result={
            "task_id": "T-1",
            "commit_sha": "a" * 40,
            "task_completion": {"state": "done"},
            "skip_ci_attestation": {"reason": "x" * 2000},
            "decision": {
                "verification": {
                    "run_id": "vr-1234",
                    "steps": [{"name": "unit", "exit_code": 0, "tail_excerpt": "t" * 3000}],
                }
            },
        },
    )

    assert main(["--db", str(db_path), "operations", "list", "--project", "demo"]) == 0
    compact = json.loads(capsys.readouterr().out)
    row = compact["operations"][0]
    assert row["operation_id"] == "land:task:T-1:aaaa"
    assert row["state"] == "succeeded"
    assert row["task_id"] == "T-1"
    assert row["task_completion_state"] == "done"
    assert row["verification_run_id"] == "vr-1234"
    assert "payload" not in row and "result" not in row and "authority" not in row

    assert main(["--db", str(db_path), "operations", "list", "--project", "demo", "--text"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "STATE\tKIND\tOPERATION\tTASK\tATTEMPTS\tWORKER\tUPDATED"
    assert "land:task:T-1:aaaa\tT-1\t1\t" in lines[1]

    assert main(["--db", str(db_path), "operations", "list", "--project", "demo", "--raw"]) == 0
    raw = json.loads(capsys.readouterr().out)
    assert "payload" in raw["operations"][0] and "result" in raw["operations"][0]

    # End-to-end `status --operation` compacts duplicate skip_ci_attestation, long changed_files, and passing tail_excerpt.
    assert main(["--db", str(db_path), "status", "--project", "demo", "--operation", "land:task:T-1:aaaa"]) == 0
    op_compact = json.loads(capsys.readouterr().out)
    assert op_compact["task_completion"] == {"state": "done"}
    assert "skip_ci_attestation" not in op_compact["operation"]["payload"]
    assert op_compact["operation"]["result"]["skip_ci_attestation"] == {"reason": "x" * 2000}
    assert len(op_compact["operation"]["payload"]["changed_files"]) == 20
    assert op_compact["operation"]["payload"]["changed_files_total"] == 40
    assert "tail_excerpt" not in op_compact["operation"]["result"]["decision"]["verification"]["steps"][0]

    assert main(["--db", str(db_path), "status", "--project", "demo", "--operation", "land:task:T-1:aaaa", "--raw"]) == 0
    op_raw = json.loads(capsys.readouterr().out)
    assert "skip_ci_attestation" in op_raw["operation"]["payload"]
    assert len(op_raw["operation"]["payload"]["changed_files"]) == 40
    assert op_raw["operation"]["result"]["decision"]["verification"]["steps"][0]["tail_excerpt"] == "t" * 3000


def test_operation_receipt_trims_bulk_tracebacks_while_preserving_diagnostics() -> None:
    args = SimpleNamespace(db=None, config=None, core_url=None, token_env=None)
    receipt = {
        "task_completion": {"state": "claimed"},
        "conflict_context": {"resolution_guidance": "Reconcile both contracts"},
        "recovery": {"kind": "resolve_integration_conflict", "task_id": "T-9"},
        "next_action": "dcp task context --project demo --id T-9",
        "operation": {
            "operation_id": "land:task:T-9:beef",
            "state": "failed",
            "error": "verification failed",
            "payload": {
                "task_id": "T-9",
                "commit_sha": "b" * 40,
                "changed_files": [f"src/mod_{i}.py" for i in range(30)],
                "skip_ci_attestation": {"reason": "verified"},
            },
            "result": {
                "skip_ci_attestation": {"reason": "verified"},
                "decision": {
                    "verification": {
                        "run_id": "vr-999",
                        "steps": [
                            {
                                "name": "unit",
                                "exit_code": 1,
                                "argv": ["pytest", *[f"tests/test_{i}.py" for i in range(25)]],
                                "tail_excerpt": "huge pytest tail " * 100,
                                "test_summary": {
                                    "passed": 10,
                                    "failed": 2,
                                    "failed_nodeids": ["tests/test_a.py::test_1", "tests/test_b.py::test_2"],
                                    "failures": [{"nodeid": "tests/test_a.py::test_1", "traceback": "tb " * 1000}],
                                },
                            },
                            {
                                "name": "lint",
                                "exit_code": 1,
                                "argv": ["ruff", "check"],
                                "tail_excerpt": "E501 line too long\n" + ("x" * 1000) + "FINAL_ERROR_MARKER",
                            },
                            {
                                "name": "passing",
                                "exit_code": 0,
                                "argv": ["pytest", "-q"],
                                "tail_excerpt": "all ok " * 100,
                            },
                        ],
                    }
                },
            },
        },
    }

    compact = format_operation_receipt(args, "demo", receipt, raw=False)
    # Top-level projections stay intact.
    assert compact["conflict_context"] == receipt["conflict_context"]
    assert compact["recovery"] == receipt["recovery"]
    assert compact["next_action"] == receipt["next_action"]
    # Duplicate skip_ci_attestation dropped from payload, kept in result.
    op = compact["operation"]
    assert "skip_ci_attestation" not in op["payload"]
    assert op["result"]["skip_ci_attestation"] == {"reason": "verified"}
    assert len(op["payload"]["changed_files"]) == 20 and op["payload"]["changed_files_total"] == 30

    ver = op["result"]["decision"]["verification"]
    assert "dcp failures list --project demo --run-id vr-999" in ver["failures_command"]
    unit, lint, passing = ver["steps"]
    assert "argv" not in unit and unit["argv_count"] == 26
    assert unit["test_summary"]["failed_nodeids"] == ["tests/test_a.py::test_1", "tests/test_b.py::test_2"]
    assert "failures" not in unit["test_summary"] and unit["test_summary"]["failures_count"] == 1
    assert "tail_excerpt" not in unit
    # Non-pytest failing step keeps its tail error snippet (truncated from the end).
    assert lint["argv"] == ["ruff", "check"]
    assert "FINAL_ERROR_MARKER" in lint["tail_excerpt"] and lint["tail_excerpt_truncated"] is True
    # Passing step drops noisy tail_excerpt.
    assert "tail_excerpt" not in passing

    # --raw returns exact unmodified receipt.
    assert format_operation_receipt(args, "demo", receipt, raw=True) is receipt
    assert format_task_list({"tasks": []}, raw=False) == {"tasks": []}
    assert format_operations_list({"operations": []}, raw=False) == {"operations": []}
    assert format_project_status({"status": "ok"}, raw=False) == {"status": "ok"}
    assert format_task_show({"task": {"task_id": "T-1"}}, raw=True) == {"task": {"task_id": "T-1"}}
