"""Tests for PIPE-25: smart rework_arbitration options, atomic split-followup/lock-checklist actions, and UI/CSP."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from dcp.core.auth import Authenticator
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.executors.acceptance_reviewer import extract_task_rereview_meta
from dcp.pipeline.goal_catalog import load_project_goal_catalog
from dcp.server.app import ControlPlaneApp

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS_PATH = REPO_ROOT / "src" / "dcp" / "server" / "ui" / "assets" / "app.js"


def _make_app(
    tmp_path: Path,
    *,
    repo_path: Path | None = None,
    config: dict | None = None,
    auth: Authenticator | None = None,
) -> ControlPlaneApp:
    db = StateDB(tmp_path / "pipe25.sqlite3")
    app = ControlPlaneApp(db, auth=auth)
    cfg = {
        "task_display_prefixes": [
            {"label": "domain:pipeline", "prefix": "PIPE", "description": "Pipeline tasks"},
            {"label": "domain:core", "prefix": "CORE", "description": "Core tasks"},
        ],
        **(config or {}),
    }
    if repo_path is not None:
        cfg["verify"] = {"commands": [{"cmd": ["git", "show", "--check", "HEAD"]}], **(cfg.get("verify") or {}), "repo_path": str(repo_path)}
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )
    return app


def _init_git_repo_with_catalog(tmp_path: Path) -> tuple[Path, str]:
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test User"], check=True)
    cat_path = work / "docs" / "acceptance-catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": 1,
        "version": "scope/v1",
        "goal_summary": "Delivery acceptance catalog",
        "groups": [
            {
                "id": "G1",
                "name": "Core Pipeline",
                "nodes": [
                    {
                        "id": "G1-01",
                        "code": "P-01",
                        "kind": "capability",
                        "weight": 50,
                        "earned": 0,
                        "tasks": ["PIPE-10"],
                        "outcome": "Arbitration workflow complete",
                    }
                ],
            }
        ],
    }
    cat_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    return bare, head_sha


def _post(
    app: ControlPlaneApp,
    path: str,
    payload: dict,
    headers: dict[str, str] | None = None,
):
    return app.dispatch("POST", path, raw_body=json.dumps(payload).encode("utf-8"), headers=headers)


def _apply_merged_reject(
    app: ControlPlaneApp,
    tid: str,
    findings: list[dict],
    *,
    prior_rejects: int,
    commit_sha: str = "a" * 40,
) -> dict:
    app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": commit_sha})
    app.tasks.update_task_context("demo", tid, {"review_reject_count": prior_rejects})
    payload = {
        "reviewed_snapshots": app._capture_review_snapshots("demo", [tid]),
        "merged": {
            "reviewers": [{"id": "claude_opus_high", "ok": True}],
            "results": {
                tid: {
                    "verdict": "reject",
                    "summaries": ["Found remaining acceptance findings"],
                    "findings": findings,
                    "reviewer_verdicts": {"claude_opus_high": "reject"},
                }
            },
            "out_of_scope_proposals": [],
        }
    }
    resp = _post(app, "/v1/projects/demo/acceptance/apply-verdicts", payload)
    assert resp.status == 200, resp.body
    return resp.body


def test_apply_verdicts_smart_arbitration_recommendations(tmp_path: Path) -> None:
    """rework_arbitration recommends lock_rework_checklist on round 2 + blocker, and accept_and_split_followup on round>=3 or non-blocker."""
    app = _make_app(tmp_path)

    # Case 1: rej_count == 2 with a blocker -> recommend lock_rework_checklist
    app.tasks.add_task("demo", TaskSpec(task_id="T-blk2", title="Round 2 blocker task", priority=20))
    res1 = _apply_merged_reject(
        app,
        "T-blk2",
        [
            {"severity": "blocker", "location": "src/core.py:42", "detail": "Crash on empty input"},
            {"severity": "major", "location": "src/core.py:88", "detail": "Missing boundary log"},
        ],
        prior_rejects=1,
    )
    assert res1["summary"]["settlements"]["T-blk2"]["action"] == "escalated_max_rejects"
    assert res1["summary"]["settlements"]["T-blk2"]["recommended_action"] == "lock_rework_checklist"

    t1 = app.tasks.get("demo", "T-blk2")
    assert t1.state == "escalated"
    assert t1.context["last_acceptance_review"]["blocker_count"] == 1
    assert t1.context["last_acceptance_review"]["major_count"] == 1
    assert t1.context["rework_arbitration_meta"] == {
        "reject_count": 2,
        "blocker_count": 1,
        "major_count": 1,
        "finding_count": 2,
        "recommended_action": "lock_rework_checklist",
    }
    q1 = t1.context["decision_questions"][0]
    assert q1["id"] == "rework_arbitration"
    opts1 = {o["action"]: o for o in q1["options"]}
    assert list(opts1.keys()) == ["accept_and_split_followup", "lock_rework_checklist", "requeue"]
    assert opts1["lock_rework_checklist"]["recommended"] is True
    assert opts1["accept_and_split_followup"]["recommended"] is False
    assert opts1["requeue"]["recommended"] is False

    # Case 2: rej_count == 2 with 0 blockers & major-only -> recommend accept_and_split_followup
    app.tasks.add_task("demo", TaskSpec(task_id="T-maj2", title="Round 2 major-only task", priority=20))
    res2 = _apply_merged_reject(
        app,
        "T-maj2",
        [
            {"severity": "major", "location": "src/edge.py:15", "detail": "Minor edge case retry jitter"},
            {"severity": "major", "location": "src/edge.py:90", "detail": "Formatting consistency"},
        ],
        prior_rejects=1,
    )
    assert res2["summary"]["settlements"]["T-maj2"]["recommended_action"] == "accept_and_split_followup"
    t2 = app.tasks.get("demo", "T-maj2")
    assert t2.context["rework_arbitration_meta"] == {
        "reject_count": 2,
        "blocker_count": 0,
        "major_count": 2,
        "finding_count": 2,
        "recommended_action": "accept_and_split_followup",
    }
    opts2 = {o["action"]: o for o in t2.context["decision_questions"][0]["options"]}
    assert opts2["accept_and_split_followup"]["recommended"] is True
    assert opts2["lock_rework_checklist"]["recommended"] is False
    assert opts2["requeue"]["recommended"] is False

    # Case 3: rej_count >= 3 WITH blocker -> keep recommending lock_rework_checklist (never split blockers)
    app.tasks.add_task("demo", TaskSpec(task_id="T-blk3", title="Round 3 blocker task", priority=20))
    res3 = _apply_merged_reject(
        app,
        "T-blk3",
        [{
            "severity": "blocker",
            "scope": "core_ac",
            "confidence": 0.95,
            "location": "src/hard.py:12",
            "evidence_quote": "assert result == expected",
            "detail": "Persistent blocker",
        }],
        prior_rejects=2,
    )
    assert res3["summary"]["settlements"]["T-blk3"]["recommended_action"] == "lock_rework_checklist"
    t3 = app.tasks.get("demo", "T-blk3")
    assert t3.context["rework_arbitration_meta"]["reject_count"] == 3
    assert t3.context["rework_arbitration_meta"]["blocker_count"] == 1
    assert t3.context["rework_arbitration_meta"]["recommended_action"] == "lock_rework_checklist"
    opts3 = {o["action"]: o for o in t3.context["decision_questions"][0]["options"]}
    assert opts3["accept_and_split_followup"]["recommended"] is False
    assert opts3["lock_rework_checklist"]["recommended"] is True


def test_apply_verdicts_server_side_merge_passes_task_review_meta(tmp_path: Path) -> None:
    """Server-side merge_batch_verdicts in apply-verdicts extracts task_review_meta so PIPE-23 scope-lock applies."""
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-r2", title="High-round task", priority=20))
    app.tasks.mark_awaiting_acceptance("demo", "T-r2", summary={"commit_sha": "b" * 40})
    app.tasks.update_task_context("demo", "T-r2", {"review_reject_count": 2})

    payload = {
        "task_ids": ["T-r2"],
        "reviewer_runs": [
            {
                "id": "claude_opus_high",
                "ok": True,
                "payload": {
                    "results": [
                        {"task_id": "T-r2", "verdict": "pass", "summary": "All core ACs and prior defects fixed"}
                    ],
                    "out_of_scope_proposals": [],
                },
            },
            {
                "id": "gemini_neon_high",
                "ok": True,
                "payload": {
                    "results": [
                        {
                            "task_id": "T-r2",
                            "verdict": "reject",
                            "summary": "Found an edge-case nit",
                            "findings": [
                                {
                                    "severity": "major",
                                    "scope": "edge_case",
                                    "confidence": 0.85,
                                    "location": "src/util.py:77",
                                    "detail": "Rare edge-case timestamp formatting",
                                    "evidence_quote": "fmt_ts(val)",
                                }
                            ],
                        }
                    ],
                    "out_of_scope_proposals": [],
                },
            },
        ],
    }
    resp = _post(app, "/v1/projects/demo/acceptance/apply-verdicts", payload)
    assert resp.status == 200, resp.body
    assert resp.body["merged"]["results"]["T-r2"]["verdict"] == "pass"
    assert len(resp.body["merged"]["out_of_scope_proposals"]) == 1
    assert resp.body["summary"]["settlements"]["T-r2"]["action"] == "accepted"
    assert app.tasks.get("demo", "T-r2").state == "done"


def test_submit_decision_accept_and_split_followup_without_catalog_and_auth_scope(tmp_path: Path) -> None:
    """accept_and_split_followup atomically completes main task, creates P2 follow-up, and requires projects:write."""
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "worker-only",
                    "token_env": "TEST_WORKER_TOK",
                    "projects": ["demo"],
                    "scopes": ["tasks:read", "tasks:write"],
                },
                {
                    "name": "operator",
                    "token_env": "TEST_OP_TOK",
                    "projects": ["demo"],
                    "scopes": ["tasks:read", "tasks:write", "projects:write", "acceptance:review"],
                },
            ]
        },
        environ={
            "TEST_WORKER_TOK": "worker-secret-token-1234",
            "TEST_OP_TOK": "operator-secret-token-5678",
        },
    )
    app = _make_app(tmp_path, auth=auth)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PIPE-10",
            title="Implement arbitration core",
            priority=10,
            labels=("domain:pipeline", "priority:P0"),
            owned_paths=("src/dcp/server/routers/tasks.py",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PIPE-11",
            title="Downstream dependent task",
            priority=20,
            depends_on=("PIPE-10",),
        ),
    )
    findings = [
        {
            "severity": "major",
            "location": "src/dcp/server/routers/tasks.py:880",
            "detail": "Improve edge-case error message wording",
            "evidence_quote": "raise ConflictError(...)",
        },
        {
            "severity": "minor",
            "location": "src/dcp/server/ui/cards.py:120",
            "detail": "Add tooltip aria-label polish",
            "evidence_quote": '<span class="arb-pill">',
        },
    ]
    app.tasks.mark_awaiting_acceptance("demo", "PIPE-10", summary={"commit_sha": "c" * 40})
    app.tasks.update_task_context("demo", "PIPE-10", {"review_reject_count": 1})
    op_headers = {"authorization": "Bearer operator-secret-token-5678"}
    worker_headers = {"authorization": "Bearer worker-secret-token-1234"}

    # Trigger arbitration escalation
    apply_payload = {
        "merged": {
            "reviewers": [{"id": "claude_opus_high", "ok": True}],
            "results": {
                "PIPE-10": {
                    "verdict": "reject",
                    "summaries": ["Only edge/major items left"],
                    "findings": findings,
                    "reviewer_verdicts": {"claude_opus_high": "reject"},
                }
            },
            "out_of_scope_proposals": [],
        }
    }
    _post(
        app,
        "/v1/projects/demo/acceptance/apply-verdicts",
        apply_payload,
        op_headers,
    )
    esc_task = app.tasks.get("demo", "PIPE-10")
    assert esc_task.state == "escalated"

    # Worker without projects:write MUST be rejected (403) both explicitly AND via answer-option smuggling!
    resp_forbidden_explicit = _post(
        app,
        "/v1/projects/demo/tasks/PIPE-10/decision",
        {"action": "accept_and_split_followup"},
        worker_headers,
    )
    assert resp_forbidden_explicit.status == 403

    accept_label = esc_task.context["decision_questions"][0]["options"][0]["label"]
    resp_forbidden_via_ans = _post(
        app,
        "/v1/projects/demo/tasks/PIPE-10/decision",
        {
            "action": "requeue",
            "answers": [{"question_id": "rework_arbitration", "selected": [accept_label]}],
        },
        worker_headers,
    )
    assert resp_forbidden_via_ans.status == 403
    assert app.tasks.get("demo", "PIPE-10").state == "escalated"

    # Operator dispatches via selected answer option (verifying answer->action dispatch too!)
    resp_ok = _post(
        app,
        "/v1/projects/demo/tasks/PIPE-10/decision",
        {
            "action": "requeue",
            "answers": [{"question_id": "rework_arbitration", "selected": [accept_label]}],
            "custom_note": "主功能已完整，边缘项放 P2 跟进",
        },
        op_headers,
    )
    assert resp_ok.status == 200, resp_ok.body
    body = resp_ok.body
    main_t = body["task"]
    follow_t = body["followup_task"]
    assert main_t["state"] == "done"
    assert body["award"] is None
    assert "PIPE-11" in body["unblocked"]
    assert app.tasks.get("demo", "PIPE-11").state == "ready"
    assert main_t["context"]["rework_priority"] is False
    assert main_t["context"].get("locked_rework_findings") is None
    assert main_t["context"].get("rework_arbitration_meta") is None
    assert main_t["context"]["completion_summary"]["accepted_via"] == "rework_arbitration_split_followup"
    assert main_t["context"]["completion_summary"]["split_followup_task_id"] == follow_t["task_id"]

    # Verify follow-up task properties
    assert follow_t is not None
    assert follow_t["task_id"].startswith("PIPE-")
    assert follow_t["priority"] == 60
    assert follow_t["depends_on"] == []
    assert follow_t["state"] == "ready"
    assert "domain:pipeline" in follow_t["context"]["labels"]
    assert "review:followup" in follow_t["context"]["labels"]
    assert "priority:P2" in follow_t["context"]["labels"]
    assert "priority:P0" not in follow_t["context"]["labels"]
    assert follow_t["context"]["source_task_id"] == "PIPE-10"
    assert set(follow_t["owned_paths"]) == {
        "src/dcp/server/routers/tasks.py",
        "src/dcp/server/ui/cards.py",
    }
    assert len(follow_t["acceptance"]) == 2
    assert "tasks.py:880" in follow_t["acceptance"][0]
    desc_info = app.tasks.read_task_text("demo", follow_t["task_id"], "description")
    assert "PIPE-10" in desc_info["text"]
    assert ("c" * 40) in desc_info["text"]
    assert "Improve edge-case error message wording" in desc_info["text"]


def test_submit_decision_accept_and_split_followup_with_goal_catalog(tmp_path: Path) -> None:
    """When goal_catalog is configured, accept_and_split_followup awards bound nodes, completes main, and splits P2."""
    bare, head_sha = _init_git_repo_with_catalog(tmp_path)
    app = _make_app(
        tmp_path,
        repo_path=bare,
        config={"goal_catalog": {"repo_relpath": "docs/acceptance-catalog.json"}},
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="PIPE-10",
            title="Catalog-bound pipeline task",
            priority=10,
            labels=("domain:pipeline",),
        ),
    )
    _apply_merged_reject(
        app,
        "PIPE-10",
        [{"severity": "major", "location": "src/pipeline/worker.py:55", "detail": "Log formatting edge case"}],
        prior_rejects=1,
        commit_sha=head_sha,
    )
    assert app.tasks.get("demo", "PIPE-10").state == "escalated"

    resp = _post(
        app,
        "/v1/projects/demo/tasks/PIPE-10/decision",
        {"action": "accept_and_split_followup", "custom_note": "核销能力节点并拆边缘单"},
    )
    assert resp.status == 200, resp.body
    body = resp.body
    assert body["task"]["state"] == "done"
    assert body["followup_task"] is not None
    assert body["followup_task"]["priority"] == 60
    assert body["award"] is not None
    assert body["award"]["awarded"] is True
    assert "G1-01" in body["award"]["node_ids"]

    # Confirm catalog on canonical git main now shows G1-01 fully earned with evidence citing followup ID
    proj = app.projects.get("demo")
    cat = load_project_goal_catalog(proj.spec)
    assert cat is not None
    node = cat.groups[0].nodes[0]
    assert node.earned == node.weight
    assert body["followup_task"]["task_id"] in node.evidence
    assert head_sha[:10] in node.evidence


def test_submit_decision_lock_rework_checklist_integrates_core24_and_pipe23(tmp_path: Path) -> None:
    """lock_rework_checklist persists locked_rework_findings picked up by build_task_context & extract_task_rereview_meta."""
    app = _make_app(tmp_path)
    app.tasks.add_task(
        "demo",
        TaskSpec(task_id="T-lock", title="Lock checklist rework task", priority=20),
    )
    _apply_merged_reject(
        app,
        "T-lock",
        [
            {
                "severity": "blocker",
                "location": "src/engine.py:123",
                "detail": "Missing rollback on transient DB lock",
                "evidence_quote": "conn.execute(...)",
            }
        ],
        prior_rejects=1,
    )
    assert app.tasks.get("demo", "T-lock").state == "escalated"

    resp = _post(
        app,
        "/v1/projects/demo/tasks/T-lock/decision",
        {
            "action": "lock_rework_checklist",
            "custom_note": "仅修复该 blocker 及直接回归",
        },
    )
    assert resp.status == 200, resp.body
    assert resp.body["locked_rework_findings_count"] == 1
    rec = app.tasks.get("demo", "T-lock")
    assert rec.state == "ready"
    assert rec.context["rework_priority"] is True
    assert rec.context.get("rework_arbitration_meta") is None
    locked = rec.context["locked_rework_findings"]
    assert len(locked) == 1
    assert locked[0]["severity"] == "blocker"
    assert locked[0]["file"] == "src/engine.py"
    assert locked[0]["line"] == 123
    assert locked[0]["scope"] == "previous_finding"
    assert "rollback" in locked[0]["summary"]
    assert locked[0]["evidence"] == "conn.execute(...)"

    # Verify CORE-24 build_task_context picks up locked_rework_findings immediately
    task_ctx = app.tasks.build_task_context("demo", "T-lock")
    assert task_ctx["rework_guidance"] is not None
    assert len(task_ctx["rework_guidance"]["locked_rework_findings"]) == 1
    assert task_ctx["rework_guidance"]["locked_rework_findings"][0]["file"] == "src/engine.py"

    # Verify PIPE-23 extract_task_rereview_meta picks up locked_rework_findings immediately
    rereview_meta = extract_task_rereview_meta(rec.to_dict())
    assert rereview_meta["review_reject_count"] == 2
    assert len(rereview_meta["locked_rework_findings"]) == 1
    assert rereview_meta["locked_rework_findings"][0]["path"] == "src/engine.py"

    # Verify CORE-24 0-findings guard is still respected when lock_rework_checklist has zero findings
    app.tasks.add_task("demo", TaskSpec(task_id="T-zero", title="Zero findings task", priority=30))
    app.tasks.escalate_task("demo", "T-zero", reason="needs human")
    app.tasks.update_task_context(
        "demo",
        "T-zero",
        {"last_acceptance_review": {"verdict": "reject", "findings": [], "summaries": ["empty"]}},
    )
    resp_zero = _post(
        app,
        "/v1/projects/demo/tasks/T-zero/decision",
        {"action": "lock_rework_checklist"},
    )
    assert resp_zero.status == 200
    assert resp_zero.body["locked_rework_findings_count"] == 0
    assert resp_zero.body["task"]["context"]["rework_priority"] is False

    # Verify strict full-scope requeue clears locked_rework_findings
    app.tasks.escalate_task("demo", "T-lock", reason="re-escalated")
    resp_req = _post(
        app,
        "/v1/projects/demo/tasks/T-lock/decision",
        {"action": "requeue", "custom_note": "全量返工"},
    )
    assert resp_req.status == 200
    assert resp_req.body["task"]["context"].get("locked_rework_findings") is None


def test_arbitration_ui_card_rendering_csp_and_js_syntax(tmp_path: Path) -> None:
    """Arbitration card displays round/severity pills, data-option-action, strict CSP, and valid JS syntax."""
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-ui-blk", title="Blocker round 2 card", priority=10))
    _apply_merged_reject(
        app,
        "T-ui-blk",
        [
            {"severity": "blocker", "location": "src/a.py:10", "detail": "Blocker issue"},
            {"severity": "major", "location": "src/b.py:20", "detail": "Major issue"},
        ],
        prior_rejects=1,
    )
    app.tasks.add_task("demo", TaskSpec(task_id="T-ui-maj", title="Major-only round 2 card", priority=15))
    _apply_merged_reject(
        app,
        "T-ui-maj",
        [{"severity": "major", "location": "src/c.py:30", "detail": "Edge case major"}],
        prior_rejects=1,
    )

    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    html = resp.raw_bytes.decode("utf-8")

    # Summary pill bar renders reject counts & blocker/major counts with appropriate classes
    assert "连续打回 2 次" in html
    assert '<span class="arb-pill arb-pill-blocker">Blocker 1</span>' in html
    assert '<span class="arb-pill arb-pill-major">Major 1</span>' in html
    assert '<span class="arb-pill arb-pill-neutral">Blocker 0</span>' in html

    # Options carry explicit data-option-action attributes and pre-check recommended choices
    assert 'data-option-action="accept_and_split_followup"' in html
    assert 'data-option-action="lock_rework_checklist"' in html
    assert 'data-option-action="requeue"' in html
    assert 'data-option-action="lock_rework_checklist" checked' in html
    choice = re.search(r'<input[^>]*data-option-action="accept_and_split_followup"[^>]*>', html)[0]
    assert "data-consequence=" in choice and " checked" not in choice

    # Strict CSP verification: ZERO inline style=, ZERO inline event handlers (onclick= etc.), ZERO inline <script>
    assert not re.search(r'\bstyle\s*=', html, re.IGNORECASE)
    assert not re.search(r'\bon[a-z]+\s*=', html, re.IGNORECASE)
    assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.IGNORECASE)

    # Frontend JS wires data-option-action and passes `node --check` cleanly
    js_text = APP_JS_PATH.read_text(encoding="utf-8")
    assert "optionAction" in js_text
    assert "accept_and_split_followup" in js_text
    assert "allow_land_and_split_followup" in js_text
    assert "lock_rework_checklist" in js_text
    node_res = subprocess.run(["node", "--check", str(APP_JS_PATH)], capture_output=True, text=True)
    assert node_res.returncode == 0, node_res.stderr


def test_pre_land_arbitration_ui_card_renders_allow_land_and_split_followup_action(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-pre-ui", title="Pre-land arbitration card", priority=15))
    app.tasks.update_task_context(
        "demo",
        "T-pre-ui",
        {
            "review_reject_count": 3,
            "rework_arbitration_meta": {
                "reject_count": 3,
                "blocker_count": 0,
                "major_count": 2,
                "finding_count": 2,
                "recommended_action": "allow_land_and_split_followup",
                "stage": "pre_land",
            },
        },
    )
    app.tasks.escalate_task(
        "demo",
        "T-pre-ui",
        reason="连续 3 次未通过预合入独立审查",
        escalation_kind="rework_arbitration",
        questions=[
            {
                "id": "rework_arbitration",
                "question": "任务 T-pre-ui 已连续 3 次未通过预合入审查，请选择处置方式",
                "multi_select": False,
                "options": [
                    {
                        "id": "allow_land_and_split_followup",
                        "action": "allow_land_and_split_followup",
                        "label": "授权经权威 CI 合入主单，并将剩余缺陷拆分为独立 P2 follow-up 任务",
                        "detail": "跳过重复预审，经 CI + CAS 合入后自动拆单",
                        "recommended": True,
                    },
                    {
                        "id": "lock_rework_checklist",
                        "action": "lock_rework_checklist",
                        "label": "锁定当前缺陷清单放回 Ready 返工",
                        "detail": "仅验本清单",
                        "recommended": False,
                    },
                ],
            }
        ],
    )
    resp = app.dispatch("GET", "/ui/projects/demo")
    assert resp.status == 200
    html = resp.raw_bytes.decode("utf-8")
    choice = re.search(r'<input[^>]*data-option-action="allow_land_and_split_followup"[^>]*>', html)[0]
    assert "data-consequence=" in choice and " checked" not in choice
    assert "授权经 CI 合入并拆分后续任务" in html

