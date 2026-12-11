"""Tests for lossless full-contract task context and optional exploratory acceptance criteria."""

from __future__ import annotations

import json
import re

from dcp.cli.main import main
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.schema import sha256_json
from dcp.core.tasks import (
    MAX_TASK_TEXT_CHARS,
    TASK_CONTEXT_TEXT_LIMIT,
    TaskSpec,
    acceptance_contract_sha256,
    current_acceptance_pass,
    review_snapshot_fingerprint,
)
from dcp.executors.acceptance_reviewer import build_batch_acceptance_prompt
from dcp.server.app import ControlPlaneApp
from dcp.server.ui.details import render_task_details_html
from dcp.server.worker import CANDIDATE_FIELDS, _pre_land_fingerprint

PID = "demo"
BASE = "/v1/projects/demo/tasks"
SHA = "a" * 40


def _make_app(tmp_path, config=None) -> ControlPlaneApp:
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(
        ProjectSpec(PID, "local", "localhost", PID, "org/demo", "main", "generic.v1", config or {})
    )
    return app


def test_build_task_context_returns_complete_long_contract_in_both_views(tmp_path):
    assert TASK_CONTEXT_TEXT_LIMIT == MAX_TASK_TEXT_CHARS == 65536
    app = _make_app(tmp_path)
    long_desc = (
        "## 契约头部\n"
        + ("A" * 2000)
        + "\n## 中段红线约束（超过旧 8192 阈值）\n"
        + ("中" * 7000)
        + "\n## 尾部关键验收说明\n"
        + ("Z" * 5900)
        + "\nTAIL_SENTINEL_15K"
    )
    assert len(long_desc) > 14000

    app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-long",
            title="Long contract task",
            owned_paths=("src/core.py",),
            acceptance=("Hard AC 1",),
            description=long_desc,
        ),
    )

    author_ctx = app.tasks.build_task_context(PID, "T-long", author_view=True)
    assert author_ctx["description"] == long_desc
    assert "TAIL_SENTINEL_15K" in author_ctx["description"]
    assert author_ctx["description_status"] == "complete"
    assert author_ctx["description_truncated"] is False
    assert "full_contract_hint" not in author_ctx
    assert {"issue_body", "review_feedback", "rework_guidance", "notes"}.isdisjoint(author_ctx)

    full_ctx = app.tasks.build_task_context(PID, "T-long", author_view=False)
    assert full_ctx["description"] == long_desc
    assert "TAIL_SENTINEL_15K" in full_ctx["description"]
    assert full_ctx["description_status"] == "complete"
    assert full_ctx["description_truncated"] is False
    assert "full_contract_hint" not in full_ctx

    # Missing CAS snapshot should surface full_contract_hint in both views.
    with app.db.write() as conn:
        conn.execute("DELETE FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ?", (f"{PID}:T-long:description",))
    author_missing = app.tasks.build_task_context(PID, "T-long", author_view=True)
    full_missing = app.tasks.build_task_context(PID, "T-long", author_view=False)
    assert author_missing["description_status"] == "missing_cas"
    assert author_missing["full_contract_hint"] == f"dcp task show --project {PID} --id T-long"
    assert full_missing["description_status"] == "missing_cas"
    assert full_missing["full_contract_hint"] == f"dcp task show --project {PID} --id T-long"


def test_exploratory_ac_cli_api_context_and_spec_rev_lifecycle(tmp_path, capsys):
    app = _make_app(tmp_path)

    # Spoofing exploratory_acceptance via public context dict is rejected.
    bad = app.dispatch(
        "POST",
        BASE,
        raw_body=json.dumps({"title": "spoof", "context": {"exploratory_acceptance": ["x"]}}).encode(),
    )
    assert bad.status == 400

    # Ordinary task has empty exploratory_criteria and omits policy noise.
    app.tasks.add_task(PID, TaskSpec(task_id="T-plain", title="Plain task", acceptance=("Must pass",)))
    plain_ctx = app.tasks.build_task_context(PID, "T-plain", author_view=True)
    assert plain_ctx["exploratory_criteria"] == []
    assert "exploratory_criteria_policy" not in plain_ctx

    # CLI task add with repeatable --exploratory-ac preserves commas inside each item.
    rc = main([
        "--db", str(app.db.path),
        "task", "add", "--project", PID,
        "--id", "T-exp",
        "--title", "Main loop with exploratory checks",
        "--paths", "src/loop.py",
        "--ac", "Main benchmark improves",
        "--exploratory-ac", "Observe candidate drift, record negative finding if absent",
        "--exploratory-ac", "Evaluate whether a dedicated guardrail is warranted",
    ])
    assert rc == 0
    created = json.loads(capsys.readouterr().out)["task"]
    assert created["exploratory_acceptance"] == [
        "Observe candidate drift, record negative finding if absent",
        "Evaluate whether a dedicated guardrail is warranted",
    ]

    for author_view in (True, False):
        ctx = app.tasks.build_task_context(PID, "T-exp", author_view=author_view)
        assert ctx["acceptance_criteria"] == ["Main benchmark improves"]
        assert ctx["exploratory_criteria"] == created["exploratory_acceptance"]
        assert "non-blocking" in ctx["exploratory_criteria_policy"].lower()

    # Claim task and verify updating exploratory_acceptance bumps spec_rev and flags spec_changed.
    app.tasks.claim_task(PID, "T-exp", owner_thread="agent-1", harness="codex")
    before = app.tasks.build_task_context(PID, "T-exp", author_view=True)
    assert before["spec_rev"] == 1 and before["spec_changed"] is False

    rc = main([
        "--db", str(app.db.path),
        "task", "update", "--project", PID, "--id", "T-exp",
        "--exploratory-ac", "Check outlier sensitivity, document conclusion",
        "--reason", "refine discovery note",
    ])
    assert rc == 0
    upd = json.loads(capsys.readouterr().out)
    assert upd["diff"]["exploratory_acceptance"]["after"] == ["Check outlier sensitivity, document conclusion"]

    after = app.tasks.build_task_context(PID, "T-exp", author_view=True)
    assert after["spec_rev"] == 2
    assert after["spec_changed"] is True
    assert after["last_spec_change"]["fields"] == ["exploratory_acceptance"]

    # Combining --exploratory-ac and --clear-exploratory-ac fails cleanly.
    rc_bad = main([
        "--db", str(app.db.path),
        "task", "update", "--project", PID, "--id", "T-exp",
        "--exploratory-ac", "x",
        "--clear-exploratory-ac",
    ])
    assert rc_bad != 0
    capsys.readouterr()

    # Clearing exploratory criteria removes context key and policy, bumping spec_rev again.
    rc_clear = main([
        "--db", str(app.db.path),
        "task", "update", "--project", PID, "--id", "T-exp",
        "--clear-exploratory-ac",
    ])
    assert rc_clear == 0
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["task"]["exploratory_acceptance"] == []
    assert "exploratory_acceptance" not in cleared["task"]["context"]
    cleared_ctx = app.tasks.build_task_context(PID, "T-exp", author_view=True)
    assert cleared_ctx["spec_rev"] == 3
    assert cleared_ctx["exploratory_criteria"] == []
    assert "exploratory_criteria_policy" not in cleared_ctx

    # Guide documents --exploratory-ac.
    assert main(["--db", str(app.db.path), "guide", "--project", PID]) == 0
    guide_md = capsys.readouterr().out
    assert "--exploratory-ac" in guide_md


def test_acceptance_digest_reviewer_prompt_and_pre_land_fingerprint(tmp_path):
    # Backward compatibility: empty exploratory_acceptance yields exact legacy sha256_json(list(ac)).
    assert acceptance_contract_sha256(["AC-1", "AC-2"]) == sha256_json(["AC-1", "AC-2"])
    assert acceptance_contract_sha256(["AC-1", "AC-2"], ()) == sha256_json(["AC-1", "AC-2"])
    exp_digest = acceptance_contract_sha256(["AC-1", "AC-2"], ["Check drift"])
    assert exp_digest != sha256_json(["AC-1", "AC-2"])

    app = _make_app(tmp_path)
    spec = app.projects.get(PID).spec
    task = app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-rev",
            title="Review target",
            owned_paths=("src/a.py",),
            acceptance=("Hard check",),
            exploratory_acceptance=("Optional guardrail observation",),
        ),
    )

    # current_acceptance_pass checks exploratory_acceptance via acceptance_contract_sha256.
    fp = review_snapshot_fingerprint({
        "commit_sha": SHA,
        "description_cas_sha256": None,
        "issue_body_cas_sha256": None,
        "acceptance_sha256": acceptance_contract_sha256(task.acceptance, task.exploratory_acceptance),
        "node_ids": [],
    })
    app.tasks.mark_awaiting_acceptance(PID, "T-rev", summary={"commit_sha": SHA})
    app.tasks.update_task_context(
        PID,
        "T-rev",
        {"last_acceptance_review": {"verdict": "pass", "review_fingerprint": fp, "node_ids": []}},
    )
    assert current_acceptance_pass(app.tasks.get(PID, "T-rev"), []) is True

    # Editing exploratory_acceptance invalidates the prior review pass.
    app.tasks.update_task(PID, "T-rev", exploratory_acceptance=("Changed observation",))
    assert current_acceptance_pass(app.tasks.get(PID, "T-rev"), []) is False

    # Pre-land fingerprint changes when exploratory_acceptance changes.
    from types import SimpleNamespace

    op = SimpleNamespace(
        payload={key: f"val-{key}" for key in CANDIDATE_FIELDS},
        authority={},
    )
    fp1 = _pre_land_fingerprint(spec, app.tasks.get(PID, "T-rev"), op)  # type: ignore[arg-type]
    app.tasks.update_task(PID, "T-rev", exploratory_acceptance=("Second observation",))
    fp2 = _pre_land_fingerprint(spec, app.tasks.get(PID, "T-rev"), op)  # type: ignore[arg-type]
    assert fp1 != fp2

    # Reviewer prompt renders exploratory block + non-blocking rule only when present.
    pkt_with = app.tasks.get(PID, "T-rev").to_dict()
    prompt_with = build_batch_acceptance_prompt(PID, [pkt_with])
    assert "Exploratory / Discovery criteria (conclusion-required, NON-BLOCKING on negative finding):" in prompt_with
    assert "Second observation" in prompt_with
    assert "Exploratory Review Rule" in prompt_with
    assert "NEVER `reject`" in prompt_with

    pkt_plain = {**pkt_with, "exploratory_acceptance": [], "context": {}}
    prompt_plain = build_batch_acceptance_prompt(PID, [pkt_plain])
    assert "Exploratory / Discovery criteria" not in prompt_plain
    assert "Exploratory Review Rule" not in prompt_plain


def test_consolidation_merges_exploratory_acceptance(tmp_path):
    app = _make_app(tmp_path)
    app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-c1",
            title="Child 1",
            owned_paths=("src/mod/a.py",),
            acceptance=("Hard 1",),
            exploratory_acceptance=("Observe X", "Observe Y"),
            labels=("review:followup",),
        ),
    )
    app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-c2",
            title="Child 2",
            owned_paths=("src/mod/b.py",),
            acceptance=("Hard 2",),
            exploratory_acceptance=("Observe Y", "Observe Z"),
            labels=("review:followup",),
        ),
    )
    res = app.tasks.consolidate_tasks(PID, task_ids=["T-c1", "T-c2"])
    assert len(res["created_tasks"]) == 1
    assert res["created_tasks"][0]["exploratory_acceptance"] == ["Observe X", "Observe Y", "Observe Z"]


def test_web_ui_exploratory_ac_rendering_and_strict_csp(tmp_path):
    app = _make_app(tmp_path)
    plain = app.tasks.add_task(
        PID,
        TaskSpec(task_id="T-ui-plain", title="Plain UI task", acceptance=("Hard AC",)),
    )
    html_plain = render_task_details_html(plain.to_dict(), active_pid=PID, task_state_map={})
    assert "探索性关注项" not in html_plain

    exp = app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-ui-exp",
            title="Exploratory UI task",
            acceptance=("Hard AC",),
            exploratory_acceptance=(
                "[x] Verify `alpha` drift",
                "Check <script>alert(1)</script> escaping",
            ),
        ),
    )
    html_exp = render_task_details_html(exp.to_dict(), active_pid=PID, task_state_map={})
    assert "探索性关注项（非阻断 · 须给结论 · 2 条）" in html_exp
    assert "<code>alpha</code>" in html_exp
    assert "<script>" not in html_exp
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_exp
    assert not re.search(r"\sstyle\s*=", html_exp, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html_exp, re.IGNORECASE)

    # Full UI page includes exploratory_acceptance textarea in both new & edit task modals.
    resp = app.dispatch("GET", f"/ui/projects/{PID}")
    assert resp.status == 200 and resp.raw_bytes is not None
    page_html = resp.raw_bytes.decode("utf-8")
    assert 'name="exploratory_acceptance"' in page_html
    assert 'id="edit-task-exploratory-acceptance"' in page_html


def test_single_source_description_suppresses_stale_issue_body_everywhere(tmp_path, capsys):
    from dcp.server.worker import _candidate_task_packet

    app = _make_app(tmp_path)
    app.tasks.add_task(
        PID,
        TaskSpec(
            task_id="T-single",
            title="Authoritative local spec",
            owned_paths=("src/core.py",),
            acceptance=("Hard AC 1",),
            description="AUTHORITATIVE_LOCAL_SPEC_BODY",
        ),
    )
    app.tasks.clear_github_drift_fields(
        PID,
        "T-single",
        synced_fields=(),
        max_revision=0,
        issue_body="STALE_GITHUB_ISSUE_BODY_NOISE",
    )

    # 1. CLI `dcp task context` defaults to clean single-source view (no issue_body/notes noise); `--full` opts into raw debug fields.
    assert main(["--db", str(app.db.path), "task", "context", "--project", PID, "--id", "T-single"]) == 0
    cli_default = json.loads(capsys.readouterr().out)["context"]
    assert cli_default["description"] == "AUTHORITATIVE_LOCAL_SPEC_BODY"
    assert cli_default["description_status"] == "complete"
    assert "issue_body" not in cli_default
    assert "notes" not in cli_default
    assert "full_contract_hint" not in cli_default
    assert "STALE_GITHUB_ISSUE_BODY_NOISE" not in json.dumps(cli_default)

    assert main(["--db", str(app.db.path), "task", "context", "--project", PID, "--id", "T-single", "--full"]) == 0
    cli_full = json.loads(capsys.readouterr().out)["context"]
    assert cli_full["issue_body"] == "STALE_GITHUB_ISSUE_BODY_NOISE"
    assert "notes" in cli_full

    # 2. AI Acceptance Reviewer prompt uses ONLY healthy `description`, never stale `issue_body` or missing issue_body warning.
    pkt_both = {
        **app.tasks.get(PID, "T-single").to_dict(),
        "description": "AUTHORITATIVE_LOCAL_SPEC_BODY",
        "description_status": "complete",
        "issue_body": "STALE_GITHUB_ISSUE_BODY_NOISE",
        "issue_body_status": "missing_cas",
    }
    prompt_both = build_batch_acceptance_prompt(PID, [pkt_both])
    assert "AUTHORITATIVE_LOCAL_SPEC_BODY" in prompt_both
    assert "STALE_GITHUB_ISSUE_BODY_NOISE" not in prompt_both
    assert "Cached GitHub Issue specification" not in prompt_both

    # Legacy fallback when description is absent still renders issue_body.
    pkt_legacy = {
        **app.tasks.get(PID, "T-single").to_dict(),
        "description": "",
        "description_status": "empty",
        "issue_body": "LEGACY_ISSUE_ONLY_BODY",
        "issue_body_status": "complete",
    }
    prompt_legacy = build_batch_acceptance_prompt(PID, [pkt_legacy])
    assert "LEGACY_ISSUE_ONLY_BODY" in prompt_legacy

    # 3. Web UI detail drawer hides GitHub Issue snapshot & missing warnings whenever authoritative description is rendered.
    td = app.tasks.get(PID, "T-single").to_dict()
    html_with_desc = render_task_details_html(
        td,
        active_pid=PID,
        task_state_map={},
        description_info={"status": "complete", "text": "AUTHORITATIVE_LOCAL_SPEC_BODY", "cas_sha256": "aaa"},
        issue_body_info={"status": "complete", "text": "STALE_GITHUB_ISSUE_BODY_NOISE", "cas_sha256": "bbb"},
    )
    assert "AUTHORITATIVE_LOCAL_SPEC_BODY" in html_with_desc
    assert "STALE_GITHUB_ISSUE_BODY_NOISE" not in html_with_desc
    assert "GitHub Issue 离线快照" not in html_with_desc

    html_missing_issue_with_desc = render_task_details_html(
        td,
        active_pid=PID,
        task_state_map={},
        description_info={"status": "complete", "text": "AUTHORITATIVE_LOCAL_SPEC_BODY", "cas_sha256": "aaa"},
        issue_body_info={"status": "missing_cas", "text": None, "cas_sha256": "bbb"},
    )
    assert "Issue 离线快照缺失" not in html_missing_issue_with_desc

    # 4. Pre-land candidate packet hydration tolerates a missing legacy issue_body CAS blob when description is complete.
    with app.db.write() as conn:
        conn.execute(
            "DELETE FROM cas_pins WHERE owner_type = 'task_text' AND owner_id = ?",
            (f"{PID}:T-single:issue_body",),
        )
    hydrated = _candidate_task_packet(app, app.tasks.get(PID, "T-single"))
    assert hydrated is not None
    assert hydrated["description"] == "AUTHORITATIVE_LOCAL_SPEC_BODY"
    assert hydrated["description_status"] == "complete"
    assert hydrated["issue_body"] == ""

