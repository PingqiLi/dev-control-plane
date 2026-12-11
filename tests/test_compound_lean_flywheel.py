"""Tests for lean Compound flywheel policy: guard_test opt-out, cross-task recurrence gate,
backlog/quota distillation backpressure, strict dynamic schema, and A/B ROI verdict."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from dcp.cli import compound as cli_compound
from dcp.cli.main import build_parser
from dcp.core.db import StateDB
from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectRegistry, ProjectSpec, resolve_compound_config, validate_compound_config
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.pipeline import compound as c
from dcp.pipeline.compound.cadence import _roi_evaluation

NOW = 1738368000
DAY = 86400


def _spec(**compound_overrides) -> ProjectSpec:
    return ProjectSpec.from_dict({
        "project": {"id": "demo"},
        "compound": {"enabled": True, "collect": True, "distill": True, **compound_overrides},
    })


def _proposal(kind: str = "solution_card", *, title: str = "Cross-module guard", evidence=("T-1", "T-2")) -> dict:
    return {
        "kind": kind,
        "title": title,
        "plain_summary": "Prevent recurring failure across independent tasks.",
        "target_paths": ["src/pkg/core.py"],
        "mechanism": "Shared boundary assumption breaks on retry",
        "check": "Verify both callers enforce the invariant",
        "evidence_tasks": list(evidence),
        "rationale": "Observed across independent tasks",
    }


def _assert_openai_strict_schema(node: dict) -> None:
    assert "pattern" not in node and "maxItems" not in node
    if node["type"] == "object":
        assert node["required"] == list(node["properties"])
        assert node["additionalProperties"] is False
        for child in node["properties"].values():
            _assert_openai_strict_schema(child)
    elif node["type"] == "array":
        _assert_openai_strict_schema(node["items"])
    elif isinstance(node["type"], list):
        assert node["type"] == ["string", "null"]


def test_lean_compound_config_defaults_and_validation() -> None:
    defaults = resolve_compound_config(None)
    assert defaults["allow_guard_test_proposals"] is True
    assert defaults["min_evidence_tasks_for_proposal"] == 1
    assert defaults["pause_distill_on_backlog"] is False

    valid = validate_compound_config({
        "allow_guard_test_proposals": False,
        "min_evidence_tasks_for_proposal": 2,
        "pause_distill_on_backlog": True,
    })
    assert valid == {
        "allow_guard_test_proposals": False,
        "min_evidence_tasks_for_proposal": 2,
        "pause_distill_on_backlog": True,
    }

    for bad in (
        {"allow_guard_test_proposals": "false"},
        {"allow_guard_test_proposals": 0},
        {"pause_distill_on_backlog": 1},
        {"min_evidence_tasks_for_proposal": 0},
        {"min_evidence_tasks_for_proposal": 11},
        {"min_evidence_tasks_for_proposal": True},
        {"min_evidence_tasks_for_proposal": "2"},
    ):
        with pytest.raises(ValidationError):
            validate_compound_config(bad)


def test_dynamic_distill_schema_excludes_guard_test_and_stays_openai_strict() -> None:
    default_schema = c.build_compound_distill_schema({})
    assert default_schema == c.COMPOUND_DISTILL_SCHEMA
    assert "guard_test" in default_schema["properties"]["proposals"]["items"]["properties"]["kind"]["enum"]

    lean_schema = c.build_compound_distill_schema({"compound": {"allow_guard_test_proposals": False}})
    _assert_openai_strict_schema(lean_schema)
    kinds = lean_schema["properties"]["proposals"]["items"]["properties"]["kind"]["enum"]
    assert kinds == ["solution_card", "rubric_update", "process_fix"]
    assert "guard_test" not in kinds


def test_backpressure_pauses_distill_on_full_quota_or_backlog(tmp_path: Path) -> None:
    cfg = _spec(
        auto_create_governance_tasks=True,
        max_open_governance_tasks=2,
        slow_pending_proposals_threshold=4,
        pause_distill_on_backlog=True,
    ).config
    state = {
        "pending_evidence": {
            "T-1": {"task_ids": ["T-1"], "signals": ["review_rejected"], "first_seen_at": NOW - 3600, "last_seen_at": NOW - 60, "has_rejection": True},
            "T-2": {"task_ids": ["T-2"], "signals": ["review_rejected"], "first_seen_at": NOW - 3600, "last_seen_at": NOW - 60, "has_rejection": True},
        },
        "done_task_ids_since_fast": ["T-1", "T-2", "T-3", "T-4"],
        "done_task_ids_since_slow": [f"T-{i}" for i in range(60)],
        "pending_proposals": [{"status": "pending"}] * 5,
        "card_health": {"active": 3, "expired": 0, "invalid": 0, "broken_anchor_count": 0},
    }

    # Both governance quota full AND pending proposal backlog pause distillation completely
    blocked = c.evaluate_compound_triggers(state, cfg, now=NOW, open_governance_tasks=2)
    assert blocked["due"] is False
    assert blocked["recommended_mode"] is None
    assert blocked["paused_for_backlog"] is True
    assert blocked["backlog_blocked_reasons"] == ["governance_quota_full", "proposal_backlog_full"]
    assert "pending_proposals_backlog" not in blocked["slow"]["hygiene_reasons"]

    # Clearing proposals while quota is still full still pauses
    only_quota = c.evaluate_compound_triggers({**state, "pending_proposals": []}, cfg, now=NOW, open_governance_tasks=2)
    assert only_quota["due"] is False
    assert only_quota["backlog_blocked_reasons"] == ["governance_quota_full"]

    # Clearing both quota and backlog resumes distillation immediately
    resumed = c.evaluate_compound_triggers({**state, "pending_proposals": []}, cfg, now=NOW, open_governance_tasks=0)
    assert resumed["due"] is True
    assert resumed["paused_for_backlog"] is False
    assert resumed["backlog_blocked_reasons"] == []

    # End-to-end DB check: build_compound_status_view passes real open_governance_tasks count
    db = StateDB(tmp_path / "state.sqlite3")
    spec = _spec(
        auto_create_governance_tasks=True,
        max_open_governance_tasks=1,
        pause_distill_on_backlog=True,
        fast_coalesce_seconds=0,
    )
    ProjectRegistry(db).register(spec)
    board = TaskBoard(db)
    board.add_task("demo", TaskSpec("GOV-1", "Open gov"), now=NOW - 100)
    board.update_task_context("demo", "GOV-1", {"compound_governance": True}, now=NOW - 100)
    for tid in ("CORE-2", "CORE-3"):
        board.add_task("demo", TaskSpec(tid, f"Work {tid}"), now=NOW - 50)
        board.update_task_context("demo", tid, {"review_reject_count": 1}, now=NOW - 50)
    collected = c.collect_compound_signals(db, spec, now=NOW)
    assert collected["triggers"]["due"] is False
    assert collected["triggers"]["paused_for_backlog"] is True
    assert "governance_quota_full" in collected["triggers"]["backlog_blocked_reasons"]

    status = c.build_compound_status_view(db, spec, now=NOW)
    assert status["open_governance_tasks"] == 1
    assert status["triggers"]["due"] is False
    assert status["triggers"]["paused_for_backlog"] is True
    db.close()


def test_server_suppresses_disallowed_guard_test_and_single_task_proposals(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    spec = _spec(
        auto_create_governance_tasks=True,
        max_open_governance_tasks=2,
        allow_guard_test_proposals=False,
        min_evidence_tasks_for_proposal=2,
        pause_distill_on_backlog=True,
        governance_labels=["chore"],
        governance_docs_labels=["docs"],
    )
    ProjectRegistry(db).register(spec)
    board = TaskBoard(db)
    for tid in ("T-1", "T-2"):
        board.add_task("demo", TaskSpec(tid, f"Task {tid}", owned_paths=("src/pkg/core.py",)), now=NOW - DAY)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")

    dossier = c.build_compound_distill_dossier(db, spec, mode="slow", now=NOW)
    assert dossier["policy"] == {
        "allow_guard_test_proposals": False,
        "min_evidence_tasks_for_proposal": 2,
        "pause_distill_on_backlog": True,
    }
    raw_report = {
        "mode": "slow",
        "summary": "Review findings",
        "proposals": [
            _proposal("guard_test", title="Ad-hoc test", evidence=("T-1", "T-2")),
            _proposal("solution_card", title="One-off slip", evidence=("T-1",)),
            _proposal("solution_card", title="Cross-task invariant", evidence=("T-1", "T-2")),
        ],
        "retire_candidates": [],
        "merge_candidates": [],
        "renew_candidates": [],
        "dossier_sha256": dossier["dossier_sha256"],
    }
    receipt = c.record_compound_distill_run(db, spec, raw_report, dossier_sha256=dossier["dossier_sha256"], now=NOW)
    assert receipt["proposals_count"] == 1
    assert receipt["suppressed_proposals_count"] == 2
    assert [s["reason"] for s in receipt["suppressed_proposals"]] == [
        "guard_test_disabled",
        "insufficient_evidence_tasks",
    ]
    assert receipt["auto_created_task"] is not None
    assert receipt["auto_created_task"]["kind"] == "curate"

    _, saved = c.load_compound_state(db, "demo")
    assert [p["title"] for p in saved["pending_proposals"]] == ["Cross-task invariant"]
    db.close()


def test_drain_skips_legacy_guard_test_when_disabled(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.sqlite3")
    legacy_spec = _spec(auto_create_governance_tasks=False, allow_guard_test_proposals=True)
    ProjectRegistry(db).register(legacy_spec)
    board = TaskBoard(db)
    board.add_task("demo", TaskSpec("T-1", "Task 1", owned_paths=("src/pkg/core.py",)), now=NOW - DAY)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")
    dossier = c.build_compound_distill_dossier(db, legacy_spec, mode="slow", now=NOW)
    c.record_compound_distill_run(
        db,
        legacy_spec,
        {
            "mode": "slow", "summary": "Legacy run",
            "proposals": [_proposal("guard_test", title="Legacy guard test", evidence=("T-1",))],
            "retire_candidates": [], "merge_candidates": [], "renew_candidates": [],
            "dossier_sha256": dossier["dossier_sha256"],
        },
        dossier_sha256=dossier["dossier_sha256"],
        now=NOW,
    )

    lean_spec = _spec(
        auto_create_governance_tasks=True,
        max_open_governance_tasks=2,
        allow_guard_test_proposals=False,
    )
    assert c.drain_pending_compound_governance(db, lean_spec, now=NOW + 10) is None
    assert [t for t in board.list_tasks("demo") if t.context.get("compound_governance")] == []
    db.close()


def test_cli_distill_uses_lean_schema_and_prompt(tmp_path: Path, monkeypatch) -> None:
    captured: dict = {}

    class FakeClient:
        def __init__(self, responses):
            self._responses = list(responses)

        def request(self, method, path, payload=None):
            m, p, resp = self._responses.pop(0)
            assert (method, path) == (m, p)
            return resp

    lean_config = {
        "harnesses": {"codex": {"model": "gpt-5"}},
        "compound": {
            "enabled": True,
            "distill": True,
            "reviewer_profile": "codex",
            "allow_guard_test_proposals": False,
            "min_evidence_tasks_for_proposal": 2,
            "pause_distill_on_backlog": True,
        },
    }
    sha = "a" * 64
    dossier = {
        "project_id": "demo", "mode": "slow", "summary_language": "zh-CN",
        "policy": {
            "allow_guard_test_proposals": False,
            "min_evidence_tasks_for_proposal": 2,
            "pause_distill_on_backlog": True,
        },
        "cases": [{"root_task_id": "T-1", "task_ids": ["T-1", "T-2"], "summary": "x"}],
        "dossier_sha256": sha,
    }
    wire = {
        "mode": "slow", "summary": "无需新建提案", "proposals": [],
        "retire_candidates": [], "merge_candidates": [], "renew_candidates": [],
        "no_action_reason": "No cross-task recurring invariant.", "dossier_sha256": sha,
    }

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "payload": wire}

    fake_host = Mock(name="codex")
    fake_host.name = "codex"
    fake_host.headless_run = Mock(run=fake_run, model="gpt-5", timeout_sec=120, binary="codex")
    fake_registry = Mock()
    fake_registry.local_reviewers = {}
    fake_registry.has.return_value = True
    fake_registry.resolve.return_value = fake_host
    client = FakeClient([
        ("GET", "/v1/projects/demo/compound/status", {"enabled": True, "effective": {"collect": False, "distill": True}, "triggers": {"due": True}}),
        ("GET", "/v1/projects/demo/compound/dossier?mode=auto&dry_run=true", dossier),
        ("GET", "/v1/projects/demo", {"project": {"config": lean_config}}),
    ])
    parser = build_parser()
    args = parser.parse_args(["compound", "distill", "--project", "demo", "--dry-run"])
    emitted = []
    assert cli_compound.run_compound_command(
        project_id="demo", args=args, client=client, emit=emitted.append, registry=fake_registry,
    ) == 0
    assert "guard_test" not in captured["json_schema"]["properties"]["proposals"]["items"]["properties"]["kind"]["enum"]
    assert "allow_guard_test_proposals=false" in captured["prompt"]
    assert "at least 2 distinct task IDs" in captured["prompt"]


def test_roi_evaluation_verdicts() -> None:
    insuff = _roi_evaluation({
        "injected_done_30d": 12, "injected_first_pass_rate": 0.25,
        "holdout_done_30d": 5, "holdout_first_pass_rate": 0.4,
    })
    assert insuff["sample_ready"] is False
    assert insuff["verdict"] == "insufficient_samples"
    assert insuff["delta_first_pass_rate"] == -0.15

    pos = _roi_evaluation({
        "injected_done_30d": 18, "injected_first_pass_rate": 0.72,
        "holdout_done_30d": 15, "holdout_first_pass_rate": 0.60,
    })
    assert pos["sample_ready"] is True
    assert pos["verdict"] == "positive"
    assert pos["delta_first_pass_rate"] == 0.12

    neg = _roi_evaluation({
        "injected_done_30d": 20, "injected_first_pass_rate": 0.50,
        "holdout_done_30d": 16, "holdout_first_pass_rate": 0.52,
    })
    assert neg["sample_ready"] is True
    assert neg["verdict"] == "neutral_or_negative"
    assert neg["delta_first_pass_rate"] == -0.02
