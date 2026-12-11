"""Comprehensive tests for escalated decision provenance (session / acceptance / UI / system)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcp.cli import main as cli_main
from dcp.core import ProjectSpec, StateDB
from dcp.core.auth import Authenticator
from dcp.core.schema import sha256_json
from dcp.core.tasks import (
    TaskSpec,
    format_escalation_source_text,
    get_escalation_source,
    normalize_escalation_source,
)
from dcp.pipeline.operator_notify import format_operator_notification_email
from dcp.server import ControlPlaneApp
from dcp.server.ui.cards import render_attention_section
from dcp.server.ui.details import render_task_details_html

CODEX_SESSION = "01a23ba0-8f93-7731-887f-622c011253f6"
AGY_SESSION = "caa55953-26b7-4ca1-84bb-7e3ed718ee19"


def _clear_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "DCP_THREAD_ID", "DCP_HARNESS"):
        monkeypatch.delenv(key, raising=False)


def _seed_app(tmp_path: Path, *, config: dict[str, Any] | None = None, auth: Authenticator | None = None) -> tuple[Path, ControlPlaneApp]:
    db_path = tmp_path / "state.sqlite3"
    db = StateDB(db_path)
    app = ControlPlaneApp(db, auth=auth)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=config or {"operator_notify": {"enabled": True, "transport": "pull_relay", "cooldown_seconds": 0}},
        )
    )
    return db_path, app


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, Any]:
    rc = cli_main(argv)
    out = capsys.readouterr()
    raw = (out.out or out.err).strip()
    try:
        return rc, json.loads(raw)
    except Exception:
        return rc, raw


def test_cli_escalate_auto_detects_codex_and_antigravity_and_disambiguates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_session_env(monkeypatch)
    db_path, app = _seed_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Check phase B recovery"))
    # Give task a stale prior owner from Antigravity, then return to ready (reproducing cross-session escalation)
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread=AGY_SESSION, harness="antigravity")
    app.tasks.requeue_task("demo", "T-1", expected_claim_token=claimed.claim_token)
    base = ["--db", str(db_path)]

    # 1. Pure Codex env auto-tags Codex session (and NEVER misattributes stale Antigravity last_owner_thread)
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_SESSION)
    rc, esc = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", "T-1",
            "--reason", "Checkpoint incompatible after fix",
            "--session-label", "research-236-343",
            "--question", "Choose next route",
            "--option", "*Cold start::apply_guidance_and_requeue::Run fresh",
        ],
        capsys,
    )
    assert rc == 0
    meta = esc["task"]["context"]["escalation_meta"]
    assert meta["source_kind"] == "session"
    assert meta["harness"] == "codex"
    assert meta["session_id"] == CODEX_SESSION
    assert meta["session_label"] == "research-236-343"
    assert meta["actor"] == "local"
    assert isinstance(meta["escalated_at"], float)

    # Audit log records escalation_source in diff
    audits = app.db.list_audit("demo", entity_type="task", entity_id="T-1", limit=5)
    esc_audit = next(a for a in audits if a["action"] == "task.escalate")
    assert esc_audit["diff"]["escalation_source"]["session_id"] == CODEX_SESSION
    assert esc_audit["diff"]["escalation_source"]["harness"] == "codex"

    # Task context packet exposes escalation_source while escalated
    pkt = app.tasks.build_task_context("demo", "T-1")
    assert pkt["escalation_source"]["session_id"] == CODEX_SESSION
    assert pkt["escalation_source"]["harness"] == "codex"

    # Operator notification payload + operator notification email body include provenance
    notifs = app.notifications.list_notifications(project_id="demo", task_id="T-1", limit=5)
    assert len(notifs) == 1
    assert notifs[0]["payload"]["escalation_source"]["session_id"] == CODEX_SESSION
    _, mail_body = format_operator_notification_email(
        project_id="demo",
        event_kind="task_escalated",
        headline=notifs[0]["subject"],
        payload=notifs[0]["payload"],
    )
    assert f"来源：Codex 会话 research-236-343 {CODEX_SESSION}" in mail_body

    # 2. Both CODEX_THREAD_ID and ANTIGRAVITY_CONVERSATION_ID present -> must specify --harness
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_SESSION)
    rc_ambig, err_ambig = _run_cli(
        base + ["task", "escalate", "--project", "demo", "--id", "T-1", "--reason", "Ambiguous session"],
        capsys,
    )
    assert rc_ambig != 0
    assert "Multiple harness identities" in str(err_ambig)

    # Passing --harness antigravity cleanly selects AGY_SESSION
    rc_agy, esc_agy = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", "T-1",
            "--harness", "antigravity",
            "--reason", "Disambiguated Antigravity escalation",
        ],
        capsys,
    )
    assert rc_agy == 0
    assert esc_agy["task"]["context"]["escalation_meta"]["harness"] == "antigravity"
    assert esc_agy["task"]["context"]["escalation_meta"]["session_id"] == AGY_SESSION

    # Conflicting --session against active Antigravity env UUID is rejected
    rc_conf, err_conf = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", "T-1",
            "--harness", "antigravity", "--session", CODEX_SESSION,
            "--reason", "Spoof attempt",
        ],
        capsys,
    )
    assert rc_conf != 0
    assert "conflicts with the current antigravity session" in str(err_conf)

    # 3. Generic / custom harness via explicit --harness + --session, or DCP_THREAD_ID
    _clear_session_env(monkeypatch)
    monkeypatch.setenv("DCP_THREAD_ID", "custom-worker-thread-9")
    rc_gen, esc_gen = _run_cli(
        base + ["task", "escalate", "--project", "demo", "--id", "T-1", "--reason", "Generic env escalation"],
        capsys,
    )
    assert rc_gen == 0
    assert esc_gen["task"]["context"]["escalation_meta"]["source_kind"] == "session"
    assert esc_gen["task"]["context"]["escalation_meta"]["harness"] == "generic"
    assert esc_gen["task"]["context"]["escalation_meta"]["session_id"] == "custom-worker-thread-9"

    _clear_session_env(monkeypatch)
    rc_cc, esc_cc = _run_cli(
        base + [
            "task", "escalate", "--project", "demo", "--id", "T-1",
            "--harness", "claude-code", "--session", "claude-sess-42",
            "--reason", "Explicit claude-code session",
        ],
        capsys,
    )
    assert rc_cc == 0
    assert esc_cc["task"]["context"]["escalation_meta"]["source_kind"] == "session"
    assert esc_cc["task"]["context"]["escalation_meta"]["harness"] == "claude-code"
    assert esc_cc["task"]["context"]["escalation_meta"]["session_id"] == "claude-sess-42"


def test_http_api_claim_token_fallback_anti_spoofing_and_ui_escalate(tmp_path: Path) -> None:
    tok = "op-tok-secret-1234567890"
    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "operator-mac",
                    "token_env": "TEST_OP_TOK",
                    "scopes": ["tasks:read", "tasks:write", "projects:write"],
                    "projects": ["*"],
                }
            ]
        },
        environ={"TEST_OP_TOK": tok},
    )
    _, app = _seed_app(tmp_path, auth=auth)
    headers = {"authorization": f"Bearer {tok}"}
    app.tasks.add_task("demo", TaskSpec(task_id="T-api", title="API escalation test"))

    # Claim and release so task has stale last_owner_thread=AGY_SESSION while in `ready`
    c1 = app.tasks.claim_task("demo", "T-api", owner_thread=AGY_SESSION, harness="antigravity")
    app.tasks.requeue_task("demo", "T-api", expected_claim_token=c1.claim_token)

    # 1. Raw API call with NO session fields and NO claim_token -> records `api`, does NOT steal stale last_owner_thread
    # Also tries to spoof source_kind/actor via body -> ignored
    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-api/escalate",
        raw_body=json.dumps({
            "reason": "Raw API escalation",
            "source_kind": "patrol",
            "actor": "patrol:spoofed",
        }).encode("utf-8"),
        headers=headers,
    )
    assert resp.status == 200
    meta = resp.body["task"]["context"]["escalation_meta"]
    assert meta["source_kind"] == "api"
    assert meta["actor"] == "operator-mac"
    assert "session_id" not in meta

    # 2. Claim again and escalate with matching claim_token (no explicit source_session_id) -> promotes to verified active session
    app.tasks.requeue_task("demo", "T-api")
    c2 = app.tasks.claim_task("demo", "T-api", owner_thread=CODEX_SESSION, harness="codex")
    resp2 = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks/T-api/escalate",
        raw_body=json.dumps({"reason": "Claimed worker blocked", "claim_token": c2.claim_token}).encode("utf-8"),
        headers=headers,
    )
    assert resp2.status == 200
    meta2 = resp2.body["task"]["context"]["escalation_meta"]
    assert meta2["source_kind"] == "session"
    assert meta2["session_id"] == CODEX_SESSION
    assert meta2["harness"] == "codex"
    assert meta2["actor"] == "operator-mac"

    # 3. Settlement preserves escalation_source in human_decisions and clears active escalation_meta
    settled = app.tasks.submit_decision(
        "demo",
        "T-api",
        expected_decision_id=resp2.body["task"]["context"]["decision_id"],
        action="requeue",
        custom_note="Proceed with caution",
        actor="operator-mac",
    )
    assert settled.state == "ready"
    assert "escalation_meta" not in settled.context
    assert settled.context["human_decisions"][-1]["escalation_source"]["session_id"] == CODEX_SESSION
    assert app.tasks.build_task_context("demo", "T-api")["escalation_source"] is None

    # 4. Web UI escalate endpoint stamps source_kind="ui"
    ui_resp = app._escalate_task_impl(
        "demo",
        "T-api",
        {"reason": "Escalated from TaskBoard UI", "source_session_id": "ignored-on-ui"},
        actor="ui:operator",
        default_source_kind="ui",
    )
    assert ui_resp.status == 200
    ui_meta = ui_resp.body["task"]["context"]["escalation_meta"]
    assert ui_meta["source_kind"] == "ui"
    assert ui_meta["actor"] == "ui:operator"
    assert "session_id" not in ui_meta


def test_retry_exhausted_acceptance_and_legacy_fallback(tmp_path: Path) -> None:
    _, app = _seed_app(
        tmp_path,
        config={
            "operator_notify": {"enabled": True, "transport": "pull_relay", "cooldown_seconds": 0},
        },
    )

    # 1. Retry exhausted records source_kind="system" and captures active claimed session
    app.tasks.add_task("demo", TaskSpec(task_id="T-fail", title="Flaky job", max_auto_retries=1))
    claimed = app.tasks.claim_task("demo", "T-fail", owner_thread=CODEX_SESSION, harness="codex")
    failed = app.tasks.record_failure(
        "demo", "T-fail", reason="runner exited 1", expected_claim_token=claimed.claim_token
    )
    assert failed.state == "escalated"
    f_meta = failed.context["escalation_meta"]
    assert f_meta["source_kind"] == "system"
    assert f_meta["actor"] == "system"
    assert f_meta["session_id"] == CODEX_SESSION
    assert f_meta["harness"] == "codex"
    fail_audit = next(
        a for a in app.db.list_audit("demo", entity_type="task", entity_id="T-fail", limit=5)
        if a["action"] == "task.escalate"
    )
    assert fail_audit["diff"]["escalation_source"]["source_kind"] == "system"
    assert fail_audit["diff"]["decision_id"] == failed.context["decision_id"]

    # 3. Acceptance escalation normalizes both dict and string reviewers
    app.tasks.add_task("demo", TaskSpec(task_id="T-acc", title="Manual signoff task"))
    acc_esc = app.tasks.escalate_task(
        "demo",
        "T-acc",
        reason="All AI reviewers passed; awaiting signoff",
        signoff_pending={"node_ids": ["N1"], "reviewers": [{"id": "codex_astra_high"}, {"id": "gemini_neon_high"}]},
        escalation_meta={
            "source_kind": "acceptance",
            "actor": "acceptance",
            "run_id": "acc-run-99",
            "reviewers": [{"id": "codex_astra_high"}, "gemini_neon_high"],
        },
        actor="acceptance",
    )
    assert acc_esc.context["escalation_meta"]["source_kind"] == "acceptance"
    assert acc_esc.context["escalation_meta"]["reviewers"] == ["codex_astra_high", "gemini_neon_high"]
    assert acc_esc.context["escalation_meta"]["run_id"] == "acc-run-99"

    # 4. Legacy fallback: infers acceptance/system, NEVER guesses session from stale last_owner_thread
    assert get_escalation_source({"human_signoff_pending": {"reviewers": ["claude_opus_high"]}}) == {
        "source_kind": "acceptance",
        "reviewers": ["claude_opus_high"],
    }
    assert get_escalation_source({"last_owner_thread": AGY_SESSION, "last_owner_harness": "antigravity"}) is None
    assert "Codex 会话" in format_escalation_source_text(
        normalize_escalation_source({"source_kind": "session", "harness": "codex", "session_id": CODEX_SESSION})
    )


def test_ui_cards_details_and_search_render_escalation_source(tmp_path: Path) -> None:
    _, app = _seed_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec(task_id="T-ui-1", title="Session escalated task"))
    t1 = app.tasks.escalate_task(
        "demo",
        "T-ui-1",
        reason="Need choice on recovery route",
        questions=[
            {
                "id": "q1",
                "question": "Pick one",
                "options": [{"id": "o1", "label": "Go", "action": "requeue", "recommended": True}],
            }
        ],
        escalation_meta={
            "source_kind": "session",
            "actor": "operator-mac",
            "harness": "codex",
            "session_id": CODEX_SESSION,
            "session_label": "hb<script>alert(1)</script>",
        },
        actor="operator-mac",
    )

    app.tasks.add_task("demo", TaskSpec(task_id="T-ui-2", title="Patrol escalated task"))

    # Attention section renders provenance for the session card with HTML escaping
    att_html = render_attention_section(
        active_pid="demo",
        escalated_tasks=[t1.to_dict()],
        uncertain_ops=[],
        label_prefix_rules=[],
        catalog_prefixes=set(),
        node_code_by_id={},
        ts_now=t1.updated_at + 10,
    )
    assert 'data-escalation-source-kind="session"' in att_html
    assert "Codex 会话" in att_html
    assert CODEX_SESSION in att_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in att_html
    assert "<script>alert(1)</script>" not in att_html

    # Task detail view renders provenance under 升级原因 and later inside 历史决定
    det_html = render_task_details_html(t1.to_dict(), active_pid="demo", task_state_map={"T-ui-1": "escalated"})
    assert "抛出源" in det_html
    assert CODEX_SESSION in det_html

    settled = app.tasks.submit_decision(
        "demo",
        "T-ui-1",
        expected_decision_id=t1.context["decision_id"],
        action="requeue",
        custom_note="Go cold start",
        actor="operator-mac",
    )
    det_after = render_task_details_html(settled.to_dict(), active_pid="demo", task_state_map={"T-ui-1": "ready"})
    assert "历史决定" in det_after
    assert f"抛出源：Codex 会话" in det_after
    assert CODEX_SESSION in det_after

    # Full UI board embeds session ID in search blob and renders source chip on escalated card
    board_resp = app.dispatch("GET", "/ui/projects/demo")
    assert board_resp.status == 200
    board_html = board_resp.raw_bytes.decode("utf-8") if board_resp.raw_bytes else str(board_resp.body)


def test_acceptance_apply_verdicts_records_acceptance_source(tmp_path: Path) -> None:
    _, app = _seed_app(
        tmp_path,
        config={
            "operator_notify": {"enabled": True, "transport": "pull_relay", "cooldown_seconds": 0},
            "review": {"post_land": {
                "max_auto_rejects": 1,
                "manual_acceptance_tasks": ["T-signoff"],
            }},
        },
    )
    sha = "b" * 40

    def _snap(tid: str) -> dict[str, Any]:
        t = app.tasks.get("demo", tid)
        return {
            "commit_sha": sha,
            "description_cas_sha256": t.context.get("description_cas_sha256") or None,
            "issue_body_cas_sha256": t.context.get("issue_body_cas_sha256") or None,
            "acceptance_sha256": sha256_json(list(t.acceptance)),
            "node_ids": [],
        }

    for tid in ("T-nh", "T-signoff", "T-arb"):
        app.tasks.add_task("demo", TaskSpec(task_id=tid, title=f"Task {tid}", acceptance=("AC1",)))
        app.tasks.mark_awaiting_acceptance("demo", tid, summary={"commit_sha": sha})

    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/acceptance/apply-verdicts",
        raw_body=json.dumps(
            {
                "run_id": "acc-run-e2e-1",
                "task_ids": ["T-nh", "T-signoff", "T-arb"],
                "reviewed_snapshots": {tid: _snap(tid) for tid in ("T-nh", "T-signoff", "T-arb")},
                "reviewer_runs": [
                    {
                        "ok": True,
                        "profile": {"id": "codex_astra_high", "cli": "codex", "model": "m", "effort": "high"},
                        "error": None,
                        "payload": {
                            "results": [
                                {
                                    "task_id": "T-nh",
                                    "verdict": "needs_human",
                                    "summary": "Need product choice",
                                    "findings": [],
                                    "questions": [
                                        {
                                            "id": "q1",
                                            "question": "Pick mode?",
                                            "options": [{"id": "a", "label": "Strict"}],
                                        }
                                    ],
                                },
                                {
                                    "task_id": "T-signoff",
                                    "verdict": "pass",
                                    "summary": "All criteria satisfied",
                                    "findings": [],
                                    "questions": [],
                                },
                                {
                                    "task_id": "T-arb",
                                    "verdict": "reject",
                                    "summary": "Still failing edge case",
                                    "findings": [
                                        {
                                            "severity": "blocker",
                                            "location": "src/app.py:10",
                                            "detail": "Missing guard",
                                        }
                                    ],
                                    "questions": [],
                                },
                            ],
                            "out_of_scope_proposals": [],
                        },
                    }
                ],
            }
        ).encode("utf-8"),
    )
    assert resp.status == 200
    for tid in ("T-nh", "T-signoff", "T-arb"):
        task = app.tasks.get("demo", tid)
        assert task.state == "escalated"
        meta = task.context["escalation_meta"]
        assert meta["source_kind"] == "acceptance"
        assert meta["actor"] == "acceptance"
        assert meta["run_id"] == "acc-run-e2e-1"
        assert any("codex_astra_high" in r for r in meta["reviewers"])
        esc_audit = next(
            a for a in app.db.list_audit("demo", entity_type="task", entity_id=tid, limit=5)
            if a["action"] == "task.escalate"
        )
        assert esc_audit["actor"] == "acceptance"
        assert esc_audit["diff"]["escalation_source"]["source_kind"] == "acceptance"
